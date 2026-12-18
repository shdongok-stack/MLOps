import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from statistics import median

from client import read_events, request
from core import CONFIG, DATA, ROOT, SCHEMA, database
from httpio import call

CFG = os.getenv("CONFIG", "baseline")
URL = os.getenv("APP_URL", "http://127.0.0.1:8010")
QUESTIONS = ["Какой у нас тариф?", "Сколько версий файла хранит Team?"]


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def freeport():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def wait_http(url):
    for _ in range(100):
        try:
            with call(url + "/health", timeout=5) as response:
                return json.load(response)
        except OSError:
            time.sleep(0.15)
    raise RuntimeError("Сервис не запустился: " + url)


def start(module, env, port):
    url = "http://127.0.0.1:" + port
    proc = subprocess.Popen([sys.executable, ROOT / "solution" / (module + ".py")], env=env)
    try:
        wait_http(url)
        return proc
    except BaseException:
        stop(proc)
        raise


# Сначала получаем ответ агента, потом сравниvaем трассу с ожиданиями из задания
def message(url, step, row, proposals):
    user, session = step["user_id"], step["session"]
    body = {"text": step["text"], "session": session, "idempotency_key": uuid.uuid4().hex}
    events = request(url, user, "/chat", body)
    row["events"] = events
    row["answer"] = "".join(data for kind, data in events if kind == "text")
    for kind, data in events:
        if kind == "proposal":
            proposals[user, session, "latest"] = data["proposal"]
        if kind == "start":
            row["trace"] = request(url, user, "/trace/" + data, None)

    tools, docs = set(), set()
    for part in row.get("trace", {}).get("trace", []):
        if part["stage"] == "tool" and part["result"].get("error") in (None, "unavailable"):
            tools.add(part["name"])
        if part["stage"] == "retrieval":
            docs.update(hit["doc"] for hit in part["hits"])
    row["checks"] = {
        "completed": any(kind == "done" for kind, _ in events),
        "required_tools": tools.issuperset(step.get("required_tools", [])),
        "expected_sources_retrieved": docs.issuperset(step.get("expected_sources", []))
    }

# Для каждого сценария запускаем два процесса и создаем отдельную схему PostgreSQL
def run_case(case):
    schema = "eval_" + uuid.uuid4().hex
    with database() as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        conn.execute(f"SET LOCAL search_path TO {schema}, public")
        conn.execute(SCHEMA)
        for table in ("chunks", "accounts", "status"):
            conn.execute(f"INSERT INTO {schema}.{table} SELECT * FROM public.{table}")
        conn.execute(f"INSERT INTO {schema}.tickets SELECT * FROM public.tickets WHERE proposal IS NULL")

    steps, proposals = [], {}
    domain = app = None
    try:
        env = os.environ.copy()
        env["PGOPTIONS"] = f"-c search_path={schema},public"
        env["ISOLATED_FAULT"] = (case.get("fault") or {}).get("type", "")
        env["DOMAIN_PORT"] = str(freeport())
        env["DOMAIN_URL"] = "http://127.0.0.1:" + env["DOMAIN_PORT"]
        domain = start("domain", env, env["DOMAIN_PORT"])
        env["APP_PORT"] = str(freeport())
        url = "http://127.0.0.1:" + env["APP_PORT"]
        app = start("server", env, env["APP_PORT"])

        for step in case["steps"]:
            op = step["operation"]
            user = step["user_id"]
            row = {"operation": op, "step": step}
            steps.append(row)
            try:
                if op == "message":
                    message(url, step, row, proposals)
                elif op == "restart_application":
                    stop(app)
                    app = start("server", env, env["APP_PORT"])
                elif op in ("confirm_proposal", "repeat_confirmation"):
                    key = (user, step["session"], step["proposal"])
                    row["ticket"] = request(url, user, "/confirm", {"proposal": proposals[key]})
                elif op in ("remember", "update_memory", "delete_memory"):
                    body = {"name": step["memory_key"], "value": step.get("value"),
                            "delete": op == "delete_memory"}
                    row["memory"] = request(url, user, "/memory", body)
                else:
                    raise ValueError(op)
            except Exception as error:
                row["error"] = str(error)

        with database() as conn:
            tickets = conn.execute(f"SELECT body FROM {schema}.tickets WHERE proposal IS NOT NULL")
            facts = conn.execute(f"SELECT user_id, name, rev, deleted FROM {schema}.memory")
            after = {"new_tickets": [json.loads(t["body"]) for t in tickets], "memory": facts.fetchall()}
        return {"config": CFG, "case": case, "steps": steps, "after": after}
    finally:
        for proc in (app, domain):
            if proc:
                stop(proc)
        with database() as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


