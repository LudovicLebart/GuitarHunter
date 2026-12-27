"""Santé des scrapers (Facebook / Kijiji) : classification de chaque scan et décision d'alerte.

Fonctions PURES (aucune base, aucun réseau) — l'enregistrement en base vit dans
`PostgresRepository.record_scrape_run()` et l'envoi de l'alerte dans
`NotificationService.notify_scrape_health()`, câblés par `bot.py`.

Principe : un ÉCHEC signifie « le scraper est cassé », jamais « il n'y a pas d'annonce ». Un scan qui
voit des cartes mais n'en garde aucune est `ok` (une petite ville peut n'avoir aucune nouvelle
guitare), et une recherche que le site déclare vide est `no_results` : ni l'un ni l'autre n'alerte. Cas d'école qui a motivé ce module : l'ID Facebook de Bromont pointait sur Bromont-Lamothe
(France) — 82 cartes vues, 100 % hors liste, 0 gardée, sans la moindre alerte (journal 2026-10).
"""
import math
import re
import unicodedata
from collections import Counter

OK = "ok"
NO_RESULTS = "no_results"            # 0 carte, et le site répond lui-même « aucune annonce » : PAS un échec
NO_CARDS = "no_cards"                # 0 carte vue sans ce message : page non chargée / sélecteur cassé
GEO_MISMATCH = "geo_mismatch"        # presque toutes les cartes hors liste : mauvaise ville recherchée
BLOCKED = "blocked"                  # redirection login / captcha
DETAIL_DEGRADED = "detail_degraded"  # fiches détail sans photo (gating, page dégradée)
ERROR = "error"                      # exception pendant le scan

FAILURE_OUTCOMES = (NO_CARDS, GEO_MISMATCH, BLOCKED, DETAIL_DEGRADED, ERROR)

# Seuils de classification (un petit nombre de cartes suffit : on mesure une PROPORTION).
GEO_MIN_CARDS = 5
GEO_OUT_OF_LIST_RATIO = 0.9
# Carte « hors liste » mais proche de la ville cherchée (même région affichée, ou GPS à moins de
# NEAR_TARGET_KM) : preuve que l'ID vise la bonne zone (2026-12-20, alertes Paris à tort quand le fil
# ne montre que la banlieue : « Saint-Denis, IDF », « Versailles, IDF »…).
NEAR_TARGET_KM = 80.0
DETAIL_MIN_DEALS = 3
DETAIL_NO_PHOTO_RATIO = 0.5

# Seuils d'alerte.
ALERT_CONSECUTIVE = 3        # N échecs de suite pour une même (source, ville)
ALERT_WINDOW = 10            # ou, sur les N derniers scans...
ALERT_WINDOW_MIN_RUNS = 6    # ...(au moins 6 scans connus)...
ALERT_FAILURE_RATIO = 0.5    # ...au moins 50 % d'échecs
ALERT_COOLDOWN_HOURS = 6     # délai minimal entre deux alertes d'une même (source, ville)

# Ce que chaque échec veut dire, en clair, dans l'alerte (« pas d'annonces » ou « mis dehors » ?).
OUTCOME_LABELS = {
    BLOCKED: "bot mis dehors par le site",
    NO_CARDS: "page ouverte mais illisible",
    GEO_MISMATCH: "mauvaise ville",
    DETAIL_DEGRADED: "fiches sans photo",
    ERROR: "erreur pendant le scan",
}

# Message de Facebook quand une recherche n'a aucun résultat. Français relevé le 2026-12-27 dans une session
# connectée (« Aucune annonce trouvée pour « … » dans un rayon de 65 kilomètres ») ; le scraper est anonyme mais
# en fr-CA. La forme anglaise n'a pas été vérifiée. Non reconnu -> `no_cards`, jamais un faux « aucune annonce ».
_EMPTY_SEARCH = re.compile(r"\baucune annonce trouvée\b|\bno listings found\b", re.IGNORECASE)

REPAIR_HINTS = {
    GEO_MISMATCH: (
        "L'ID Facebook de cette ville pointe probablement sur une autre ville (homonyme à l'étranger). "
        "Vérifier : python -m backend.scripts.list_fb_city_candidates --names \"{city}\" --try-all"
    ),
    BLOCKED: "Le site met le bot dehors (connexion ou contrôle exigé) : ce n'est pas un manque d'annonces. Attendre ; si ça dure, revoir le rythme des scans.",
    NO_CARDS: "La page s'ouvre mais aucune annonce n'y est lisible : page incomplète ou modifiée. Consulter les logs du scan.",
    DETAIL_DEGRADED: "Les fiches détail n'ont pas de photos : page dégradée (gating Facebook non authentifié ?). Consulter les logs.",
    ERROR: "Exception pendant le scan. Consulter les logs (journalctl / LogViewer) pour la trace.",
}


