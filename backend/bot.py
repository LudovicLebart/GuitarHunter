import time
import re
import unicodedata
import threading
from math import ceil
import random
import logging
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
import firebase_admin.auth as fb_auth

from config import (
    DEFAULT_TAXONOMY,
    APP_ID_TARGET, USER_ID_TARGET,
    DEFAULT_EXCLUSION_KEYWORDS, DEFAULT_MAIN_PROMPT,
    DEFAULT_GATEKEEPER_INSTRUCTION, DEFAULT_ANALYST_INSTRUCTION, DEFAULT_EXPERT_CONTEXT,
    GEMINI_MODELS, IMAGE_RETENTION_REJECTED_DAYS, KIJIJI_GUITARS_CATEGORY_ID, HA_NODE_ID
)
from urllib.parse import urlparse
from backend.url_guard import is_listing_url
from backend.analyzer import DealAnalyzer
from backend.cities import normalize_city_key, format_city_label, pick_best_label, extract_region
from backend.sold_markers import find_sold_marker
from backend.scraping import FacebookScraper, ListingParser
from backend.scraping.city_finder import CityFinder
from backend.scraping.city_verification import trusted_gazetteer
from backend.scraping.utils import calculate_distance, city_name_variants
from backend.scraping.geo_clustering import compute_anchor_clusters
from backend.scraping.zone import bucket_city, is_outside_canada, nearest_listed_city
from backend.pricing import normalize_price
from backend.scraping.catchup import catchup_allowed
from backend.scraping.config import ScraperConfig
from backend.scraping.kijiji import KijijiScraper, nearest_configured_city
from backend.scraping.kijiji.locations import DEFAULT_SEARCH_RADIUS_KM
from backend.pg_repository import PostgresRepository
from backend.deal_mapping import GATEKEEPER_FIELD_TO_COLUMN
from backend.services import ConfigManager
from backend.notifications import NotificationService
from backend import scrape_health
from backend.facebook_gate import CLEANUP_INTERVAL_S, FACEBOOK_GATE, TURN_TIMEOUT_S
from backend.taxonomy import matches_active_search_family, routing_classification

_CLEANUP_TURN = threading.Lock()     # un seul compte à la fois vérifie ses annonces en vente (voir _perform_cleanup)


