"""Garde-fou du verrou de démarrage en tête de `backend/api/schema.sql` (2026-12-22).

Le bot (`backend/pg_db.py`, psycopg) et les API (`backend/api/db.py`, asyncpg) jouent tout le schéma à
chaque démarrage, et le déploiement les redémarre à la même seconde. Sans verrou, deux exécutions
simultanées font échouer l'une d'elles (« tuple concurrently updated » sur les CREATE OR REPLACE
FUNCTION / CREATE TRIGGER) : le bot plantait, systemd le relançait 10 s plus tard et le contrôle final du
déploiement échouait (20 et 21 déc. 2026).

- Sans Postgres : le verrou est la première instruction et le fichier ne contient aucun BEGIN/COMMIT
  (sinon le verrou serait libéré avant la fin du script).
- Avec Postgres (`KB_TEST_DATABASE_URL`, base jetable) : plusieurs exécutions simultanées, comme le
  font les deux pilotes au démarrage, passent toutes.
"""
import asyncio
import os
import re
import threading
import unittest

SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
LOCK_RE = re.compile(r"^SELECT\s+pg_advisory_xact_lock\(\s*\d+\s*\)\s*;", re.IGNORECASE)
PARALLEL = 4
ROUNDS = 3


def _schema_sql() -> str:
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        return fh.read()


def _without_comments_and_bodies(sql: str) -> str:
    """Retire les commentaires `--` et les corps `$$ ... $$` (où BEGIN/END sont du plpgsql, pas des
    ordres de transaction)."""
    sql = re.sub(r"\$\$.*?\$\$", "$$$$", sql, flags=re.DOTALL)
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


class TestSchemaLockStatic(unittest.TestCase):
    def test_lock_is_first_statement(self):
        code = _without_comments_and_bodies(_schema_sql()).strip()
        self.assertRegex(code, LOCK_RE, "schema.sql doit commencer par SELECT pg_advisory_xact_lock(<clé>);")

    def test_no_transaction_control(self):
        code = _without_comments_and_bodies(_schema_sql())
        found = re.findall(r"^\s*(BEGIN|COMMIT|ROLLBACK|END|START\s+TRANSACTION)\b\s*;", code,
                           re.IGNORECASE | re.MULTILINE)
        self.assertEqual(found, [], "un BEGIN/COMMIT dans schema.sql libérerait le verrou avant la fin du script")


def _test_dsn() -> str | None:
    return os.getenv("KB_TEST_DATABASE_URL")


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_test_dsn() and _psycopg_available(),
                     "KB_TEST_DATABASE_URL (base jetable) et psycopg requis.")
class TestSchemaLockConcurrent(unittest.TestCase):
    """Rejoue le schéma en parallèle sur une base déjà initialisée, comme au redémarrage du déploiement."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.schema = _schema_sql()
        with psycopg.connect(_test_dsn(), autocommit=True) as conn:
            conn.execute(cls.schema)

    def test_psycopg_parallel_runs(self):
        """Comme `backend/pg_db.py::init_pool` : connexion hors autocommit, script entier, puis commit."""
        import psycopg
        for _ in range(ROUNDS):
            barrier = threading.Barrier(PARALLEL)
            errors = []

            def run():
                try:
                    with psycopg.connect(_test_dsn()) as conn:   # autocommit=False, commit à la sortie
                        barrier.wait(timeout=30)
                        conn.execute(self.schema)
                except Exception as exc:  # noqa: BLE001 — on veut voir toute erreur
                    errors.append(repr(exc))

            threads = [threading.Thread(target=run) for _ in range(PARALLEL)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            self.assertEqual(errors, [])

    def test_asyncpg_parallel_runs(self):
        """Comme `backend/api/db.py::init_pool` : `conn.execute(script)` sans paramètres."""
        try:
            import asyncpg
        except ImportError:
            self.skipTest("asyncpg non installé")

        async def one():
            conn = await asyncpg.connect(_test_dsn())
            try:
                await conn.execute(self.schema)
            finally:
                await conn.close()

        async def rounds():
            for _ in range(ROUNDS):
                results = await asyncio.gather(*(one() for _ in range(PARALLEL)), return_exceptions=True)
                self.assertEqual([repr(r) for r in results if isinstance(r, BaseException)], [])

        asyncio.run(rounds())

    def test_mixed_drivers_parallel_runs(self):
        """Le cas réel : le bot (psycopg) et une API (asyncpg) à la même seconde."""
        try:
            import asyncpg
        except ImportError:
            self.skipTest("asyncpg non installé")
        import psycopg

        for _ in range(ROUNDS):
            barrier = threading.Barrier(2)
            errors = []

            def bot():
                try:
                    with psycopg.connect(_test_dsn()) as conn:
                        barrier.wait(timeout=30)
                        conn.execute(self.schema)
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            def api():
                async def run():
                    conn = await asyncpg.connect(_test_dsn())
                    try:
                        barrier.wait(timeout=30)
                        await conn.execute(self.schema)
                    finally:
                        await conn.close()
                try:
                    asyncio.run(run())
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            threads = [threading.Thread(target=bot), threading.Thread(target=api)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