def classify_facebook(scan_result, exception=None):
    """(outcome, detail) d'un scan Facebook à partir du dict de `FacebookScraper.scan_marketplace()`."""
    if exception is not None:
        return ERROR, str(exception)[:300]
    if scan_result.get("error"):
        return ERROR, str(scan_result["error"])[:300]
    if scan_result.get("anti_bot_blocked"):
        return BLOCKED, "redirection login/captcha"
    cards = scan_result.get("total_cards_seen", 0) or 0
    if cards == 0:
        if scan_result.get("empty_search"):
            return NO_RESULTS, "le site répond : aucune annonce"
        return NO_CARDS, "0 carte vue"
    out_of_list = scan_result.get("rejected_out_of_list", 0) or 0
    no_location = scan_result.get("dropped_no_location", 0) or 0
    # Une carte de la ville cherchée prouve que l'ID est le bon : un compte à une seule ville (Paris)
    # a naturellement ~90 % de cartes de banlieue « hors liste » sans que le scraper soit cassé.
    in_list = cards - out_of_list - no_location
    # Toute une page de banlieue (Paris, 2026-12) : aucune carte « Paris », mais des cartes de la même
    # région que la ville cherchée. Un homonyme lointain (Paris, ON) n'en a aucune.
    near_target = scan_result.get("rejected_near_target", 0) or 0
    if cards >= GEO_MIN_CARDS and in_list <= 0 and near_target <= 0 and out_of_list / cards >= GEO_OUT_OF_LIST_RATIO:
        return GEO_MISMATCH, f"{out_of_list}/{cards} cartes hors liste de villes"
    deals = scan_result.get("deals") or []
    if len(deals) >= DETAIL_MIN_DEALS:
        no_photo = sum(1 for d in deals if not d.get("imageUrls"))
        if no_photo / len(deals) >= DETAIL_NO_PHOTO_RATIO:
            return DETAIL_DEGRADED, f"{no_photo}/{len(deals)} fiches sans photo"
    return OK, ""


def is_empty_search_text(text):
    """`True` si le texte de la page dit que la recherche n'a aucun résultat (espaces insécables compris)."""
    return bool(_EMPTY_SEARCH.search(" ".join(text.split()))) if isinstance(text, str) else False


def outcome_label(code):
    return OUTCOME_LABELS.get(code, code)


def region_code(label):
    """Région d'un lieu de carte, normalisée pour comparaison : « Saint-Denis, IDF » -> « idf »,
    « Paris, Île-de-France » -> « ile de france »… `""` si absente."""
    if not label or "," not in str(label):
        return ""
    region = str(label).split(",", 1)[1].strip().lower().replace("-", " ")
    return unicodedata.normalize("NFD", region).encode("ascii", "ignore").decode("ascii")


def _distance_km(lat1, lon1, lat2, lon2):
    """Haversine, recopiée ici pour garder ce module sans dépendance (importer `backend.scraping`
    chargerait Playwright et créerait un import circulaire avec `scraping/core.py`)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# Noms complets de région écrits par d'autres sources, ramenés au code affiché par Facebook.
_REGION_CODES = {"ile de france": "idf", "quebec": "qc", "ontario": "on"}


def _canonical_region(code):
    return _REGION_CODES.get(code, code)


def is_near_target(card_location, target_region, card_coords=None, target_coords=None, radius_km=NEAR_TARGET_KM):
    """`True` si une carte écartée (hors liste de villes) est pourtant proche de la ville cherchée :
    même région affichée que celle de la ville cherchée (`target_region`, ex. « IDF »), ou coordonnées
    GPS (fiche détail) à moins de `radius_km`. Sans région connue ni GPS, on ne conclut pas (`False`)."""
    if card_coords and target_coords:
        try:
            points = [float(target_coords[0]), float(target_coords[1]), float(card_coords["lat"]), float(card_coords["lng"])]
        except (KeyError, TypeError, IndexError, ValueError):
            points = None
        if points and _distance_km(*points) <= radius_km:
            return True
    wanted = _canonical_region(region_code(f", {target_region}") if target_region else "")
    if not wanted:
        return False
    return _canonical_region(region_code(card_location)) == wanted


def classify_kijiji(last_scan, exception=None):
    """(outcome, detail) d'un scan Kijiji à partir de `KijijiScraper.last_scan`
    ({"blocked": bool, "error": str|None, "cards_seen": int})."""
    if exception is not None:
        return ERROR, str(exception)[:300]
    last_scan = last_scan or {}
    if last_scan.get("blocked"):
        return BLOCKED, "redirection login/captcha"
    if last_scan.get("error"):
        return ERROR, str(last_scan["error"])[:300]
    if (last_scan.get("cards_seen") or 0) == 0:
        return NO_CARDS, "0 annonce lue"
    return OK, ""


def should_alert(outcomes):
    """Décide s'il faut alerter pour une (source, ville).

    `outcomes` : codes des scans connus, du PLUS RÉCENT au plus ancien.
    Retourne (alerter: bool, code dominant: str|None, nombre d'échecs récents: int).
    Jamais d'alerte si le scan le plus récent est `ok` (2026-12-20) : on n'alerte que sur un échec.
    """
    if not outcomes:
        return False, None, 0
    # Le scan qui vient de se terminer a réussi : pas d'alerte, même si la fenêtre garde des échecs
    # plus anciens. Sinon le premier scan réussi après un correctif déclenche une alerte comptant les
    # échecs d'AVANT le correctif (Paris, 2026-12-20 21:10 UTC : « 7 échecs », dernier succès à la même minute).
    if outcomes[0] not in FAILURE_OUTCOMES:
        return False, None, 0

    consecutive = 0
    for o in outcomes:
        if o in FAILURE_OUTCOMES:
            consecutive += 1
        else:
            break
    if consecutive >= ALERT_CONSECUTIVE:
        dominant = Counter(outcomes[:consecutive]).most_common(1)[0][0]
        return True, dominant, consecutive

    window = outcomes[:ALERT_WINDOW]
    failures = [o for o in window if o in FAILURE_OUTCOMES]
    if len(window) >= ALERT_WINDOW_MIN_RUNS and len(failures) / len(window) >= ALERT_FAILURE_RATIO:
        return True, Counter(failures).most_common(1)[0][0], len(failures)
    return False, None, len(failures)


def repair_hint(code, city):
    return REPAIR_HINTS.get(code, "Consulter les logs.").format(city=city)
