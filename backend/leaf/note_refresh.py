"""Recalcul des notes de TOUTES les annonces actives à partir de la base : gratuit (aucune requête, aucun modèle). Fait après chaque passage,
car une annonce Facebook déjà connue n'est pas relue, et parce qu'un réglage changé ou une annonce jumelle peut modifier une note ailleurs."""
import logging
from typing import Any, Dict, Optional

from backend.leaf import normalize
from backend.leaf.expert import row_to_listing
from backend.leaf.twins import compute_notes


def note_listing(row: Dict[str, Any]) -> Dict[str, Any]:
    """Ligne `vehicle_deals` -> annonce lue par la note. Barres et équipement sont relus dans le texte stocké avec les règles ACTUELLES."""
    listing = row_to_listing(row)
    text = f"{row.get('title') or ''} {row.get('description') or ''}"
    bars = normalize.extract_capacity_bars(text)
    found = {k: True for k, v in normalize.detect_mentions(text).items() if v}
    return {**listing, "city": row.get("location"), "capacity_bars": row.get("capacity_bars") or (bars[0] if bars else None),
            "mentions": {**listing["mentions"], **found}}


def refresh_notes(repo, logger: Optional[logging.Logger] = None) -> int:
    """Nombre de notes changées. Ne lève jamais : une note en échec ne doit pas faire échouer un passage."""
    log = logger or logging.getLogger(__name__)
    try:
        rows = repo.active_rows()
        notes = compute_notes([note_listing(r) for r in rows])
        changed = {r["id"]: notes[r["id"]] for r in rows if r["id"] in notes and (r.get("analysis") or {}).get("note") != notes[r["id"]]}
        for deal_id, note in changed.items():
            repo.store_note(deal_id, note)
        return len(changed)
    except Exception as e:
        log.error(f"[Leaf] Notes non recalculées : {e}", exc_info=True)
        return 0
