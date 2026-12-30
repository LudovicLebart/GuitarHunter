"""Lecture d'une fiche Facebook DÉJÀ OUVERTE par le scraper : texte complet, kilométrage et type de vendeur. Fonctions PURES (la page est
reçue sous forme de texte), aucune requête de plus.

Pourquoi : le scraper partagé lit la balise `og:description`, que Facebook coupe vers 200 caractères ; la santé de la batterie, les pannes et
le kilométrage sont souvent après la coupure. La page contient le texte entier et des champs de véhicule dans ses données. Une page parle aussi
d'autres annonces (suggestions) : un texte n'est retenu que s'il commence comme celui de la balise, un champ que s'il n'a qu'UNE valeur."""
import json
from typing import Any, Dict, Optional

from backend.leaf import normalize
from backend.leaf.settings import SETTINGS, rx

_RULE = SETTINGS["facebook_page"]


def _start(text: Optional[str]) -> str:
    """Début comparable : sans accents, sans ponctuation ni espaces, longueur fixée par les réglages."""
    return "".join(c for c in normalize.normalize_text(text) if c.isalnum())[:_RULE["debut_commun"]]


def full_text(html: str, short: Optional[str]) -> Optional[str]:
    """Texte complet de l'annonce s'il prolonge `short` (texte coupé), sinon None."""
    wanted = _start((short or "").rstrip(". …"))
    if not wanted:
        return None
    best = None
    for m in rx(_RULE["cle_texte"]).finditer(html or ""):
        try:
            text = json.loads(m.group(1))
        except ValueError:
            continue
        if _start(text)[:len(wanted)] == wanted and len(text) > len(best or short or ""):
            best = text
    return best[:_RULE["max_caracteres"]] if best else None


def _single(values) -> Any:
    unique = set(values)
    return unique.pop() if len(unique) == 1 else None


def odometer(html: str, visible: str = "") -> Optional[int]:
    """Kilométrage du champ de véhicule, sinon de la phrase affichée (« A roulé 98 000 km »). None s'il y a plusieurs valeurs."""
    found = _single((unit, int(value)) for unit, value in rx(_RULE["cle_km"]).findall(html or ""))
    if found:
        km = round(found[1] * (_RULE["km_par_mille"] if found[0] == "MILES" else 1))
    else:
        text = _single(rx(_RULE["km_visible"]).findall(normalize.normalize_text(visible)))
        km = int("".join(c for c in text if c.isdigit())) if text else None
    return km if km is not None and normalize.KM_MIN <= km <= normalize.KM_MAX else None


def read_page(html: str, short: Optional[str], visible: str = "") -> Dict[str, Any]:
    """{'description', 'km', 'seller_type'} : seulement ce qui a été trouvé."""
    seller = _RULE["vendeurs"].get(_single(rx(_RULE["cle_vendeur"]).findall(html or "")))
    out = {"description": full_text(html, short), "km": odometer(html, visible), "seller_type": seller}
    return {k: v for k, v in out.items() if v is not None}
