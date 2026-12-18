import json
import os
import time
import uuid
import uvicorn
from fastapi import FastAPI, Depends, Header, Body, HTTPException
from core import database
from httpio import identity, Problem

app = FastAPI()

# Проверка токена пользователя
def auth(authorization: str = Header("")):
    try:
        return identity(authorization)
    except Problem as e:
        raise HTTPException(e.status, str(e))


@app.get("/health")
def health():
    with database() as conn:
        conn.execute("SELECT 1")

    return {"ok": True}


# Организацию берем из данных авторизованного пользователя
@app.post("/get_account")
def get_account(user=Depends(auth)):
    tenant_id = user["tenant_id"]

    with database() as conn:
        row = conn.execute("""
            SELECT body FROM accounts
            WHERE org = %s
        """, (tenant_id,)).fetchone()

    if not row:
        raise HTTPException(404, "Аккаунт не найден")

    return json.loads(row["body"])


@app.post("/get_service_status")
def get_service_status(
    service_id: str = Body(embed=True),
    account=Depends(get_account)
):
    if service_id not in ["auth", "upload", "search"]:
        raise HTTPException(400, "Неверный service_id")

    region = account["region"]

    with database() as conn:
        row = conn.execute("""
            SELECT body FROM status
            WHERE region = %s AND service = %s
        """, (region, service_id)).fetchone()

    if not row:
        raise HTTPException(404, "Сервис не найден")

    return json.loads(row["body"])


# Проверяем организацию и владельца
@app.post("/get_ticket")
def get_ticket(ticket_id: str = Body(embed=True), user=Depends(auth)):
    user_id = user["user_id"]
    tenant_id = user["tenant_id"]

    # Пользователь может получить только свой тикет
    with database() as conn:
        row = conn.execute("""
            SELECT body FROM tickets
            WHERE id = %s AND org = %s AND user_id = %s
        """, (ticket_id, tenant_id, user_id)).fetchone()

    if not row:
        raise HTTPException(404, "Тикет не найден")

    return json.loads(row["body"])


# При повторном подтверждении тот же proposal должен вернуть тот же тикет
@app.post("/create_ticket")
def create_ticket(proposal: str = Body(embed=True), user=Depends(auth)):
    user_id = user["user_id"]
    tenant_id = user["tenant_id"]

    with database() as conn:

        # Проверяем что черновик актуален и принадлежит пользователю
        draft = conn.execute("""
            SELECT body FROM props
            WHERE id = %s AND user_id = %s AND active = 1
            FOR UPDATE
        """, (proposal, user_id)).fetchone()

        if not draft:
            raise HTTPException(409, "Черновик недоступен или устарел")

        ticket = json.loads(draft["body"])

        ticket_id = "T" + uuid.uuid4().hex[:12]

        ticket["ticket_id"] = ticket_id
        ticket["status"] = "open"
        ticket["priority"] = "P3"
        ticket["user_id"] = user_id
        ticket["tenant_id"] = tenant_id

        result = conn.execute("""
            INSERT INTO tickets VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (proposal) DO NOTHING
        """, (ticket_id, user_id, tenant_id, json.dumps(ticket), proposal))

        # Если тикет уже создавали, то возвращаем существующий
        if result.rowcount == 0:
            row = conn.execute("""
                SELECT body FROM tickets
                WHERE proposal = %s
            """, (proposal,)).fetchone()

            return json.loads(row["body"])

    # Имитируем потерю ответа после записи в БД
    if os.getenv("ISOLATED_FAULT") == "lost_write_response_once":
        time.sleep(11)

    return ticket


if __name__ == "__main__":
    port = int(os.getenv("DOMAIN_PORT", "9000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
