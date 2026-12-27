"""Tests purs (sans base ni réseau) de `backend/scrape_health.py`."""
import unittest

from backend import scrape_health as sh


def fb(cards=0, out_of_list=0, blocked=False, error=None, deals=None):
    return {"total_cards_seen": cards, "rejected_out_of_list": out_of_list,
            "anti_bot_blocked": blocked, "error": error, "deals": deals or []}


class TestClassifyFacebook(unittest.TestCase):
    def test_bromont_france_case_is_geo_mismatch(self):
        # Mesure réelle du 2026-10-23 : 82 cartes, 82 hors liste, 0 gardée.
        self.assertEqual(sh.classify_facebook(fb(82, 82))[0], sh.GEO_MISMATCH)

    def test_quebec_bromont_case_is_ok(self):
        # 24 cartes, 3 hors liste, 21 gardées.
        deals = [{"imageUrls": ["u"]}] * 21
        self.assertEqual(sh.classify_facebook(fb(24, 3, deals=deals))[0], sh.OK)

    def test_small_town_without_new_guitar_is_ok_not_a_failure(self):
        # Cartes vues, aucune gardée (déjà connues / filtrées) : pas un échec du scraper.
        self.assertEqual(sh.classify_facebook(fb(12, 1))[0], sh.OK)

    def test_single_city_account_with_mostly_suburb_cards_is_ok(self):
        # Paris (mesure réelle 2026-10-29) : 148 scans signalés à tort, tous avec au moins
        # une carte de la ville cherchée (27 cartes, 26 de banlieue hors liste).
        self.assertEqual(sh.classify_facebook(fb(27, 26))[0], sh.OK)
        self.assertEqual(sh.classify_facebook(fb(82, 80))[0], sh.OK)

    def test_suburb_only_page_with_target_region_is_ok(self):
        # Paris (alertes du 17 au 20 déc. 2026) : certains scans ne montrent que la banlieue
        # (« Saint-Denis, IDF »…), aucune carte « Paris ». Des cartes de la région cherchée prouvent l'ID.
        scan = fb(24, 24)
        scan["rejected_near_target"] = 20
        self.assertEqual(sh.classify_facebook(scan)[0], sh.OK)

    def test_far_homonym_without_near_cards_is_still_geo_mismatch(self):
        # Homonyme lointain (Paris, ON pour Paris, IDF) : aucune carte de la région cherchée.
        scan = fb(24, 24)
        scan["rejected_near_target"] = 0
        self.assertEqual(sh.classify_facebook(scan)[0], sh.GEO_MISMATCH)

    def test_few_cards_all_out_of_list_is_not_geo_mismatch(self):
        # Sous le plancher de 5 cartes, on ne conclut pas (une toute petite ville).
        self.assertEqual(sh.classify_facebook(fb(3, 3))[0], sh.OK)

    def test_zero_cards(self):
        self.assertEqual(sh.classify_facebook(fb(0))[0], sh.NO_CARDS)

    def test_empty_search_said_by_the_site_is_not_a_failure(self):
        scan = fb(0)
        scan["empty_search"] = True
        self.assertEqual(sh.classify_facebook(scan)[0], sh.NO_RESULTS)
        self.assertNotIn(sh.NO_RESULTS, sh.FAILURE_OUTCOMES)
        self.assertEqual(sh.should_alert([sh.NO_RESULTS] * 10), (False, None, 0))
        scan["anti_bot_blocked"] = True                       # mis dehors : prioritaire
        self.assertEqual(sh.classify_facebook(scan)[0], sh.BLOCKED)

    def test_empty_search_text(self):
        # Texte relevé sur Facebook le 2026-12-27, avec ses espaces insécables.
        self.assertTrue(sh.is_empty_search_text("Aucune\u00a0annonce trouvée pour «\u00a0x\u00a0» dans un rayon de 65\u00a0kilomètres"))
        for other in ("", None, "Se connecter à Facebook", "Résultats de recherche", "Cette page n’est pas disponible"):
            self.assertFalse(sh.is_empty_search_text(other))

    def test_alert_texts_say_which_case_it_is(self):
        self.assertIn("mis dehors", sh.outcome_label(sh.BLOCKED))
        self.assertIn("pas un manque d'annonces", sh.repair_hint(sh.BLOCKED, "X"))
        self.assertEqual(set(sh.OUTCOME_LABELS), set(sh.FAILURE_OUTCOMES))
        for code in sh.FAILURE_OUTCOMES:                      # ntfy coupe à 200 caractères
            if code != sh.GEO_MISMATCH:
                self.assertLessEqual(len(f"10 échec(s) récent(s). {sh.repair_hint(code, 'X')}"), 200)

    def test_blocked_wins_over_everything(self):
        self.assertEqual(sh.classify_facebook(fb(0, blocked=True))[0], sh.BLOCKED)

    def test_error_field_and_exception(self):
        self.assertEqual(sh.classify_facebook(fb(10, error="boom"))[0], sh.ERROR)
        self.assertEqual(sh.classify_facebook(fb(), exception=RuntimeError("x"))[0], sh.ERROR)

    def test_detail_degraded_when_most_details_have_no_photo(self):
        deals = [{"imageUrls": []}, {"imageUrls": []}, {"imageUrls": ["u"]}]
        self.assertEqual(sh.classify_facebook(fb(20, 2, deals=deals))[0], sh.DETAIL_DEGRADED)

    def test_few_deals_never_degraded(self):
        self.assertEqual(sh.classify_facebook(fb(20, 2, deals=[{"imageUrls": []}]))[0], sh.OK)


