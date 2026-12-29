"""Tests pour l'orchestration de scan de GuitarHunterBot :
- _run_kijiji_scan() : source additionnelle Kijiji (préfixage d'ID, correction GPS de la
  localisation, tolérance aux pannes par ville).
- _run_sources_in_parallel() : dispatche Facebook et Kijiji chacun dans son propre thread
  au lieu de les enchaîner en séquence.
Le reste de GuitarHunterBot (Firestore, Playwright Facebook, IA, _run_facebook_scan) n'est
pas testé ici : aucun test unitaire n'existait encore pour bot.py avant ce module, le
périmètre reste volontairement limité à l'orchestration ajoutée pour Kijiji."""
import queue
import threading
import unittest
from unittest.mock import MagicMock, patch

from backend.facebook_gate import CLEANUP_INTERVAL_S, FACEBOOK_GATE
from backend.bot import GuitarHunterBot
from backend.scraping.utils import calculate_distance


def _make_bot():
    """Instance minimale, sans passer par __init__ (qui exige Firestore/Firebase Auth) —
    seuls les attributs lus par _run_kijiji_scan/should_skip_deal/handle_deal_found sont
    posés à la main. handle_deal_found et should_skip_deal sont mockés : on teste
    l'orchestration de _run_kijiji_scan elle-même, pas le pipeline de traitement complet
    (déjà hors scope du module Kijiji autonome).

    `_local` (Chantier H, porté 2026-09-22) : `_run_kijiji_scan` passe désormais par
    `_dispatch_analysis_batch`, qui alimente `session_processed_ids` (backé par
    `threading.local()`, posé dans `__init__`, jamais appelé ici) — sans cet attribut,
    l'accès à la propriété lève `AttributeError` dès le premier lot traité.
    `handle_deal_found` renvoie explicitement `"processed"` (au lieu du MagicMock par
    défaut) pour refléter le vrai contrat de la méthode (toujours une chaîne d'issue),
    dont `_dispatch_analysis_batch` dépend pour agréger `cycle_stats`."""
    bot = GuitarHunterBot.__new__(GuitarHunterBot)
    bot.logger = MagicMock()
    bot._user_id = "test_user_id"
    bot.stop_event = None
    bot.scan_stop_event = None
    bot._browser_semaphore = None
    bot._fb_scans_done = {}
    bot._local = threading.local()
    bot.handle_deal_found = MagicMock(return_value="processed")
    bot.should_skip_deal = MagicMock(return_value=False)
    return bot


LONGUEUIL = {"name": "Longueuil", "id": "loc1", "latitude": 45.5369, "longitude": -73.5105}
QUEBEC = {"name": "Quebec", "id": "loc2", "latitude": 46.8139, "longitude": -71.208}
SAINT_BRUNO = {"name": "Saint-Bruno-de-Montarville", "id": "loc3", "latitude": 45.5333, "longitude": -73.3500}


def _deal(deal_id="123", lat=None, lng=None):
    return {
        "id": deal_id, "title": f"Guitare {deal_id}", "price": 200,
        "location": "Longueuil / South Shore", "source": "kijiji",
        "latitude": lat, "longitude": lng,
    }


