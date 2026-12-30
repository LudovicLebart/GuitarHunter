"""Note et ventes, branchées sur le bot et sur une vraie base Postgres JETABLE (se saute sans `KB_TEST_DATABASE_URL`). Annonces INVENTÉES."""
import os
import unittest
from unittest import mock

from backend.leaf import availability
from backend.leaf.test_leaf_hunter import SCHEMA, URL, raw


class FakeChecker:
    """Remplace la vérification : `texts` = champs lus sur Facebook, `sold` = annonces trouvées vendues."""
    def __init__(self, repo):
        self.repo, self.texts, self.sites = repo, {}, []

    def check_sites(self, healthy, seen):
        self.sites.append((healthy, seen))
        return 0

    def check_facebook(self):
        return {"pages": 1, "gone": 0, "texts": self.texts, "blocked": False}


@unittest.skipUnless(URL, "définir KB_TEST_DATABASE_URL (base Postgres JETABLE)")
class TestNoteInDatabase(unittest.TestCase):
    UID = "u-leaf-note"

    def setUp(self):
        import psycopg
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        from psycopg_pool import ConnectionPool
        from backend.leaf.hunter import LeafHunter
        from backend.leaf.repository import LeafRepository
        with open(SCHEMA, encoding="utf-8") as fh:
            schema = fh.read()
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(schema)
            conn.execute("TRUNCATE vehicle_deals, user_vehicle_matches, user_vehicle_state, vehicle_price_history, scrape_runs CASCADE")
            conn.execute("DELETE FROM users WHERE uid = %s", (self.UID,))
            conn.execute("INSERT INTO users (uid, config) VALUES (%s, %s)",
                         (self.UID, Jsonb({"leafConfig": {"enabled": True, "scanConfig": {"sources": ["kijiji", "facebook"]}}})))
        self.pool = ConnectionPool(URL, min_size=1, max_size=3, kwargs={"row_factory": dict_row}, open=True)
        self.addCleanup(self.pool.close)
        self.repo = LeafRepository(self.pool)
        self.checker = FakeChecker(self.repo)
        self.raws, self.runs = [raw("leaf_test_1", price=4000)], [{"source": "kijiji", "outcome": "ok", "cards_seen": 1, "duration_ms": 5}]
        self.hunter = LeafHunter(self.repo, self.UID, collector=lambda scan: (self.raws, self.runs), detail_fetcher_factory=lambda: None,
                                 notifier=lambda *a, **k: True, checker=self.checker)
        env = mock.patch.dict(os.environ, {"LEAF_ENABLED": "true"})
        env.start()
        self.addCleanup(env.stop)

    def fb(self, id_, description, **extra):
        return raw(f"leaf_facebook_{id_}", source="facebook", source_id=str(id_), title="2017 Nissan Leaf", description=description,
                   **{"km": None, "year": None, "trim": None, "year_optional": True, "detail_fetched": True, "price": 3000, **extra})

    def note(self, id_="leaf_test_1"):
        return self.repo.get_vehicle(id_)["analysis"].get("note")

    def test_every_pass_notes_every_active_ad_and_keeps_the_note(self):
        self.hunter.run_scan()
        first = self.note()
        self.assertEqual((first["group"], first["missing"]), ("A_QUESTIONNER", ["santé de la batterie", "particulier ou commerçant"]))
        self.raws = [raw("leaf_test_2", price=4200, title="2016 Nissan Leaf", description="Ne démarre pas")]
        self.hunter.run_scan()
        self.assertEqual(self.note(), first)                                  # absente de ce passage : sa note reste
        self.assertEqual([e["code"] for e in self.note("leaf_test_2")["exclusions"]], ["EN_PANNE"])
        self.assertEqual(self.checker.sites[-1], (["kijiji"], {"leaf_test_2"}))

    def test_a_note_written_before_this_version_or_a_new_setting_is_recomputed(self):
        self.hunter.run_scan()
        good = self.note()
        self.repo.store_note("leaf_test_1", {"version": 0, "score": 1})
        self.raws = []
        self.hunter.run_scan()
        self.assertEqual(self.note(), good)

    def test_note_failure_never_breaks_the_pass(self):
        with mock.patch("backend.leaf.note_refresh.compute_notes", side_effect=RuntimeError("réglage cassé")):
            self.assertEqual(self.hunter.run_scan()["kept"], 1)
        self.assertIsNone(self.note())

    def test_a_failing_check_never_breaks_the_pass(self):
        self.checker.check_sites = mock.Mock(side_effect=RuntimeError("panne"))
        self.assertEqual(self.hunter.run_scan()["kept"], 1)
        self.assertIsNotNone(self.note())

    def test_full_facebook_text_replaces_the_cut_one_and_changes_the_note(self):
        self.raws = [self.fb(1, "Très bon état. Autonomie parfaite pour la ville...")]
        self.hunter.run_scan()
        self.assertEqual(self.note("leaf_facebook_1")["exclusions"], [])
        self.checker.texts = {"leaf_facebook_1": {"description": "Très bon état. Autonomie parfaite pour la ville, une cellule de batterie est à remplacer. LeafSpy SOH 84 %",
                                                  "km": 129000, "seller_type": "ownr"}}
        self.hunter.cleanup()
        row = self.repo.get_vehicle("leaf_facebook_1")
        self.assertEqual((row["km"], row["seller_type"], float(row["soh_announced"])), (129000, "ownr", 84.0))
        self.assertEqual([e["code"] for e in self.note("leaf_facebook_1")["exclusions"]], ["BATTERIE_DEFECTUEUSE"])

    def test_full_text_that_breaks_the_users_filters_withdraws_the_ad(self):
        self.raws = [self.fb(1, "Bonne voiture")]
        self.hunter.run_scan()
        self.checker.texts = {"leaf_facebook_1": {"km": 230000}}               # au-dessus du kilométrage maximum des réglages
        self.hunter.cleanup()
        self.assertEqual(self.repo.availability_rows(self.UID, "facebook"), [])
        self.assertEqual(self.repo.get_vehicle("leaf_facebook_1")["status"], "active")

    def test_checks_are_counted_dated_and_do_not_touch_the_change_date(self):
        self.raws = [self.fb(1, "Bonne voiture"), self.fb(2, "Autre voiture", price=3500)]
        self.hunter.run_scan()
        before = self.repo.get_vehicle("leaf_facebook_1")["timestamp"]
        self.assertEqual(self.repo.count_facebook_checks(), 0)
        self.repo.store_availability("leaf_facebook_1", availability.ONLINE)
        self.assertEqual(self.repo.count_facebook_checks(), 1)
        rows = {r["id"]: r for r in self.repo.availability_rows(self.UID, "facebook")}
        self.assertIsNotNone(rows["leaf_facebook_1"]["checked_at"])
        self.assertIsNone(rows["leaf_facebook_2"]["checked_at"])
        self.assertEqual(rows["leaf_facebook_1"]["note_score"], self.note("leaf_facebook_1")["score"])
        self.assertEqual(self.repo.get_vehicle("leaf_facebook_1")["timestamp"], before)
        self.hunter.run_scan()
        self.assertEqual(self.repo.count_facebook_checks(), 1)                 # un passage n'efface pas la date de vérification

    def test_real_checker_marks_sold_and_hides_rejected_ads(self):
        self.raws = [raw("leaf_kijiji_1", source="kijiji", price=4000), raw("leaf_kijiji_2", source="kijiji", price=3000, km=50000)]
        self.hunter.run_scan()
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO user_vehicle_state (user_id, deal_id, is_rejected) VALUES (%s, 'leaf_kijiji_2', true)", (self.UID,))
        opened = []
        real = availability.AvailabilityChecker(self.repo, self.UID, fetch=lambda u: opened.append(u) or (404, u, ""))
        self.assertEqual(real.check_sites(["kijiji"], set()), 1)
        self.assertEqual((len(opened), self.repo.active_ids()), (1, ["leaf_kijiji_2"]))


if __name__ == "__main__":
    unittest.main()
