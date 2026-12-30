"""Ce que le TEXTE d'une annonce Leaf dit et que la note utilise : fonctions PURES. Chaque signal garde son extrait (texte normalisé), pour que
la raison affichée soit vérifiable. Les expressions sont dans `leaf_settings.json` ; une mention niée (« aucune rouille ») ne compte pas."""
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from backend.leaf import normalize
from backend.leaf.settings import SETTINGS, first_match, rx

EXCERPT_AFTER = SETTINGS["textes"]["extrait_suite"]
EXCEPTION_WINDOW = SETTINGS["textes"]["fenetre_exceptions"]


def _excerpt(text: str, start: int, end: int) -> str:
    """Passage trouvé, prolongé de quelques mots sans dépasser la phrase ou la virgule."""
    stop = min(len(text), end + EXCERPT_AFTER)
    tail = rx(r"[.,;(]").split(text[end:stop])[0]
    if end + len(tail) < len(text) and " " in tail:
        tail = tail.rsplit(" ", 1)[0]
    return (text[start:end] + tail).strip(" ,;:-")


def _excepted(rule: Dict[str, Any], text: str, start: int, end: int) -> bool:
    """Une exception du motif est écrite juste avant ou juste après (« traité CONTRE LA rouille », « cellule défectueuse REMPLACÉE »)."""
    return any(rx(p).search(text[max(0, start - EXCEPTION_WINDOW):start]) for p in rule.get("sauf_avant", ())) \
        or any(rx(p).search(text[end:end + EXCEPTION_WINDOW]) for p in rule.get("sauf_apres", ()))


def stated(patterns: Iterable[Union[str, Dict[str, Any]]], text: str, denied_after: bool = False) -> Optional[str]:
    """Extrait de la première mention AFFIRMÉE, ou None (absente, niée ou couverte par une exception). `denied_after` : « rouille : aucune »
    compte aussi comme une négation (jamais pour une panne : « ne démarre pas : aucune idée pourquoi » reste une panne)."""
    for p in patterns:
        rule = {"motif": p} if isinstance(p, str) else p
        for m in rx(rule["motif"]).finditer(text):
            if normalize.negated_before(text, m.start()) or (denied_after and normalize.negated_after(text, m.end())):
                continue
            if not _excepted(rule, text, m.start(), m.end()):
                return _excerpt(text, m.start(), m.end())
    return None


def _km_range(patterns: Iterable[str], text: str) -> Optional[Tuple[int, int]]:
    limits = SETTINGS["batterie"]["autonomie_annoncee"]
    m = first_match(patterns, text)
    if not m:
        return None
    values = sorted(int(g) for g in m.groups() if g)
    return (values[0], values[-1]) if limits["km_min"] <= values[0] and values[-1] <= limits["km_max"] else None


def exclusions(title: str, text: str, year: Optional[int]) -> List[Dict[str, Any]]:
    out = []
    for rule in SETTINGS["exclusions"]:
        if rule.get("sans_annee") and year is not None:
            continue
        found = stated(rule["titre"], title) if "titre" in rule else stated(rule["texte"], text, rule.get("nie_apres", False))
        if found:
            out.append({"code": rule["code"], "label": rule["libelle"], "evidence": found})
    return out


def penalties(text: str) -> List[Dict[str, Any]]:
    out = []
    for rule in SETTINGS["penalites"]:
        found = stated(rule["texte"], text, rule.get("nie_apres", False))
        if found:
            out.append({"code": rule["code"], "label": rule["libelle"], "points": rule["points"], "evidence": found})
    return out


def seller(listing: Dict[str, Any], text: str) -> Optional[str]:
    """« commercant », « particulier » ou None. Le champ de la source gagne ; sinon des mots qu'un particulier n'écrit pas."""
    kind = {"delr": "commercant", "ownr": "particulier"}.get(listing.get("seller_type"))
    return kind or ("commercant" if stated(SETTINGS["textes"]["commercant"], text) else None)


def read(listing: Dict[str, Any]) -> Dict[str, Any]:
    """Tous les signaux d'une annonce (titre et description)."""
    title = normalize.normalize_text(listing.get("title"))
    text = normalize.normalize_text(f"{listing.get('title') or ''} {listing.get('description') or ''}")
    words = SETTINGS["textes"]
    swapped = first_match(words["batterie_changee_pour"], text)
    winter = _km_range(words["autonomie_hiver"], text)
    without_winter = text
    for p in words["autonomie_hiver"]:                     # l'autonomie d'hiver ne doit pas être relue comme l'autonomie courante
        without_winter = rx(p).sub(" ", without_winter)
    return {"text": text, "swapped_kwh": int(swapped.group(1)) if swapped else None, "range_km": _km_range(words["autonomie"], without_winter),
            "winter_km": winter, "seller": seller(listing, text), "exclusions": exclusions(title, text, listing.get("year")),
            "penalties": penalties(text)}
