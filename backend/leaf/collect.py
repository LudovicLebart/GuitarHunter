"""Lecture des sources Leaf pour un passage : Kijiji et AutoHebdo en HTTP simple, Facebook par le navigateur partagé (sorti de `hunter.py`)."""
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.leaf.settings import SETTINGS
from backend.leaf.sources import BlockedError, autohebdo, fetch_html, kijiji_autos

BROWSER_WAIT_S = SETTINGS["rythme"]["attente_navigateur_s"]     # attente maximale d'un emplacement de navigateur (les scans de guitares peuvent durer)


def collect_sources(scan: Dict[str, Any], fetch: Callable[[str], str] = fetch_html, logger: Optional[logging.Logger] = None,
                    browser_guard: Optional[Any] = None, should_skip: Optional[Callable[[str, Any], bool]] = None,
                    stop_event: Optional[Any] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(annonces brutes, passages par source). Résultat d'une source : ok | no_cards | blocked | error | skipped.
    `browser_guard` (sémaphore du bot, facultatif) limite les navigateurs ouverts en même temps (Facebook seulement)."""
    raws: List[Dict[str, Any]] = []
    runs: List[Dict[str, Any]] = []
    if "kijiji" in scan["sources"]:
        t0, found, outcome, detail = time.time(), [], "ok", None
        for page in range(1, scan["pages"] + 1):
            try:
                got = kijiji_autos.parse_search_page(fetch(kijiji_autos.build_search_url(page, scan["min_price"], scan["max_price"])))
            except BlockedError as e:
                outcome, detail = "blocked", str(e)
                break
            except Exception as e:
                outcome, detail = "error", f"page {page} : {e}"
                break
            found += got
            if not got:
                break
        if outcome == "ok" and not found:
            outcome = "no_cards"
        raws += found
        runs.append({"source": "kijiji", "outcome": outcome, "detail": detail, "cards_seen": len(found),
                     "duration_ms": int((time.time() - t0) * 1000)})
    if "autohebdo" in scan["sources"]:
        t0, found, outcome, detail = time.time(), [], "ok", None
        for year in scan["years"]:
            try:
                found += autohebdo.parse_results_page(fetch(autohebdo.build_search_url(year)), year)
            except BlockedError as e:
                outcome, detail = "blocked", str(e)
                break
            except Exception as e:
                outcome, detail = "error", f"{year} : {e}"
                break
        if outcome == "ok" and not found:
            outcome = "no_cards"
        raws += found
        runs.append({"source": "autohebdo", "outcome": outcome, "detail": detail, "cards_seen": len(found),
                     "duration_ms": int((time.time() - t0) * 1000)})
    if "facebook" in scan["sources"]:
        from backend.leaf.sources import facebook
        from backend.facebook_gate import FACEBOOK_GATE
        acquired = True
        if browser_guard:
            acquired = browser_guard.acquire(timeout=BROWSER_WAIT_S)     # jamais d'attente illimitée : Kijiji/AutoHebdo sont déjà lus
        if not acquired:
            runs.append({"source": "facebook", "outcome": "skipped", "cards_seen": 0, "duration_ms": 0,
                         "detail": "navigateurs occupés par les scans de guitares"})
        else:
            turn = False
            try:
                turn = FACEBOOK_GATE.acquire(timeout=BROWSER_WAIT_S)     # une seule session Facebook à la fois, avec les guitares
                pause = FACEBOOK_GATE.scan_pause_left()
                if not turn or pause:
                    found, run = [], {"source": "facebook", "outcome": "skipped", "cards_seen": 0, "duration_ms": 0,
                                      "detail": "pause après un blocage de Facebook" if pause else "un autre scan Facebook est en cours"}
                else:
                    found, run = facebook.collect_facebook(scan, logger, should_skip=should_skip, stop_event=stop_event)
            finally:
                if turn:
                    FACEBOOK_GATE.release()
                if browser_guard:
                    browser_guard.release()
            raws += found
            runs.append(run)
    return raws, runs
