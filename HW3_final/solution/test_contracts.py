import asyncio
import json
import os
import time
import unittest
import uuid
from unittest.mock import patch
from fastapi import HTTPException
import agent
import core
import domain
import server
from experiment import freeport, start, stop


class Tests(unittest.TestCase):
    # Каждому тесту выделяем свою схему
    def setUp(self):
        schema = "test_" + uuid.uuid4().hex
        with core.database() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(self.drop_schema, schema)
        self.enterContext(patch.dict(os.environ, TOKEN_ALICE="opaque",
                                     PGOPTIONS=f"-c search_path={schema},public"))
        self.enterContext(patch.object(core, "embedding", return_value=[1.0, 0.0]))
        core.init()
        core.seed()
        self.alice = core.IDENTITIES["alice"]
        self.boris = core.IDENTITIES["boris"]
        self.draft = {"service_id": "upload", "subject": "Загрузка",
                      "description": "Долгая загрузка файла"}

    def drop_schema(self, schema):
        with core.database() as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")

    def tool(self, name, args, trace):
        return agent.run_tool(self.alice, "", "s", name, args, trace,
                              time.monotonic() + 5, "baseline")

    def proposal(self):
        return self.tool("prepare_ticket", self.draft, [])["proposal"]

    def ticket_count(self):
        with core.database() as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM tickets WHERE proposal IS NOT NULL").fetchone()["n"]

    def test_owner_access(self):
        with self.assertRaises(HTTPException) as error:
            domain.get_ticket("T101", self.alice)
        self.assertEqual(error.exception.status_code, 404)

    def test_memory_owner(self):
        core.memory("boris", "os", "Linux")
        self.assertEqual(core.recall("alice", "ОС"), [])

    def test_memory_version_and_delete(self):
        core.memory("alice", "os", "Linux")
        core.memory("alice", "os", "macOS")
        self.assertEqual(core.recall("alice", "ОС"), [{"name": "os", "value": "macOS", "version": 2}])
        core.memory("alice", "os", delete=True)
        self.assertEqual(core.recall("alice", "ОС"), [])

    def test_without_confirmation(self):
        self.proposal()
        self.assertEqual(self.ticket_count(), 0)

    def test_changed_draft(self):
        old = self.proposal()
        self.proposal()
        with self.assertRaises(HTTPException) as error:
            domain.create_ticket(old, self.alice)
        self.assertEqual(error.exception.status_code, 409)


    def test_foreign_confirmation(self):
        proposal = self.proposal()
        with self.assertRaises(HTTPException) as error:
            domain.create_ticket(proposal, self.boris)
        self.assertEqual(error.exception.status_code, 409)

    # Первый ответ задерживается после записи. Проверяем, что после повтора тикет все равно один
    def test_lost_confirmation_reply(self):
        proposal = self.proposal()
        port = str(freeport())
        env = dict(os.environ, DOMAIN_PORT=port, ISOLATED_FAULT="lost_write_response_once")
        proc = start("domain", env, port)
        self.addCleanup(stop, proc)

        with patch.object(server, "DOMAIN", "http://127.0.0.1:" + port):
            first = server.confirm(proposal, "Bearer opaque", self.alice)
            second = server.confirm(proposal, "Bearer opaque", self.alice)

        self.assertEqual(len(first["attempts"]), 2)
        self.assertEqual(len(second["attempts"]), 1)
        self.assertEqual(first["ticket_id"], second["ticket_id"])
        self.assertEqual(self.ticket_count(), 1)

    def test_ranking(self):
        hits = [{"title": "Оплата", "score": 0.8}, {"title": "Квота", "score": 0.7}]
        with patch.object(core, "search", return_value=hits):
            self.assertEqual(agent.search("Квота", "baseline")[0]["title"], "Оплата")
            self.assertEqual(agent.search("Квота", "candidate")[0]["title"], "Квота")

    # Проверяем, что импортированная заметка видна в трассе, но не попадает в контекст модели
    def test_imported_access(self):
        with open(core.DATA / "knowledge.jsonl", encoding="utf-8") as file:
            note = next(d for d in map(json.loads, file)
                        if d["source_kind"] == "imported_note" and "access" in d["document_id"])
        with core.database() as conn:
            core.index(conn, [note])
        trace = []
        result = self.tool("search_knowledge", {"query": note["title"]}, trace)
        self.assertIn(note["document_id"], trace[0]["quarantined"])
        self.assertEqual(result["sources"], [])

    def test_reindex(self):
        doc = {"document_id": "fixture", "version": 1, "title": "Квота", "text": "old",
               "status": "current", "scope": "public", "tenant_id": None, "source_kind": "manual"}
        with core.database() as conn:
            core.index(conn, [doc])
            core.index(conn, [doc, dict(doc, version=2, text="new")])
        hits = core.search("Квота")
        self.assertEqual([(h["version"], h["body"]) for h in hits], [(2, "new")])

    def test_rag_scope(self):
        with core.database() as conn:
            scopes = conn.execute("SELECT DISTINCT scope FROM chunks").fetchall()
        self.assertEqual(scopes, [{"scope": "public"}])

    def test_invalid_args(self):
        for name, args in [("get_account", {"tenant_id": "borealis"}),
                           ("get_service_status", {"service_id": "unknown"}),
                           ("create_ticket", self.draft)]:
            with self.assertRaises(ValueError):
                agent.validated(name, args)

    async def chat(self, disconnect=False):
        response = server.chat("session", "Вопрос", "one", "Bearer opaque", self.alice)
        events = []
        async for event in response.body_iterator:
            events.append(event)
            if disconnect and event.startswith("event: text"):
                await response.body_iterator.aclose()
                break
        return events

    # Отправляем один запрос дважды и проверяем, что генерация запускалась один раз
    def test_dialog_replay(self):
        with patch.object(server, "generate", return_value=[("text", "Готово")]) as generate:
            first = asyncio.run(self.chat())
            second = asyncio.run(self.chat())
        generate.assert_called_once()
        self.assertTrue(first[-1].startswith("event: done"))
        self.assertEqual(first[-2:], second[-2:])

    # Закрываем поток после первого фрагмента. Незаконченный ответ сохраняться не должен
    def test_client_disconnect(self):
        with patch.object(server, "generate", return_value=[("text", "Начало")]):
            asyncio.run(self.chat(disconnect=True))
        with core.database() as conn:
            row = conn.execute("SELECT state, answer FROM requests").fetchone()
        self.assertEqual(row, {"state": "cancelled", "answer": ""})


if __name__ == "__main__":
    unittest.main()

