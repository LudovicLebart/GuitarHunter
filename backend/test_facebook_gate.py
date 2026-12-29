"""Rythme commun des visites à Facebook (2026-12-29). Horloge simulée, aucun réseau."""
import threading
import unittest
from unittest import mock

from backend import facebook_gate
from backend.facebook_gate import CLEANUP_PAUSE_S, PAGE_INTERVAL_S, RECHECK_AFTER_S, SCAN_PAUSE_S, FacebookGate


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FacebookGateTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.gate = FacebookGate(clock=self.clock)
        patcher = mock.patch.object(facebook_gate.time, "sleep", side_effect=self.clock.sleep)
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_pages_are_spaced(self):
        for _ in range(3):
            self.gate.wait_turn("fiche")
        self.assertEqual(self.clock.now, 1000 + 2 * PAGE_INTERVAL_S)
        self.clock.now += 100
        self.gate.wait_turn("fiche")
        self.assertEqual(self.sleep.call_count, 2)      # assez de temps passé : pas d'attente

    def test_only_one_session_at_a_time(self):
        self.assertTrue(self.gate.acquire())
        other = []
        t = threading.Thread(target=lambda: other.append(self.gate.acquire(timeout=0.01)))
        t.start(); t.join()
        self.assertEqual(other, [False])
        self.gate.release()
        self.assertTrue(self.gate.acquire(timeout=0.01))

    def test_pauses_after_block(self):
        self.assertEqual((self.gate.scan_pause_left(), self.gate.cleanup_pause_left()), (0, 0))
        self.gate.report_block("nettoyage", mock.Mock())
        self.assertEqual((self.gate.scan_pause_left(), self.gate.cleanup_pause_left()), (SCAN_PAUSE_S, CLEANUP_PAUSE_S))
        self.gate.report_open()                          # un scan passe : le nettoyage garde sa pause
        self.assertEqual((self.gate.scan_pause_left(), self.gate.cleanup_pause_left()), (0, CLEANUP_PAUSE_S))
        self.clock.now += CLEANUP_PAUSE_S
        self.assertEqual(self.gate.cleanup_pause_left(), 0)

    def test_block_logs_page_counts(self):
        self.gate.wait_turn("recherche")
        self.clock.now += 1200
        for _ in range(3):
            self.gate.wait_turn("nettoyage")
        logger = mock.Mock()
        self.gate.report_block("nettoyage", logger)
        text = logger.warning.call_args.args[0]
        self.assertIn("10 dernières min : 3 (nettoyage 3)", text)
        self.assertIn("dernière heure : 4 (nettoyage 3, recherche 1)", text)

    def test_every_listing_checked_about_once_a_day(self):
        listings = [{"id": i, "url": f"u{i}"} for i in range(100)]
        seen = []
        for _ in range(4):                               # quatre passages, un toutes les 6 h
            lot = self.gate.pick_for_cleanup(listings)
            self.assertEqual(len(lot), 25)
            for item in lot:
                self.gate.mark_checked(item["url"])
                seen.append(item["url"])
            self.clock.now += 6 * 3600
        self.assertEqual(len(set(seen)), 100)
        self.assertEqual([i["url"] for i in self.gate.pick_for_cleanup(listings)], seen[:25])   # les plus anciennes d'abord

    def test_listing_shared_by_two_accounts_checked_once(self):
        self.gate.mark_checked("u1")
        self.assertEqual(self.gate.pick_for_cleanup([{"id": 1, "url": "u1"}]), [])
        self.clock.now += RECHECK_AFTER_S
        self.assertEqual(len(self.gate.pick_for_cleanup([{"id": 1, "url": "u1"}])), 1)

    def test_lot_is_capped(self):
        self.assertEqual(len(self.gate.pick_for_cleanup([{"id": i, "url": str(i)} for i in range(1000)])), 60)
        self.assertEqual(self.gate.pick_for_cleanup([]), [])


if __name__ == "__main__":
    unittest.main()
