"""Annonces « jumelles » : deux annonces différentes qui semblent décrire la MÊME voiture. Fonctions PURES, réglages dans `leaf_settings.json`.

Plus large que `dedup.same_vehicle` (qui MASQUE une copie) : ici on ne masque rien, on transmet seulement les défauts avoués d'une annonce à
l'autre. Même prix, même ville et même année ne suffisent pas (deux voitures ordinaires peuvent les partager) : il faut aussi un texte presque
identique, ou une même suite de deux mots rares, comme le nom d'un garage."""
from collections import Counter
from typing import Any, Dict, List, Sequence, Set, Tuple

from backend.leaf import normalize
from backend.leaf.settings import SETTINGS

_RULE = SETTINGS["jumelles"]
_COMMON = set(_RULE["mots_courants"])


def _city(listing: Dict[str, Any]) -> str:
    return normalize.normalize_text(listing.get("city") or listing.get("location")).split(",")[0]


def _words(listing: Dict[str, Any]) -> List[str]:
    text = normalize.normalize_text(f"{listing.get('title') or ''} {listing.get('description') or ''}")
    return "".join(c if c.isalnum() else " " for c in text).split()


def _rare_pairs(listing: Dict[str, Any], words: List[str], frequency: Counter) -> Set[Tuple[str, str]]:
    place = set(_city(listing).replace("-", " ").split())            # la ville est déjà comparée : son nom ne prouve rien de plus

    def rare(w):
        return len(w) >= _RULE["mot_longueur_min"] and not w.isdigit() and w not in _COMMON and w not in place \
            and frequency[w] <= _RULE["mot_rare_annonces_max"]
    return {(a, b) for a, b in zip(words, words[1:]) if rare(a) and rare(b)}


def _close(a: float, b: float, tolerance: float) -> bool:
    return max(a, b) > 0 and abs(a - b) / max(a, b) <= tolerance


def find_twins(listings: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """{id: [annonces jumelles]} pour toutes les annonces données (seulement celles qui en ont)."""
    words = {l["id"]: _words(l) for l in listings}
    frequency = Counter(w for ws in words.values() for w in set(ws))
    pairs = {l["id"]: _rare_pairs(l, words[l["id"]], frequency) for l in listings}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for i, a in enumerate(listings):
        for b in listings[i + 1:]:
            if not a.get("price") or not b.get("price") or not _close(a["price"], b["price"], _RULE["ecart_prix"]):
                continue
            if not _city(a) or _city(a) != _city(b) or not a.get("year") or a.get("year") != b.get("year"):
                continue
            if a.get("km") is not None and b.get("km") is not None and not _close(a["km"], b["km"], _RULE["ecart_km"]):
                continue
            wa, wb = set(words[a["id"]]), set(words[b["id"]])
            alike = len(wa & wb) / len(wa | wb) >= _RULE["texte_semblable"] if wa | wb else False
            if alike or pairs[a["id"]] & pairs[b["id"]]:
                out.setdefault(a["id"], []).append(b)
                out.setdefault(b["id"], []).append(a)
    return out


def compute_notes(listings: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """{id: note} pour un ensemble d'annonces, défauts des jumelles compris."""
    from backend.leaf.note import compute_note
    twins = find_twins(listings)
    notes = {l["id"]: compute_note(l, twins.get(l["id"], ())) for l in listings}
    return {i: n for i, n in notes.items() if n}
