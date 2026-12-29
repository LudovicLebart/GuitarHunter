"""Scan manuel d'une URL Facebook (2026-12-29) : un lien /share/ renvoyé vers la page de connexion est un
blocage (`blocked`), pas un « ID introuvable ». Faux navigateur, aucun réseau."""
import unittest
from unittest import mock

from backend.notifications import NotificationService
from backend.scraping import core

SHARE = "https://www.facebook.com/share/abc123/"
ITEM = "https://www.facebook.com/marketplace/item/42/"
LOGIN_ITEM = "https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Fmarketplace%2Fitem%2F42%2F%3Frdid%3Dx"
LOGIN_REMOVED = "https://www.facebook.com/login/?next=%2Fmarketplace%2F"
GROUP = "https://www.facebook.com/groups/1/posts/2/"


def tearDownModule():
    core.FACEBOOK_GATE.__init__()     # état partagé par tout le processus : ne pas laisser une « pause » aux tests suivants


def run(final_url, url=SHARE, late_url=None):
    """Lance le scan ; `late_url` : redirection qui n'arrive qu'à la fermeture de la fenêtre de connexion."""
    page = mock.Mock(url=url)
    page.goto = lambda *a, **k: setattr(page, "url", final_url)
    scraper = core.FacebookScraper({}, {}, logger=mock.Mock())
    scraper._ensure_session = lambda: None
    scraper.context = mock.Mock(new_page=lambda: page)
    scraper._close_login_popup = lambda p: setattr(p, "url", late_url or p.url)
    scraper._extract_scan_url_fields = lambda p: ("Guitare", 100, "Granby, QC")
    details = {"description": "", "imageUrls": ["x"], "coordinates": None}
    found = mock.Mock()
    with mock.patch.object(core.time, "sleep"), \
         mock.patch.object(core.ListingParser, "parse_details_page", return_value=details):
        scraper.scan_specific_url(url, found)
    page.close.assert_called_once()
    return scraper, found


class ScanUrlBlockTest(unittest.TestCase):
    def test_share_link_sent_to_login_is_blocked(self):
        scraper, found = run(LOGIN_ITEM)
        self.assertEqual(scraper.last_scan_url_failure, "blocked")
        found.assert_not_called()

    def test_login_after_load_is_blocked(self):
        scraper, found = run(ITEM, late_url=LOGIN_ITEM)
        self.assertEqual(scraper.last_scan_url_failure, "blocked")
        found.assert_not_called()

    def test_removed_listing(self):
        scraper, _ = run(LOGIN_REMOVED)
        self.assertEqual(scraper.last_scan_url_failure, "probably_removed")

    def test_not_a_listing_stays_generic(self):
        scraper, found = run(GROUP)
        self.assertIsNone(scraper.last_scan_url_failure)
        found.assert_not_called()

    def test_share_link_to_listing_works(self):
        scraper, found = run(ITEM)
        self.assertIsNone(scraper.last_scan_url_failure)
        self.assertEqual(found.call_args.args[0]["id"], "42")

    def test_messages_exist(self):
        for code in ("blocked", "probably_removed"):
            self.assertIn(code, NotificationService._SCAN_URL_OUTCOME_MESSAGES)


class DetailBlockTest(unittest.TestCase):
    """Une fiche renvoyée vers la connexion arrête le scan : les fiches suivantes ne sont pas ouvertes."""

    def scan(self, detail_url):
        core.FACEBOOK_GATE.__init__()
        links = [mock.Mock(get_attribute=lambda name, i=i: f"/marketplace/item/{i}/") for i in range(1, 4)]
        search = mock.Mock(url="https://www.facebook.com/marketplace/1/search/?sortBy=creation_time_descend")
        search.locator.return_value.all.return_value = links
        details = []

        def new_page():
            if not scraper.context.new_page.call_count > 1:
                return search
            details.append(mock.Mock(url=detail_url))
            return details[-1]
        scraper = core.FacebookScraper({}, {"granby": "1"}, logger=mock.Mock())
        scraper._ensure_session = scraper._close_login_popup = scraper._apply_filters = lambda *a, **k: None
        scraper.is_city_allowed = lambda city: True
        scraper.context = mock.Mock(new_page=mock.Mock(side_effect=new_page))
        config = {"search_query": "guitar", "location": "granby", "min_price": 0, "max_price": 300, "max_ads": 5}
        card = {"title": "t", "price": 100, "imageUrl": "", "location": "Granby, QC"}
        with mock.patch.object(core.time, "sleep"), \
             mock.patch.object(core.ListingParser, "parse_listing_card", return_value=card):
            return scraper.scan_marketplace(config), details

    def test_block_on_first_detail_stops_the_scan(self):
        result, details = self.scan(LOGIN_ITEM)
        self.assertTrue(result["anti_bot_blocked"])
        self.assertEqual((len(details), result["deals"]), (1, []))
        details[0].close.assert_called_once()
        self.assertGreater(core.FACEBOOK_GATE.scan_pause_left(), 0)

    def test_removed_listing_is_skipped_without_stopping(self):
        result, details = self.scan(LOGIN_REMOVED)
        self.assertFalse(result["anti_bot_blocked"])
        self.assertEqual((len(details), result["deals"]), (3, []))


if __name__ == "__main__":
    unittest.main()
