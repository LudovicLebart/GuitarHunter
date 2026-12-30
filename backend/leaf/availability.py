"""Repérer les annonces Leaf vendues ou retirées en regardant leur PAGE, au lieu d'attendre qu'elles vieillissent.

- Kijiji et AutoHebdo (`check_sites`) : une annonce active qui n'est plus dans une recherche réussie est relue une fois par simple requête.
- Facebook (`check_facebook`) : quelques pages par jour, les mieux notées d'abord, au rythme commun de `facebook_gate` (une session à la fois,
  pages espacées, pause après un blocage) ; arrêt au premier blocage. La même visite rapporte le texte complet de la fiche.

Règle : une annonce n'est marquée vendue que sur une preuve. Une redirection Facebook « peut-être supprimée » n'en est une que si une annonce
TÉMOIN, vue en ligne au dernier passage, se charge normalement juste après (sinon c'est peut-être la session qui est bloquée).
Le compteur de pages et la date de chaque vérification sont en base (`analysis.availability`) : un redémarrage du bot ne remet rien à zéro."""
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from backend.leaf.normalize import is_sold_title, normalize_text
from backend.leaf.settings import SETTINGS
from backend.leaf.sources import BlockedError, fetch_page

_SITES, _FB = SETTINGS["disponibilite"]["sites"], SETTINGS["disponibilite"]["facebook"]
ONLINE, GONE, UNKNOWN, BLOCKED = "online", "gone", "unknown", "blocked"


def site_state(source: str, source_id: str, status: int, final_url: str, title: str = "") -> str:
    """État d'une annonce Kijiji/AutoHebdo d'après la réponse du site. Il faut une preuve dans les DEUX sens : une page d'accueil ou une page
    anti-robot (réponse 200 elle aussi) ne dit ni « vendue » ni « en ligne »."""
    rule = _SITES[source]
    if status in (404, 410):
        return GONE
    if status != 200:
        return UNKNOWN
    url = (final_url or "").lower()
    if any(mark in url for mark in rule["adresse_retiree"]):
        return GONE
    if not source_id or source_id.lower() not in url or _SITES["titre_attendu"] not in normalize_text(title):
        return UNKNOWN
    return GONE if is_sold_title(title) else ONLINE


def due_facebook(rows: Sequence[Dict[str, Any]], now: datetime, seats: int) -> List[Dict[str, Any]]:
    """Annonces à visiter : jamais vérifiées ou vérifiées depuis assez longtemps pour leur groupe, les plus prometteuses d'abord."""
    ages = _FB["revue_apres_jours"]
    order = list(ages)

    def waiting(row):
        checked = row.get("checked_at")
        return checked is None or now - checked >= timedelta(days=ages.get(row.get("note_group"), max(ages.values())))

    def rank(row):
        group = row.get("note_group")
        return (order.index(group) if group in order else len(order), -(row.get("note_score") or 0), row["id"])
    return sorted((r for r in rows if r.get("link") and waiting(r)), key=rank)[:max(0, seats)]


def pick_witness(rows: Sequence[Dict[str, Any]], chosen: Set[str], now: datetime) -> Optional[Dict[str, Any]]:
    """Annonce vue en ligne le plus récemment par la recherche (hors de celles à vérifier), ou None."""
    fresh = [r for r in rows if r["id"] not in chosen and r.get("link") and r.get("last_seen_at")
             and now - r["last_seen_at"] <= timedelta(hours=_FB["temoin_vu_depuis_h"])]
    return max(fresh, key=lambda r: r["last_seen_at"], default=None)


