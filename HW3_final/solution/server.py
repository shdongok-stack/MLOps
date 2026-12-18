import json
import os
import re
import time
import uuid
from threading import Lock
from urllib.error import HTTPError

import uvicorn
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool

from agent import BASE, DOMAIN, MODEL, checked_result, generate
from core import CONFIG, database, init, memory
from httpio import Problem, call, identity

app = FastAPI()
VERSION = os.getenv("CONFIG", "baseline")
if VERSION not in ("baseline", "candidate"):
    raise ValueError("Неизвестная конфигурация")

active = set()
lock = Lock()

def auth(authorization: str = Header(""), content_length: int = Header(0)):
    if content_length < 0 or content_length > 16000:
        raise HTTPException(413, "Слишком большой запрос")

    try:
        return identity(authorization)
    except Problem as error:
        raise HTTPException(error.status, str(error))


@app.get("/health")
def health():
    with database() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS count
            FROM chunks
            WHERE scope = 'public'
        """).fetchone()

    with call(DOMAIN + "/health", timeout=3) as response:
        domain = json.load(response)["ok"]

    try:
        with call(BASE + "/models", timeout=3) as response:
            models = json.load(response)["data"]
            llm = MODEL in [model["id"] for model in models]

    except (OSError, ValueError, KeyError):
        llm = False

    return {
        "app": True,
        "database": True,
        "domain": domain,
        "chunks": row["count"],
        "model": MODEL,
        "llm": llm,
        "config": VERSION
    }

# Зная ID запроса, другой пользователь не должен получить чужую трассу
@app.get("/trace/{request_id}")
def trace(request_id: str, user=Depends(auth)):
    with database() as conn:
        row = conn.execute("""
            SELECT id, state, config, trace
            FROM requests
            WHERE id = %s AND user_id = %s
        """, (request_id, user["user_id"])).fetchone()

    if not row:
        raise HTTPException(404, "Запрос не найден")

    row["trace"] = json.loads(row["trace"])
    return row


@app.post("/memory")
def save_memory(
    name: str = Body(min_length=1, max_length=80),
    value: str | None = Body(None, max_length=500),
    delete: bool = Body(False, strict=True),
    user=Depends(auth)
):
    if not name.strip():
        raise HTTPException(400, "Введите название")

    if not delete:
        if not value or not value.strip():
            raise HTTPException(400, "Введите значение")

    memory(user["user_id"], name, value, delete)

    return {"ok": True}

# Если ответ потерялся, повторяем запрос с тем же идентификатором черновика
@app.post("/confirm")
def confirm(
    proposal: str = Body(embed=True, min_length=1, max_length=120),
    authorization: str = Header(""),
    user=Depends(auth)
):
    attempts = []
    url = DOMAIN + "/create_ticket"

    for _ in range(2):
        start = time.monotonic()

        try:
            with call(url, authorization, {"proposal": proposal}) as response:
                ticket = json.load(response)

            checked_result("create_ticket", ticket)

            attempts.append({
                "status": "ok",
                "seconds": time.monotonic() - start
            })

            ticket["attempts"] = attempts
            return ticket

        except HTTPError as error:
            raise HTTPException(error.code, "Отклонено сервисом")

        except OSError as error:
            attempts.append({
                "status": type(error).__name__,
                "seconds": time.monotonic() - start
            })

    raise HTTPException(503, "Нет ответа от сервиса")


# Пустая строка в конце отделяет одно событие SSE от следующего
def event(kind, data):
    text = json.dumps(data, ensure_ascii=False)
    return f"event: {kind}\ndata: {text}\n\n"

# Перед записью в БД скрываем известные токены и пароль
def trace_json(steps):
    text = json.dumps(steps, ensure_ascii=False)

    for key, value in os.environ.items():
        if not value:
            continue

        if key.startswith("TOKEN_") or key in ("DB_PASSWORD", "LLM_API_KEY"):
            secret = json.dumps(value, ensure_ascii=False)[1:-1]
            text = text.replace(secret, "[redacted]")

    return re.sub(r"(?i)Bearer [a-z0-9._~+/-]+", "Bearer [redacted]", text)

def release(pair):
    with lock:
        active.discard(pair)

# Сначала считаем запрос отмененным. Успех ставим только после получения полного ответа
async def stream(user, token, session, question, rid):
    start = time.monotonic()
    end = start + CONFIG["deadline_seconds"]

    steps = []
    answer = ""
    first = None
    reason = None
    state = "cancelled"

    try:
        yield event("start", rid)

        parts = generate(
            user, token, session, question,
            VERSION, steps, end
        )

        async for kind, data in iterate_in_threadpool(parts):
            if kind == "text":
                answer += data

                if first is None and data.strip():
                    first = time.monotonic() - start

            yield event(kind, data)

        if not answer.strip():
            raise Problem(502, "Пустой ответ")

        state = "done"

    except Exception as error:
        state = "error"

        if isinstance(error, Problem):
            reason = str(error)
        else:
            reason = type(error).__name__

    finally:
        steps.append({
            "stage": "finish",
            "state": state,
            "reason": reason,
            "ttft": first,
            "seconds": time.monotonic() - start
        })

        if state != "done":
            answer = ""

        try:
            with database() as conn:
                conn.execute("""
                    UPDATE requests
                    SET answer = %s, state = %s, trace = %s
                    WHERE id = %s
                """, (answer, state, trace_json(steps), rid))

        finally:
            release((user["user_id"], session))

    if state == "done":
        yield event("done", rid)
    else:
        yield event("error", {"id": rid, "reason": reason})

# Для новой реплики запускаем агента. При повторе того же запроса отдаем сохраненный ответ
@app.post("/chat")
def chat(session: str = Body(min_length=1, max_length=120),
         text: str = Body(min_length=1, max_length=1600),
         idempotency_key: str = Body(min_length=1, max_length=120),
         authorization: str = Header(""), user=Depends(auth)):
    uid = user["user_id"]
    pair = (uid, session)
    rid = uuid.uuid4().hex
    with lock:
        if pair in active:
            raise HTTPException(409, "Диалог занят")
        if len(active) >= CONFIG["parallelism"]:
            raise HTTPException(429, "Слишком много запросов")
        active.add(pair)

    try:
        with database() as conn:
            inserted = conn.execute("""
                INSERT INTO requests (
            id, user_id, session, idem, question,
            answer, state, config, trace, created
            ) 
            VALUES (%s,%s,%s,%s,%s,'','running',%s,'[]',%s)
                ON CONFLICT (user_id, idem) DO NOTHING
            """, (rid, uid, session, idempotency_key, text, VERSION, time.time())).rowcount
            if inserted:
                events = stream(user, authorization, session, text, rid)
            else:
                old = conn.execute("""
                    SELECT id, answer FROM requests
                    WHERE user_id=%s AND idem=%s AND session=%s
                      AND question=%s AND state='done'
                """, (uid, idempotency_key, session, text)).fetchone()
                if not old:
                    raise HTTPException(409, "Ключ запроса уже использован")
                events = [event("text", old["answer"]), event("done", old["id"])]

        response = StreamingResponse(events, media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache"})
    except Exception:
        release(pair)
        raise
    if not inserted:
        release(pair)
    return response

if __name__ == "__main__":
    init()
    with database() as conn:
        conn.execute("UPDATE requests SET state='cancelled' WHERE state='running'")
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("APP_PORT", "8010")))

