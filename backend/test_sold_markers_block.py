"""Tests de `is_block_page_url` (revue R-3-2) : une page de blocage n'est pas une suppression."""
import unittest

from backend.sold_markers import is_block_page_url, is_deleted_item_login_redirect


class BlockPageUrlTest(unittest.TestCase):
    def test_pages_de_blocage(self):
        for url in (
            "https://www.facebook.com/login/?next=%2Fmarketplace%2Fitem%2F1",
            "https://www.facebook.com/checkpoint/1501092823525282/",
            "https://www.kijiji.ca/captcha?x=1",
            "https://www.google.com/recaptcha/api2/anchor",
        ):
            self.assertTrue(is_block_page_url(url), url)

    def test_fiches_et_accueil(self):
        for url in (
            "https://www.facebook.com/marketplace/item/123456/",
            "https://www.facebook.com/marketplace/",
            "https://www.kijiji.ca/v-guitare/montreal/fender/1234567",
            "", None,
        ):
            self.assertFalse(is_block_page_url(url), url)


class DeletedItemRedirectTest(unittest.TestCase):
    def test_suppression_probable(self):
        for url in (
            "https://www.facebook.com/login/?next=%2Fmarketplace%2F",
            "https://www.facebook.com/login/?next=%2Fmarketplace",
        ):
            self.assertTrue(is_deleted_item_login_redirect(url), url)

    def test_vrai_blocage_ou_fiche(self):
        for url in (
            "https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Fmarketplace%2Fitem%2F1%2F",
            "https://www.facebook.com/login/?next=%2Fmarketplace%2Fitem%2F1",
            "https://www.facebook.com/marketplace/",
            "https://www.facebook.com/checkpoint/1/",
            "", None,
        ):
            self.assertFalse(is_deleted_item_login_redirect(url), url)


if __name__ == "__main__":
    unittest.main()