class AvailabilityChecker:
    def __init__(self, repo, user_id: str, logger: Optional[logging.Logger] = None, browser_guard: Optional[Any] = None, stop: Optional[Any] = None,
                 fetch: Callable[[str], Tuple[int, str, str]] = fetch_page, scraper_factory: Optional[Callable[[logging.Logger], Any]] = None,
                 gate: Optional[Any] = None, sleep: Callable[[float], None] = time.sleep):
        self.repo, self.user_id, self.log = repo, user_id, logger or logging.getLogger(__name__)
        self._guard, self._stop, self._fetch, self._factory, self._gate, self._sleep = browser_guard, stop, fetch, scraper_factory, gate, sleep

    def _record(self, row: Dict[str, Any], state: str) -> None:
        self.repo.store_availability(row["id"], state)
        if state == GONE:
            self.repo.mark_sold([row["id"]])
            self.log.info(f"[Leaf] Annonce {row['id'][-12:]} vendue ou retirée (page vérifiée).")

    # ------------------------------------------------------------------ Kijiji, AutoHebdo

    def check_sites(self, healthy_sources: Sequence[str], seen_ids: Set[str]) -> int:
        """Annonces absentes d'une recherche RÉUSSIE : leur page est relue (plafond par passage). Retourne le nombre marqué vendu."""
        now, gone = datetime.now(timezone.utc), 0
        wait = timedelta(hours=_SITES["attente_entre_verifications_h"])
        for source in healthy_sources:
            if not isinstance(_SITES.get(source), dict):
                continue
            rows = [r for r in self.repo.availability_rows(self.user_id, source) if r["id"] not in seen_ids and r.get("link")
                    and (r["checked_at"] is None or now - r["checked_at"] >= wait)]
            for row in sorted(rows, key=lambda r: r["last_seen_at"])[:_SITES["max_par_passage"]]:
                try:
                    state = site_state(source, row["source_id"], *self._fetch(row["link"]))
                except BlockedError as e:
                    self.log.warning(f"[Leaf] {source} refuse la vérification des annonces : arrêt ({e}).")
                    break
                except Exception as e:
                    self.log.info(f"[Leaf] Vérification impossible ({row['id'][-12:]}) : {e}")
                    continue
                self._record(row, state)
                if state == ONLINE:
                    self.repo.touch_seen([row["id"]])            # toujours en ligne : elle ne doit pas vieillir jusqu'à « vendue »
                gone += state == GONE
        return gone

    # ------------------------------------------------------------------ Facebook

    def check_facebook(self) -> Dict[str, Any]:
        """Une visite groupée, au plus `max_pages_par_jour` sur 24 h (témoin compris). {'pages', 'gone', 'texts': {id: champs lus}, 'blocked'}."""
        out: Dict[str, Any] = {"pages": 0, "gone": 0, "texts": {}, "blocked": False}
        seats = _FB["max_pages_par_jour"] - self.repo.count_facebook_checks()
        if seats < _FB["min_pages_par_visite"]:
            return out
        now, rows = datetime.now(timezone.utc), self.repo.availability_rows(self.user_id, "facebook")
        due = due_facebook(rows, now, seats - 1)                 # une place gardée pour le témoin
        if not due:
            return out
        gate = self._gate or _default_gate()
        if gate.cleanup_pause_left():
            self.log.info("[Leaf] Vérification Facebook reportée : pause après un blocage.")
            return out
        guard_wait = SETTINGS["rythme"]["attente_navigateur_s"]
        if self._guard and not self._guard.acquire(timeout=guard_wait):
            self.log.info("[Leaf] Vérification Facebook reportée : navigateurs occupés.")
            return out
        scraper = None
        try:
            scraper = (self._factory or _default_scraper)(self.log)
            self._visit(scraper, gate, due, pick_witness(rows, {r["id"] for r in due}, now), guard_wait, out)
        finally:
            if scraper is not None:
                try:
                    scraper.close_session()
                except Exception as e:
                    self.log.debug(f"[Leaf] Fermeture du navigateur : {e}")
            if self._guard:
                self._guard.release()
        self.log.info(f"[Leaf] Vérification Facebook : {out['pages']} page(s), {out['gone']} annonce(s) vendue(s) ou retirée(s)"
                      + (", arrêt sur un blocage." if out["blocked"] else "."))
        return out

    def _open(self, scraper, gate, row, turn_wait, out) -> str:
        """Visite UNE fiche à son tour. `suspect` = redirection qui ressemble à une suppression."""
        if not gate.acquire(timeout=turn_wait):
            return "busy"
        try:
            available = scraper.check_listing_availability(row["link"])
        finally:
            gate.release()
        out["pages"] += 1
        if getattr(scraper, "last_check_blocked", False):
            return BLOCKED
        if getattr(scraper, "last_check_suspect", False):
            return "suspect"
        if not available:
            return GONE
        return ONLINE if getattr(scraper, "last_check_loaded", False) else UNKNOWN

    def _visit(self, scraper, gate, due, witness, turn_wait, out) -> None:
        suspects, loaded = [], 0
        for i, row in enumerate(due):
            if self._stop is not None and self._stop.is_set():
                return
            if i:
                self._sleep(_FB["pause_entre_pages_s"])
            state = self._open(scraper, gate, row, turn_wait, out)
            if state == "busy":
                break
            if state == BLOCKED:
                self._record(row, BLOCKED)                       # comptée, et elle ne revient pas en tête à la prochaine visite
                out["blocked"] = True
                return
            if state == "suspect":
                suspects.append(row)
                self._record(row, UNKNOWN)                       # page ouverte : comptée tout de suite, même si la visite s'arrête avant le témoin
                continue
            loaded += state == ONLINE
            self._record(row, state)
            out["gone"] += state == GONE
            page = getattr(scraper, "last_page", None)
            if state == ONLINE and page:
                out["texts"][row["id"]] = page
        if not suspects:
            return
        if witness is not None:
            self._sleep(_FB["pause_entre_pages_s"])
            state = self._open(scraper, gate, witness, turn_wait, out)
            if state != "busy":
                self._record(witness, state if state in (ONLINE, GONE, BLOCKED) else UNKNOWN)
            proven = state == ONLINE
            out["blocked"] = state == BLOCKED
        else:
            proven = loaded >= len(suspects)
        for row in suspects if proven else ():
            self._record(row, GONE)
            out["gone"] += 1
        if not proven:
            self.log.warning(f"[Leaf] {len(suspects)} annonce(s) peut-être retirée(s), non marquée(s) : aucune fiche témoin ne s'est chargée.")


def _default_gate():
    from backend.facebook_gate import FACEBOOK_GATE
    return FACEBOOK_GATE


def _default_scraper(logger: logging.Logger):
    from backend.leaf.sources.facebook import make_checker
    return make_checker(logger)