class GuitarHunterBot:
    # Seuil de similarité (Jaccard sur les tokens du titre) au-delà duquel une annonce
    # de même prix venant d'une AUTRE source (Facebook vs Kijiji, distinguées via le
    # préfixe `kijiji_` de l'ID) est considérée comme le même objet déjà analysé.
    CROSS_PLATFORM_TITLE_SIMILARITY_THRESHOLD = 0.6
    # Distance GPS max (km) entre deux annonces de même prix/titre pour les considérer
    # comme le même objet — voir _find_cross_platform_duplicate().
    CROSS_PLATFORM_MAX_DISTANCE_KM = 5

    # Rayon (km) utilisé pour regrouper les villes configurées en points d'ancrage, au
    # lieu d'une recherche séparée par ville — voir docs/management/JOURNAL.md
    # (2026-08-24/25) et `backend/scraping/geo_clustering.py`.
    # Facebook applique déjà un rayon implicite non documenté autour de la ville
    # recherchée : 80km est une valeur EMPIRIQUE (99.7% de couverture validée sur les
    # annonces déjà indexées), pas une garantie du site. Voir les logs "📏 Rayon observé"
    # (émis à chaque scan de ville, ci-dessous) pour son suivi dans le temps — à
    # recalibrer si un jour ils révèlent une sous-estimation.
    FACEBOOK_ANCHOR_RADIUS_KM = 80
    # Kijiji, à l'inverse, reçoit un rayon EXPLICITE et réellement respecté par le site
    # (`scan_city(..., radius_km=...)`) — cette valeur ne borne que la taille des
    # clusters (quelles villes voyagent ensemble), jamais le rayon réellement envoyé à
    # Kijiji : voir `_run_kijiji_scan()`, qui utilise `AnchorCluster.max_member_distance_km()`
    # (le strict nécessaire pour ce cluster précis) plutôt que cette constante elle-même.
    KIJIJI_ANCHOR_CLUSTERING_RADIUS_KM = 80

    # Chantier H (porté depuis dev le 2026-09-22) : nombre de workers du pool qui analyse les
    # annonces d'un même lot en parallèle (voir _dispatch_analysis_batch) — motivé par l'ajout
    # d'un appel d'observation Qwen (Portier) nettement plus lent que Gemini (~22s contre ~5s),
    # sans parallélisation cet appel ralentirait directement la cadence de scan. Valeur prudente,
    # à recalibrer selon les limites de débit réelles de TokenRouter/Gemini si des erreurs de
    # rate-limit apparaissent en production.
    ANALYSIS_WORKERS = 5

    def __init__(self, pg_pool, storage_bucket=None, is_offline=False, stop_event=None, scan_stop_event=None,
                 app_id=None, user_id=None, browser_semaphore=None):
        self.stop_event = stop_event
        self.scan_stop_event = scan_stop_event
        self.offline_mode = is_offline

        # Support multi-utilisateurs : utiliser les params explicites si fournis, sinon fallback sur config
        self._app_id = app_id or APP_ID_TARGET
        self._user_id = user_id or USER_ID_TARGET

        # Logger isolé par utilisateur pour ne pas mélanger les logs en multi-user
        self.logger = logging.getLogger(f"bot.{self._user_id[:8]}")

        # session_processed_ids isolé par thread via threading.local()
        self._local = threading.local()

        # Sémaphore global Playwright partagé entre tous les bots (limite les navigateurs simultanés)
        self._browser_semaphore = browser_semaphore

        # Scans Facebook complets réussis par recherche (ville, requête, budget, villes autorisées) :
        # alimente `catchup_allowed`. En mémoire : un redémarrage refait une passe complète.
        self._fb_scans_done = {}

        # Gestionnaire d'état robuste
        self._status_lock = threading.Lock()
        self._current_status = 'idle'
        self._active_tasks = set()

        # Email de destination pour les notifications (résolu après init Firebase Auth)
        self._user_email = ''  # Valeur par défaut : notifications email silencieusement désactivées

        if self.offline_mode:
            self.logger.warning("Le bot est en mode hors ligne.")
            self.analyzer = DealAnalyzer(logger=self.logger)
            self.scraper = FacebookScraper({}, {}, logger=self.logger)
            return

        self.repo = PostgresRepository(pg_pool, self._user_id, bucket=storage_bucket, logger=self.logger)
        self.set_status('idle')
        self.analyzer = DealAnalyzer(logger=self.logger)

        initial_scan_config = {
            "max_ads": 5, "frequency": 60, "location": "montreal", "distance": 10,
            "min_price": 0, "max_price": 150, "search_query": "electric guitar",
            "kijiji_enabled": False,
        }

        self.config_manager = ConfigManager(self.repo, initial_scan_config)

        self.is_cleaning = False
        self.cleanup_lock = threading.Lock()

        # Récupération de l'email Firebase Auth pour les notifications (Firebase Auth reste inchangé)
        self._user_email = self._resolve_user_email()

        self.logger.info("--- Configuration du Bot Terminée ---")
        self.logger.info(f"APP ID: {self._app_id}")
        self.logger.info(f"USER ID: {self._user_id}")
        self.logger.info(f"EMAIL: {self._user_email or 'Non disponible'}")

        self._init_db_structure(initial_scan_config)
        self.sync_and_apply_config(initial=True)

    def _resolve_user_email(self) -> str:
        """Récupère l'email Firebase Auth de l'utilisateur. Retourne '' si indisponible."""
        try:
            fb_user = fb_auth.get_user(self._user_id)
            return fb_user.email or ''
        except Exception as e:
            self.logger.warning(f"Impossible de récupérer l'email pour {self._user_id[:8]}: {e}")
            return ''

    @property
    def session_processed_ids(self):
        """Set isolé par thread — chaque thread (scan, refresh) a sa propre mémoire de session."""
        if not hasattr(self._local, 'processed_ids'):
            self._local.processed_ids = set()
        return self._local.processed_ids

    def set_status(self, new_status, task_name=None):
        """
        Gestionnaire centralisé du statut pour éviter les conflits entre threads.
        """
        if self.offline_mode: return
        
        with self._status_lock:
            # Gestion basique des tâches (si un task_name est fourni, on le traque)
            if task_name:
                if new_status == 'idle':
                    self._active_tasks.discard(task_name)
                else:
                    self._active_tasks.add(task_name)
                    
            # Logique de priorité : le scan est prioritaire sur le nettoyage dans l'affichage UI
            if new_status == 'idle' and len(self._active_tasks) > 0:
                # Si on demande 'idle' mais qu'il reste des tâches, on restaure le statut de la tâche restante (priorité au scan)
                if 'scanning' in self._active_tasks:
                    calculated_status = 'scanning'
                else:
                    calculated_status = list(self._active_tasks)[0] # Prend la première tâche restante
            else:
                calculated_status = new_status
                
            if self._current_status != calculated_status or calculated_status == 'idle':
                self._current_status = calculated_status
                try:
                    self.repo.update_bot_status(calculated_status)
                except Exception as e:
                    self.logger.error(f"Erreur lors de la mise à jour du statut {calculated_status}: {e}")

    def _init_db_structure(self, initial_scan_config):
        initial_config = {
            'exclusionKeywords': DEFAULT_EXCLUSION_KEYWORDS,
            'scanConfig': initial_scan_config,
            'botStatus': self._current_status,
            'analysisConfig': {
                'gatekeeperModel': GEMINI_MODELS["default_gatekeeper"],
                'mainModel': GEMINI_MODELS["default_analyst"],
                'expertModel': GEMINI_MODELS["default_expert"],  # Clé legacy (lue par le frontend)
                'mainAnalysisPrompt': DEFAULT_MAIN_PROMPT,
                'gatekeeperVerbosityInstruction': DEFAULT_GATEKEEPER_INSTRUCTION,
                'analystVerbosityInstruction': DEFAULT_ANALYST_INSTRUCTION,
                'expertProContextInstruction': DEFAULT_EXPERT_CONTEXT,
            },
            'availableModels': GEMINI_MODELS["available"]
        }
        self.logger.info("Initialisation de la structure Postgres pour l'utilisateur...")
        self.repo.ensure_initial_structure(initial_config)

    def sync_and_apply_config(self, initial=False):
        if self.offline_mode: return
        sync_result = self.config_manager.sync_with_db(initial=initial)
        return sync_result

    @staticmethod
    def _normalize_price(price):
        return normalize_price(price)

    @staticmethod
    def _is_number(value):
        """`bool` est une sous-classe d'`int` en Python mais n'est pas une coordonnée
        valide — même piège que celui déjà documenté pour
        `scraping.kijiji.locations.nearest_configured_city` (calculate_distance() capture
        une exception sur une entrée non numérique et retourne 0, qui gagnerait alors
        silencieusement comme "distance minimale")."""
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    # Mode strict Kijiji (`distance=0`) : nom de localisation ET position GPS doivent désigner une ville
    # de la liste. Le nom est le choix du vendeur (parfois une grande région), le GPS est fiable.
    KIJIJI_STRICT_GPS_KM = 5            # GPS seul suffit si l'annonce est à <= 5 km d'une ville listée
    KIJIJI_STRICT_NAME_GPS_KM = DEFAULT_SEARCH_RADIUS_KM  # nom reconnu : tolérance GPS plus large (grande sous-région)
    # Mêmes valeurs côté Facebook (2026-10-29), constantes distinctes pour pouvoir les régler séparément.
    FACEBOOK_STRICT_GPS_KM = 5
    FACEBOOK_STRICT_NAME_GPS_KM = DEFAULT_SEARCH_RADIUS_KM
    # Arrêt « scan rattrapé » (2026-10-29) : cartes de la zone connues d'affilée au bout desquelles un scan
    # Facebook s'arrête (0 = désactivé, tant que le test Montréal n'a pas validé la règle). Le premier scan
    # d'une recherche et un scan sur FACEBOOK_FULL_PASS_EVERY restent complets (voir `catchup_allowed`).
    FACEBOOK_CATCHUP_KNOWN_RUN = 0
    FACEBOOK_FULL_PASS_EVERY = 6

    @staticmethod
    def _match_allowed_city(location, allowed_norms):
        """Ville de la liste (nom normalisé) citée dans `location` (mots entiers : « Longueuil /
        South Shore » -> longueuil, mais « Saints-Anges » ne matche pas « saints »). Égalité
        exacte prioritaire, sinon le nom le plus long."""
        norm = ListingParser.normalize_city_name(location or '')
        if not norm:
            return None
        if norm in allowed_norms:
            return norm
        hits = [a for a in allowed_norms if a and re.search(r'(?<![a-z0-9])' + re.escape(a) + r'(?![a-z0-9])', norm)]
        return max(hits, key=len) if hits else None

    def _kijiji_strict_label(self, deal, city_points, allowed_norms, coordless_norms=frozenset()):
        """Clé normalisée de la ville de la liste à laquelle rattacher l'annonce Kijiji, ou None si
        elle est hors liste. Avec GPS : ville la plus proche dans la borne (5 km, ou 15 km si le nom
        est reconnu ; élargie à `kijijiRadiusKm` pour une ville qui en porte un). Sans GPS : le nom.
        `coordless_norms` : villes listées sans coordonnées exploitables (le nom suffit pour elles)."""
        matched = self._match_allowed_city(deal.get('location'), allowed_norms)
        lat, lng = deal.get('latitude'), deal.get('longitude')
        if not (self._is_number(lat) and self._is_number(lng)):
            return matched
        if matched and matched in coordless_norms:
            # Ville listée sans coordonnées exploitables : aucune vérification GPS possible, le nom suffit.
            return matched
        base = self.KIJIJI_STRICT_NAME_GPS_KM if matched else self.KIJIJI_STRICT_GPS_KM
        return nearest_listed_city(lat, lng, city_points, base)

    @staticmethod
    def _title_tokens(title):
        """Normalise un titre en un set de tokens (minuscules, sans accents) pour un
        calcul de similarité de Jaccard bon marché — pas de dépendance NLP."""
        if not title:
            return set()
        normalized = unicodedata.normalize('NFD', title.lower()).encode('ascii', 'ignore').decode('utf-8')
        return set(re.findall(r'[a-z0-9]+', normalized))

    def _find_cross_platform_duplicate(self, listing_data, source):
        """Cherche dans l'index léger (`deals_index`) une annonce déjà analysée venant
        d'une AUTRE source, avec le même prix, un titre suffisamment similaire et une
        localisation compatible. Retourne l'ID du doublon trouvé, ou None. Placé avant
        l'appel IA dans `handle_deal_found()` pour éviter de payer le pipeline Gemini
        deux fois sur la même annonce postée sur Facebook et Kijiji.

        **Localisation par distance GPS plutôt que par nom de ville exact (2026-07-27,
        signalé par l'utilisateur — faux négatif confirmé sur un vrai doublon)** :
        `location` (nom) côté Kijiji est structurellement moins précis que côté Facebook
        (grande sous-région Kijiji type "Longueuil / South Shore" vs ville précise, voir
        ARCHITECTURE.md § kijiji/), y compris après correction GPS
        (`nearest_configured_city()`) — rien ne garantit que la ville configurée la plus
        proche corresponde à celle que Facebook affiche pour la même annonce. `latitude`/
        `longitude`, quand disponibles des deux côtés, sont nettement plus fiables (le
        `location.coordinates` Kijiji est précis même quand `location.name` ne l'est pas)
        — comparées par distance Haversine (`CROSS_PLATFORM_MAX_DISTANCE_KM=5`) plutôt que
        par égalité de texte. Coordonnées absentes d'un côté (arrive côté Facebook, moins
        systématiquement extraites) : repli sur l'ancienne comparaison par nom de ville
        normalisé, pour ne pas perdre tout filtre géographique (garde-fou contre un faux
        positif sur un titre générique + prix identique par coïncidence, entre deux villes
        différentes)."""
        if self.offline_mode:
            return None

        new_price = self._normalize_price(listing_data.get('price'))
        new_tokens = self._title_tokens(listing_data.get('title'))
        if new_price <= 0 or not new_tokens:
            return None

        new_lat, new_lng = listing_data.get('latitude'), listing_data.get('longitude')
        has_new_coords = self._is_number(new_lat) and self._is_number(new_lng)
        new_location = ListingParser.normalize_city_name(listing_data.get('location'))

        is_kijiji = (source == "Kijiji")
        for deal_id, entry in self.repo.get_deals_index_snapshot().items():
            if deal_id.startswith('kijiji_') == is_kijiji:
                continue  # même source : pas un doublon cross-plateforme (déjà géré par ID exact)

            if self._normalize_price(entry.get('p')) != new_price:
                continue

            candidate_tokens = self._title_tokens(entry.get('title'))
            if not candidate_tokens:
                continue
            similarity = len(new_tokens & candidate_tokens) / len(new_tokens | candidate_tokens)
            if similarity < self.CROSS_PLATFORM_TITLE_SIMILARITY_THRESHOLD:
                continue

            entry_lat, entry_lng = entry.get('la'), entry.get('lo')
            has_entry_coords = self._is_number(entry_lat) and self._is_number(entry_lng)
            if has_new_coords and has_entry_coords:
                distance = calculate_distance(new_lat, new_lng, entry_lat, entry_lng)
                if distance <= self.CROSS_PLATFORM_MAX_DISTANCE_KM:
                    return deal_id
                continue  # coordonnées fiables des deux côtés mais trop éloignées : pas un doublon

            if new_location and ListingParser.normalize_city_name(entry.get('l')) == new_location:
                return deal_id

        return None

    def should_skip_deal(self, deal_id, price):
        """2026-09-19 (catalogue partagé) : `get_deal_by_id` est global — si CE scan retrouve une
        annonce déjà connue (créée par un autre utilisateur ou par une session précédente), elle
        correspond quand même aux critères de recherche de CET utilisateur. `record_deal_match`
        doit être appelé ici (correctif 2026-09-20, revue de code) : sans ça, une annonce au prix
        inchangé resterait invisible pour toujours dans le fil de cet utilisateur, puisque ce
        chemin court-circuite `handle_deal_found` (seul autre endroit qui enregistre le match)."""
        if deal_id in self.session_processed_ids: return True
        if self.offline_mode: return False
        existing_deal = self.repo.get_deal_by_id(deal_id)
        if not existing_deal: return False
        if existing_deal.get('status') == 'rejected':
            self.session_processed_ids.add(deal_id)
            self.repo.record_deal_match(deal_id)
            return True

        old_price = self._normalize_price(existing_deal.get('price', -1))
        new_price = self._normalize_price(price)

        if old_price > 0 and old_price == new_price:
            self.session_processed_ids.add(deal_id)
            self.repo.record_deal_match(deal_id)
            return True

        return False

    def _check_exclusion(self, listing_data, config):
        exclusion_keywords = config.get('exclusionKeywords', DEFAULT_EXCLUSION_KEYWORDS)
        if isinstance(exclusion_keywords, str):
             exclusion_keywords = [k.strip() for k in exclusion_keywords.split('\n') if k.strip()]
        if not exclusion_keywords: return None
        text_to_check = (listing_data.get('title', '') + " " + listing_data.get('description', '')).lower()
        for keyword in exclusion_keywords:
            if keyword.lower() in text_to_check: return keyword
        return None

    def _create_rejection_analysis(self, keyword):
        return {"verdict": "REJECTED", "reasoning": f"REJET AUTOMATIQUE : Mot-clé '{keyword}' détecté.", "model_used": "pre-filter"}

    # Chantier H (porté depuis dev le 2026-09-22) : outcomes après lesquels l'id ne doit PAS être
    # ajouté à `session_processed_ids` — un mécanisme de retentative existe déjà pour ces cas
    # précis dans `handle_deal_found` (scraping raté, doublon cross-plateforme, marqueur de vente,
    # arrêt demandé, erreur inattendue, échec du Portier T1 depuis le 2026-09-24) : le marquer
    # "traité" prématurément casserait cette retentative. Tout le reste (rejeté, hors budget, déjà
    # connu, traité...) EST marqué, comme avant.
    _NEVER_MARK_PROCESSED_OUTCOMES = frozenset({
        "scrape_failed", "duplicate_cross_platform", "marked_sold", "sold_marker",
        "stopped", "error", "gatekeeper_failed", "analysis_failed",
    })

    def _handle_deal_found_unless_stopped(self, deal, source):
        """Vérifie l'arrêt au moment où CE worker démarre réellement la tâche (pas seulement à
        la soumission, des dizaines de secondes plus tôt pour les tâches en file) — une tâche pas
        encore commencée s'arrête donc net dès qu'un stop est demandé, au lieu de lancer une
        analyse complète (Gemini + observation Qwen, ~5-25s) qui serait de toute façon jetée."""
        if self._is_stop_requested():
            return "stopped"
        return self.handle_deal_found(deal, source=source)

    def _timed_handle_deal_found_unless_stopped(self, deal, source):
        """Chronomètre l'exécution réelle (dans CE worker) de `_handle_deal_found_unless_stopped`
        — sert uniquement à mesurer l'efficacité de la parallélisation (voir
        `_dispatch_analysis_batch`), pas le temps d'attente en file avant d'être pris par un
        worker libre."""
        start = time.time()
        outcome = self._handle_deal_found_unless_stopped(deal, source)
        return outcome, time.time() - start

    def _dispatch_analysis_batch(self, deals, source, cycle_stats):
        """Chantier H (porté depuis dev le 2026-09-22) : analyse `deals` (déjà filtrés/enrichis,
        prêts pour handle_deal_found) en parallèle via un pool de workers borné (ANALYSIS_WORKERS)
        — remplace la boucle séquentielle historique. Le scraping (Playwright) est déjà
        entièrement terminé avant cet appel (`deals` est une simple liste de dicts), donc aucune
        instance de scraper n'est partagée entre les workers : chaque appel `handle_deal_found` ne
        fait que des requêtes HTTP (Gemini/TokenRouter, téléchargement d'image, Postgres via le
        pool `psycopg`, tous thread-safe côté clients utilisés ici) et des écritures Postgres.

        `session_processed_ids` est thread-local (voir sa docstring, conçu pour le modèle "un
        thread par utilisateur") : les workers de CE pool tournent dans des threads distincts du
        thread appelant (celui qui scrapera la ville suivante juste après) et n'écrivent donc PAS
        dans le même set — l'ajout fait à l'intérieur de `handle_deal_found` se perdrait pour la
        suite du cycle. On l'alimente donc explicitement ICI, dans le thread appelant, mais
        SEULEMENT une fois l'issue réelle connue (voir `_NEVER_MARK_PROCESSED_OUTCOMES`) — un
        pré-marquage aveugle de tout le lot AVANT analyse casserait le mécanisme de retentative
        déjà en place dans `handle_deal_found` pour ces cas précis.

        Mesure l'efficacité réelle de la parallélisation : compare le temps mur du lot au temps
        cumulé individuel de chaque analyse (chronométré dans le worker qui l'exécute, hors
        attente en file) — le ratio des deux est l'accélération réellement obtenue, à comparer à
        `ANALYSIS_WORKERS`.
        """
        if not deals:
            return

        batch_start = time.time()
        total_individual_time = 0.0
        with ThreadPoolExecutor(max_workers=self.ANALYSIS_WORKERS) as executor:
            future_to_deal = {
                executor.submit(self._timed_handle_deal_found_unless_stopped, deal, source): deal
                for deal in deals
            }
            for future in as_completed(future_to_deal):
                deal = future_to_deal[future]
                try:
                    outcome, elapsed = future.result()
                    outcome = outcome or "unknown"
                except Exception as e:
                    self.logger.error(f"❌ [{source}] Erreur lors de l'analyse de '{deal.get('title', '?')}' : {e}", exc_info=True)
                    outcome, elapsed = "error", 0.0
                total_individual_time += elapsed
                cycle_stats[outcome] = cycle_stats.get(outcome, 0) + 1
                if outcome not in self._NEVER_MARK_PROCESSED_OUTCOMES:
                    self.session_processed_ids.add(deal['id'])

        wall_time = time.time() - batch_start
        speedup = (total_individual_time / wall_time) if wall_time > 0 else 0.0
        self.logger.info(
            f"⏱️ [{source}] Lot de {len(deals)} annonce(s) traité en {wall_time:.1f}s "
            f"(ANALYSIS_WORKERS={self.ANALYSIS_WORKERS}) — {total_individual_time:.1f}s cumulées "
            f"individuellement, accélération ×{speedup:.1f}"
        )

    def handle_deal_found(self, listing_data, is_manual_scan=False, source="Facebook"):
        self.logger.info(f"[{source}] Traitement de la nouvelle annonce : {listing_data['title']}")

        # Chantier redondance Dell (préparation) : trace quelle machine a scrapé cette occurrence
        # (voir backend/ha/, deal_mapping.py). No-op tant que HA_NODE_ID n'est pas configuré.
        if HA_NODE_ID:
            listing_data['scraped_by_node'] = HA_NODE_ID

        # Scraping probablement raté (page dégradée/gatée par Facebook) : ni image ni prix
        # extraits. On ne stocke rien pour ne pas figer une fiche vide comme "déjà traitée" —
        # l'annonce sera retentée lors d'une prochaine session/scan.
        has_images = bool(listing_data.get('imageUrls') or listing_data.get('imageUrl'))
        has_price = self._normalize_price(listing_data.get('price')) > 0
        if not has_images and not has_price:
            self.logger.warning(f"⏩ [{source}] Scraping incomplet (0 image, prix 0$) pour '{listing_data.get('title')}' — ignorée, sera retentée à la prochaine session.")
            return "scrape_failed"

        # Doublon cross-plateforme (même annonce postée sur Facebook ET Kijiji) : détecté
        # avant tout appel IA via l'index léger (prix + ville + similarité de titre). Ignoré
        # pour les scans manuels (`is_manual_scan`), où l'utilisateur demande explicitement
        # une analyse de cette URL précise.
        if not is_manual_scan:
            cross_dup_id = self._find_cross_platform_duplicate(listing_data, source)
            if cross_dup_id:
                self.logger.info(f"⏩ [{source}] Doublon cross-plateforme détecté (déjà analysée sous '{cross_dup_id}'). Ignorée, aucun token IA consommé.")
                return "duplicate_cross_platform"

        is_update = False
        original_price = None
        existing_deal = None
        
        if not self.offline_mode:
            existing_deal = self.repo.get_deal_by_id(listing_data['id'])
            if existing_deal:
                # 2026-09-19 (catalogue partagé) : cette annonce existe déjà — peut-être trouvée
                # par un AUTRE utilisateur en premier. Le scan de CET utilisateur l'a quand même
                # retrouvée (elle correspond à ses propres critères de recherche) : enregistrer sa
                # visibilité même si aucune écriture d'analyse ne suit (ex: prix inchangé, déjà
                # rejetée) — sinon elle n'apparaîtrait jamais dans son propre fil.
                self.repo.record_deal_match(listing_data['id'])

        # Filtre pré-IA : annonce déjà vendue signalée dans le titre ou la description
        # (vendeur qui ajoute "VENDU" sans supprimer l'annonce).
        found_sold_marker = (
            find_sold_marker(listing_data.get('title'))
            or find_sold_marker((listing_data.get('description') or '')[:200])  # 200 premiers chars suffisent
        )
        
        if found_sold_marker and not is_manual_scan:
            if existing_deal and existing_deal.get('status') != 'sold':
                self.logger.info(f"   📉 [{source}] Annonce {listing_data['id']} existante marquée VENDUE suite à la détection du marqueur '{found_sold_marker}'.")
                if not self.offline_mode:
                    self.repo.mark_deal_as_sold(listing_data['id'], f"Marqueur de vente détecté ('{found_sold_marker}')")
                return "marked_sold"
            else:
                self.logger.info(f"⏩ [{source}] Annonce ignorée : marqueur de vente détecté ('{found_sold_marker}') dans '{listing_data.get('title')}'. Aucun token IA consommé.")
                return "sold_marker"

        self.session_processed_ids.add(listing_data['id'])

        if existing_deal:
            is_update = True
            if existing_deal.get('status') == 'rejected':
                self.logger.info(f"[{source}] Annonce déjà rejetée. Ignorée.")
                return "already_rejected"

            old_p = self._normalize_price(existing_deal.get('price'))
            new_p = self._normalize_price(listing_data['price'])

            if old_p > 0 and old_p == new_p:
                self.logger.info(f"[{source}] Annonce déjà existante avec le même prix nettoyé. Ignorée.")
                return "duplicate_unchanged"

            # Prix différent !
            original_price = existing_deal.get('price')
            self.logger.info(f"[{source}] Annonce existante mais prix différent (Ancien: {original_price}$, Nouveau: {listing_data['price']}$). Mise à jour et Réanalyse.")

            # Enrichissement des données avec les infos de baisse de prix
            try:
                if old_p > new_p > 0:
                    listing_data['original_price'] = original_price
                    listing_data['price_drop_amount'] = old_p - new_p
            except Exception as e:
                self.logger.warning(f"Erreur lors du calcul de la baisse de prix: {e}")

        current_config = self.config_manager.current_config_snapshot
        
        found_keyword = None
        price_too_high = False
        max_price = current_config.get('scanConfig', {}).get('max_price', 0)
        listing_price = self._normalize_price(listing_data.get('price'))

        if not is_manual_scan:
            found_keyword = self._check_exclusion(listing_data, current_config)
            price_too_high = max_price > 0 and listing_price > max_price
        else:
            self.logger.info(f"[{source}] Scan manuel : contournement des filtres de prix et de mots-clés pour '{listing_data.get('title')}'.")

        if price_too_high:
            # Hors budget = hors du périmètre de recherche, pas une "mauvaise annonce" —
            # ignorée sans être stockée ni analysée (aucune écriture en base), contrairement
            # à un rejet par mot-clé. Comportement uniforme Facebook/Kijiji : le filtre de prix
            # côté recherche (URL Facebook/Kijiji) est censé éviter ce cas en amont, ceci n'est
            # qu'un filet de sécurité pour ce qu'il laisse passer.
            self.logger.info(f"[{source}] Annonce ignorée (hors budget) : prix ({listing_price}$) supérieur au plafond configuré ({max_price}$).")
            return "out_of_budget"

        if found_keyword:
            self.logger.info(f"[{source}] Annonce rejetée par pré-filtrage. Mot-clé : '{found_keyword}'")
            rejection_analysis = self._create_rejection_analysis(found_keyword)
            if not self.offline_mode:
                if is_update:
                    # On met à jour l'analyse ET l'objet entier qui contient désormais le nouveau prix et original_price
                    self.repo.update_deal_data_and_analysis(listing_data['id'], listing_data, rejection_analysis)
                else:
                    self.repo.create_new_deal(listing_data['id'], listing_data, rejection_analysis)
            return "rejected_prefilter"

        analysis = self.analyzer.analyze_deal(
            listing_data, firestore_config=current_config, user_email=self._user_email,
            bypass_active_search=is_manual_scan,
        )

        # Skip (2026-09-24, provisoire tant qu'aucun autre fallback n'est implémenté) : le Portier
        # T1 n'a produit aucun verdict fiable (échec d'appel ou réponse malformée, voir
        # analyzer.py::T1_ERROR_STATUSES) — l'annonce n'est ni notifiée ni stockée, elle sera
        # re-scrapée et retentée au prochain cycle de scan (voir _NEVER_MARK_PROCESSED_OUTCOMES).
        if analysis.get('verdict') == 'GATEKEEPER_FAILED_SKIP':
            self.logger.warning(f"⏩ [{source}] Portier T1 en échec pour '{listing_data.get('title')}' — sautée, sera retentée à la prochaine session.")
            return "gatekeeper_failed"

        # Revue R-4-2 (2026-11-06) : un échec de l'Analyste (Tier 2) renvoie le verdict du Portier avec un
        # texte d'erreur et aucun score ; ce n'est pas une analyse. Ni notifiée ni stockée : retentée au
        # prochain cycle, comme un échec du Portier.
        if self._is_analysis_error(analysis):
            self.logger.warning(f"⏩ [{source}] Analyste T2 en échec pour '{listing_data.get('title')}' — analyse non enregistrée, sera retentée à la prochaine session.")
            if is_update and not self.offline_mode:
                # Le nouveau prix (et son historique) est un fait du scrape, pas de l'analyse : on le garde,
                # l'analyse existante reste en place.
                self.repo.update_deal_data_and_analysis(listing_data['id'], listing_data, None)
            return "analysis_failed"

        # Garde-fou : une ré-analyse (mise à jour de prix) ne doit jamais déclasser une PEPITE en
        # NOT_PROMOTED — le Portier local n'est pas déterministe, et le routage par recherche
        # active ne doit jamais cacher une pépite. On garde l'analyse existante, seul le prix bouge.
        keep_existing_analysis = (
            is_update and existing_deal
            and existing_deal.get('verdict') == 'PEPITE'
            and analysis.get('verdict') == 'NOT_PROMOTED'
        )
        if keep_existing_analysis:
            self.logger.warning(
                f"🛡️ [{source}] Ré-analyse NOT_PROMOTED ignorée pour la pépite {listing_data.get('id')} — analyse existante conservée."
            )

        deal_id = listing_data.get('id')
        if keep_existing_analysis:
            if not self.offline_mode:
                self.repo.update_deal_data_and_analysis(listing_data['id'], listing_data, None)
            return "processed"
        NotificationService.notify_deal(
            deal_id, listing_data, analysis,
            is_update=is_update,
            user_email=self._user_email,
            logger=self.logger
        )
        
        if not self.offline_mode:
            # Upload des images dans Firebase Storage avant la sauvegarde
            image_urls = listing_data.get('imageUrls') or ([listing_data.get('imageUrl')] if listing_data.get('imageUrl') else [])
            if image_urls:
                stable_urls, gs_uris = self.repo.upload_images_to_storage(image_urls, listing_data['id'])
                if stable_urls:
                    listing_data['storageImageUrls'] = stable_urls
                    listing_data['storageImageGsUris'] = gs_uris
            
            if is_update:
                # Appel de la nouvelle méthode pour écraser le prix en base et ajouter l'historique
                self.repo.update_deal_data_and_analysis(listing_data['id'], listing_data, analysis)
            else:
                self.repo.create_new_deal(listing_data['id'], listing_data, analysis)

        return "processed"

    @staticmethod
    def _is_analysis_error(analysis):
        """True si `analysis` est le résultat d'un échec d'appel de modèle (`model_used` finit par
        "(Error)", voir `analyzer._run_analysis_cascade_body`), pas une vraie analyse."""
        return str((analysis or {}).get('model_used') or '').endswith('(Error)')

    def _is_stop_requested(self):
        """Vérifie si un arrêt total (STOP_BOT) ou un arrêt de scan (STOP_SCAN) est demandé."""
        if self.stop_event and self.stop_event.is_set():
            return True
        if self.scan_stop_event and self.scan_stop_event.is_set():
            return True
        return False

    def run_scan(self):
        if self._is_stop_requested():
            self.logger.info("🛑 run_scan ignoré car un arrêt est en cours.")
            return

        if not self.offline_mode:
            self.set_status('scanning', task_name='scanning')

        self.session_processed_ids.clear()

        try:
            scan_config = self.config_manager.scan_config
            self.logger.info(f"Démarrage du scan planifié (fréq: {scan_config.get('frequency', 'N/A')} min)...")
            
            # get_cities() retourne directement les villes isScannable du catalogue partagé
            cities_to_scan = self.repo.get_cities()

            self.logger.info(f"Villes scanables ({len(cities_to_scan)}): {', '.join([c.get('name', 'Inconnue') for c in cities_to_scan])}")

            if not cities_to_scan:
                self.logger.warning("Aucune ville scannable configurée. Scan ignoré.")
            else:
                self.logger.info(f"Scan de {len(cities_to_scan)} villes : {', '.join([c.get('name', 'Inconnue') for c in cities_to_scan])}")
                self._run_sources_in_parallel(scan_config, cities_to_scan)
            self.logger.info("Scan planifié terminé.")
        finally:
            if not self.offline_mode:
                self.set_status('idle', task_name='scanning')

    def _run_sources_in_parallel(self, scan_config, cities_to_scan):
        """Lance Facebook (si `scanConfig.facebook_enabled`, activé par défaut — absent
        pour tout compte existant avant ce réglage) et Kijiji (si `scanConfig.kijiji_enabled`)
        chacun dans son propre thread plutôt qu'en séquence — le cycle complet dure
        max(FB, Kijiji) au lieu de FB + Kijiji. Les deux sources sont désactivables
        indépendamment (ex: isoler un scan Kijiji seul en désactivant Facebook, pour
        déboguer sans le bruit de l'autre source dans les logs partagés). Sûr à
        paralléliser : les deux sources n'écrivent jamais la même annonce (IDs
        Kijiji préfixés `kijiji_`, voir _run_kijiji_scan), `session_processed_ids` est déjà
        isolé par thread (`threading.local()`, voir sa docstring), et `_browser_semaphore`
        (déjà thread-safe) continue de plafonner le nombre réel de navigateurs Playwright
        simultanés — 2 threads ne veut pas dire 2 navigateurs ouverts en même temps si la
        limite est à 1.
        """
        def _run_and_log(name, target):
            try:
                target(scan_config, cities_to_scan)
            except Exception as e:
                self.logger.error(f"❌ Erreur non gérée dans le thread de scan {name}: {e}", exc_info=True)

        threads = []
        if scan_config.get('facebook_enabled', True):
            threads.append(threading.Thread(
                target=_run_and_log, args=("Facebook", self._run_facebook_scan),
                name=f"scan-facebook-{self._user_id[:8]}", daemon=True,
            ))
        if scan_config.get('kijiji_enabled'):
            threads.append(threading.Thread(
                target=_run_and_log, args=("Kijiji", self._run_kijiji_scan),
                name=f"scan-kijiji-{self._user_id[:8]}", daemon=True,
            ))

        if not threads:
            self.logger.warning("⚠️ Aucune source de scan activée (Facebook et Kijiji désactivés) — cycle ignoré.")
            return

        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def _record_scrape_health(self, source, city_data, query, outcome, detail=None,
                              cards_seen=None, out_of_list=None, kept=None, started_at=None):
        """Enregistre le résultat technique d'un scan de ville (table `scrape_runs`) et alerte
        (ntfy + email) si la même (source, ville) échoue de façon répétée — seuils dans
        `backend/scrape_health.py`. Ne lève JAMAIS : un suivi de santé en panne ne doit pas casser un
        scan. À ne pas appeler quand l'arrêt du bot a été demandé (un scan interrompu n'est pas un échec)."""
        try:
            if getattr(self, 'offline_mode', False):
                return
            city_id = str(city_data.get('id')) if city_data.get('id') is not None else None
            city_name = city_data.get('name') or '?'
            duration_ms = int((time.time() - started_at) * 1000) if started_at else None
            run_id = self.repo.record_scrape_run(
                source, city_id, city_name, query, outcome, detail,
                cards_seen=cards_seen, out_of_list=out_of_list, kept=kept, duration_ms=duration_ms,
            )
            if outcome in scrape_health.FAILURE_OUTCOMES:
                self.logger.warning(f"⚠️ [Santé {source}] '{city_name}' : {outcome} ({detail or '-'})")

            alert, code, failures = scrape_health.should_alert(
                self.repo.recent_scrape_outcomes(source, city_id, scrape_health.ALERT_WINDOW)
            )
            if not alert or self.repo.was_scrape_alerted_recently(source, city_id, scrape_health.ALERT_COOLDOWN_HOURS):
                return
            hint = scrape_health.repair_hint(code, city_name)
            self.logger.error(f"🚨 [Santé {source}] '{city_name}' : {failures} échec(s) récent(s), cause dominante « {code} ». {hint}")
            NotificationService.notify_scrape_health(
                source, city_name, code, failures, self.repo.last_ok_scrape_run(source, city_id), hint,
                user_email=self._user_email, logger=self.logger,
            )
            self.repo.mark_scrape_run_alerted(run_id)
        except Exception as e:
            self.logger.warning(f"[Santé {source}] enregistrement/alerte impossible : {e}")

    def _purge_scrape_runs_safely(self):
        try:
            self.repo.purge_scrape_runs()
        except Exception as e:
            self.logger.warning(f"[Santé] purge de scrape_runs impossible : {e}")

    def _run_facebook_scan(self, scan_config, cities_to_scan):
        all_allowed_cities_norm = [ListingParser.normalize_city_name(c.get('name', '')) for c in cities_to_scan if c.get('name')]

        # Comptabilisation des échecs sur tout le cycle (pas seulement les deals trouvés) —
        # sert à distinguer "peu d'annonces sur Facebook" d'"annonces perdues côté scraper".
        cycle_stats = {
            "rejected_out_of_list": 0, "anti_bot_blocked_cities": [], "matched_other_city": 0,
            "scrape_failed": 0, "sold_marker": 0, "marked_sold": 0, "already_rejected": 0,
            "duplicate_unchanged": 0, "duplicate_cross_platform": 0, "rejected_prefilter": 0,
            "out_of_budget": 0, "processed": 0, "total_cards_seen": 0,
            "dropped_no_location": 0, "dropped_no_price": 0,
        }

        # Points d'ancrage (2026-08-25) : remplace une recherche Facebook par ville
        # configurée (22 requêtes/cycle) par une recherche par cluster géographique — voir
        # `FACEBOOK_ANCHOR_RADIUS_KM` et `backend/scraping/geo_clustering.py`. Le filtrage
        # par ville ci-dessous (mode strict ou par rayon) reste inchangé : il continue de
        # s'appuyer sur la liste COMPLÈTE des 22 villes (`all_allowed_cities_norm`), pas sur
        # le cluster — une annonce localisée dans une ville membre non-ancre est donc traitée
        # exactement comme aujourd'hui quand Facebook la retourne via la recherche de l'ancre.
        clusters = compute_anchor_clusters(cities_to_scan, self.FACEBOOK_ANCHOR_RADIUS_KM)

        # Ordre de scan mélangé (2026-08-24, diagnostic blocages anti-bot) — copie locale
        # indépendante : `cities_to_scan` est le MÊME objet passé à `_run_kijiji_scan()`,
        # exécuté en parallèle dans un autre thread (voir `_run_sources_in_parallel()`), donc
        # jamais mélangé en place (ça ferait courir les deux threads sur une liste mutée sous
        # leurs pieds). Scanner toujours dans le même ordre est en soi un signal robotique,
        # indépendamment du contenu des requêtes. Mélange désormais les CLUSTERS (indépendant
        # de `cities_to_scan` lui-même, aucun risque de mutation partagée).
        shuffled_clusters = list(clusters)
        random.shuffle(shuffled_clusters)

        # Mode strict : le GPS de la fiche détail décide si une carte est dans la zone (voir scraping/zone.py),
        # comme côté Kijiji ; les points et libellés ne dépendent pas du cluster, calculés une seule fois.
        fb_zone_points, fb_zone_labels = [], {}
        if scan_config.get('distance', 0) == 0:
            fb_zone_points = [
                (ListingParser.normalize_city_name(c['name']), c['latitude'], c['longitude'])
                for c in cities_to_scan
                if c.get('name') and self._is_number(c.get('latitude')) and self._is_number(c.get('longitude'))
            ]
            if fb_zone_points:
                fb_zone_labels = self._build_city_display_names(cities_to_scan)
        # Région affichée de chaque ville (« Paris, IDF » -> « idf »), reprise des annonces déjà vues : le
        # suivi de santé ne conclut pas à un mauvais ID quand le fil ne montre que la banlieue (2026-12-20).
        fb_city_labels = fb_zone_labels or self._build_city_display_names(cities_to_scan)

        for cluster in shuffled_clusters:
            if self._is_stop_requested():
                self.logger.info("🛑 Interruption de la boucle des villes (Facebook).")
                break

            city_data = cluster.anchor
            city_name = city_data.get('name')
            # ID Facebook RÉEL : `fb_location_id` s'il est renseigné (ID corrigé / partagé), sinon `id`
            # (convention historique `cities.id` = ID Facebook). Voir schema.sql.
            city_id = city_data.get('fbLocationId') or city_data.get('id')
            city_lat = city_data.get('latitude')
            city_lon = city_data.get('longitude')
            city_norm_name = ListingParser.normalize_city_name(city_name)

            if not all([city_name, city_id, city_lat is not None, city_lon is not None]):
                self.logger.warning(f"Données incomplètes pour la ville {city_name or 'inconnue'}. Scan de cette ville ignoré.")
                continue

            city_specific_config = scan_config.copy()
            city_specific_config['location'] = city_norm_name
            city_specific_config['target_region'] = extract_region(fb_city_labels.get(city_norm_name) or "")
            city_specific_config['target_coords'] = (city_lat, city_lon)
            if len(cluster.members) > 1:
                covered_names = ', '.join(m.get('name', '?') for m in cluster.members if m is not city_data)
                self.logger.info(f"--- Scan de l'ancrage : {city_name} ({city_id}) — couvre aussi : {covered_names} ---")
            else:
                self.logger.info(f"--- Scan de la ville : {city_name} ({city_id}) ---")

            found_deals = []
            if self._browser_semaphore:
                self._browser_semaphore.acquire()
            turn = FACEBOOK_GATE.acquire(TURN_TIMEOUT_S)     # une seule session Facebook à la fois, tous comptes confondus
            try:
                if not turn:
                    self.logger.error("❌ Scan Facebook abandonné : une autre session Facebook n'a pas rendu son tour en 30 min (navigateur figé ?).")
                    self._record_scrape_health("facebook", city_data, scan_config.get('search_query'), scrape_health.ERROR,
                                               "tour Facebook occupé depuis 30 min")
                    break
                pause = FACEBOOK_GATE.scan_pause_left()
                if pause:
                    self.logger.info(f"⏸️ Facebook en pause encore {ceil(pause / 60)} min après un blocage : recherche reportée au prochain scan.")
                    break
                temp_scraper = FacebookScraper({}, {}, config=ScraperConfig(catchup_known_run=self.FACEBOOK_CATCHUP_KNOWN_RUN),
                                               logger=self.logger)
                temp_scraper.city_mapping = {city_norm_name: city_id}
                temp_scraper.allowed_cities = all_allowed_cities_norm
                if fb_zone_points:
                    temp_scraper.set_gps_zone(fb_zone_points, self.FACEBOOK_STRICT_GPS_KM,
                                              self.FACEBOOK_STRICT_NAME_GPS_KM, fb_zone_labels)

                try:
                    scan_started_at = time.time()
                    try:
                        scan_key = (str(city_id), scan_config.get('search_query'), scan_config.get('min_price'),
                                    scan_config.get('max_price'), scan_config.get('max_ads'), hash(frozenset(all_allowed_cities_norm)))
                        scan_result = temp_scraper.scan_marketplace(
                            city_specific_config, self.should_skip_deal, stop_event=self.stop_event or self.scan_stop_event,
                            allow_catchup=catchup_allowed(self._fb_scans_done.get(scan_key, 0), self.FACEBOOK_FULL_PASS_EVERY))
                    except Exception as scan_exc:
                        # Un arrêt demandé ferme la page/le contexte en plein scan : l'exception qui en résulte n'est pas
                        # un échec du scraper (trois « échecs » d'affilée déclencheraient une fausse alerte).
                        if not self._is_stop_requested():
                            self._record_scrape_health("facebook", city_data, scan_config.get('search_query'),
                                                       scrape_health.ERROR, str(scan_exc)[:300], started_at=scan_started_at)
                        raise
                    found_deals = scan_result["deals"]
                    if not self._is_stop_requested():
                        if not scan_result["error"] and not scan_result["anti_bot_blocked"]:
                            self._fb_scans_done[scan_key] = self._fb_scans_done.get(scan_key, 0) + 1
                        fb_outcome, fb_detail = scrape_health.classify_facebook(scan_result)
                        self._record_scrape_health(
                            "facebook", city_data, scan_config.get('search_query'), fb_outcome, fb_detail,
                            cards_seen=scan_result["total_cards_seen"], out_of_list=scan_result["rejected_out_of_list"],
                            kept=len(found_deals), started_at=scan_started_at,
                        )
                    cycle_stats["rejected_out_of_list"] += scan_result["rejected_out_of_list"]
                    cycle_stats["total_cards_seen"] += scan_result["total_cards_seen"]
                    cycle_stats["dropped_no_location"] += scan_result["dropped_no_location"]
                    cycle_stats["dropped_no_price"] += scan_result["dropped_no_price"]
                    if scan_result["anti_bot_blocked"]:
                        cycle_stats["anti_bot_blocked_cities"].append(city_name)

                    # --- INSTRUMENTATION : fiabiliser le rayon d'ancrage (2026-08-25) ---
                    # Distance réelle entre le point recherché et CHAQUE annonce retournée par
                    # Facebook, avant tout filtrage — preuve directe (pas une hypothèse testée
                    # après coup) de l'étendue du rayon implicite que Facebook applique autour
                    # de la ville recherchée. Le max observé dans le temps sur ces logs est une
                    # borne fiable à suivre pour recalibrer `FACEBOOK_ANCHOR_RADIUS_KM` si besoin
                    # (voir docs/management/JOURNAL.md, 2026-08-24).
                    deal_distances = [
                        calculate_distance(city_lat, city_lon, d['latitude'], d['longitude'])
                        for d in found_deals
                        if d.get('latitude') is not None and d.get('longitude') is not None
                    ]
                    if deal_distances:
                        max_distance = max(deal_distances)
                        self.logger.info(f"📏 Rayon observé pour '{city_name}' : {max_distance:.1f}km (max sur {len(deal_distances)} annonce(s) géolocalisée(s)).")
                        if max_distance > self.FACEBOOK_ANCHOR_RADIUS_KM:
                            self.logger.warning(f"⚠️ Annonce trouvée à {max_distance:.1f}km de '{city_name}', au-delà du rayon d'ancrage actuel ({self.FACEBOOK_ANCHOR_RADIUS_KM}km) — le rayon empirique est peut-être sous-estimé.")

                    # --- FILTRAGE PAR RAYON ---
                    radius_km = scan_config.get('distance', 0)
                    if radius_km == 0:
                        # Mode nom strict, à 3 voies :
                        # 1) localisation = ville recherchée -> traitée normalement.
                        # 2) localisation = une AUTRE ville de la liste autorisée -> traitée quand
                        #    même maintenant (au lieu d'être jetée après avoir payé le coût de la
                        #    fiche détail) : ça alimente session_processed_ids et évite un refetch
                        #    complet si Facebook la ressert lors du tour de cette autre ville.
                        # 3) localisation hors de la liste des villes -> rejetée (inchangé).
                        norm_city = ListingParser.normalize_city_name(city_name)
                        own_city_deals, other_city_deals, out_of_scope_count = [], [], 0
                        for deal in found_deals:
                            # Ville de rangement : GPS de la fiche seulement pour une carte rattachée par GPS (voir zone.bucket_city).
                            norm_deal_loc = ListingParser.normalize_city_name(bucket_city(deal))
                            if norm_deal_loc and (norm_deal_loc == norm_city or norm_city in norm_deal_loc or norm_deal_loc.startswith(norm_city)):
                                own_city_deals.append(deal)
                            elif norm_deal_loc and any(
                                norm_deal_loc == other or other in norm_deal_loc or norm_deal_loc.startswith(other)
                                for other in all_allowed_cities_norm if other != norm_city
                            ):
                                other_city_deals.append(deal)
                            else:
                                out_of_scope_count += 1
                                self.logger.info(f"[STRICT] '{deal.get('title', 'N/A')}' rejeté — localisation '{deal.get('location', '')}' hors liste des villes autorisées.")
                        if other_city_deals:
                            self.logger.info(f"[STRICT] {len(other_city_deals)} annonce(s) d'une autre ville autorisée trouvée(s) pendant le scan de '{city_name}' — traitées maintenant.")
                        self.logger.info(f"[STRICT] {len(own_city_deals)}/{len(found_deals)} annonces pour '{city_name}', {len(other_city_deals)} pour une autre ville de la liste, {out_of_scope_count} hors liste.")
                        cycle_stats["matched_other_city"] += len(other_city_deals)
                        found_deals = own_city_deals + other_city_deals
                    elif radius_km > 0:
                        # Distance mesurée par rapport à la ville membre du cluster la plus
                        # proche (pas seulement l'ancre recherchée) : une annonce trouvée près
                        # d'une ville membre non-ancre (ex: Saint-Bruno, couverte par l'ancre
                        # Longueuil) doit être jugée selon SA propre distance à Saint-Bruno, pas
                        # selon sa distance à Longueuil — sinon la consolidation en clusters
                        # rétrécirait artificiellement la zone couverte par rapport au
                        # comportement d'avant (une recherche dédiée par ville).
                        members_with_coords = [
                            m for m in cluster.members
                            if m.get('latitude') is not None and m.get('longitude') is not None
                        ]
                        deals_in_radius = []
                        for deal in found_deals:
                            deal_lat = deal.get('latitude')
                            deal_lon = deal.get('longitude')
                            if deal_lat is not None and deal_lon is not None:
                                distance = min(
                                    calculate_distance(m['latitude'], m['longitude'], deal_lat, deal_lon)
                                    for m in members_with_coords
                                ) if members_with_coords else calculate_distance(city_lat, city_lon, deal_lat, deal_lon)
                                if distance <= radius_km:
                                    deals_in_radius.append(deal)
                                else:
                                    self.logger.info(f"Annonce '{deal.get('title', 'N/A')}' rejetée (distance: {distance:.1f}km > {radius_km}km de la ville membre la plus proche du cluster).")
                            else:
                                deals_in_radius.append(deal)

                        self.logger.info(f"{len(deals_in_radius)}/{len(found_deals)} annonces conservées après filtrage par rayon de {radius_km}km.")
                        found_deals = deals_in_radius

                finally:
                    temp_scraper.close_session()
            finally:
                if turn:
                    FACEBOOK_GATE.release()
                if self._browser_semaphore:
                    self._browser_semaphore.release()

            # --- TRAITEMENT DES ANNONCES FILTRÉES (parallélisé, voir _dispatch_analysis_batch) ---
            # Hors du sémaphore et de la session Playwright : le scraping est fini, l'analyse IA
            # (minutes) ne doit pas retenir un des emplacements navigateur des autres comptes.
            self._dispatch_analysis_batch(found_deals, "Facebook", cycle_stats)

            time.sleep(2)

        self._purge_scrape_runs_safely()
        blocked = cycle_stats["anti_bot_blocked_cities"]
        self.logger.info(
            "📊 Résumé du cycle Facebook : "
            f"{cycle_stats['total_cards_seen']} carte(s) vue(s) au total, "
            f"{cycle_stats['processed']} traitée(s) (analyse IA), "
            f"{cycle_stats['rejected_prefilter']} rejetée(s) pré-filtre (mot-clé), "
            f"{cycle_stats['out_of_budget']} ignorée(s) (hors budget), "
            f"{cycle_stats['matched_other_city']} récupérée(s) via une autre ville de la liste, "
            f"{cycle_stats['rejected_out_of_list']} hors liste de villes, "
            f"{cycle_stats['dropped_no_location']} abandonnée(s) (localisation illisible sur la carte), "
            f"{cycle_stats['dropped_no_price']} abandonnée(s) (prix illisible sur la carte), "
            f"{cycle_stats['scrape_failed']} échec(s) de scraping (0 image/prix), "
            f"{cycle_stats['sold_marker']} ignorée(s) (marqueur vente, pas en base), "
            f"{cycle_stats['marked_sold']} annonce(s) existante(s) marquée(s) vendue(s), "
            f"{cycle_stats['duplicate_unchanged'] + cycle_stats['already_rejected']} ignorée(s) (déjà connues), "
            f"{cycle_stats['duplicate_cross_platform']} doublon(s) cross-plateforme, "
            f"{len(blocked)} ville(s) bloquée(s) par anti-bot" + (f" ({', '.join(blocked)})" if blocked else "") + "."
        )

    def _build_city_display_names(self, cities):
        """`{clé de ville: libellé d'affichage}` pour étiqueter une annonce Kijiji.

        Kijiji ne fournit pas de nom de ville fiable : `nearest_configured_city()` rattache
        l'annonce à une ville configurée par GPS, mais ne renvoie que sa CLÉ normalisée
        ("montreal"). L'écrire telle quelle produisait une seconde graphie à côté de celle de
        Facebook ("Montréal, QC") — la même ville comptée deux fois dans les statistiques.

        Le catalogue de villes ne stocke pas la région : elle est reprise d'une graphie déjà
        présente dans l'index léger pour cette même ville (typiquement écrite par Facebook), via
        `format_city_label()`. Une ville jamais vue côté Facebook garde son nom seul — la clé
        canonique la regroupera quand même avec ses futures graphies (voir `backend/cities.py`).
        """
        display_names = {
            normalize_city_key(c['name']): c['name']
            for c in cities if c.get('name')
        }
        try:
            known_labels = {}
            for entry in self.repo.get_deals_index_snapshot().values():
                raw = (entry or {}).get('l')
                if raw:
                    known_labels.setdefault(normalize_city_key(raw), []).append(raw)
        except Exception as e:
            self.logger.warning(f"[Kijiji] Libellés de villes existants illisibles ({e}) — noms seuls utilisés.")
            return display_names

        return {
            key: format_city_label(name, pick_best_label(known_labels.get(key, [])))
            for key, name in display_names.items()
        }

    def _run_kijiji_scan(self, scan_config, cities_to_scan):
        """Scanne Kijiji.ca en plus de Facebook Marketplace, par point d'ancrage (2026-08-25,
        voir `backend/scraping/geo_clustering.py`) sur le même catalogue de villes
        (`cities_to_scan`) et les mêmes filtres partagés (`max_ads`, `search_query`,
        `distance`) que le scan Facebook — pas de config Kijiji séparée dans cette
        itération. Source activable/désactivable via `scanConfig.kijiji_enabled`
        (ConfigPanel), module autonome (`backend/scraping/kijiji/`), non fusionné avec
        `FacebookScraper`.

        Rayon de recherche Kijiji (`radius_km` de `scan_city()`), priorité décroissante :
        `city_data['kijijiRadiusKm']` (réglage par ville, `user_city_prefs`) — la ville n'est alors
        JAMAIS regroupée dans un cluster, toujours scannée seule avec ce rayon exact > pour
        une ville regroupée par défaut, le plus grand entre `scan_config['distance']`
        (réglage global explicite, partagé avec Facebook) et le rayon minimal requis pour
        couvrir tous les membres de son cluster > défaut à deux paliers appliqué par
        `scan_city()` elle-même (`None` transmis) si aucun des deux ne s'applique (cluster
        d'une seule ville, pas de réglage global). Un seul rayon fixe pour toutes les
        villes serait soit trop petit pour une grande ville, soit trop large (faux
        positifs) pour une petite — voir `KijijiScraper.DEFAULT_RADIUS_KM_RESOLVED`/
        `DEFAULT_RADIUS_KM_HUB_FALLBACK`. Le filtre géographique d'appartenance
        (`nearest_configured_city`, plus bas) continue de s'appuyer sur les coordonnées de
        TOUTES les villes configurées, pas seulement les ancres — une annonce Kijiji
        retournée pour le cluster reste rattachée à sa ville membre la plus proche, jamais
        à l'ancre par défaut.
        """
        self.logger.info("--- Scan Kijiji (source additionnelle) ---")

        # Kijiji ne couvre que le Canada : une ville hors du pays (La Réunion, Paris) n'y donnerait que
        # des scans vides et de fausses alertes `no_cards`.
        foreign = [c.get('name') for c in cities_to_scan if is_outside_canada(c.get('latitude'), c.get('longitude'))]
        if foreign:
            self.logger.info(f"Kijiji ignore les villes hors Canada : {', '.join(map(str, foreign))}.")
            cities_to_scan = [c for c in cities_to_scan if not is_outside_canada(c.get('latitude'), c.get('longitude'))]
        if not cities_to_scan:
            return

        # Coordonnées des villes configurées, pour nearest_configured_city() — corrige
        # 'location' (souvent une région Kijiji élargie, pas la ville précise, voir
        # ARCHITECTURE.md) en la rattachant à la ville configurée la plus proche par GPS.
        city_coordinates = {
            ListingParser.normalize_city_name(c['name']): {"lat": c['latitude'], "lng": c['longitude']}
            for c in cities_to_scan
            if c.get('latitude') is not None and c.get('longitude') is not None
        }
        # Clé normalisée -> NOM D'AFFICHAGE de la ville (tel que saisi dans le catalogue, donc
        # accentué). `nearest_configured_city()` ne renvoie que la clé : l'écrire telle quelle
        # dans `location` produisait "montreal" là où Facebook stocke "Montréal, QC" — la même
        # ville comptée deux fois dans les statistiques par ville (signalé par l'utilisateur).
        # OPTION A : Kijiji doit produire EXACTEMENT le même format que Facebook ("Montréal, QC"),
        # sinon les deux producteurs continuent de diverger et la base se refragmente au prochain
        # scan. Le catalogue de villes ne porte pas la région : on la récupère depuis une graphie
        # déjà stockée pour cette ville (l'index léger suffit, aucune lecture de guitar_deals).
        city_display_names = self._build_city_display_names(cities_to_scan)
        radius_km = scan_config.get('distance', 0)
        max_radius_km = radius_km if radius_km > 0 else None
        strict_cities = [ListingParser.normalize_city_name(c['name']) for c in cities_to_scan if c.get('name')]
        city_points = [
            (ListingParser.normalize_city_name(c['name']), c['latitude'], c['longitude'], c.get('kijijiRadiusKm') or 0)
            for c in cities_to_scan
            if c.get('name') and self._is_number(c.get('latitude')) and self._is_number(c.get('longitude'))
        ]
        coordless_cities = frozenset(strict_cities) - {key for key, *_ in city_points}
        min_price = scan_config.get('min_price', 0)
        max_price = scan_config.get('max_price', 0)

        # Points d'ancrage (2026-08-25), même principe que côté Facebook — voir
        # `backend/scraping/geo_clustering.py` et `KIJIJI_ANCHOR_CLUSTERING_RADIUS_KM`.
        # Une ville avec `kijijiRadiusKm` (réglage explicite par ville, `user_city_prefs`) signale
        # une intention précise de l'utilisateur POUR CETTE VILLE : jamais absorbée dans
        # un cluster, toujours scannée seule avec son propre rayon, exactement comme
        # avant. Seules les villes "par défaut" sont regroupées.
        cities_with_override = [c for c in cities_to_scan if (c.get('kijijiRadiusKm') or 0) > 0]
        cities_for_clustering = [c for c in cities_to_scan if c not in cities_with_override]
        clusters = compute_anchor_clusters(cities_for_clustering, self.KIJIJI_ANCHOR_CLUSTERING_RADIUS_KM)

        # Chaque cible = une seule recherche Kijiji. Pour un cluster, le rayon envoyé est
        # le PLUS GRAND entre le réglage global explicite (`scanConfig.distance`, à
        # respecter tel quel) et `max_member_distance_km()` (le strict nécessaire pour
        # couvrir tous les membres de CE cluster précis) — jamais une constante fixe
        # arbitraire : Kijiji respecte réellement ce paramètre, l'élargir sans besoin
        # récupérerait des annonces hors de toute ville configurée pour rien.
        scan_targets = []
        for cluster in clusters:
            if not cluster.anchor.get('name'):
                continue
            cluster_min_radius = cluster.max_member_distance_km()
            candidates = [v for v in (radius_km, cluster_min_radius) if v and v > 0]
            scan_targets.append({
                "city_data": cluster.anchor,
                "radius_km": max(candidates) if candidates else None,
                "cluster_members": cluster.members,
            })
        for c in cities_with_override:
            scan_targets.append({
                "city_data": c,
                "radius_km": c.get('kijijiRadiusKm'),
                "cluster_members": [c],
            })

        # Comptabilisation du cycle Kijiji, symétrique à celle du scan Facebook — les deux
        # threads tournent en parallèle et écrivent dans le même logger, donc chaque entrée
        # (et le résumé final) doit porter son origine pour rester lisible dans le LogViewer.
        cycle_stats = {
            "rejected_out_of_radius": 0, "rejected_strict": 0, "scrape_failed": 0, "sold_marker": 0, "marked_sold": 0,
            "already_rejected": 0, "duplicate_unchanged": 0, "duplicate_cross_platform": 0,
            "rejected_prefilter": 0, "out_of_budget": 0, "processed": 0,
        }

        pending_batches = []
        if self._browser_semaphore:
            self._browser_semaphore.acquire()
        try:
            temp_scraper = KijijiScraper(logger=self.logger)
            try:
                for target in scan_targets:
                    if self._is_stop_requested():
                        self.logger.info("🛑 Interruption du scan Kijiji.")
                        break

                    city_data = target["city_data"]
                    city_name = city_data.get('name')
                    if not city_name:
                        continue
                    city_lat = city_data.get('latitude')
                    city_lon = city_data.get('longitude')
                    # Rayon déjà résolu au moment de la construction de `scan_targets`
                    # (voir sa construction plus haut et la docstring de cette méthode).
                    # Le sélecteur de rayon du site Kijiji n'autorise pas 0km, contrairement
                    # à `distance=0` côté Facebook ("correspondance exacte de ville", un
                    # concept qui n'existe pas pour Kijiji) — jamais 0 envoyé ici.
                    kijiji_search_radius_km = target["radius_km"]

                    if len(target["cluster_members"]) > 1:
                        covered_names = ', '.join(m.get('name', '?') for m in target["cluster_members"] if m is not city_data)
                        self.logger.info(f"--- Scan Kijiji : ancrage {city_name} (rayon {kijiji_search_radius_km}km) — couvre aussi : {covered_names} ---")
                    else:
                        self.logger.info(f"--- Scan Kijiji : {city_name} ---")
                    kijiji_started_at = time.time()
                    try:
                        # ID préfixé avant même le check de dédup (pas seulement après coup
                        # sur `found_deals`) : `should_skip_deal` compare contre
                        # `session_processed_ids`/la base, qui utilisent tous deux l'ID
                        # préfixé — sinon aucune annonce déjà connue n'y matcherait jamais,
                        # et chaque cycle revisiterait inutilement sa fiche détail.
                        found_deals = temp_scraper.scan_city(
                            city_name,
                            category_id=KIJIJI_GUITARS_CATEGORY_ID,
                            query=scan_config.get('search_query', 'electric guitar'),
                            max_ads=scan_config.get('max_ads', 5),
                            should_skip_callback=lambda kijiji_id, price: self.should_skip_deal(f"kijiji_{kijiji_id}", price),
                            stop_event=self.stop_event or self.scan_stop_event,
                            min_price=min_price, max_price=max_price,
                            lat=city_lat, lng=city_lon, radius_km=kijiji_search_radius_km,
                        )
                        if not self._is_stop_requested():
                            kj_outcome, kj_detail = scrape_health.classify_kijiji(temp_scraper.last_scan)
                            self._record_scrape_health(
                                "kijiji", city_data, scan_config.get('search_query'), kj_outcome, kj_detail,
                                cards_seen=temp_scraper.last_scan.get("cards_seen"), kept=len(found_deals),
                                started_at=kijiji_started_at,
                            )
                    except Exception as e:
                        self.logger.error(f"❌ Erreur scan Kijiji pour '{city_name}': {e}", exc_info=True)
                        if not self._is_stop_requested():       # un arrêt demandé n'est pas un échec du scraper
                            self._record_scrape_health("kijiji", city_data, scan_config.get('search_query'),
                                                       scrape_health.ERROR, str(e)[:300], started_at=kijiji_started_at)
                        continue

                    # Pré-traitement séquentiel (préfixe d'ID, résolution de ville, filtre de
                    # rayon) — bon marché, aucun appel réseau — puis analyse parallélisée des
                    # annonces retenues (voir _dispatch_analysis_batch).
                    ready_deals = []
                    for deal in found_deals:
                        if self._is_stop_requested():
                            break
                        # Préfixé pour ne jamais collisionner avec un ID Facebook (les deux
                        # sites utilisent de simples entiers, dans des espaces différents).
                        deal['id'] = f"kijiji_{deal['id']}"

                        if max_radius_km is None:
                            # Mode strict (`distance=0`), comme [STRICT] côté Facebook : hors liste -> rejetée.
                            # Avant, le GPS rattachait l'annonce à la ville configurée la plus proche sans
                            # aucune borne (Laval -> « Sherbrooke »).
                            label = self._kijiji_strict_label(deal, city_points, strict_cities, coordless_cities)
                            if label:
                                deal['location'] = city_display_names.get(label, label)
                                ready_deals.append(deal)
                            else:
                                self.logger.info(f"[STRICT] '{deal.get('title', 'N/A')}' rejetée — localisation '{deal.get('location', '')}' hors liste des villes autorisées.")
                                cycle_stats["rejected_strict"] += 1
                            continue
                        nearest = nearest_configured_city(
                            deal.get('latitude'), deal.get('longitude'), city_coordinates, max_radius_km=max_radius_km
                        )
                        if nearest:
                            deal['location'] = city_display_names.get(nearest['city'], nearest['city'])
                        elif max_radius_km is not None:
                            self.logger.info(f"[Kijiji] '{deal.get('title', 'N/A')}' rejetée — hors rayon de {max_radius_km}km de toute ville configurée.")
                            cycle_stats["rejected_out_of_radius"] += 1
                            continue
                        ready_deals.append(deal)

                    pending_batches.append(ready_deals)

                    time.sleep(2)
            finally:
                temp_scraper.close_session()
        finally:
            if self._browser_semaphore:
                self._browser_semaphore.release()

        # Analyse IA hors du sémaphore et de la session Playwright (scraping terminé), comme côté Facebook.
        for ready_deals in pending_batches:
            self._dispatch_analysis_batch(ready_deals, "Kijiji", cycle_stats)

        self._purge_scrape_runs_safely()
        self.logger.info(
            "📊 Résumé du cycle Kijiji : "
            f"{cycle_stats['processed']} traitée(s) (analyse IA), "
            f"{cycle_stats['rejected_prefilter']} rejetée(s) pré-filtre (mot-clé), "
            f"{cycle_stats['out_of_budget']} ignorée(s) (hors budget), "
            f"{cycle_stats['rejected_out_of_radius']} hors rayon de toute ville configurée, "
            f"{cycle_stats['rejected_strict']} hors liste (mode strict), "
            f"{cycle_stats['scrape_failed']} échec(s) de scraping (0 image/prix), "
            f"{cycle_stats['sold_marker']} ignorée(s) (marqueur vente, pas en base), "
            f"{cycle_stats['marked_sold']} annonce(s) existante(s) marquée(s) vendue(s), "
            f"{cycle_stats['duplicate_unchanged'] + cycle_stats['already_rejected']} ignorée(s) (déjà connues), "
            f"{cycle_stats['duplicate_cross_platform']} doublon(s) cross-plateforme."
        )

    def scan_specific_url(self, url):
        """Scan manuel d'une URL précise ("Scanner une URL spécifique") — dispatche vers
        `KijijiScraper` ou `FacebookScraper` selon le domaine de `url` (2026-07-27 : avant
        ce correctif, `FacebookScraper` était utilisé sans condition, y compris pour une
        URL kijiji.ca — échec silencieux, "❓ Impossible de récupérer les informations..."
        générique, notification mal étiquetée "URL Facebook" — signalé par l'utilisateur).
        """
        # Revue R-6-1 : défense en profondeur (l'API filtre déjà) — jamais de navigation vers autre chose
        # qu'une annonce Facebook/Kijiji en https.
        if not is_listing_url(url):
            self.logger.error(f"❌ Scan URL refusé : adresse non autorisée ({str(url)[:120]})")
            NotificationService.notify_scan_url_finished(
                str(url)[:200], user_email=self._user_email, logger=self.logger, outcome="url_refused",
            )
            return
        if not self.offline_mode:
            self.set_status('scanning_url', task_name='scanning_url')
        if self._browser_semaphore:
            # Timeout défensif (2026-08-29) : un `acquire()` bloquant sans limite peut
            # rester bloqué indéfiniment si un autre thread de scan (cycle Facebook/Kijiji
            # planifié) reste accroché sans jamais relâcher son permis (ex: navigateur figé
            # en anti-bot, `close_session()` sans timeout) — sans ce garde-fou, la commande
            # ne loggue jamais rien (le premier log de `scan_specific_url()` côté scraper
            # n'est atteint qu'après l'acquisition) et le statut reste bloqué sur
            # `scanning_url`, symptôme signalé par l'utilisateur ("rien ne revient, rien
            # dans les logs").
            acquired = self._browser_semaphore.acquire(timeout=300)
            if not acquired:
                self.logger.error(
                    "❌ Scan URL abandonné : impossible d'obtenir un navigateur disponible "
                    "après 5 min (tous les créneaux Playwright sont occupés)."
                )
                if not self.offline_mode:
                    self.set_status('idle', task_name='scanning_url')
                return
        is_kijiji = (urlparse(url.strip()).hostname or "").lower().endswith("kijiji.ca")
        # Scan demandé par l'utilisateur : attend son tour, mais n'est jamais retenu par la pause après un blocage.
        facebook_turn = False if is_kijiji else FACEBOOK_GATE.acquire(timeout=300)
        try:
            if not is_kijiji and not facebook_turn:
                self.logger.error("❌ Scan URL abandonné : un autre scan Facebook est en cours depuis plus de 5 min.")
                NotificationService.notify_scan_url_finished(url, user_email=self._user_email, logger=self.logger, outcome="busy")
                return
            source = "Kijiji" if is_kijiji else "Facebook"
            temp_scraper = KijijiScraper(logger=self.logger) if is_kijiji else FacebookScraper({}, {}, logger=self.logger)
            # Coordonnées des villes configurées, pour nearest_configured_city() — même
            # correction que _run_kijiji_scan() (voir sa docstring : `location` Kijiji est
            # souvent une grande sous-région, pas la ville précise), jusqu'ici absente du
            # scan manuel (2026-07-27, corrigé — signalé par l'utilisateur).
            city_display_names = {}
            manual_city_norms, manual_city_points, manual_coordless = [], [], frozenset()
            if is_kijiji and not self.offline_mode:
                configured_cities = self.repo.get_cities()
                # Voir _run_kijiji_scan() : on stocke le libellé d'affichage, pas la clé normalisée.
                city_display_names = self._build_city_display_names(configured_cities)
                manual_city_norms = [ListingParser.normalize_city_name(c['name']) for c in configured_cities if c.get('name')]
                manual_city_points = [
                    (ListingParser.normalize_city_name(c['name']), c['latitude'], c['longitude'], c.get('kijijiRadiusKm') or 0)
                    for c in configured_cities
                    if c.get('name') and self._is_number(c.get('latitude')) and self._is_number(c.get('longitude'))
                ]
                manual_coordless = frozenset(manual_city_norms) - {key for key, *_ in manual_city_points}
            try:
                scan_result = {}
                def handle_manual_deal(listing_data):
                    if is_kijiji:
                        # Préfixe requis avant handle_deal_found() (voir _run_kijiji_scan) :
                        # Facebook et Kijiji utilisent tous deux de simples entiers comme
                        # ID, dans des espaces différents — sans préfixe, une collision
                        # entre les deux sources écraserait la mauvaise annonce.
                        listing_data['id'] = f"kijiji_{listing_data['id']}"
                        # Même borne que le scan planifié (strict) : une annonce hors liste garde son
                        # libellé Kijiji d'origine plutôt qu'une ville configurée lointaine.
                        label = self._kijiji_strict_label(listing_data, manual_city_points, manual_city_norms, manual_coordless)
                        if label:
                            listing_data['location'] = city_display_names.get(label, label)
                    scan_result["outcome"] = self.handle_deal_found(listing_data, is_manual_scan=True, source=source)
                    scan_result["listing_data"] = listing_data
                temp_scraper.scan_specific_url(url, handle_manual_deal)
                if "outcome" not in scan_result and not is_kijiji:
                    scan_result["outcome"] = temp_scraper.last_scan_url_failure
                try:
                    NotificationService.notify_scan_url_finished(
                        url, user_email=self._user_email, logger=self.logger,
                        outcome=scan_result.get("outcome"), listing_data=scan_result.get("listing_data"),
                        source=source,
                    )
                except Exception as e:
                    self.logger.warning(f"Erreur envoi notification scan manuel URL: {e}")
            finally:
                try:
                    temp_scraper.close_session()
                except Exception as e:
                    self.logger.warning(f"Erreur lors de la fermeture du scraper temporaire URL : {e}")
        finally:
            if facebook_turn:
                FACEBOOK_GATE.release()
            if self._browser_semaphore:
                self._browser_semaphore.release()
            if not self.offline_mode:
                self.set_status('idle', task_name='scanning_url')

    def cleanup_sold_listings(self):
        if self.offline_mode or self.is_cleaning: return
        self.logger.info("Démarrage du nettoyage des annonces vendues...")
        threading.Thread(target=self._perform_cleanup, daemon=True).start()

    def _perform_cleanup(self):
        # `_CLEANUP_TURN` : un compte à la fois. Le nettoyage Facebook, espacé, dure jusqu'à 25 min ; tous les comptes
        # le lancent à la même heure et occuperaient sinon tous les emplacements de navigateur.
        self.is_cleaning = True
        with self.cleanup_lock, _CLEANUP_TURN:
            if not self.offline_mode: self.set_status('cleaning', task_name='cleaning')

            if self._browser_semaphore:
                self._browser_semaphore.acquire()
            try:
                try:
                    docs = self.repo.get_active_listings()
                    listings = [{'id': d.id, 'url': d.to_dict().get('link')} for d in docs]
                    # Kijiji (préfixe `kijiji_`, voir _run_kijiji_scan) doit être vérifié avec
                    # KijijiScraper, pas FacebookScraper : une URL Kijiji ne contient jamais
                    # "/marketplace/item/", donc FacebookScraper.check_listing_availability()
                    # la classerait à tort en "redirection détectée" = vendue.
                    fb_listings = [item for item in listings if item['url'] and not item['id'].startswith('kijiji_')]
                    kijiji_listings = [item for item in listings if item['url'] and item['id'].startswith('kijiji_')]
                    self.logger.info(
                        f"Vérification de la disponibilité de {len(fb_listings) + len(kijiji_listings)} annonces actives "
                        f"({len(fb_listings)} Facebook, {len(kijiji_listings)} Kijiji)."
                    )
                    deleted_count = 0
                    pause = FACEBOOK_GATE.cleanup_pause_left()
                    fb_due = [] if pause else FACEBOOK_GATE.pick_for_cleanup(fb_listings)
                    self.logger.info(f"Facebook : {len(fb_due)} annonce(s) à vérifier à ce passage sur {len(fb_listings)}"
                                     + (f" (pause après un blocage, encore {ceil(pause / 3600)} h)." if pause else "."))
                    if fb_due:
                        deleted_count += self._check_listings_availability(FacebookScraper({}, {}, logger=self.logger), fb_due, facebook=True)
                    deleted_count += self._check_listings_availability(KijijiScraper(logger=self.logger), kijiji_listings)
                    self.logger.info(f"Nettoyage terminé. {deleted_count} annonces supprimées.")
                except Exception as e:
                    self.logger.error(f"Erreur durant le nettoyage : {e}", exc_info=True)
            finally:
                if self._browser_semaphore:
                    self._browser_semaphore.release()
                self.is_cleaning = False
                if not self.offline_mode: self.set_status('idle', task_name='cleaning')

    def _check_listings_availability(self, scraper, listings, facebook=False):
        """Vérifie chaque annonce de `listings` via `scraper.check_listing_availability()`,
        marque vendue si indisponible. Ferme toujours `scraper` avant de retourner. Retourne
        le nombre d'annonces marquées vendues. `facebook=True` : pages espacées, tour rendu entre deux pages
        (un scan qui attend passe devant), arrêt dès le premier blocage."""
        max_blocks = 1 if facebook else 3
        delay = CLEANUP_INTERVAL_S if facebook else 0.5
        deleted_count = 0
        consecutive_blocks = 0
        suspects, loaded, aborted = [], 0, False
        try:
            for item in listings:
                if self._is_stop_requested():
                    self.logger.info("🛑 Nettoyage interrompu.")
                    aborted = True
                    break
                turn = facebook and FACEBOOK_GATE.acquire(TURN_TIMEOUT_S)
                try:
                    if facebook and (not turn or FACEBOOK_GATE.cleanup_pause_left()):
                        self.logger.warning("⏸️ Nettoyage Facebook arrêté : " + ("Facebook vient de bloquer un scan." if turn else "tour Facebook occupé depuis 30 min."))
                        aborted = True
                        break
                    available = scraper.check_listing_availability(item['url'])
                finally:
                    if turn:
                        FACEBOOK_GATE.release()
                if facebook:     # même bloquée : une fiche toujours refusée ne doit pas revenir en tête à chaque passage
                    FACEBOOK_GATE.mark_checked(item['url'])
                # Redirection « annonce supprimée » (Facebook anonyme) : mise de côté, décidée en fin de passe.
                # Ne compte ni comme blocage ni comme remise à zéro du compteur.
                if getattr(scraper, 'last_check_suspect', False) is True:
                    suspects.append(item)
                    time.sleep(delay)
                    continue
                if getattr(scraper, 'last_check_loaded', False) is True:
                    loaded += 1
                if getattr(scraper, 'last_check_blocked', False):
                    consecutive_blocks += 1
                    if consecutive_blocks >= max_blocks:
                        self.logger.warning("⚠️ Blocage anti-bot pendant le nettoyage : arrêt, annonces conservées.")
                        aborted = True
                        break
                else:
                    consecutive_blocks = 0
                if not available:
                    self.logger.info(f"   📉 Marquage de l'annonce {item['id']} comme VENDUE.")
                    self.repo.mark_deal_as_sold(item['id'], 'Annonce indisponible ou vendue (détecté par le bot)')
                    deleted_count += 1
                time.sleep(delay)
            if suspects:
                self.logger.info(f"Nettoyage : {loaded} fiche(s) chargée(s) normalement, {len(suspects)} suppression(s) probable(s).")
                # Garde-fou : tout redirigé (IP dégradée) ressemblerait à des suppressions en masse. On ne marque que si
                # au moins autant de fiches se sont chargées normalement que de suspects, et si la passe est allée au bout.
                if aborted or loaded < len(suspects):
                    self.logger.warning(f"⚠️ {len(suspects)} annonce(s) suspecte(s) non marquée(s) ({loaded} fiche(s) chargée(s) normalement) : possible blocage.")
                else:
                    for item in suspects:
                        self.logger.info(f"   📉 Marquage de l'annonce {item['id']} comme VENDUE (redirigée vers l'accueil Marketplace).")
                        self.repo.mark_deal_as_sold(item['id'], 'Annonce supprimée (redirection vers Marketplace)')
                        deleted_count += 1
        finally:
            errors = getattr(scraper, 'availability_errors', 0)
            if errors:
                self.logger.warning(f"⚠️ Nettoyage : {errors}/{len(listings)} vérification(s) en échec (annonces conservées par défaut).")
            try:
                scraper.close_session()
            except Exception as e:
                self.logger.warning(f"Erreur lors de la fermeture du scraper temporaire : {e}")
        return deleted_count

    @staticmethod
    def _build_listing_data_from_row(doc_id, data, prefer_storage_images=False):
        """Reconstruit un `listing_data` (forme attendue par `analyzer.analyze_deal`) à partir
        d'une ligne déjà en base — factorisé pour `process_retry_queue`/`reevaluate_not_promoted`,
        qui ne diffèrent que par la priorité donnée aux URLs Storage (permanentes) vs Facebook
        brutes (voir CLAUDE.md, points d'attention critiques)."""
        image_urls = data.get('imageUrls', [])
        if prefer_storage_images:
            image_urls = data.get('storageImageUrls') or image_urls
        return {
            "title": data.get('title'), "price": data.get('price'),
            "description": data.get('description', ''), "location": data.get('location', 'Inconnue'),
            "imageUrls": image_urls, "imageUrl": data.get('imageUrl'),
            "link": data.get('link'), "id": doc_id,
            **({'latitude': data['latitude'], 'longitude': data['longitude']} if 'latitude' in data else {})
        }

    def process_retry_queue(self):
        """Traite les annonces en attente de réanalyse."""
        if self.offline_mode: return

        docs = list(self.repo.get_retry_queue_listings())
        if not docs:
            return

        self.set_status('reanalyzing', task_name='retry_queue')

        try:
            for doc in docs:
                if self._is_stop_requested():
                    self.logger.info("🛑 File d'attente interrompue.")
                    break

                data = doc.to_dict()
                self.logger.info(f"Réanalyse de l'annonce en file d'attente : {data.get('title')}")

                # R-4-1 : les URL Facebook du CDN expirent, les copies Firebase Storage non.
                listing_data = self._build_listing_data_from_row(doc.id, data, prefer_storage_images=True)

                current_config = self.config_manager.current_config_snapshot
                
                found_keyword = self._check_exclusion(listing_data, current_config)
                if found_keyword:
                    self.logger.info(f"Annonce rejetée par pré-filtrage lors de la réanalyse. Mot-clé : '{found_keyword}'")
                    rejection_analysis = self._create_rejection_analysis(found_keyword)
                    self.repo.update_deal_analysis(doc.id, rejection_analysis)
                    continue 

                try:
                    analysis = self.analyzer.analyze_deal(listing_data, firestore_config=current_config, user_email=self._user_email)
                    if self._is_analysis_error(analysis):
                        # R-4-2 : ne pas écraser l'ancienne analyse par un résultat d'erreur.
                        # Statut INCHANGÉ (`retry_analysis`) : l'annonce reste en file et sera retentée au prochain
                        # cycle ; la passer en `analysis_failed` la sortirait des vues normales sur une panne passagère.
                        self.logger.warning(f"Réanalyse en échec pour {doc.id} : analyse existante conservée, annonce laissée en file.")
                        continue
                    self.repo.update_deal_analysis(doc.id, analysis)
                except Exception as e:
                    self.logger.error(f"Erreur lors de la réanalyse de {doc.id}: {e}")
                    self.repo.update_deal_status(doc.id, 'analysis_failed', str(e))
        finally:
            self.set_status('idle', task_name='retry_queue')

    def reevaluate_not_promoted(self, payload=None):
        """Rattrapage Chantier G (2026-09-19, mirroir de `dev`'s `repository.py::
        reevaluate_not_promoted` côté Firestore — cette branche Postgres n'a pas de
        `backend/repository.py::reevaluate_not_promoted` propre, la classe Firestore n'ayant
        jamais reçu ce chantier) : quand `activeSearchFamilies` change (élargi ou vidé), repromeut
        vers T2/T3 les annonces mises de côté (`verdict == 'NOT_PROMOTED'`) dont la classification
        déjà connue du Portier correspond désormais au filtre actif — sans rappeler le Portier
        (`force_expert=True`, comme `analyze_single_deal`), puisque sa classification reste valide
        (aucune nouvelle photo, aucun nouveau texte)."""
        if self.offline_mode: return

        current_config = self.config_manager.current_config_snapshot
        active_families = (current_config.get('analysisConfig') or {}).get('activeSearchFamilies') or []
        taxonomy = (current_config.get('analysisConfig') or {}).get('taxonomy', DEFAULT_TAXONOMY)

        self.set_status('reevaluating_not_promoted', task_name='reevaluate_not_promoted')
        try:
            docs = list(self.repo.get_not_promoted_listings())
            promoted_count = 0
            for doc in docs:
                if self._is_stop_requested():
                    self.logger.info("🛑 Ré-évaluation des annonces mises de côté interrompue.")
                    break

                data = doc.to_dict()
                # Colonne plate (pas de nesting aiAnalysis côté Postgres, contrairement à
                # Firestore) — voir pg_repository.py::get_not_promoted_listings.
                classification = data.get('gatekeeper_classification')
                matches_active_search = not active_families or matches_active_search_family(
                    routing_classification(classification, taxonomy, self.analyzer._get_taxonomy_index(taxonomy)),
                    active_families)
                if not matches_active_search:
                    continue

                self.logger.info(f"   🔎 Repromotion vers T2/T3 : '{data.get('title')}' (classification '{classification}' correspond au filtre actif).")
                listing_data = self._build_listing_data_from_row(doc.id, data, prefer_storage_images=True)

                try:
                    analysis = self.analyzer.analyze_deal(
                        listing_data, firestore_config=current_config,
                        force_expert=True, user_email=self._user_email,
                    )
                    # force_expert=True saute le Portier et efface gatekeeperBrand/Classification/
                    # Verdict (le Portier n'ayant pas tourné, _attach_gatekeeper_metadata leur
                    # affecte des valeurs vides/MANUAL_RETRY) — on restaure ICI INCONDITIONNELLEMENT
                    # les valeurs déjà connues (seule source de vérité pour cette classification,
                    # aucun nouvel appel Portier ne les regénère), y compris quand elles valent
                    # légitimement None : ne pas le faire laisserait le placeholder MANUAL_RETRY
                    # écraser un gatekeeper_verdict correct mais vide.
                    if self._is_analysis_error(analysis):
                        self.logger.warning(f"Repromotion de {doc.id} en échec ({analysis.get('reasoning')}) : annonce laissée telle quelle.")
                        continue
                    for key, col in GATEKEEPER_FIELD_TO_COLUMN.items():
                        analysis[key] = data.get(col)
                    # Chantier H (porté depuis dev le 2026-09-22) : restaure aussi l'observation
                    # fantôme (`flashliteGatekeeper*`/`qwenGatekeeper*`) — jamais promue en colonne
                    # Postgres dédiée (voir analyzer.py::_attach_gatekeeper_metadata), elle ne vit
                    # que dans `ai_analysis_raw` (JSONB). Sans cette restauration, la repromotion
                    # perdrait silencieusement les données de comparaison Qwen/Gemini déjà
                    # accumulées pour cette annonce.
                    raw = data.get('ai_analysis_raw') or {}
                    shadow_prefixes = ('qwenGatekeeper', 'flashliteGatekeeper')
                    for key, value in raw.items():
                        if key.startswith(shadow_prefixes):
                            analysis[key] = value
                    self.repo.update_deal_analysis(doc.id, analysis)
                    promoted_count += 1
                except Exception as e:
                    self.logger.error(f"Erreur lors de la repromotion de {doc.id}: {e}")
                    self.repo.update_deal_status(doc.id, 'analysis_failed', str(e))

            self.logger.info(f"Ré-évaluation terminée : {promoted_count}/{len(docs)} annonce(s) repromue(s) vers T2/T3.")
        finally:
            self.set_status('idle', task_name='reevaluate_not_promoted')

    def reanalyze_all_listings(self):
        """Marque toutes les annonces actives pour réanalyse."""
        if self.offline_mode: return
        
        if not self.offline_mode:
            self.set_status('reanalyzing_all', task_name='reanalyzing_all')
        
        try:
            self.logger.info("Démarrage de la réanalyse de TOUTES les annonces...")
            count = self.repo.mark_all_for_reanalysis()
            self.logger.info(f"{count} annonces marquées pour réanalyse. Elles seront traitées par le thread de surveillance.")
        except Exception as e:
            self.logger.error(f"Erreur lors de la demande de réanalyse globale : {e}", exc_info=True)
        finally:
            if not self.offline_mode:
                self.set_status('idle', task_name='reanalyzing_all')

    def _geocode_nominatim(self, city_name: str) -> dict | None:
        """Retourne {'lat': float, 'lon': float} via Nominatim (OSM), ou None.
        Essaie plusieurs variantes du nom sans restriction géographique forcée."""
        headers = {"User-Agent": "GuitarHunter/1.0"}
        # On essaie d'abord le nom tel quel (le plus probable pour des villes internationales)
        # Puis des variantes avec suffixes si on est au Canada (historique)
        variants = city_name_variants(city_name)
        
        # Stratégie de recherche élargie
        search_queries = [
            city_name, # Global first
            city_name + ", France",
            city_name + ", Canada",
            city_name + ", USA",
            city_name + ", Quebec"
        ]

        for query in search_queries:
            params = {"q": query, "format": "json", "limit": 1}
            
            try:
                resp = requests.get(
                    "https://nominatim.openstreetmap.org/search",
                    params=params,
                    headers=headers,
                    timeout=10,
                )
                resp.raise_for_status()
                results = resp.json()
                if results:
                    res = results[0]
                    return {"lat": float(res["lat"]), "lon": float(res["lon"])}
            except Exception as e:
                self.logger.warning(f"Erreur Nominatim pour '{query}': {e}")
            
            time.sleep(1) # Respect Nominatim usage policy
            
        return None

    def add_city_auto(self, city_payload):
        """`city_payload` : soit une simple chaîne (comportement historique, avant le sélecteur
        de suggestions du frontend — recherche Facebook/Nominatim en aveugle, sans indice de
        région), soit un dict `{name, latitude, longitude, region_hint}` produit par la sélection
        explicite de l'utilisateur (ex: via Nominatim/Photon côté frontend) :
        - `latitude`/`longitude` : coordonnées déjà confirmées visuellement par l'utilisateur —
          priorité ABSOLUE sur toute coordonnée devinée (Facebook ou Nominatim), voir plus bas.
        - `region_hint` : texte de région/pays (ex: "Québec, Canada") transmis à `CityFinder`
          pour choisir la bonne suggestion Facebook parmi toutes celles proposées, plutôt que de
          cliquer la première aveuglément (voir `city_finder.py`, correctif 2026-08-26 suite au
          city_id de "Saint-Lambert" qui s'est révélé être un homonyme hors Québec).
        """
        if self.offline_mode: return
        if isinstance(city_payload, dict):
            city_name = city_payload.get('name')
            confirmed_lat = city_payload.get('latitude')
            confirmed_lon = city_payload.get('longitude')
            region_hint = city_payload.get('region_hint')
        else:
            city_name = city_payload
            confirmed_lat = confirmed_lon = region_hint = None
        self.logger.info(f"Tentative d'ajout de la ville: {city_name}")

        # Dédoublonnage sur le catalogue partagé (nom). Comparaison sur la clé canonique
        # (`normalize_city_key`, insensible aux accents/casse/tirets/abréviations Saint-St —
        # miroir de la clé utilisée côté stats, voir `backend/cities.py`) plutôt qu'un simple
        # `.lower()` : un `.lower()` seul laissait passer des graphies quasi identiques
        # ("Montréal" vs "montreal") comme deux villes distinctes, créant un doublon au
        # catalogue (trouvé 2026-09-27, voir backend/scripts/audit_city_catalog_duplicates.py).
        catalog = self.repo.get_all_catalog_cities()
        target_key = normalize_city_key(city_name)
        existing_id_by_name = None
        for city_id_key, data in catalog.items():
            if normalize_city_key(data.get('name', '')) == target_key:
                existing_id_by_name = city_id_key
                break

        # Si ville déjà dans le catalogue par nom ET coords complètes → juste activer
        if existing_id_by_name:
            existing_data = catalog[existing_id_by_name]
            if existing_data.get('latitude') is not None and existing_data.get('longitude') is not None:
                self.logger.info(f"Ville '{city_name}' déjà dans le catalogue (id={existing_id_by_name}). Activation pour cet user.")
                self.repo.set_city_user_pref(existing_id_by_name, True)
                return True
            else:
                self.logger.info(f"Ville '{city_name}' dans le catalogue mais sans coordonnées. Lancement CityFinder pour enrichissement...")

        if self._browser_semaphore:
            self._browser_semaphore.acquire()
        turn = FACEBOOK_GATE.acquire(timeout=300)
        try:
            if not turn:
                raise RuntimeError("Facebook est occupé par un autre scan depuis plus de 5 min : réessaie plus tard.")
            temp_scraper = FacebookScraper({}, {}, logger=self.logger)
            try:
                # CityFinder v2 (2026-10-23) VÉRIFIE l'ID avant de le rendre (sonde du fil de la ville) :
                # coordonnées confirmées par l'utilisateur + coordonnées fiables du catalogue servent à
                # départager des homonymes de la même province. Un ID non vérifié (ambigu, indéterminé,
                # introuvable) revient `None` -> la ville n'est PAS enregistrée (voir l'exception plus bas).
                city_id, city_coords, matched_label, matched_confidently = CityFinder.find_city_id_and_coords(
                    temp_scraper, city_name, region_hint=region_hint,
                    expected_coords=(confirmed_lat, confirmed_lon) if confirmed_lat is not None and confirmed_lon is not None else None,
                    gazetteer=trusted_gazetteer(list(catalog.values())),
                )
            finally:
                temp_scraper.close_session()
        finally:
            if turn:
                FACEBOOK_GATE.release()
            if self._browser_semaphore:
                self._browser_semaphore.release()

        if city_id:
            # Dédoublonnage sur l'ID Facebook
            city_id_str = str(city_id)
            in_catalog = city_id_str in catalog or existing_id_by_name is not None
            target_id = city_id_str if city_id_str in catalog else (existing_id_by_name or city_id_str)

            # --- GESTION DES COORDONNÉES ---
            # Priorité 1 : coordonnées déjà confirmées par l'utilisateur (sélection explicite
            #              d'une suggestion Nominatim/Photon côté frontend) — jamais remplacées
            #              par une devinette, c'est la source la plus fiable possible.
            # Priorité 2 : coordonnées extraites de l'URL Facebook (souvent absentes en pratique).
            # Priorité 3 : Nominatim en aveugle (repli historique, seulement si aucune des deux
            #              autres sources n'est disponible — ex: ancien payload en simple chaîne).
            coords_from_blind_geocode = False
            if confirmed_lat is not None and confirmed_lon is not None:
                final_coords = {'lat': confirmed_lat, 'lon': confirmed_lon}
                self.logger.info(f"Utilisation des coordonnées déjà confirmées par l'utilisateur pour '{city_name}': {final_coords}")
            elif city_coords:
                final_coords = city_coords
                self.logger.info(f"Utilisation des coords Facebook pour '{city_name}': {final_coords}")
            else:
                self.logger.info(f"Pas de coords confirmées ni FB pour '{city_name}', tentative Nominatim (repli)...")
                final_coords = self._geocode_nominatim(city_name)
                coords_from_blind_geocode = final_coords is not None

            if not final_coords:
                self.logger.warning(f"Aucune coordonnée trouvée pour '{city_name}'. Ville ajoutée sans coordonnées.")

            # `needsReview` : deux sources possibles, jamais bloquantes (le city_id reste
            # indispensable au scraper), juste un signal à vérifier manuellement dans l'app.
            # 1) la suggestion Facebook cliquée ne correspondait pas à l'indice de région fourni —
            #    le city_id lui-même est peut-être un homonyme (voir docstring plus haut).
            # 2) les coordonnées viennent du repli Nominatim en aveugle (Priorité 3 ci-dessus,
            #    sans indice régional) : Nominatim retourne son 1er résultat sans distinction de
            #    pays (volontaire — cet outil sert aussi à des villes hors Québec/Canada, voir
            #    `_geocode_nominatim`), donc un homonyme lointain (ex: "Saint-Lambert" -> France,
            #    voir `run_once.py` 2026-08-25/2026-09-08) passe sans être détecté autrement.
            needs_review = (bool(region_hint) and not matched_confidently) or coords_from_blind_geocode

            city_data = {'name': city_name, 'id': city_id_str}
            if target_id != city_id_str:
                # Le nom existe déjà au catalogue sous un autre identifiant (ID texte hérité, ID erroné...) :
                # on garde cette ligne (clé primaire, préférences utilisateurs) et on lui attache l'ID
                # Facebook VÉRIFIÉ — avant ce correctif, l'ID trouvé par CityFinder était simplement ignoré.
                city_data['fbLocationId'] = city_id_str
            if final_coords:
                city_data.update({'latitude': final_coords['lat'], 'longitude': final_coords['lon']})
            if needs_review:
                city_data['needsReview'] = True
                if coords_from_blind_geocode:
                    self.logger.warning(
                        f"'{city_name}' marquée needsReview : coordonnées obtenues via le repli Nominatim "
                        f"en aveugle (aucun indice régional), à vérifier manuellement — voir {final_coords}."
                    )
                else:
                    self.logger.warning(
                        f"'{city_name}' marquée needsReview : suggestion Facebook cliquée ('{matched_label}') "
                        f"ne correspond pas à l'indice de région fourni ('{region_hint}')."
                    )
            elif in_catalog and matched_confidently and not coords_from_blind_geocode:
                # Ville DÉJÀ au catalogue, peut-être marquée « à vérifier » (ID homonyme, géocodage en aveugle) : son ID
                # Facebook vient d'être VÉRIFIÉ par CityFinder, et ses coordonnées sont confirmées — le signal doit tomber.
                # (Sans cette ligne, `add_city_to_catalog` ne touche que les champs présents : le drapeau restait posé.)
                city_data['needsReview'] = False

            if in_catalog:
                self.logger.info(f"ID {target_id} déjà dans le catalogue. Mise à jour et activation.")
                self.repo.add_city_to_catalog(target_id, city_data)
            else:
                self.logger.info(f"Nouvelle ville {city_name} (id={city_id_str}). Ajout au catalogue partagé...")
                city_data['createdBy'] = self._user_id  # created_at : défaut SQL now()
                self.repo.add_city_to_catalog(city_id_str, city_data)

            self.repo.set_city_user_pref(target_id, True)
            self.logger.info(f"Ville {city_name} prete dans le catalogue.")
            return True
        else:
            self.logger.warning(f"Impossible de trouver l'ID pour la ville {city_name}.")
            raise Exception(
                f"Impossible de vérifier l'ID Facebook de la ville '{city_name}' (aucune suggestion fiable) : "
                f"ville non ajoutée plutôt qu'enregistrée avec un ID douteux. Détail dans les logs du bot."
            )

    def clear_logs(self, _=None):
        if self.offline_mode:
            self.logger.warning("Cannot clear logs in offline mode.")
            return
        self.logger.info("--- COMMANDE REÇUE : Effacement des logs ---")
        try:
            deleted_count = self.repo.delete_all_logs()
            self.logger.info(f"--- {deleted_count} logs ont été supprimés avec succès. ---")
        except Exception as e:
            self.logger.error(f"Erreur lors de la suppression des logs: {e}", exc_info=True)
            raise

    def analyze_single_deal(self, payload):
        """Analyse une annonce spécifique à la demande."""
        if self.offline_mode: return
        
        deal_id = payload.get('dealId')
        force_expert = payload.get('forceExpert', False)
        user_comment = payload.get('userComment') or None

        if not deal_id:
            self.logger.error("analyze_single_deal: dealId manquant dans le payload.")
            return

        self.logger.info(f"Demande d'analyse manuelle pour l'annonce {deal_id} (Force Expert: {force_expert}, Commentaire: {'oui' if user_comment else 'non'})")
        
        deal_data = self.repo.get_deal_by_id(deal_id)
        if not deal_data:
            self.logger.error(f"Annonce {deal_id} introuvable en base.")
            return
        # update_deal_analysis n'enregistre plus le match lui-même (correctif 2026-09-20,
        # voir sa docstring) — cette demande explicite de l'utilisateur est un vrai signal
        # d'intérêt, à enregistrer ici.
        self.repo.record_deal_match(deal_id)

        listing_data = {
            "title": deal_data.get('title'),
            "price": deal_data.get('price'),
            "description": deal_data.get('description', ''),
            "location": deal_data.get('location', 'Inconnue'),
            "imageUrls": deal_data.get('storageImageUrls') or deal_data.get('imageUrls', []),
            "imageUrl": deal_data.get('imageUrl'),
            "link": deal_data.get('link'),
            "id": deal_id,
            **({'latitude': deal_data['latitude'], 'longitude': deal_data['longitude']} if 'latitude' in deal_data else {})
        }

        current_config = self.config_manager.current_config_snapshot
        
        try:
            analysis = self.analyzer.analyze_deal(
                listing_data, firestore_config=current_config, force_expert=force_expert,
                user_comment=user_comment, user_email=self._user_email
            )
            if self._is_analysis_error(analysis):
                # Même garde que process_retry_queue : un échec de modèle n'écrase pas l'analyse existante.
                self.logger.warning(f"Analyse manuelle de {deal_id} en échec ({analysis.get('reasoning')}) : analyse existante conservée.")
                return
            self.repo.update_deal_analysis(deal_id, analysis)
            self.logger.info(f"Analyse manuelle terminée pour {deal_id}.")
        except Exception as e:
            self.logger.error(f"Erreur lors de l'analyse manuelle de {deal_id}: {e}", exc_info=True)
            self.repo.update_deal_status(deal_id, 'analysis_failed', str(e))

    def purge_rejected_images(self):
        """Politique de cycle de vie : purge les images des deals rejetés anciens."""
        if self.offline_mode: return
        self.logger.info(f"--- Démarrage de la purge des images (rétention: {IMAGE_RETENTION_REJECTED_DAYS}j) ---")
        try:
            count = self.repo.purge_rejected_images(retention_days=IMAGE_RETENTION_REJECTED_DAYS)
            self.logger.info(f"--- Purge terminée : {count} image(s) supprimée(s). ---")
        except Exception as e:
            self.logger.error(f"Erreur lors de la purge des images: {e}", exc_info=True)