@patch("backend.bot.time.sleep")  # évite les vraies pauses de 2s entre villes pendant les tests
class TestRunKijijiScan(unittest.TestCase):
    def setUp(self):
        self.bot = _make_bot()
        self.scan_config = {"max_ads": 5, "search_query": "electric guitar", "distance": 0}

    @patch("backend.bot.KijijiScraper")
    def test_prefixes_id_and_corrects_location_via_gps(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [_deal("123", lat=45.5369, lng=-73.5105)]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_called_once()
        (processed_deal,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(processed_deal["id"], "kijiji_123")
        self.assertEqual(processed_deal["location"], "Longueuil")
        mock_scraper.close_session.assert_called_once()

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_rejects_listing_outside_city_list(self, mock_scraper_cls, _sleep):
        """Régression : à `distance=0`, une annonce de Laval était rattachée par GPS à la ville
        configurée la plus proche (« Sherbrooke »). Mode strict : nom hors liste -> rejetée."""
        mock_scraper = mock_scraper_cls.return_value
        laval = {**_deal("456", lat=45.6066, lng=-73.7124), "location": "Laval, QC"}
        mock_scraper.scan_city.return_value = [laval]
        sherbrooke = {"name": "Sherbrooke", "latitude": 45.5179, "longitude": -73.5672}

        self.bot._run_kijiji_scan(self.scan_config, [sherbrooke])

        self.bot.handle_deal_found.assert_not_called()

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_rejects_name_match_with_far_gps(self, mock_scraper_cls, _sleep):
        """Nom reconnu (« Longueuil ») mais GPS à Sherbrooke : la position prime, rejetée."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [_deal("1", lat=45.404, lng=-71.893)]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_not_called()

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_accepts_regional_name_when_gps_is_in_a_listed_city(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        deal = {**_deal("2", lat=LONGUEUIL["latitude"], lng=LONGUEUIL["longitude"]), "location": "Rive-Sud"}
        mock_scraper.scan_city.return_value = [deal]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_called_once()
        (processed_deal,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(processed_deal["location"], "Longueuil")

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_per_city_radius_widens_acceptance(self, mock_scraper_cls, _sleep):
        """`kijijiRadiusKm` d'une ville élargit la borne GPS du mode strict."""
        mock_scraper = mock_scraper_cls.return_value
        deal = {**_deal("3", lat=45.404, lng=-71.893 + 0.2), "location": "Un village"}  # ~15-16 km
        mock_scraper.scan_city.return_value = [deal]
        sherbrooke = {"name": "Sherbrooke", "latitude": 45.404, "longitude": -71.893, "kijijiRadiusKm": 30}

        self.bot._run_kijiji_scan(self.scan_config, [sherbrooke])

        self.bot.handle_deal_found.assert_called_once()

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_rejects_listing_without_name_or_gps_match(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [{**_deal("4"), "location": None}]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_not_called()

    def test_match_allowed_city_uses_whole_words(self, _sleep):
        match = self.bot._match_allowed_city
        self.assertEqual(match("Longueuil / South Shore", ["longueuil"]), "longueuil")
        self.assertIsNone(match("Parisville", ["paris"]))

    @patch("backend.bot.KijijiScraper")
    def test_strict_mode_accepts_name_match_for_listed_city_without_coordinates(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [_deal("5", lat=45.5369, lng=-73.5105)]  # « Longueuil / South Shore »
        no_coords = {"name": "Longueuil", "latitude": None, "longitude": None}

        self.bot._run_kijiji_scan(self.scan_config, [no_coords])

        self.bot.handle_deal_found.assert_called_once()

    @patch("backend.bot.KijijiScraper")
    def test_scan_city_called_per_configured_city(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, QUEBEC])

        self.assertEqual(mock_scraper.scan_city.call_count, 2)
        called_cities = [call.args[0] for call in mock_scraper.scan_city.call_args_list]
        self.assertEqual(called_cities, ["Longueuil", "Quebec"])
        _, kwargs = mock_scraper.scan_city.call_args_list[0]
        self.assertEqual(kwargs["category_id"], 613)

    @patch("backend.bot.KijijiScraper")
    def test_should_skip_callback_prefixes_id_before_delegating(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        _, kwargs = mock_scraper.scan_city.call_args
        callback = kwargs["should_skip_callback"]
        callback("999", 100)
        self.bot.should_skip_deal.assert_called_once_with("kijiji_999", 100)

    @patch("backend.bot.KijijiScraper")
    def test_radius_km_defaults_to_none_when_nothing_configured(self, mock_scraper_cls, _sleep):
        """`scanConfig.distance=0` (défaut) et pas de `kijijiRadiusKm` par ville : `None`
        transmis à `scan_city()`, qui applique elle-même son défaut à deux paliers plutôt
        que de recevoir un plancher arbitraire côté `bot.py` (voir JOURNAL.md 2026-07-27)."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        _, kwargs = mock_scraper.scan_city.call_args
        self.assertIsNone(kwargs["radius_km"])

    @patch("backend.bot.KijijiScraper")
    def test_radius_km_uses_global_distance_when_configured(self, mock_scraper_cls, _sleep):
        """`scanConfig.distance` > 0 (réglage global explicite) transmis tel quel."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        scan_config = {**self.scan_config, "distance": 12}
        self.bot._run_kijiji_scan(scan_config, [LONGUEUIL])

        _, kwargs = mock_scraper.scan_city.call_args
        self.assertEqual(kwargs["radius_km"], 12)

    @patch("backend.bot.KijijiScraper")
    def test_radius_km_per_city_overrides_global_distance(self, mock_scraper_cls, _sleep):
        """`city_data['kijijiRadiusKm']` prime sur `scanConfig.distance` — réglage le plus
        spécifique gagne."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        city_with_override = {**LONGUEUIL, "kijijiRadiusKm": 3}
        scan_config = {**self.scan_config, "distance": 12}
        self.bot._run_kijiji_scan(scan_config, [city_with_override])

        _, kwargs = mock_scraper.scan_city.call_args
        self.assertEqual(kwargs["radius_km"], 3)

    @patch("backend.bot.KijijiScraper")
    def test_out_of_radius_deal_is_dropped_when_radius_configured(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        # Coordonnées de Toronto alors que seul Longueuil est configuré, avec un rayon de 25km.
        mock_scraper.scan_city.return_value = [_deal("456", lat=43.6532, lng=-79.3832)]

        scan_config = {**self.scan_config, "distance": 25}
        self.bot._run_kijiji_scan(scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_not_called()

    @patch("backend.bot.KijijiScraper")
    def test_deal_without_gps_keeps_raw_location_when_no_radius_configured(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [_deal("789", lat=None, lng=None)]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        self.bot.handle_deal_found.assert_called_once()
        (processed_deal,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(processed_deal["location"], "Longueuil")

    @patch("backend.bot.KijijiScraper")
    def test_one_city_failure_does_not_abort_the_others(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.side_effect = [Exception("boom"), [_deal("321", lat=46.8139, lng=-71.208)]]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, QUEBEC])

        self.assertEqual(mock_scraper.scan_city.call_count, 2)
        self.bot.handle_deal_found.assert_called_once()

    @patch("backend.bot.KijijiScraper")
    def test_close_cities_are_clustered_into_a_single_search(self, mock_scraper_cls, _sleep):
        """Deux villes proches (<80km, sans réglage `kijijiRadiusKm`) sont regroupées
        derrière un seul point d'ancrage — une seule recherche Kijiji au lieu de deux
        (2026-08-25, voir backend/scraping/geo_clustering.py)."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, SAINT_BRUNO])

        self.assertEqual(mock_scraper.scan_city.call_count, 1)

    @patch("backend.bot.KijijiScraper")
    def test_clustered_search_radius_covers_every_member(self, mock_scraper_cls, _sleep):
        """Le rayon envoyé à Kijiji pour un cluster doit être au moins celui requis pour
        atteindre son membre le plus éloigné — sinon la consolidation en un seul point
        d'ancrage perdrait des villes qu'une recherche dédiée aurait trouvées."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, SAINT_BRUNO])

        _, kwargs = mock_scraper.scan_city.call_args
        required_radius = calculate_distance(
            LONGUEUIL["latitude"], LONGUEUIL["longitude"], SAINT_BRUNO["latitude"], SAINT_BRUNO["longitude"]
        )
        self.assertGreaterEqual(kwargs["radius_km"], required_radius)

    @patch("backend.bot.KijijiScraper")
    def test_clustered_search_radius_respects_larger_global_distance(self, mock_scraper_cls, _sleep):
        """`scanConfig.distance` reste respecté tel quel s'il est plus grand que ce que le
        cluster exige — la consolidation ne doit jamais RÉDUIRE la portée que
        l'utilisateur a explicitement configurée."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        scan_config = {**self.scan_config, "distance": 60}
        self.bot._run_kijiji_scan(scan_config, [LONGUEUIL, SAINT_BRUNO])

        _, kwargs = mock_scraper.scan_city.call_args
        self.assertEqual(kwargs["radius_km"], 60)

    @patch("backend.bot.KijijiScraper")
    def test_city_with_radius_override_is_never_clustered(self, mock_scraper_cls, _sleep):
        """Une ville avec `kijijiRadiusKm` explicite (réglage Firestore par ville) signale
        une intention précise de l'utilisateur pour CETTE ville — jamais absorbée dans un
        cluster, toujours scannée seule avec exactement ce rayon."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = []

        city_with_override = {**SAINT_BRUNO, "kijijiRadiusKm": 3}
        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, city_with_override])

        self.assertEqual(mock_scraper.scan_city.call_count, 2)
        radius_by_city = {
            call.args[0]: call.kwargs["radius_km"] for call in mock_scraper.scan_city.call_args_list
        }
        self.assertEqual(radius_by_city["Saint-Bruno-de-Montarville"], 3)

    @patch("backend.bot.KijijiScraper")
    def test_deal_from_clustered_member_city_still_gets_its_own_location(self, mock_scraper_cls, _sleep):
        """Une annonce retournée pour le cluster (recherché sous l'ancre Longueuil) mais
        géolocalisée près de Saint-Bruno doit rester rattachée à Saint-Bruno — pas à
        l'ancre par défaut (`nearest_configured_city` s'appuie sur TOUTES les villes
        configurées, pas seulement les ancres)."""
        mock_scraper = mock_scraper_cls.return_value
        mock_scraper.scan_city.return_value = [
            _deal("555", lat=SAINT_BRUNO["latitude"], lng=SAINT_BRUNO["longitude"])
        ]

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL, SAINT_BRUNO])

        (processed_deal,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(processed_deal["location"], "Saint-Bruno-de-Montarville")

    @patch("backend.bot.KijijiScraper")
    def test_stop_requested_skips_scan_entirely(self, mock_scraper_cls, _sleep):
        mock_scraper = mock_scraper_cls.return_value
        self.bot.stop_event = MagicMock()
        self.bot.stop_event.is_set.return_value = True

        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])

        mock_scraper.scan_city.assert_not_called()
        self.bot.handle_deal_found.assert_not_called()


@patch("backend.bot.FacebookScraper")
@patch("backend.bot.CityFinder")
class TestAddCityAuto(unittest.TestCase):
    """add_city_auto() (2026-08-26) : priorité des coordonnées (confirmées par l'utilisateur >
    Facebook > Nominatim) et flag `needsReview` quand la suggestion Facebook cliquée ne
    correspond pas à l'indice de région fourni — voir city_finder.py pour le correctif du
    city_id "Saint-Lambert" retrouvé être un homonyme hors Québec."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot.offline_mode = False
        self.bot.repo = MagicMock()
        self.bot.repo.get_all_catalog_cities.return_value = {}
        self.bot._geocode_nominatim = MagicMock(return_value={"lat": 1.0, "lon": 2.0})

    def test_string_payload_falls_back_to_nominatim_when_no_fb_coords(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", None, "Saint-Lambert", False)

        self.bot.add_city_auto("Saint-Lambert")

        self.bot._geocode_nominatim.assert_called_once_with("Saint-Lambert")
        city_data = self.bot.repo.add_city_to_catalog.call_args[0][1]
        self.assertEqual(city_data["latitude"], 1.0)
        self.assertEqual(city_data["longitude"], 2.0)
        # Repli Nominatim en aveugle (aucun indice régional pour distinguer un homonyme,
        # ex: "Saint-Lambert" -> France, voir bot.py 2026-09-08) -> toujours needsReview.
        self.assertTrue(city_data["needsReview"])

    def test_confirmed_coords_take_priority_over_facebook_coords(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", {"lat": 40.0, "lon": 50.0}, "Saint-Lambert, QC", True)

        self.bot.add_city_auto({"name": "Saint-Lambert", "latitude": 45.53, "longitude": -73.5, "region_hint": "Québec"})

        self.bot._geocode_nominatim.assert_not_called()
        city_data = self.bot.repo.add_city_to_catalog.call_args[0][1]
        self.assertEqual(city_data["latitude"], 45.53)
        self.assertEqual(city_data["longitude"], -73.5)
        self.assertNotIn("createdAt", city_data)  # created_at : défaut SQL (régression NameError firestore)

    def test_needs_review_when_suggestion_does_not_match_region_hint(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", None, "Saint-Lambert, Orne, France", False)

        self.bot.add_city_auto({"name": "Saint-Lambert", "latitude": 45.53, "longitude": -73.5, "region_hint": "Québec"})

        _, kwargs = mock_city_finder.find_city_id_and_coords.call_args
        self.assertEqual(kwargs["region_hint"], "Québec")
        city_data = self.bot.repo.add_city_to_catalog.call_args[0][1]
        self.assertTrue(city_data["needsReview"])

    def test_no_needs_review_when_suggestion_matches_region_hint(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", None, "Saint-Lambert, Québec, Canada", True)

        self.bot.add_city_auto({"name": "Saint-Lambert", "latitude": 45.53, "longitude": -73.5, "region_hint": "Québec"})

        city_data = self.bot.repo.add_city_to_catalog.call_args[0][1]
        self.assertNotIn("needsReview", city_data)

    def test_a_verified_id_clears_a_stale_needs_review_on_an_existing_city(self, mock_city_finder, _mock_fb_scraper):
        """Ville déjà au catalogue (sans coordonnées, donc ré-enrichie par CityFinder) marquée « à vérifier », ré-ajoutée avec un ID
        VÉRIFIÉ : le drapeau doit tomber. (Une ville déjà complète est seulement activée, sans CityFinder.)"""
        self.bot.repo.get_all_catalog_cities.return_value = {
            "555": {"name": "Sherbrooke", "latitude": None, "longitude": None, "needsReview": True}}   # sans coordonnées : CityFinder tourne
        mock_city_finder.find_city_id_and_coords.return_value = ("555", None, "Sherbrooke, QC", True)

        self.bot.add_city_auto({"name": "Sherbrooke", "latitude": 45.4, "longitude": -71.9, "region_hint": "Québec"})

        _, city_data = self.bot.repo.add_city_to_catalog.call_args[0]
        self.assertIs(city_data["needsReview"], False)

    def test_an_unverified_id_does_not_clear_needs_review_on_an_existing_city(self, mock_city_finder, _mock_fb_scraper):
        self.bot.repo.get_all_catalog_cities.return_value = {
            "555": {"name": "Sherbrooke", "latitude": None, "longitude": None, "needsReview": True}}   # sans coordonnées : CityFinder tourne
        mock_city_finder.find_city_id_and_coords.return_value = ("555", None, "Sherbrooke, France", False)

        self.bot.add_city_auto({"name": "Sherbrooke", "latitude": 45.4, "longitude": -71.9, "region_hint": "Québec"})

        _, city_data = self.bot.repo.add_city_to_catalog.call_args[0]
        self.assertIs(city_data["needsReview"], True)

    def test_raises_when_facebook_city_id_not_found(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = (None, None, None, False)

        with self.assertRaises(Exception):
            self.bot.add_city_auto("Ville introuvable")

    def test_dedup_matches_existing_name_ignoring_accents_and_case(self, mock_city_finder, _mock_fb_scraper):
        """2026-09-27 : un `.lower()` seul ne détectait pas "Montreal" comme déjà présent sous
        "Montréal" (accent différent) et créait un doublon au catalogue partagé — voir
        backend/scripts/audit_city_catalog_duplicates.py. La comparaison doit passer par la même
        clé canonique que les stats (`normalize_city_key`)."""
        self.bot.repo.get_all_catalog_cities.return_value = {
            "111": {"name": "Montréal", "latitude": 45.5, "longitude": -73.6}
        }

        result = self.bot.add_city_auto("montreal")

        self.assertTrue(result)
        self.bot.repo.set_city_user_pref.assert_called_once_with("111", True)
        mock_city_finder.find_city_id_and_coords.assert_not_called()


    def test_passes_expected_coords_and_trusted_gazetteer_to_city_finder(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", None, "Saint-Lambert", True)
        self.bot.repo.get_all_catalog_cities.return_value = {
            "1": {"name": "Granby", "latitude": 45.40, "longitude": -72.73},
            "2": {"name": "Montréal", "latitude": 45.5, "longitude": -73.57},
            "3": {"name": "Sherbrooke", "latitude": 45.5, "longitude": -73.57},  # coordonnées de Montréal : doutes
        }

        self.bot.add_city_auto({"name": "Saint-Lambert", "latitude": 45.53, "longitude": -73.5, "region_hint": "Québec"})

        _, kwargs = mock_city_finder.find_city_id_and_coords.call_args
        self.assertEqual(kwargs["expected_coords"], (45.53, -73.5))
        self.assertEqual(set(kwargs["gazetteer"]), {"granby"})

    def test_no_expected_coords_without_confirmed_coordinates(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("999", None, "X", False)
        self.bot.add_city_auto("Saint-Lambert")
        _, kwargs = mock_city_finder.find_city_id_and_coords.call_args
        self.assertIsNone(kwargs["expected_coords"])

    def test_verified_id_is_attached_to_an_existing_city_with_another_id(self, mock_city_finder, _mock_fb_scraper):
        """Avant 2026-10-23, l'ID trouvé par CityFinder était ignoré quand le nom existait déjà au
        catalogue sans coordonnées : un ID faux (« edmonton » pour Sherbrooke) n'était jamais réparé."""
        self.bot.repo.get_all_catalog_cities.return_value = {"edmonton": {"name": "Sherbrooke", "latitude": None, "longitude": None}}
        mock_city_finder.find_city_id_and_coords.return_value = ("555", None, "Sherbrooke, QC", True)

        self.bot.add_city_auto({"name": "Sherbrooke", "latitude": 45.4, "longitude": -71.9, "region_hint": "Québec"})

        target_id, city_data = self.bot.repo.add_city_to_catalog.call_args[0]
        self.assertEqual(target_id, "edmonton")           # la ligne (clé primaire, préférences) est conservée
        self.assertEqual(city_data["fbLocationId"], "555")  # ... et reçoit l'ID Facebook vérifié
        self.bot.repo.set_city_user_pref.assert_called_once_with("edmonton", True)

    def test_brand_new_city_uses_the_facebook_id_as_key_without_fb_location_id(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = ("555", None, "Granby", True)
        self.bot.add_city_auto({"name": "Granby", "latitude": 45.4, "longitude": -72.7, "region_hint": "Québec"})
        target_id, city_data = self.bot.repo.add_city_to_catalog.call_args[0]
        self.assertEqual(target_id, "555")
        self.assertNotIn("fbLocationId", city_data)

    def test_unverified_id_means_the_city_is_not_added(self, mock_city_finder, _mock_fb_scraper):
        mock_city_finder.find_city_id_and_coords.return_value = (None, None, None, False)
        with self.assertRaises(Exception) as ctx:
            self.bot.add_city_auto({"name": "Bromont", "latitude": 45.3, "longitude": -72.6, "region_hint": "Québec"})
        self.assertIn("vérifier", str(ctx.exception))
        self.bot.repo.add_city_to_catalog.assert_not_called()
        self.bot.repo.set_city_user_pref.assert_not_called()


class TestRunSourcesInParallel(unittest.TestCase):
    """_run_sources_in_parallel() dispatche Facebook et Kijiji chacun dans son propre
    thread (au lieu de les enchaîner en séquence) — voir demande utilisateur du
    2026-07-27. Les scans réels (_run_facebook_scan/_run_kijiji_scan) sont mockés : ce
    qui est testé ici est l'orchestration (les deux tournent bien EN MÊME TEMPS, pas
    juste "les deux sont appelés"), pas leur logique interne (déjà couverte ailleurs
    pour Kijiji, jamais testée pour Facebook avant ce module)."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot._run_facebook_scan = MagicMock()
        self.bot._run_kijiji_scan = MagicMock()
        self.cities = [LONGUEUIL]

    def test_both_sources_called_when_kijiji_enabled(self):
        self.bot._run_sources_in_parallel({"kijiji_enabled": True}, self.cities)

        self.bot._run_facebook_scan.assert_called_once_with({"kijiji_enabled": True}, self.cities)
        self.bot._run_kijiji_scan.assert_called_once_with({"kijiji_enabled": True}, self.cities)

    def test_only_facebook_called_when_kijiji_disabled(self):
        self.bot._run_sources_in_parallel({"kijiji_enabled": False}, self.cities)

        self.bot._run_facebook_scan.assert_called_once()
        self.bot._run_kijiji_scan.assert_not_called()

    def test_facebook_enabled_by_default_when_absent(self):
        """`facebook_enabled` absent (comptes existants avant ce réglage, 2026-07-27) :
        Facebook tourne quand même — pas de désactivation silencieuse."""
        self.bot._run_sources_in_parallel({}, self.cities)

        self.bot._run_facebook_scan.assert_called_once()

    def test_only_kijiji_called_when_facebook_disabled(self):
        """Facebook désactivable indépendamment — utile pour isoler un scan Kijiji seul
        en debug (demande utilisateur du 2026-07-27)."""
        self.bot._run_sources_in_parallel({"facebook_enabled": False, "kijiji_enabled": True}, self.cities)

        self.bot._run_facebook_scan.assert_not_called()
        self.bot._run_kijiji_scan.assert_called_once()

    def test_no_scan_when_both_sources_disabled(self):
        self.bot._run_sources_in_parallel({"facebook_enabled": False, "kijiji_enabled": False}, self.cities)

        self.bot._run_facebook_scan.assert_not_called()
        self.bot._run_kijiji_scan.assert_not_called()
        self.bot.logger.warning.assert_called_once()

    def test_sources_actually_overlap_in_time_not_sequential(self):
        """Preuve de parallélisme réel (pas juste 'les deux mocks ont été appelés') :
        chaque cible signale son propre démarrage puis attend celui de l'autre — un
        timeout indique un enchaînement séquentiel plutôt qu'un vrai parallélisme
        (l'un ne peut démarrer qu'après le retour du premier)."""
        fb_started = threading.Event()
        kijiji_started = threading.Event()
        results = queue.Queue()

        def fb_target(scan_config, cities):
            fb_started.set()
            results.put(("fb", kijiji_started.wait(timeout=2)))

        def kijiji_target(scan_config, cities):
            kijiji_started.set()
            results.put(("kijiji", fb_started.wait(timeout=2)))

        self.bot._run_facebook_scan.side_effect = fb_target
        self.bot._run_kijiji_scan.side_effect = kijiji_target

        self.bot._run_sources_in_parallel({"kijiji_enabled": True}, self.cities)

        outcomes = dict(results.get_nowait() for _ in range(2))
        self.assertTrue(outcomes["fb"], "Le thread Facebook n'a jamais vu Kijiji démarrer — pas de vrai parallélisme.")
        self.assertTrue(outcomes["kijiji"], "Le thread Kijiji n'a jamais vu Facebook démarrer — pas de vrai parallélisme.")

    def test_exception_in_one_source_does_not_prevent_the_other(self):
        self.bot._run_facebook_scan.side_effect = Exception("boom Facebook")
        # _run_kijiji_scan (mock par défaut) réussit normalement.

        self.bot._run_sources_in_parallel({"kijiji_enabled": True}, self.cities)  # ne doit pas lever

        self.bot._run_kijiji_scan.assert_called_once()
        self.bot.logger.error.assert_called_once()


class TestScanSpecificUrl(unittest.TestCase):
    """scan_specific_url() ("Scanner une URL spécifique") doit dispatcher vers le bon
    scraper selon le domaine de l'URL — avant ce correctif (2026-07-27), `FacebookScraper`
    était utilisé sans condition, y compris pour une URL kijiji.ca : échec silencieux
    (mauvais site/sélecteurs), notification générique "Impossible de récupérer les
    informations..." mal étiquetée "URL Facebook" — signalé par l'utilisateur."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot.offline_mode = True
        self.bot._user_email = ''
        self.bot.handle_deal_found = MagicMock(return_value="processed")

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    @patch("backend.bot.FacebookScraper")
    def test_facebook_url_uses_facebook_scraper(self, mock_fb_cls, mock_kj_cls, _mock_notif):
        mock_fb = mock_fb_cls.return_value
        self.bot.scan_specific_url("https://www.facebook.com/marketplace/item/123456")

        mock_fb_cls.assert_called_once()
        mock_kj_cls.assert_not_called()
        mock_fb.scan_specific_url.assert_called_once()

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.FacebookScraper")
    def test_facebook_block_reported_to_user(self, mock_fb_cls, mock_notif):
        """2026-12-29 : la raison notée par le scraper arrive dans le courriel (plus « URL invalide ou bloquée »)."""
        mock_fb_cls.return_value.last_scan_url_failure = "blocked"
        self.bot.scan_specific_url("https://www.facebook.com/share/abc123/")
        self.assertEqual(mock_notif.notify_scan_url_finished.call_args.kwargs["outcome"], "blocked")

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    @patch("backend.bot.FacebookScraper")
    def test_kijiji_url_uses_kijiji_scraper(self, mock_fb_cls, mock_kj_cls, _mock_notif):
        mock_kj = mock_kj_cls.return_value
        self.bot.scan_specific_url("https://www.kijiji.ca/v-guitar/longueuil-rive-sud/guitare-electrique/1740804650")

        mock_kj_cls.assert_called_once()
        mock_fb_cls.assert_not_called()
        mock_kj.scan_specific_url.assert_called_once()

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    @patch("backend.bot.FacebookScraper")
    def test_kijiji_deal_id_is_prefixed_and_source_passed(self, _mock_fb_cls, mock_kj_cls, _mock_notif):
        mock_kj = mock_kj_cls.return_value

        def fake_scan(url, on_deal_found):
            on_deal_found({"id": "1740804650", "title": "Guitare électrique"})
        mock_kj.scan_specific_url.side_effect = fake_scan

        self.bot.scan_specific_url("https://www.kijiji.ca/v-guitar/longueuil-rive-sud/guitare-electrique/1740804650")

        (listing_data,), kwargs = self.bot.handle_deal_found.call_args
        self.assertEqual(listing_data["id"], "kijiji_1740804650")
        self.assertEqual(kwargs["source"], "Kijiji")
        self.assertTrue(kwargs["is_manual_scan"])

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    @patch("backend.bot.FacebookScraper")
    def test_notification_labeled_with_correct_source(self, _mock_fb_cls, mock_kj_cls, mock_notif):
        self.bot.scan_specific_url("https://www.kijiji.ca/v-guitar/longueuil-rive-sud/guitare-electrique/1740804650")

        _, kwargs = mock_notif.notify_scan_url_finished.call_args
        self.assertEqual(kwargs["source"], "Kijiji")

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    def test_kijiji_manual_scan_keeps_raw_location_when_outside_city_list(self, mock_kj_cls, _mock_notif):
        """Une annonce de Laval scannée par URL ne doit pas être rattachée à une ville lointaine."""
        mock_kj = mock_kj_cls.return_value

        def fake_scan(url, on_deal_found):
            on_deal_found({"id": "1700000001", "title": "Guitare", "latitude": 45.61, "longitude": -73.75, "location": "Laval, QC"})
        mock_kj.scan_specific_url.side_effect = fake_scan

        self.bot.offline_mode = False
        self.bot.set_status = MagicMock()
        self.bot.repo = MagicMock()
        self.bot.repo.get_cities.return_value = [{"name": "Sherbrooke", "latitude": 45.4042, "longitude": -71.8929}]

        self.bot.scan_specific_url("https://www.kijiji.ca/v-guitar/laval/guitare/1700000001")

        (listing_data,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(listing_data["location"], "Laval, QC")

    @patch("backend.bot.NotificationService")
    @patch("backend.bot.KijijiScraper")
    def test_kijiji_manual_scan_corrects_location_via_gps(self, mock_kj_cls, _mock_notif):
        """Régression : le scan manuel Kijiji ne corrigeait pas `location` (imprécis par
        nature, ex: "Longueuil / South Shore") via GPS, contrairement au scan automatique
        (`_run_kijiji_scan`) — signalé par l'utilisateur (empêchait la dédup
        cross-plateforme de repli par nom de ville de fonctionner)."""
        mock_kj = mock_kj_cls.return_value

        def fake_scan(url, on_deal_found):
            on_deal_found({"id": "1740804650", "title": "Guitare", "latitude": 45.58, "longitude": -73.32, "location": "Longueuil / South Shore"})
        mock_kj.scan_specific_url.side_effect = fake_scan

        self.bot.offline_mode = False
        self.bot.set_status = MagicMock()
        self.bot.repo = MagicMock()
        self.bot.repo.get_cities.return_value = [
            {"name": "Sainte-Julie", "latitude": 45.5906, "longitude": -73.3306},
            {"name": "Longueuil", "latitude": 45.5369, "longitude": -73.5105},
        ]

        self.bot.scan_specific_url("https://www.kijiji.ca/v-guitar/longueuil-rive-sud/guitare-electrique/1740804650")

        (listing_data,), _ = self.bot.handle_deal_found.call_args
        self.assertEqual(listing_data["location"], "Sainte-Julie")


class TestFindCrossPlatformDuplicate(unittest.TestCase):
    """`_find_cross_platform_duplicate()` repère une même annonce postée sur Facebook et
    Kijiji avant de payer le pipeline IA une seconde fois. Localisation comparée par
    distance GPS (précise même quand `location.name` Kijiji ne l'est pas), avec repli sur
    le nom de ville normalisé si les coordonnées manquent d'un côté — voir sa docstring
    pour le contexte complet (2026-07-27, signalé par l'utilisateur : faux négatif d'abord,
    puis risque de faux positif sur titre générique identifié avant d'implémenter)."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot.offline_mode = False
        self.bot.repo = MagicMock()

    def _set_index(self, entries):
        self.bot.repo.get_deals_index_snapshot.return_value = entries

    def test_returns_none_when_offline(self):
        self.bot.offline_mode = True
        self._set_index({"123": {"p": 200, "title": "Guitare"}})
        result = self.bot._find_cross_platform_duplicate({"price": 200, "title": "Guitare"}, "Kijiji")
        self.assertIsNone(result)

    def test_matches_via_gps_distance_when_both_have_coordinates(self):
        """Même prix/titre, coordonnées à quelques centaines de mètres (jitter de
        géocodage) : doublon détecté même si les noms de ville diffèrent (l'annonce
        Kijiji "Longueuil / South Shore" vs Facebook "Sainte-Julie", cas réel signalé)."""
        self._set_index({
            "999": {"p": 220, "title": "Guitare électrique", "l": "sainte-julie", "la": 45.5906, "lo": -73.3306},
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 220, "title": "Guitare électrique", "location": "Longueuil / South Shore",
             "latitude": 45.58, "longitude": -73.32},
            "Kijiji",
        )
        self.assertEqual(result, "999")

    def test_no_match_via_gps_when_too_far_even_with_generic_title(self):
        """Régression clé (signalé par l'utilisateur) : même prix et titre générique
        identique ("guitare électrique") ne doit PAS suffire si les coordonnées GPS des
        deux côtés montrent des villes clairement différentes — sans ce garde-fou, deux
        guitares différentes à Montréal et Québec seraient à tort fusionnées."""
        self._set_index({
            "999": {"p": 200, "title": "Guitare électrique", "la": 46.8139, "lo": -71.2080},  # Québec
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 200, "title": "Guitare électrique", "latitude": 45.5017, "longitude": -73.5673},  # Montréal
            "Kijiji",
        )
        self.assertIsNone(result)

    def test_falls_back_to_location_name_when_coordinates_missing(self):
        """Coordonnées absentes d'un côté : repli sur la comparaison par nom de ville
        (comportement historique, préservé pour ne pas perdre tout filtre géographique)."""
        self._set_index({
            "999": {"p": 200, "title": "Guitare électrique", "l": "sainte-julie"},  # pas de la/lo
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 200, "title": "Guitare électrique", "location": "Sainte-Julie"},  # pas de latitude/longitude
            "Kijiji",
        )
        self.assertEqual(result, "999")

    def test_no_match_via_location_fallback_when_cities_differ(self):
        self._set_index({
            "999": {"p": 200, "title": "Guitare électrique", "l": "quebec"},
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 200, "title": "Guitare électrique", "location": "Montreal"},
            "Kijiji",
        )
        self.assertIsNone(result)

    def test_same_source_entries_are_skipped(self):
        """Un doublon même-source (même préfixe `kijiji_` ou son absence) est déjà géré
        par ID exact (`should_skip_deal`) — ne doit jamais matcher ici."""
        self._set_index({
            "kijiji_999": {"p": 200, "title": "Guitare électrique", "la": 45.58, "lo": -73.32},
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 200, "title": "Guitare électrique", "latitude": 45.58, "longitude": -73.32},
            "Kijiji",  # même source que "kijiji_999"
        )
        self.assertIsNone(result)

    def test_returns_none_when_price_or_title_missing(self):
        self._set_index({"999": {"p": 200, "title": "Guitare électrique"}})
        self.assertIsNone(self.bot._find_cross_platform_duplicate({"price": 0, "title": "Guitare électrique"}, "Kijiji"))
        self.assertIsNone(self.bot._find_cross_platform_duplicate({"price": 200, "title": ""}, "Kijiji"))

    def test_ignores_non_numeric_coordinates(self):
        """Régression : une coordonnée non numérique (chaîne, `None`) ne doit pas être
        traitée comme "0,0" par calculate_distance() — même piège que
        nearest_configured_city(), voir `_is_number()`."""
        self._set_index({
            "999": {"p": 200, "title": "Guitare électrique", "l": "sainte-julie", "la": "invalide", "lo": -73.3306},
        })
        result = self.bot._find_cross_platform_duplicate(
            {"price": 200, "title": "Guitare électrique", "location": "Sainte-Julie",
             "latitude": 45.5906, "longitude": -73.3306},
            "Kijiji",
        )
        # Repli sur le nom de ville (coordonnées invalides côté candidat) plutôt que de
        # planter ou de considérer "invalide" comme une coordonnée valide.
        self.assertEqual(result, "999")


def _make_handle_deal_found_bot(analyzer_verdict):
    """Instance minimale pour tester `handle_deal_found` (pas mocké ici, contrairement à
    `_make_bot()` ci-dessus) sur une annonce NEUVE (pas de doublon, pas de marqueur de
    vente, dans le budget) dont l'analyse retourne `analyzer_verdict`."""
    bot = GuitarHunterBot.__new__(GuitarHunterBot)
    bot.logger = MagicMock()
    bot._user_id = "test_user_id"
    bot._user_email = "user@example.com"
    bot._local = threading.local()
    bot.offline_mode = False
    bot.repo = MagicMock()
    bot.repo.get_deals_index_snapshot.return_value = {}
    bot.repo.get_deal_by_id.return_value = None  # annonce neuve
    bot.repo.upload_images_to_storage.return_value = ([], [])
    bot.config_manager = MagicMock()
    bot.config_manager.current_config_snapshot = {"scanConfig": {"max_price": 0}, "exclusionKeywords": []}
    bot.analyzer = MagicMock()
    bot.analyzer.analyze_deal.return_value = analyzer_verdict
    return bot


def _new_listing():
    return {
        "id": "deal_1", "title": "Guitare Fender Stratocaster", "description": "Bon état",
        "price": 300, "imageUrl": "https://example.com/photo.jpg",
        "location": "Longueuil", "latitude": 45.53, "longitude": -73.51,
    }


@patch("backend.bot.NotificationService")
class TestHandleDealFoundGatekeeperSkip(unittest.TestCase):
    """Régression Portier T1 (2026-09-24) : un échec du Portier ne doit plus fail-open vers
    l'Analyste — l'annonce doit être sautée sans écriture ni notification, pour être
    retentée au prochain cycle de scan (voir _NEVER_MARK_PROCESSED_OUTCOMES)."""

    def test_gatekeeper_failed_skip_writes_nothing_and_returns_dedicated_outcome(self, mock_notification_service):
        bot = _make_handle_deal_found_bot({"verdict": "GATEKEEPER_FAILED_SKIP", "reasoning": "Portier en échec."})
        outcome = bot.handle_deal_found(_new_listing(), source="Facebook")

        self.assertEqual(outcome, "gatekeeper_failed")
        self.assertIn("gatekeeper_failed", bot._NEVER_MARK_PROCESSED_OUTCOMES)
        bot.repo.create_new_deal.assert_not_called()
        bot.repo.update_deal_data_and_analysis.assert_not_called()

    def test_gatekeeper_failed_skip_does_not_notify_user(self, mock_notification_service):
        bot = _make_handle_deal_found_bot({"verdict": "GATEKEEPER_FAILED_SKIP", "reasoning": "Portier en échec."})
        bot.handle_deal_found(_new_listing(), source="Facebook")

        mock_notification_service.notify_deal.assert_not_called()

    def test_normal_verdict_still_processed_and_stored(self, mock_notification_service):
        """Garde-fou anti-régression : un verdict normal (Portier opérationnel) doit
        toujours être stocké et notifié comme avant ce changement."""
        bot = _make_handle_deal_found_bot({"verdict": "BAD_DEAL", "reasoning": "Prix trop élevé."})
        outcome = bot.handle_deal_found(_new_listing(), source="Facebook")

        self.assertEqual(outcome, "processed")
        bot.repo.create_new_deal.assert_called_once()
        mock_notification_service.notify_deal.assert_called_once()


@patch("backend.bot.NotificationService")
class TestHandleDealFoundAnalystFailure(unittest.TestCase):
    """Revue R-4-2 : un échec de l'Analyste (T2) n'est ni stocké ni notifié comme analyse ; pour une mise à
    jour de prix, le nouveau prix est conservé."""
    ERROR = {"verdict": "GOOD_DEAL", "reasoning": "Erreur Tier 2", "model_used": "a -> b (Error)"}

    def test_nouvelle_annonce_ni_stockee_ni_notifiee(self, ns):
        bot = _make_handle_deal_found_bot(dict(self.ERROR))
        outcome = bot.handle_deal_found(_new_listing(), source="Facebook")
        self.assertEqual(outcome, "analysis_failed")
        self.assertIn("analysis_failed", bot._NEVER_MARK_PROCESSED_OUTCOMES)
        bot.repo.create_new_deal.assert_not_called()
        bot.repo.update_deal_data_and_analysis.assert_not_called()
        ns.notify_deal.assert_not_called()

    def test_mise_a_jour_de_prix_gardee_sans_toucher_a_l_analyse(self, ns):
        bot = _make_handle_deal_found_bot(dict(self.ERROR))
        bot.repo.get_deal_by_id.return_value = {"id": "deal_1", "price": 400, "status": "analyzed", "verdict": "GOOD_DEAL"}
        bot.repo.get_deals_index_snapshot.return_value = {"deal_1": {"price": 400, "status": "analyzed"}}
        outcome = bot.handle_deal_found(_new_listing(), source="Facebook")
        self.assertEqual(outcome, "analysis_failed")
        bot.repo.create_new_deal.assert_not_called()
        ns.notify_deal.assert_not_called()
        if bot.repo.update_deal_data_and_analysis.called:  # prix mis à jour, analyse laissée telle quelle (None)
            self.assertIsNone(bot.repo.update_deal_data_and_analysis.call_args.args[2])


@patch("backend.bot.NotificationService")
class TestScanSpecificUrlRefusal(unittest.TestCase):
    """Revue R-6-1 : une adresse hors Facebook/Kijiji n'est jamais visitée, et l'utilisateur en est informé."""

    def test_adresse_refusee_notifiee_sans_navigation(self, ns):
        bot = _make_bot()
        bot.offline_mode = False
        bot.set_status = MagicMock()
        bot._user_email = ""
        bot._browser_semaphore = MagicMock()
        bot.scan_specific_url("https://l.facebook.com/l.php?u=http://127.0.0.1:8000/")
        ns.notify_scan_url_finished.assert_called_once()
        self.assertEqual(ns.notify_scan_url_finished.call_args.kwargs["outcome"], "url_refused")
        bot._browser_semaphore.acquire.assert_not_called()
        bot.set_status.assert_not_called()


@patch("backend.bot.time.sleep")
@patch("backend.bot.FacebookScraper")
class TestFacebookScanUsesRealFacebookId(unittest.TestCase):
    """Le scan Facebook doit chercher avec `fb_location_id` (ID corrigé) quand il est renseigné, sinon
    avec `cities.id` (convention historique) — sinon corriger la base ne changerait rien au scan."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot._record_scrape_health = MagicMock()
        self.scan_config = {"max_ads": 5, "search_query": "guitar", "distance": 0}
        self.empty = {"deals": [], "anti_bot_blocked": False, "rejected_out_of_list": 0, "total_cards_seen": 0,
                      "dropped_no_location": 0, "dropped_no_price": 0, "error": None}

    def _run(self, city, mock_scraper_cls):
        scraper = mock_scraper_cls.return_value
        scraper.scan_marketplace.return_value = self.empty
        self.bot._run_facebook_scan(self.scan_config, [city])
        return scraper

    def test_uses_fb_location_id_when_present(self, mock_scraper_cls, _sleep):
        city = {"id": "110035235685771", "fbLocationId": "103111009728836", "name": "Bromont", "latitude": 45.3, "longitude": -72.6}
        scraper = self._run(city, mock_scraper_cls)
        self.assertEqual(scraper.city_mapping, {"bromont": "103111009728836"})

    def test_falls_back_to_catalog_id(self, mock_scraper_cls, _sleep):
        city = {"id": "103111009728836", "fbLocationId": None, "name": "Bromont", "latitude": 45.3, "longitude": -72.6}
        scraper = self._run(city, mock_scraper_cls)
        self.assertEqual(scraper.city_mapping, {"bromont": "103111009728836"})

    def test_health_record_keeps_the_catalog_id_as_key(self, mock_scraper_cls, _sleep):
        city = {"id": "110035235685771", "fbLocationId": "103111009728836", "name": "Bromont", "latitude": 45.3, "longitude": -72.6}
        self._run(city, mock_scraper_cls)
        args, _ = self.bot._record_scrape_health.call_args
        self.assertEqual(args[1]["id"], "110035235685771")  # clé stable de la ville dans scrape_runs

    def _allow_flags(self, mock_scraper_cls, runs, **overrides):
        city = {"id": "103111009728836", "fbLocationId": None, "name": "Bromont", "latitude": 45.3, "longitude": -72.6}
        scraper = mock_scraper_cls.return_value
        scraper.scan_marketplace.return_value = {**self.empty, **overrides}
        flags = []
        for _ in range(runs):
            self.bot._run_facebook_scan(self.scan_config, [city])
            flags.append(scraper.scan_marketplace.call_args.kwargs["allow_catchup"])
        return flags

    def test_first_scan_is_a_full_pass_then_catchup_with_a_periodic_full_pass(self, mock_scraper_cls, _sleep):
        n = self.bot.FACEBOOK_FULL_PASS_EVERY
        flags = self._allow_flags(mock_scraper_cls, n + 2)
        self.assertEqual(flags, [False] + [True] * (n - 1) + [False, True])

    def test_failed_or_blocked_scans_do_not_count_as_complete(self, mock_scraper_cls, _sleep):
        self.assertEqual(self._allow_flags(mock_scraper_cls, 3, error="boom"), [False, False, False])
        self.assertEqual(self._allow_flags(mock_scraper_cls, 2, error=None, anti_bot_blocked=True), [False, False])

    def test_changed_search_restarts_with_a_full_pass(self, mock_scraper_cls, _sleep):
        self.assertEqual(self._allow_flags(mock_scraper_cls, 2), [False, True])
        self.scan_config = {**self.scan_config, "max_price": 999}
        self.assertEqual(self._allow_flags(mock_scraper_cls, 1), [False])

    def test_scraper_gets_the_configured_catchup_run(self, mock_scraper_cls, _sleep):
        self._allow_flags(mock_scraper_cls, 1)
        config = mock_scraper_cls.call_args.kwargs["config"]
        self.assertEqual(config.catchup_known_run, self.bot.FACEBOOK_CATCHUP_KNOWN_RUN)


class TestRecordScrapeHealth(unittest.TestCase):
    """Suivi de santé des scrapers (backend/scrape_health.py) : enregistrement par scan de ville,
    alerte à seuil avec délai minimal, et — surtout — jamais d'exception vers le scan."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot._user_email = "a@b.c"
        self.bot.repo = MagicMock()
        self.bot.repo.record_scrape_run.return_value = 42
        self.bot.repo.was_scrape_alerted_recently.return_value = False
        self.bot.repo.last_ok_scrape_run.return_value = "2026-10-20 12:00 UTC"
        self.city = {"id": 110035235685771, "name": "Bromont"}

    def _record(self, outcome="ok", detail=""):
        self.bot._record_scrape_health("facebook", self.city, "guitar", outcome, detail, cards_seen=82, out_of_list=82, kept=0)

    @patch("backend.bot.NotificationService")
    def test_healthy_scan_is_recorded_without_alert(self, mock_notif):
        self.bot.repo.recent_scrape_outcomes.return_value = ["ok", "ok"]
        self._record()
        args, kwargs = self.bot.repo.record_scrape_run.call_args
        self.assertEqual(args[:5], ("facebook", "110035235685771", "Bromont", "guitar", "ok"))
        self.assertEqual((kwargs["cards_seen"], kwargs["out_of_list"], kwargs["kept"]), (82, 82, 0))
        mock_notif.notify_scrape_health.assert_not_called()

    @patch("backend.bot.NotificationService")
    def test_three_consecutive_failures_alert_once_and_mark_the_run(self, mock_notif):
        self.bot.repo.recent_scrape_outcomes.return_value = ["geo_mismatch"] * 3
        self._record("geo_mismatch", "82/82 cartes hors liste de villes")
        mock_notif.notify_scrape_health.assert_called_once()
        args, kwargs = mock_notif.notify_scrape_health.call_args
        self.assertEqual(args[:5], ("facebook", "Bromont", "geo_mismatch", 3, "2026-10-20 12:00 UTC"))
        self.assertIn("Bromont", args[5])  # piste de réparation nominative
        self.assertEqual(kwargs["user_email"], "a@b.c")
        self.bot.repo.mark_scrape_run_alerted.assert_called_once_with(42)

    @patch("backend.bot.NotificationService")
    def test_successful_scan_does_not_alert_on_older_failures(self, mock_notif):
        # Premier scan réussi après un correctif : les échecs d'avant restent dans la fenêtre, pas d'alerte.
        self.bot.repo.recent_scrape_outcomes.return_value = ["ok"] + ["geo_mismatch"] * 7 + ["ok"] * 2
        self._record("ok")
        mock_notif.notify_scrape_health.assert_not_called()
        self.bot.repo.mark_scrape_run_alerted.assert_not_called()

    @patch("backend.bot.NotificationService")
    def test_cooldown_suppresses_repeated_alert(self, mock_notif):
        self.bot.repo.recent_scrape_outcomes.return_value = ["geo_mismatch"] * 5
        self.bot.repo.was_scrape_alerted_recently.return_value = True
        self._record("geo_mismatch")
        mock_notif.notify_scrape_health.assert_not_called()
        self.bot.repo.mark_scrape_run_alerted.assert_not_called()

    @patch("backend.bot.NotificationService")
    def test_repository_failure_never_propagates(self, mock_notif):
        self.bot.repo.record_scrape_run.side_effect = RuntimeError("db down")
        self._record("error", "boom")  # ne doit pas lever
        mock_notif.notify_scrape_health.assert_not_called()

    @patch("backend.bot.NotificationService")
    def test_notification_failure_never_propagates(self, mock_notif):
        self.bot.repo.recent_scrape_outcomes.return_value = ["error"] * 3
        mock_notif.notify_scrape_health.side_effect = RuntimeError("smtp down")
        self._record("error", "boom")  # ne doit pas lever

    def test_offline_mode_records_nothing(self):
        self.bot.offline_mode = True
        self._record()
        self.bot.repo.record_scrape_run.assert_not_called()


@patch("backend.bot.time.sleep")
class TestScrapeHealthWiringKijiji(unittest.TestCase):
    """`_run_kijiji_scan` enregistre un résultat par ville scannée."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot._record_scrape_health = MagicMock()
        self.scan_config = {"max_ads": 5, "search_query": "guitar", "distance": 0}

    @patch("backend.bot.KijijiScraper")
    def test_ok_scan_is_recorded_with_cards_seen(self, mock_scraper_cls, _sleep):
        scraper = mock_scraper_cls.return_value
        scraper.scan_city.return_value = []
        scraper.last_scan = {"blocked": False, "error": None, "cards_seen": 12}
        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])
        args, kwargs = self.bot._record_scrape_health.call_args
        self.assertEqual(args[0], "kijiji")
        self.assertEqual(args[3], "ok")
        self.assertEqual(kwargs["cards_seen"], 12)

    @patch("backend.bot.KijijiScraper")
    def test_blocked_scan_is_recorded_as_blocked(self, mock_scraper_cls, _sleep):
        scraper = mock_scraper_cls.return_value
        scraper.scan_city.return_value = []
        scraper.last_scan = {"blocked": True, "error": None, "cards_seen": 0}
        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])
        self.assertEqual(self.bot._record_scrape_health.call_args.args[3], "blocked")

    @patch("backend.bot.KijijiScraper")
    def test_exception_is_recorded_as_error_and_scan_continues(self, mock_scraper_cls, _sleep):
        scraper = mock_scraper_cls.return_value
        scraper.scan_city.side_effect = RuntimeError("boom")
        self.bot._run_kijiji_scan(self.scan_config, [LONGUEUIL])
        self.assertEqual(self.bot._record_scrape_health.call_args.args[3], "error")


class TestCheckListingsAvailability(unittest.TestCase):
    """Revue R-3-2 : un blocage anti-bot (login/captcha) ne doit jamais marquer une annonce vendue,
    et le nettoyage s'arrête après trois blocages d'affilée."""

    def setUp(self):
        self.bot = _make_bot()
        self.bot.repo = MagicMock()
        self.bot._is_stop_requested = MagicMock(return_value=False)
        self.listings = [{"id": str(i), "url": f"https://x/{i}"} for i in range(6)]

    @patch("backend.bot.time.sleep")
    def test_annonce_indisponible_marquee_vendue(self, _sleep):
        scraper = MagicMock(last_check_blocked=False)
        scraper.check_listing_availability.side_effect = [False, True]
        n = self.bot._check_listings_availability(scraper, self.listings[:2])
        self.assertEqual(n, 1)
        self.bot.repo.mark_deal_as_sold.assert_called_once()

    @patch("backend.bot.time.sleep")
    def test_facebook_un_seul_blocage_arrete_et_pages_espacees(self, sleep):
        FACEBOOK_GATE.__init__()
        self.addCleanup(FACEBOOK_GATE.__init__)
        scraper = _FakeAvailabilityScraper([(True, False, True, False), (True, False, False, True), (True, False, True, False)])
        self.assertEqual(self.bot._check_listings_availability(scraper, self.listings[:3], facebook=True), 0)
        self.assertEqual(len(scraper._results), 1)                       # la 3e fiche n'est jamais ouverte
        self.assertEqual(sleep.call_args_list[0].args[0], CLEANUP_INTERVAL_S)
        self.assertTrue(FACEBOOK_GATE.acquire(timeout=0))                # le tour est rendu même après un blocage
        self.assertEqual(FACEBOOK_GATE.pick_for_cleanup(self.listings[:2]), [])

    @patch("backend.bot.time.sleep")
    def test_facebook_nettoyage_s_arrete_si_un_scan_vient_d_etre_bloque(self, _sleep):
        FACEBOOK_GATE.__init__()
        self.addCleanup(FACEBOOK_GATE.__init__)
        FACEBOOK_GATE.report_block("recherche", MagicMock())
        scraper = _FakeAvailabilityScraper([(True, False, True, False)])
        self.bot._check_listings_availability(scraper, self.listings[:1], facebook=True)
        self.assertEqual(len(scraper._results), 1)

    @patch("backend.bot.time.sleep")
    def test_blocages_repetes_arretent_le_nettoyage_sans_rien_marquer(self, _sleep):
        scraper = MagicMock(last_check_blocked=True)
        scraper.check_listing_availability.return_value = True
        n = self.bot._check_listings_availability(scraper, self.listings)
        self.assertEqual(n, 0)
        self.assertEqual(scraper.check_listing_availability.call_count, 3)
        self.bot.repo.mark_deal_as_sold.assert_not_called()


class TestFacebookScanPause(unittest.TestCase):
    """2026-12-29 : après un blocage, un scan automatique n'ouvre rien ; sinon il rend toujours son tour."""

    def _scan(self, result=None):
        bot = _make_bot()
        bot.repo, bot._record_scrape_health = MagicMock(), MagicMock()
        bot._is_stop_requested = MagicMock(return_value=False)
        bot._dispatch_analysis_batch, bot._purge_scrape_runs_safely = MagicMock(), MagicMock()
        bot._fb_scans_done, bot.stop_event, bot.scan_stop_event = {}, None, None
        bot._build_city_display_names = MagicMock(return_value={})
        cities = [{"id": "1", "name": "Granby", "latitude": 45.4, "longitude": -72.7},
                  {"id": "2", "name": "Paris", "latitude": 48.8, "longitude": 2.3}]
        with patch("backend.bot.FacebookScraper") as scraper_cls, patch("backend.bot.time.sleep"):
            scraper_cls.return_value.scan_marketplace.side_effect = result
            bot._run_facebook_scan({"distance": 10}, cities)
        return scraper_cls

    def setUp(self):
        FACEBOOK_GATE.__init__()
        self.addCleanup(FACEBOOK_GATE.__init__)

    def test_en_pause_aucune_session(self):
        FACEBOOK_GATE.report_block("nettoyage", MagicMock())
        self._scan().assert_not_called()
        self.assertTrue(FACEBOOK_GATE.acquire(timeout=0))

    def test_blocage_sur_une_ville_les_autres_attendent(self):
        def blocked(*_a, **_k):
            FACEBOOK_GATE.report_block("recherche", MagicMock())
            return {"deals": [], "error": None, "anti_bot_blocked": True, "rejected_out_of_list": 0, "total_cards_seen": 0,
                    "dropped_no_location": 0, "dropped_no_price": 0}
        self.assertEqual(self._scan(blocked).call_count, 1)
        self.assertTrue(FACEBOOK_GATE.acquire(timeout=0))


class _FakeAvailabilityScraper:
    """Rejoue une suite de résultats (available, suspect, loaded, blocked) sans navigateur."""
    def __init__(self, results):
        self._results = list(results)
        self.last_check_suspect = self.last_check_loaded = self.last_check_blocked = False

    def check_listing_availability(self, _url):
        available, self.last_check_suspect, self.last_check_loaded, self.last_check_blocked = self._results.pop(0)
        return available

    def close_session(self):
        pass


class TestCleanupSuspectsDecision(unittest.TestCase):
    """Annonces « supprimées » (redirection vers l'accueil) : marquées en fin de passe seulement si
    au moins autant de fiches se sont chargées normalement que de suspects (2026-12-07)."""
    LOADED = (True, False, True, False)
    SUSPECT = (True, True, False, False)
    BLOCKED = (True, False, False, True)

    def setUp(self):
        self.bot = _make_bot()
        self.bot.repo = MagicMock()
        self.bot._is_stop_requested = MagicMock(return_value=False)

    def _run(self, results):
        listings = [{"id": f"d{i}", "url": f"https://x/{i}"} for i in range(len(results))]
        with patch("backend.bot.time.sleep"):
            return self.bot._check_listings_availability(_FakeAvailabilityScraper(results), listings)

    def test_tout_redirige_rien_marque(self):
        self.assertEqual(self._run([self.SUSPECT] * 4), 0)
        self.bot.repo.mark_deal_as_sold.assert_not_called()

    def test_assez_de_fiches_chargees_marque_les_suspects(self):
        self.assertEqual(self._run([self.SUSPECT, self.LOADED, self.LOADED]), 1)
        self.bot.repo.mark_deal_as_sold.assert_called_once()
        self.assertEqual(self.bot.repo.mark_deal_as_sold.call_args.args[0], "d0")

    def test_moins_de_fiches_chargees_que_de_suspects_rien_marque(self):
        self.assertEqual(self._run([self.SUSPECT, self.SUSPECT, self.LOADED]), 0)
        self.bot.repo.mark_deal_as_sold.assert_not_called()

    def test_coupe_circuit_des_blocages_rien_marque(self):
        self.assertEqual(self._run([self.LOADED, self.LOADED, self.SUSPECT, self.BLOCKED, self.BLOCKED, self.BLOCKED]), 0)
        self.bot.repo.mark_deal_as_sold.assert_not_called()

    def test_suspects_d_affilee_ne_declenchent_pas_le_coupe_circuit(self):
        results = [self.SUSPECT] * 3 + [self.LOADED] * 3
        self.assertEqual(self._run(results), 3)
        self.assertEqual(self.bot.repo.mark_deal_as_sold.call_count, 3)

class TestRetryQueueRevue(unittest.TestCase):
    """Revue R-4-1 / R-4-2 : la file de ré-analyse utilise les photos stockées et n'écrase pas
    l'ancienne analyse par un résultat d'erreur."""

    def _bot_with_doc(self, analysis):
        bot = _make_bot()
        bot.offline_mode = False
        bot.set_status = MagicMock()
        bot._is_stop_requested = MagicMock(return_value=False)
        bot._check_exclusion = MagicMock(return_value=None)
        bot.config_manager = MagicMock()
        bot._user_email = ''
        doc = MagicMock(id="42")
        doc.to_dict.return_value = {
            "title": "Strat", "imageUrls": ["https://fb/expire.jpg"],
            "storageImageUrls": ["https://storage/ok.jpg"],
        }
        bot.repo = MagicMock()
        bot.repo.get_retry_queue_listings.return_value = [doc]
        bot.analyzer = MagicMock()
        bot.analyzer.analyze_deal.return_value = analysis
        return bot

    def test_urls_stockees_preferees(self):
        bot = self._bot_with_doc({"verdict": "GOOD_DEAL", "model_used": "a -> b"})
        bot.process_retry_queue()
        listing = bot.analyzer.analyze_deal.call_args.args[0]
        self.assertEqual(listing["imageUrls"], ["https://storage/ok.jpg"])
        bot.repo.update_deal_analysis.assert_called_once()

    def test_analyse_en_erreur_non_enregistree(self):
        bot = self._bot_with_doc({"verdict": "PEPITE", "reasoning": "Erreur Tier 2", "model_used": "a -> b (Error)"})
        bot.process_retry_queue()
        bot.repo.update_deal_analysis.assert_not_called()
        # Statut inchangé : l'annonce reste en file (`retry_analysis`), pas de bascule en `analysis_failed`.
        bot.repo.update_deal_status.assert_not_called()

    def test_is_analysis_error(self):
        self.assertTrue(GuitarHunterBot._is_analysis_error({"model_used": "x (Error)"}))
        self.assertFalse(GuitarHunterBot._is_analysis_error({"model_used": "x"}))
        self.assertFalse(GuitarHunterBot._is_analysis_error(None))



class TestManualAnalysisErrorGuard(unittest.TestCase):
    """Revue pipeline #2 : une analyse manuelle ou une repromotion en échec n'écrase pas l'analyse existante."""
    ERROR = {"verdict": "ERROR", "reasoning": "clé absente", "model_used": "gemini (Error)"}

    def test_analyze_single_deal_conserve_l_analyse(self):
        bot = _make_bot()
        bot.offline_mode = False
        bot._user_email = None
        bot.repo = MagicMock()
        bot.repo.get_deal_by_id.return_value = {"title": "Strat", "price": 500}
        bot.config_manager = MagicMock()
        bot.analyzer = MagicMock()
        bot.analyzer.analyze_deal.return_value = dict(self.ERROR)
        bot.analyze_single_deal({"dealId": "d1"})
        bot.repo.update_deal_analysis.assert_not_called()
        bot.repo.update_deal_status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