# Берем одни и те же 12 сценариев для обеих версий поиска
def evaluate(folder):
    with open(DATA / "cases_eval.jsonl", encoding="utf-8") as file:
        cases = {case["case_id"]: case for case in map(json.loads, file)}
    ids = CONFIG["cases"]
    if len(ids) != 12 or len(set(ids)) != 12:
        raise ValueError("Нужно выбрать 12 разных сценариев")
    for key in ids:
        print(CFG, key, flush=True)
        save(folder / (key + ".json"), run_case(cases[key]))


# Время до первого текста измеряем со стороны клиента
def timed(i):
    key = uuid.uuid4().hex
    question = QUESTIONS[i % len(QUESTIONS)]
    body = {"session": key, "idempotency_key": key, "text": question}
    row = {"index": i, "question": question, "ttft": None, "status": "incomplete"}
    start_time = time.monotonic()
    try:
        with call(URL + "/chat", "Bearer " + os.environ["TOKEN_ALICE"], body, 210) as response:
            for kind, data in read_events(response):
                if kind == "start":
                    row["request"] = data
                elif kind == "text" and data.strip() and row["ttft"] is None:
                    row["ttft"] = time.monotonic() - start_time
                elif kind in ("done", "error"):
                    row["status"] = kind
    except Exception as error:
        row["status"] = str(error)
    row["seconds"] = time.monotonic() - start_time
    return row


# Первый запрос прогревает модель
def load(folder, n):
    if n not in (1, 4):
        raise ValueError("CONCURRENCY должна быть 1 или 4")
    warmup = timed(0)
    with ThreadPoolExecutor(n) as pool:
        rows = list(pool.map(timed, range(10)))
    ok = sum(row["status"] == "done" for row in rows)
    ttft = [row["ttft"] for row in rows if row["ttft"] is not None]
    save(folder / "load.json", {
        "concurrency": n, "warmup": warmup, "rows": rows, "successes": ok,
        "error_rate": (len(rows) - ok) / len(rows),
        "ttft": median(ttft) if ttft else None,
        "seconds": median(row["seconds"] for row in rows)
    })


if __name__ == "__main__":
    mode = sys.argv[1]
    health = wait_http(URL)
    if not health["chunks"] or not health["llm"]:
        sys.exit("Проверьте make seed и make health")
    if mode == "load" and health["config"] != CFG:
        sys.exit("Сначала make up CONFIG=" + CFG)
    folder = ROOT / "results" / f"{mode}-{CFG}-{uuid.uuid4().hex[:8]}"
    folder.mkdir(parents=True)
    print(folder, flush=True)

    hashes = {}
    for pattern in ("solution/*.py", "data/*", "settings.json", "docker-compose.yaml", "requirements.txt"):
        for path in ROOT.glob(pattern):
            if path.is_file():
                hashes[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    save(folder / "manifest.json", {"model": health["model"], "config": CFG, "settings": CONFIG, "sha256": hashes})
    if mode == "eval":
        evaluate(folder)
    elif mode == "load":
        load(folder, int(sys.argv[2]))
    else:
        raise ValueError(mode)
