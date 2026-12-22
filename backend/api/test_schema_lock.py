"""Garde-fou du verrou de démarrage en tête de `backend/api/schema.sql` (2026-12-22).

Le bot (`backend/pg_db.py`, psycopg) et les API (`backend/api/db.py`, asyncpg) jouent tout le schéma à
chaque démarrage, et le déploiement les redémarre à la même seconde. Sans verrou, deux exécutions
simultanées font échouer l'une d'elles (« tuple concurrently updated » sur les CREATE OR REPLACE
FUNCTION / CREATE TRIGGER) : le bot plantait, systemd le relançait 10 s plus tard et le contrôle final du
déploiement échouait (20 et 21 déc. 2026).

- Sans Postgres : le verrou est la première instruction et le fichier ne contient aucun ordre de
  transaction (BEGIN, COMMIT…), qui libérerait le verrou avant la fin du script.
- Avec Postgres (`KB_TEST_DATABASE_URL`, base jetable) : plusieurs exécutions simultanées, comme le
  font les deux pilotes au démarrage, passent toutes.
"""
import asyncio
import os
import re
import threading
import unittest

SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
LOCK_RE = re.compile(r"^SELECT\s+pg_advisory_xact_lock\(\s*\d+\s*\)$", re.IGNORECASE)
# Ordres qui terminent ou découpent la transaction (toutes leurs variantes : BEGIN WORK, COMMIT AND CHAIN,
# START TRANSACTION ISOLATION LEVEL…, ABORT, END TRANSACTION, COMMIT PREPARED…).
TX_CONTROL_RE = re.compile(
    r"^(BEGIN|COMMIT|ROLLBACK|ABORT|END|START\s+TRANSACTION|SAVEPOINT|RELEASE|PREPARE\s+TRANSACTION)\b",
    re.IGNORECASE,
)
PARALLEL = 4
ROUNDS = 3
TIMEOUT_S = 120


def _schema_sql() -> str:
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        return fh.read()


_DOLLAR_TAG_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def top_level_statements(sql: str) -> list[str]:
    """Découpe un script SQL en instructions de premier niveau, sans commentaires (`--`, `/* */`
    imbriqués) et en remplaçant chaînes ('…', "…") et corps entre dollars ($$…$$, $tag$…$tag$) par un
    marqueur : un BEGIN/END de plpgsql ou un `;` dans un corps n'est pas pris pour une instruction."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif sql.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
        elif c in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == c and j + 1 < n and sql[j + 1] == c:   # '' ou "" échappé
                    j += 2
                elif sql[j] == c:
                    break
                else:
                    j += 1
            out.append(" _str_ ")
            i = j + 1
        elif c == "$" and (m := _DOLLAR_TAG_RE.match(sql, i)) and not (i and (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            tag = m.group(0)
            j = sql.find(tag, m.end())
            out.append(" _body_ ")
            i = n if j < 0 else j + len(tag)
        else:
            out.append(c)
            i += 1
    return [" ".join(s.split()) for s in "".join(out).split(";") if s.strip()]


class TestStatementSplitter(unittest.TestCase):
    """Le découpage lui-même, sur les cas qui trompaient une simple expression régulière."""

    def test_tagged_dollar_body_and_comment_with_dollars(self):
        sql = ("-- exemple : AS $$ ... $$\n"
               "CREATE FUNCTION f() RETURNS void AS $fn$ BEGIN PERFORM 1; END; $fn$ LANGUAGE plpgsql;\n"
               "/* en-tête /* imbriqué */ COMMIT; */ SELECT 'a;b' ;")
        self.assertEqual(top_level_statements(sql),
                         ["CREATE FUNCTION f() RETURNS void AS _body_ LANGUAGE plpgsql", "SELECT _str_"])

    def test_transaction_control_variants_are_seen(self):
        sql = "SELECT 1; BEGIN TRANSACTION; COMMIT WORK; END TRANSACTION; ABORT; SELECT 2; COMMIT AND CHAIN;"
        found = [s for s in top_level_statements(sql) if TX_CONTROL_RE.match(s)]
        self.assertEqual(len(found), 5)


class TestSchemaLockStatic(unittest.TestCase):
    def test_lock_is_first_statement(self):
        statements = top_level_statements(_schema_sql())
        self.assertTrue(statements and LOCK_RE.match(statements[0]),
                        f"schema.sql doit commencer par SELECT pg_advisory_xact_lock(<clé>); (trouvé : {statements[:1]})")

    def test_no_transaction_control(self):
        found = [s for s in top_level_statements(_schema_sql()) if TX_CONTROL_RE.match(s)]
        self.assertEqual(found, [], "un ordre de transaction dans schema.sql libérerait le verrou avant la fin du script")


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

    def _run_threads(self, targets):
        threads = [threading.Thread(target=t, daemon=True) for t in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=TIMEOUT_S)
        self.assertFalse(any(t.is_alive() for t in threads), f"une exécution du schéma bloque encore après {TIMEOUT_S} s")

    def _psycopg_runner(self, barrier, errors):
        """Comme `backend/pg_db.py::init_pool` : connexion hors autocommit, script entier, puis commit."""
        import psycopg

        def run():
            try:
                with psycopg.connect(_test_dsn()) as conn:   # autocommit=False, commit à la sortie
                    barrier.wait(timeout=30)
                    conn.execute(self.schema)
            except Exception as exc:  # noqa: BLE001 — on veut voir toute erreur
                errors.append(repr(exc))
        return run

    def _asyncpg_runner(self, barrier, errors):
        """Comme `backend/api/db.py::init_pool` : `conn.execute(script)` sans paramètres."""
        import asyncpg

        async def run():
            conn = await asyncpg.connect(_test_dsn())
            try:
                await asyncio.to_thread(barrier.wait, 30)
                await conn.execute(self.schema)
            finally:
                await conn.close()

        def thread_main():
            try:
                asyncio.run(asyncio.wait_for(run(), TIMEOUT_S))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))
        return thread_main

    def test_psycopg_parallel_runs(self):
        for _ in range(ROUNDS):
            barrier, errors = threading.Barrier(PARALLEL), []
            self._run_threads([self._psycopg_runner(barrier, errors) for _ in range(PARALLEL)])
            self.assertEqual(errors, [])

    def test_asyncpg_parallel_runs(self):
        try:
            import asyncpg  # noqa: F401
        except ImportError:
            self.skipTest("asyncpg non installé")
        for _ in range(ROUNDS):
            barrier, errors = threading.Barrier(PARALLEL), []
            self._run_threads([self._asyncpg_runner(barrier, errors) for _ in range(PARALLEL)])
            self.assertEqual(errors, [])

    def test_mixed_drivers_parallel_runs(self):
        """Le cas réel : le bot (psycopg) et une API (asyncpg) à la même seconde."""
        try:
            import asyncpg  # noqa: F401
        except ImportError:
            self.skipTest("asyncpg non installé")
        for _ in range(ROUNDS):
            barrier, errors = threading.Barrier(2), []
            self._run_threads([self._psycopg_runner(barrier, errors), self._asyncpg_runner(barrier, errors)])
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
