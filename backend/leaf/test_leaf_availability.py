"""Vérification des annonces vendues (Kijiji, AutoHebdo, Facebook) et lecture complète d'une fiche Facebook : tout est simulé (aucun réseau,
aucun navigateur). Annonces INVENTÉES. Les tests de base de données sont dans `test_leaf_note_db.py`."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.leaf import availability as av
from backend.leaf.settings import SETTINGS
from backend.leaf.sources import BlockedError, facebook_page

NOW = datetime.now(timezone.utc)
FB = SETTINGS["disponibilite"]["facebook"]


def row(id_, group="A_QUESTIONNER", score=40, checked_days=None, seen_h=100):
    return {"id": id_, "source_id": id_, "link": f"https://exemple.invalide/{id_}", "note_group": group, "note_score": score, "last_seen_at": NOW - timedelta(hours=seen_h),
            "checked_at": None if checked_days is None else NOW - timedelta(days=checked_days)}


class FakeRepo:
    def __init__(self, rows=(), checks=0):
        self.rows, self.checks, self.states, self.sold, self.seen = list(rows), checks, {}, [], []

    def availability_rows(self, user_id, source):
        return self.rows

    def count_facebook_checks(self):
        return self.checks

    def store_availability(self, id_, state):
        self.states[id_] = state

    def mark_sold(self, ids):
        self.sold += ids

    def touch_seen(self, ids):
        self.seen += ids


class FakeGate:
    def __init__(self, pause=0, busy=False):
        self.pause, self.busy, self.held, self.turns = pause, busy, False, 0

    def cleanup_pause_left(self):
        return self.pause

    def acquire(self, timeout=None):
        assert not self.held
        self.held, self.turns = not self.busy, self.turns + 1
        return not self.busy

    def release(self):
        self.held = False


class FakeScraper:
    """`script` : {identifiant: online | sold | suspect | blocked | empty}."""
    def __init__(self, script):
        self.script, self.visited, self.closed = script, [], False

    def check_listing_availability(self, url):
        id_ = url.rsplit("/", 1)[1]
        self.visited.append(id_)
        what = self.script.get(id_, "online")
        self.last_check_blocked, self.last_check_suspect, self.last_check_loaded = what == "blocked", what == "suspect", what in ("online", "sold")
        self.last_page = {"description": f"texte complet {id_}"} if what == "online" else None
        return what != "sold"

    def close_session(self):
        self.closed = True


class TestSites(unittest.TestCase):
    AD = "https://www.kijiji.ca/v-cars-trucks/ville/titre/123456"

    def state(self, status=200, url=AD, title="2016 Nissan Leaf | Kijiji", source="kijiji"):
        return av.site_state(source, "123456", status, url, title)

    def test_state_is_sold_only_on_proof(self):
        self.assertEqual(self.state(), av.ONLINE)
        self.assertEqual(self.state(url="https://www.kijiji.ca/b-autos/ville?adRemoved=123456", title="Autos"), av.GONE)
        self.assertEqual(self.state(status=404), av.GONE)
        self.assertEqual(self.state(title="VENDU Nissan Leaf"), av.GONE)
        self.assertEqual(self.state(status=503), av.UNKNOWN)

    def test_an_unexpected_page_proves_nothing_either_way(self):
        for source in ("kijiji", "autohebdo"):
            self.assertEqual(self.state(url="https://exemple.invalide/", title="Accueil : Nissan Leaf et autres", source=source), av.UNKNOWN)
            self.assertEqual(self.state(title="Êtes-vous un robot ?", source=source), av.UNKNOWN)            # même adresse, page anti-robot
            self.assertEqual(self.state(source=source), av.ONLINE)
        self.assertEqual(self.state(url="https://www.kijiji.ca/b-autos/ville"), av.UNKNOWN)

    def test_sold_as_is_is_not_sold(self):
        for title in ("2016 Nissan Leaf * VENDU TEL QUEL *", "Nissan Leaf 2017 vendue par particulier", "Leaf 2016 SV vendu avec pneus d'hiver", "Nissan Leaf SOLD AS IS",
                      "Nissan Leaf doit être vendue !", "Nissan Leaf 2016 pas encore vendue", "Nissan Leaf non vendu"):
            self.assertEqual(self.state(title=title), av.ONLINE, title)
        for title in ("VENDU - Nissan Leaf 2016", "Vendue Nissan Leaf 2017", "Nissan Leaf 2016 (vendu)", "Leaf SV *** SOLD ***", "Nissan Leaf vendu | Autos | Kijiji",
                      "Nissan Leaf 2016 déjà vendue merci", "Leaf 2016, plus disponible"):
            self.assertEqual(self.state(title=title), av.GONE, title)

    def check(self, rows, fetch, seen=()):
        repo = FakeRepo(rows)
        return av.AvailabilityChecker(repo, "u", fetch=fetch).check_sites(["kijiji", "facebook"], set(seen)), repo

    def test_only_missing_ads_are_opened_and_the_pass_is_capped(self):
        opened = []

        def fetch(url):
            opened.append(url)
            return 200, "https://www.kijiji.ca/b-autos?adRemoved=1", ""
        gone, repo = self.check([row(f"k{i}") for i in range(9)] + [row("vue"), row("hier", checked_days=0.2)], fetch, seen=["vue"])
        cap = SETTINGS["disponibilite"]["sites"]["max_par_passage"]
        self.assertEqual((gone, len(opened), len(repo.sold)), (cap, cap, cap))
        self.assertFalse(any("vue" in u or "hier" in u for u in opened))

    def test_an_ad_still_online_is_kept_fresh(self):
        gone, repo = self.check([row("k1")], lambda u: (200, "https://www.kijiji.ca/v-x/k1", "Leaf"))
        self.assertEqual((gone, repo.sold, repo.seen, repo.states), (0, [], ["k1"], {"k1": av.ONLINE}))

    def test_refusal_stops_and_network_errors_prove_nothing(self):
        calls = []

        def refuse(url):
            calls.append(url)
            raise BlockedError("HTTP 429")
        self.assertEqual(self.check([row("k1"), row("k2")], refuse)[1].sold, [])
        self.assertEqual(len(calls), 1)

        def down(url):
            raise OSError("panne")
        gone, repo = self.check([row("k1"), row("k2")], down)
        self.assertEqual((gone, repo.sold, repo.states), (0, [], {}))


class TestFacebook(unittest.TestCase):
    def run_(self, rows, script, checks=0, gate=None, stop=None):
        repo, scraper, waits = FakeRepo(rows, checks), FakeScraper(script), []
        out = av.AvailabilityChecker(repo, "u", scraper_factory=lambda log: scraper, gate=gate or FakeGate(), sleep=waits.append, stop=stop).check_facebook()
        return out, repo, scraper, waits

    def test_best_notes_first_and_each_group_has_its_own_delay(self):
        rows = [row("ecartee", "ECARTEE", 60), row("faible", "FAIBLE", 20), row("q1", score=41), row("q2", score=55), row("bonne", "BONNE", 70), row("sans_note", None, None),
                row("bonne_hier", "BONNE", 80, checked_days=1.1), row("q_hier", score=99, checked_days=1.1)]
        self.assertEqual([r["id"] for r in av.due_facebook(rows, NOW, 10)], ["bonne_hier", "bonne", "q2", "q1", "faible", "ecartee", "sans_note"])
        self.assertEqual(len(av.due_facebook(rows, NOW, 3)), 3)

    def test_daily_cap_includes_the_witness(self):
        rows = [row(f"f{i:02d}") for i in range(30)] + [row("temoin", checked_days=0.1, seen_h=1)]
        out, repo, scraper, waits = self.run_(rows, {"f00": "suspect"})
        self.assertEqual((out["pages"], scraper.visited[-1]), (FB["max_pages_par_jour"], "temoin"))
        self.assertEqual(set(waits), {FB["pause_entre_pages_s"]})
        self.assertTrue(scraper.closed)
        out, _, scraper, _ = self.run_(rows, {}, checks=FB["max_pages_par_jour"] - 1)          # presque plus de pages aujourd'hui : on attend demain
        self.assertEqual((out["pages"], scraper.visited), (0, []))

    def test_many_removed_ads_are_marked_when_the_witness_loads(self):
        rows = [row(f"f{i}") for i in range(6)] + [row("temoin", checked_days=0.1, seen_h=1)]
        out, repo, _, _ = self.run_(rows, {f"f{i}": "suspect" for i in range(6)})
        self.assertEqual((out["gone"], sorted(repo.sold)), (6, [f"f{i}" for i in range(6)]))

    def test_nothing_is_marked_when_the_witness_does_not_load(self):
        rows = [row("f1"), row("f2"), row("temoin", checked_days=0.1, seen_h=1)]
        for state in ("suspect", "blocked", "empty"):
            out, repo, _, _ = self.run_(rows, {"f1": "suspect", "f2": "suspect", "temoin": state})
            self.assertEqual((out["gone"], repo.sold, repo.states["f1"]), (0, [], av.UNKNOWN), state)

    def test_without_witness_enough_normal_pages_are_needed(self):
        out, repo, _, _ = self.run_([row("f1", score=90), row("f2")], {"f1": "suspect"})
        self.assertEqual(repo.sold, ["f1"])
        out, repo, _, _ = self.run_([row("f1"), row("f2")], {"f1": "suspect", "f2": "suspect"})
        self.assertEqual(repo.sold, [])

    def test_first_block_stops_everything(self):
        gate = FakeGate()
        out, repo, scraper, _ = self.run_([row("f1", score=90), row("f2", score=80), row("f3", score=70)], {"f1": "suspect", "f2": "blocked"}, gate=gate)
        self.assertEqual((scraper.visited, out["blocked"], repo.sold, gate.held), (["f1", "f2"], True, [], False))
        self.assertEqual(repo.states, {"f1": av.UNKNOWN, "f2": av.BLOCKED})                            # les DEUX pages ouvertes sont comptées dans la journée
        self.assertEqual(self.run_([row("f1")], {}, gate=FakeGate(pause=60))[2].visited, [])          # pause en cours : aucune page
        self.assertEqual(self.run_([row("f1")], {}, gate=FakeGate(busy=True))[2].visited, [])

    def test_sold_badge_is_proof_and_online_pages_bring_their_text(self):
        out, repo, _, _ = self.run_([row("f1", score=90), row("f2")], {"f1": "sold"})
        self.assertEqual((repo.sold, repo.states, out["texts"]), (["f1"], {"f1": av.GONE, "f2": av.ONLINE}, {"f2": {"description": "texte complet f2"}}))


def html(text, km=None, seller="PRIVATE_SELLER", others=()):
    parts = ['<script>{"redacted_description":{"text":' + json.dumps(t) + "}}</script>" for t in (*others, text)]
    if km:
        parts.append('<script>{"vehicle_odometer_data":{"unit":"KILOMETERS","value":%d}}</script>' % km)
    return "".join(parts) + '<script>{"vehicle_seller_type":"%s"}</script>' % seller


class TestFacebookPage(unittest.TestCase):
    FULL = "À vendre Leaf en ordre \n100 % électrique, « très propre ». Pneus d'hiver.\nCellule de batterie à changer."

    def test_full_text_mileage_and_seller(self):
        got = facebook_page.read_page(html(self.FULL, 98000, others=["Une autre annonce suggérée, sans rapport"]), "À vendre Leaf en ordre 100 % électrique, «...")
        self.assertEqual(got, {"description": self.FULL, "km": 98000, "seller_type": "ownr"})

    def test_a_text_that_is_not_the_same_ad_is_ignored(self):
        self.assertNotIn("description", facebook_page.read_page(html("Une autre annonce suggérée"), "À vendre Leaf en ordre..."))
        self.assertNotIn("description", facebook_page.read_page(html(self.FULL), ""))

    def test_ambiguous_fields_are_ignored(self):
        two = html(self.FULL, 98000) + html(self.FULL, 45000, seller="DEALER")
        self.assertEqual(set(facebook_page.read_page(two, "À vendre Leaf en ordre")), {"description"})

    def test_mileage_shown_on_the_page_and_in_miles(self):
        self.assertEqual(facebook_page.odometer("", "A roulé 98 000 km\nTransmission automatique"), 98000)
        self.assertEqual(facebook_page.odometer('"vehicle_odometer_data":{"unit":"MILES","value":60000}'), 96561)
        self.assertIsNone(facebook_page.odometer("", "Montréal · 65 km"))
        self.assertIsNone(facebook_page.odometer('"vehicle_odometer_data":{"unit":"KILOMETERS","value":1}'))

    def test_broken_page_gives_nothing(self):
        self.assertEqual(facebook_page.read_page('"redacted_description":{"text":"\\uZZZZ"}', "abc"), {})
        self.assertEqual(facebook_page.read_page("", "abc"), {})


class FakeLocator:
    def __init__(self, text):
        self.text, self.first = text, self

    def get_attribute(self, name, timeout=None):
        return self.text

    def inner_text(self, timeout=None):
        return self.text


class FakePage:
    def __init__(self, content, short, visible=""):
        self._content, self._short, self._visible = content, short, visible

    def content(self):
        if self._content is None:
            raise RuntimeError("page fermée")
        return self._content

    def locator(self, selector):
        return FakeLocator(self._short if selector.startswith("meta") else self._visible)


class TestLeafScraper(unittest.TestCase):
    """Le scraper partagé n'est jamais lancé : seules les deux lectures ajoutées par Leaf sont essayées, sur de fausses pages."""
    FULL, SHORT = TestFacebookPage.FULL, "À vendre Leaf en ordre 100 % électrique, «..."

    def setUp(self):
        import logging
        from backend.leaf.sources.facebook import make_checker
        self.scraper = make_checker(logging.getLogger("test"))

    def details(self, page):
        from backend.scraping.core import FacebookScraper
        with mock.patch.object(FacebookScraper, "_parse_details_with_reload_retry", return_value={"description": self.SHORT, "imageUrls": ["x"]}):
            return self.scraper._parse_details_with_reload_retry(page, "Leaf", "Ville-Test", "9001")

    def test_scan_reads_the_whole_ad_from_the_page_already_open(self):
        got = self.details(FakePage(html(self.FULL, 98000), self.SHORT))
        self.assertEqual(got, {"description": self.FULL, "imageUrls": ["x"]})
        self.assertEqual(self.scraper.pages["9001"]["km"], 98000)

    def test_unreadable_page_keeps_the_cut_text(self):
        self.assertEqual(self.details(FakePage(None, self.SHORT))["description"], self.SHORT)
        self.assertEqual(self.scraper.pages["9001"], {})

    def test_mileage_and_seller_reach_the_pipeline(self):
        from backend.leaf.sources import facebook

        class Fake:
            pages = {"9001": {"km": 98000, "seller_type": "ownr"}}

            def scan_marketplace(self, *a, **k):
                return {"deals": [{"id": "9001", "title": "2017 Nissan Leaf", "price": 4000}, {"id": "9002", "title": "2016 Nissan Leaf", "price": 4000}],
                        "total_cards_seen": 2, "anti_bot_blocked": False, "error": None}

            def close_session(self):
                pass
        raws, _ = facebook.collect_facebook({"min_price": 1, "max_price": 9, "facebook_city": {"id": "1", "name": "Ville-Test"}}, scraper_factory=lambda *a: Fake())
        self.assertEqual([(r["km"], r["seller_type"]) for r in raws], [(98000, "ownr"), (None, None)])

    def test_the_shared_check_gives_the_page_to_leaf_only_when_the_ad_is_online(self):
        import inspect
        from backend.scraping.core import FacebookScraper
        self.assertIsNone(FacebookScraper._on_available_page(self.scraper, None))                  # guitares : rien de changé
        source = inspect.getsource(FacebookScraper.check_listing_availability)
        self.assertLess(source.index("if found_marker"), source.index("self._on_available_page(page)"))
        for title, guitars, leaf in (("Leaf 2016 vendu tel quel", True, False), ("VENDU - Leaf 2016", True, True), ("Leaf 2016", False, False)):
            self.assertEqual((bool(FacebookScraper._is_sold_title(self.scraper, title)), self.scraper._is_sold_title(title)), (guitars, leaf), title)
        self.assertIn("self._is_sold_title(og_title)", source)
        self.scraper._on_available_page(FakePage(html(self.FULL), self.SHORT))
        self.assertEqual(self.scraper.last_page["description"], self.FULL)


if __name__ == "__main__":
    unittest.main()
