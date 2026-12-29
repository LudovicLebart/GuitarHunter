"""Mur de connexion Facebook apparu APRÈS le chargement de la recherche (2026-12-26) : le scan doit
conclure `blocked`, jamais `no_cards`. Et sans blocage : « aucune annonce » (`no_results`) ou page illisible (`no_cards`). Faux navigateur, aucun réseau."""
import unittest
from unittest import mock

from backend import scrape_health
from backend.scraping import core

SEARCH = "https://www.facebook.com/marketplace/1/search/?query=guitar&sortBy=creation_time_descend"
LOGIN = "https://www.facebook.com/login/?next=%2F"


def tearDownModule():
    core.FACEBOOK_GATE.__init__()     # état partagé par tout le processus : ne pas laisser une « pause » aux tests suivants


class FakePage:
    """Page de recherche sans carte, ou avec `cards` cartes ; `url` change quand Facebook redirige."""
    def __init__(self, cards=0, text="Résultats de recherche"):
        self.text = text
        self.url = SEARCH
        self.cards = cards
        self.wheels = 0
        self.closed = False
        self.redirect_on_wheel = False
        self.mouse = mock.Mock(wheel=self._wheel)

    def _wheel(self, dx, dy):
        self.wheels += 1
        if self.redirect_on_wheel:
            self.url = LOGIN

    def goto(self, *a, **k): pass
    def evaluate(self, *a, **k): pass
    def get_by_role(self, *a, **k): return mock.Mock()
    def close(self): self.closed = True

    def locator(self, selector):
        link = mock.Mock(get_attribute=lambda name: "/marketplace/item/1/")
        return mock.Mock(all=lambda: [link] * self.cards, inner_text=lambda timeout=None: self.text)

    def title(self): return "Facebook"


def run_scan(page, on_goto=False, on_cookies=False, on_popup=False, on_filters=False):
    def redirect(active):
        def step(*a, **k):
            if active:
                page.url = LOGIN
        return step

    scraper = core.FacebookScraper({}, {"granby": "1"}, logger=mock.Mock())
    scraper._ensure_session = lambda: None
    scraper.context = mock.Mock(new_page=lambda: page)
    page.goto = redirect(on_goto)
    page.get_by_role = lambda *a, **k: mock.Mock(click=redirect(on_cookies))
    scraper._close_login_popup = mock.Mock(side_effect=redirect(on_popup))
    scraper._apply_filters = mock.Mock(side_effect=redirect(on_filters))
    config = {"search_query": "guitar", "location": "granby", "min_price": 0, "max_price": 300, "max_ads": 5}
    card = {"title": "t", "price": 100, "imageUrl": "", "location": "Ailleurs, QC"}
    with mock.patch.object(core.time, "sleep"), \
         mock.patch.object(core.ListingParser, "parse_listing_card", return_value=card):
        result = scraper.scan_marketplace(config)
    errors = " ".join(str(c.args[0]) for c in scraper.logger.error.call_args_list)
    return result, scraper, errors


class TestLoginWall(unittest.TestCase):
    def assert_blocked(self, result, page):
        self.assertTrue(result["anti_bot_blocked"])
        self.assertEqual(scrape_health.classify_facebook(result)[0], scrape_health.BLOCKED)
        self.assertTrue(page.closed)

    def test_redirect_during_navigation(self):
        page = FakePage()
        result, _, _ = run_scan(page, on_goto=True)
        self.assert_blocked(result, page)

    def test_redirect_while_the_page_settles(self):
        page = FakePage()
        result, scraper, errors = run_scan(page, on_cookies=True)
        self.assert_blocked(result, page)
        self.assertIn("après le chargement", errors)
        scraper._close_login_popup.assert_not_called()   # rien n'est cliqué sur la page de connexion

    def test_redirect_after_closing_the_popup(self):
        page = FakePage()
        result, scraper, errors = run_scan(page, on_popup=True)
        self.assert_blocked(result, page)
        self.assertIn("fermeture de la fenêtre", errors)
        scraper._apply_filters.assert_not_called()

    def test_redirect_after_filters_stops_before_scrolling(self):
        page = FakePage()
        result, _, errors = run_scan(page, on_filters=True)
        self.assert_blocked(result, page)
        self.assertIn("filtres de prix", errors)
        self.assertEqual(page.wheels, 0)

    def test_redirect_while_scrolling_an_empty_page(self):
        page = FakePage()
        page.redirect_on_wheel = True
        result, _, errors = run_scan(page)
        self.assert_blocked(result, page)
        self.assertIn("défilement", errors)

    def test_facebook_says_there_is_nothing(self):
        result, _, _ = run_scan(FakePage(text="Aucune annonce trouvée pour « Guitar » dans un rayon de 65 kilomètres"))
        self.assertFalse(result["anti_bot_blocked"])
        self.assertEqual(scrape_health.classify_facebook(result)[0], scrape_health.NO_RESULTS)

    def test_wall_wins_over_the_empty_message(self):
        page = FakePage(text="Aucune annonce trouvée")
        page.redirect_on_wheel = True
        result, _, _ = run_scan(page)
        self.assert_blocked(result, page)

    def test_unreadable_page_is_no_cards(self):
        page = FakePage()
        page.locator = mock.Mock(side_effect=[mock.Mock(all=lambda: [])] * 3 + [RuntimeError("page fermée")])
        result, _, _ = run_scan(page)
        self.assertIsNone(result["error"])
        self.assertEqual(scrape_health.classify_facebook(result)[0], scrape_health.NO_CARDS)

    def test_page_without_cards_nor_message_stays_no_cards(self):
        result, scraper, _ = run_scan(FakePage())
        self.assertFalse(result["anti_bot_blocked"])
        self.assertIn("Titre", " ".join(str(c.args[0]) for c in scraper.logger.warning.call_args_list))
        self.assertEqual(scrape_health.classify_facebook(result)[0], scrape_health.NO_CARDS)

    def test_cards_already_read_are_kept_if_the_wall_comes_late(self):
        page = FakePage(cards=1)
        page.redirect_on_wheel = True
        result, _, _ = run_scan(page)
        self.assertFalse(result["anti_bot_blocked"])
        self.assertEqual(result["total_cards_seen"], 1)


if __name__ == "__main__":
    unittest.main()