class TestClassifyKijiji(unittest.TestCase):
    def test_outcomes(self):
        self.assertEqual(sh.classify_kijiji({"cards_seen": 12})[0], sh.OK)
        self.assertEqual(sh.classify_kijiji({"cards_seen": 0})[0], sh.NO_CARDS)
        self.assertEqual(sh.classify_kijiji({"blocked": True})[0], sh.BLOCKED)
        self.assertEqual(sh.classify_kijiji({"error": "no_anchor"})[0], sh.ERROR)
        self.assertEqual(sh.classify_kijiji(None)[0], sh.NO_CARDS)
        self.assertEqual(sh.classify_kijiji({"cards_seen": 3}, exception=ValueError("x"))[0], sh.ERROR)


class TestShouldAlert(unittest.TestCase):
    def test_no_history_no_alert(self):
        self.assertEqual(sh.should_alert([]), (False, None, 0))

    def test_three_consecutive_failures_alert(self):
        alert, code, n = sh.should_alert([sh.GEO_MISMATCH] * 3 + [sh.OK])
        self.assertTrue(alert)
        self.assertEqual((code, n), (sh.GEO_MISMATCH, 3))

    def test_two_failures_then_ok_do_not_alert(self):
        self.assertFalse(sh.should_alert([sh.ERROR, sh.ERROR, sh.OK, sh.OK])[0])

    def test_consecutive_failures_of_mixed_codes_use_dominant(self):
        alert, code, _ = sh.should_alert([sh.NO_CARDS, sh.BLOCKED, sh.BLOCKED, sh.OK])
        self.assertTrue(alert)
        self.assertEqual(code, sh.BLOCKED)

    def test_ratio_window_alerts_even_when_interleaved(self):
        # F, OK, F, OK, F, OK : 50 % d'échecs sur 6 scans, jamais 3 de suite.
        history = [sh.ERROR, sh.OK, sh.ERROR, sh.OK, sh.ERROR, sh.OK]
        alert, code, n = sh.should_alert(history)
        self.assertTrue(alert)
        self.assertEqual((code, n), (sh.ERROR, 3))

    def test_ratio_needs_enough_runs(self):
        self.assertFalse(sh.should_alert([sh.ERROR, sh.OK, sh.ERROR, sh.OK])[0])

    def test_healthy_history_no_alert(self):
        self.assertFalse(sh.should_alert([sh.OK] * 10)[0])

    def test_latest_scan_ok_never_alerts_even_with_old_failures(self):
        # Cas Paris du 2026-12-20 : premier scan réussi après le correctif, 7 échecs d'avant dans la fenêtre.
        history = [sh.OK] + [sh.GEO_MISMATCH] * 7 + [sh.OK] * 2
        self.assertEqual(sh.should_alert(history), (False, None, 0))

    def test_new_failure_after_ok_still_uses_the_window(self):
        # Un échec qui revient après un succès alerte encore si la fenêtre est majoritairement en échec.
        history = [sh.GEO_MISMATCH, sh.OK] + [sh.GEO_MISMATCH] * 4
        alert, code, n = sh.should_alert(history)
        self.assertTrue(alert)
        self.assertEqual((code, n), (sh.GEO_MISMATCH, 5))


class TestIsNearTarget(unittest.TestCase):
    def test_same_region_code(self):
        self.assertTrue(sh.is_near_target("Saint-Denis, IDF", "IDF"))
        self.assertTrue(sh.is_near_target("Versailles, IDF", "idf"))

    def test_full_region_name_matches_code(self):
        self.assertTrue(sh.is_near_target("Boulogne-Billancourt, Île-de-France", "IDF"))
        self.assertTrue(sh.is_near_target("Saint-Denis, IDF", "Île-de-France"))

    def test_other_region_is_not_near(self):
        self.assertFalse(sh.is_near_target("Brantford, ON", "IDF"))
        self.assertFalse(sh.is_near_target("Riom, ARA", "IDF"))

    def test_unknown_target_region_does_not_conclude(self):
        self.assertFalse(sh.is_near_target("Saint-Denis, IDF", ""))
        self.assertFalse(sh.is_near_target("Saint-Denis, IDF", None))
        self.assertFalse(sh.is_near_target("Saint-Denis", "IDF"))

    def test_gps_within_radius(self):
        paris = (48.8566, 2.3522)
        self.assertTrue(sh.is_near_target("Lieu inconnu", None, {"lat": 48.9362, "lng": 2.3574}, paris))  # Saint-Denis
        self.assertFalse(sh.is_near_target("Lieu inconnu", None, {"lat": 43.1939, "lng": -80.3845}, paris))  # Paris, ON

    def test_bad_coordinates_do_not_count_as_near(self):
        self.assertFalse(sh.is_near_target("x", None, {"lat": None, "lng": 2.3}, (48.85, 2.35)))
        self.assertFalse(sh.is_near_target("x", None, {"lat": "abc", "lng": 2.3}, (48.85, 2.35)))


class TestRepairHint(unittest.TestCase):
    def test_geo_mismatch_names_the_city(self):
        self.assertIn("Bromont", sh.repair_hint(sh.GEO_MISMATCH, "Bromont"))

    def test_unknown_code_has_fallback(self):
        self.assertTrue(sh.repair_hint("inconnu", "X"))


if __name__ == "__main__":
    unittest.main()
