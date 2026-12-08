"""Tests des routes de diagnostic en lecture seule (`/ops/*`, 2026-12-08). Sans base : faux pool."""
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import ops_read

TOKEN = "jeton-de-test-invente"


class FakePool:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


class OpsReadTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(ops_read.router)
        self.client = TestClient(app)
        self.pool = FakePool()
        patcher = patch.object(ops_read, "get_pool", return_value=self.pool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _env(self, value):
        patcher = patch.dict(os.environ, {"OPS_READ_TOKEN": value})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_desactivee_sans_variable(self):
        self._env("")
        r = self.client.get("/ops/logs", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 404)

    def test_refus_sans_jeton_ou_avec_mauvais_jeton(self):
        self._env(TOKEN)
        self.assertEqual(self.client.get("/ops/logs").status_code, 401)
        self.assertEqual(self.client.get("/ops/logs", headers={"Authorization": "Bearer autre"}).status_code, 401)
        self.assertEqual(self.pool.calls, [])

    def test_logs_avec_filtres(self):
        self._env(TOKEN)
        r = self.client.get("/ops/logs", params={"contains": "Blocage", "level": "warning", "limit": 50},
                            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        sql, args = self.pool.calls[0]
        self.assertIn("FROM logs", sql)
        self.assertEqual(args, ("Blocage", "WARNING", 50))

    def test_logs_archive_et_limite_maximale(self):
        self._env(TOKEN)
        h = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.client.get("/ops/logs", params={"archive": "true"}, headers=h).status_code, 200)
        self.assertIn("logs_archive", self.pool.calls[0][0])
        self.assertEqual(self.client.get("/ops/logs", params={"limit": 5001}, headers=h).status_code, 422)

    def test_deal_status_plafonne_les_identifiants(self):
        self._env(TOKEN)
        ids = ",".join(f"id{i}" for i in range(300))
        r = self.client.get("/ops/deal-status", params={"ids": ids}, headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.pool.calls[0][1][0]), ops_read.MAX_IDS)


if __name__ == "__main__":
    unittest.main()
