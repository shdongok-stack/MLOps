import json
import os
from pathlib import Path

import psycopg
import requests
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

with open(ROOT / "settings.json", encoding="utf-8") as file:
    CONFIG = json.load(file)

with open(DATA / "service_state.json", encoding="utf-8") as file:
    state = json.load(file)

IDENTITIES = {}

for user in state["identities"]:
    IDENTITIES[user["user_id"]] = user

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS chunks (
    doc_id TEXT, version INTEGER, chunk_id INTEGER,
    scope TEXT, kind TEXT, title TEXT, body TEXT, emb vector,
    PRIMARY KEY (doc_id, version, chunk_id)
);
CREATE TABLE IF NOT EXISTS memory (
    user_id TEXT, name TEXT, rev INTEGER, body TEXT, deleted INTEGER, emb vector,
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, user_id TEXT, session TEXT, idem TEXT,
    question TEXT, answer TEXT, state TEXT, config TEXT, trace TEXT,
    created DOUBLE PRECISION,
    UNIQUE (user_id, idem)
);
CREATE TABLE IF NOT EXISTS props (
    id TEXT PRIMARY KEY, user_id TEXT, session TEXT, body TEXT, active INTEGER
);
CREATE TABLE IF NOT EXISTS accounts (org TEXT PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS status (
    region TEXT, service TEXT, body TEXT, PRIMARY KEY (region, service)
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY, user_id TEXT, org TEXT, body TEXT, proposal TEXT UNIQUE
);
"""


def database():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)


def init():
    with database() as conn:
        conn.execute(SCHEMA)


def embedding(text):
    response = requests.post(
        "http://ollama:11434/api/embed",
        json={"model": CONFIG["embedding_model"], "input": text},
        timeout=CONFIG["embedding_timeout"],
    )
    response.raise_for_status()
    return response.json()["embeddings"][0]


# Сортируем версии по возрастанию
def index(conn, docs):
    current = {}

    for doc in sorted(docs, key=lambda x: x["version"]):
        if doc["status"] == "current" and doc["scope"] == "public":
            current[doc["document_id"]] = doc

    conn.execute("DELETE FROM chunks")

    for doc in current.values():
        text = doc["text"]

        for start in range(0, len(text), 600):
            body = text[start:start + 600]
            vector = embedding(body)

            conn.execute("""
                INSERT INTO chunks (
                    doc_id, version, chunk_id, scope,
                    kind, title, body, emb
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
            """, (
                doc["document_id"],
                doc["version"],
                start // 600,
                doc["scope"],
                doc["source_kind"],
                doc["title"],
                body,
                json.dumps(vector)
            ))


# При повторном запуске пересобираем индекс и сохраняем тикеты
def seed():
    with database() as conn:

        with open(DATA / "knowledge.jsonl", encoding="utf-8") as file:
            docs = [json.loads(line) for line in file]

        index(conn, docs)

        for account in state["accounts"]:
            conn.execute("""
                INSERT INTO accounts VALUES (%s, %s)
                ON CONFLICT DO NOTHING
            """,(
                account["tenant_id"],
                json.dumps(account)
            ))

        for item in state["service_statuses"]:
            conn.execute("""
                INSERT INTO status VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
            """,  (
                item["region"],
                item["service_id"],
                json.dumps(item)
            ))

        for ticket in state["tickets"]:
            conn.execute("""
                INSERT INTO tickets VALUES (%s, %s, %s, %s, NULL)
                ON CONFLICT DO NOTHING
            
            """, (
                ticket["ticket_id"],
                ticket["user_id"],
                ticket["tenant_id"],
                json.dumps(ticket)
            ))

# Чем меньше косинусное расстояние, тем больше итоговая оценка
def search(question):
    vector = embedding(question)

    with database() as conn:
        result = conn.execute("""
            SELECT doc_id, version, chunk_id,
                   scope, kind, title, body,
                   1 - (emb <=> %s::vector) AS score
            FROM chunks
            WHERE scope = 'public'
            ORDER BY score DESC, doc_id, chunk_id
            LIMIT %s
        """, (json.dumps(vector), CONFIG["k"]))

        return result.fetchall()

# При удалении очищаем текст и вектор
def memory(user, name, value=None, delete=False):

    if delete:
        value = ""
        vector = None
    else:
        vector = json.dumps(embedding(name + " " + value))

    with database() as conn:
        conn.execute("""
            INSERT INTO memory
            VALUES (%s, %s, 1, %s, %s, %s::vector)
            ON CONFLICT (user_id, name) DO UPDATE SET
                rev = memory.rev + 1,
                body = excluded.body,
                deleted = excluded.deleted,
                emb = excluded.emb
        """, (user, name, value, int(delete), vector)) 

# Ищем только среди активных фактов этого пользователя
def recall(user, question):
    vector = json.dumps(embedding(question))

    with database() as conn:
        return conn.execute("""
            SELECT name, body AS value, rev AS version
            FROM memory
            WHERE user_id = %s AND deleted = 0
            ORDER BY emb <=> %s::vector
            LIMIT 3
        """, (user, vector)).fetchall()

if __name__ == "__main__":
    init()
    seed()
