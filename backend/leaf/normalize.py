"""Normalisation d'une annonce Leaf : fonctions PURES, sans réseau ni base.

Tout le texte est comparé sous forme normalisée (minuscules, sans accents, espaces compactés) ; les
« preuves » (`soh_evidence`) sont des extraits de CETTE forme normalisée, ce qui permet de les
revalider plus tard par simple recherche de sous-chaîne (garde-fou contre les citations inventées).
"""
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from backend.leaf.settings import SETTINGS, first_match, rx

_READ = SETTINGS["lecture"]                               # bornes, négations et expressions : `leaf_settings.json`, jamais ici
SOH_MIN, SOH_MAX = _READ["bornes"]["sante"]
KM_MIN, KM_MAX = _READ["bornes"]["km"]
YEAR_MIN, YEAR_MAX = _READ["bornes"]["annee"]
_NOT = _READ["negation"]
_MENTIONS = _READ["mentions"]


def normalize_text(text: Optional[str]) -> str:
    """Minuscules, sans accents, apostrophes unifiées, espaces compactés."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", str(text))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.lower().replace("’", "'").replace(" ", " ").replace(" ", " ")
    return re.sub(r"\s+", " ", t).strip()


def parse_year(text: Optional[str]) -> Optional[int]:
    for m in re.finditer(r"\b(20[12]\d)\b", normalize_text(text)):
        y = int(m.group(1))
        if YEAR_MIN <= y <= YEAR_MAX:
            return y
    return None


_KM_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[ .,]\d{3})+|\d{4,6})\s*km\b")


def parse_km(text: Optional[str]) -> Optional[int]:
    m = _KM_RE.search(normalize_text(text))
    if not m:
        return None
    value = int(re.sub(r"[ .,]", "", m.group(1)))
    return value if KM_MIN <= value <= KM_MAX else None


def negated_before(text: str, start: int) -> bool:
    """« aucune rouille » : la négation est juste avant la mention (sans virgule entre les deux)."""
    return bool(rx(_NOT["avant"]).search(text[max(0, start - _NOT["fenetre"]):start]))


def negated_after(text: str, end: int) -> bool:
    """« rouille : aucune » : la réponse suit la mention."""
    return bool(rx(_NOT["apres"]).search(text[end:end + _NOT["fenetre"]]))


def parse_trim(text: Optional[str]) -> Optional[str]:
    """S / SV / SL, sinon None (jamais « ? » : l'absence d'information reste explicite)."""
    m = first_match(_READ["versions"], normalize_text(text))
    return m.group(1).upper() if m else None


def battery_info(year: Optional[int], trim: Optional[str], text: Optional[str] = None
                 ) -> Tuple[Optional[int], Optional[int], str]:
    """(kwh_bas, kwh_haut, source). source : 'stated' | 'inferred' | 'unknown'.
    Capacité non dite : table `lecture.capacite_par_annee` (2016 sans version connue : 24 ou 30 kWh possibles)."""
    t = normalize_text(text)
    for m in rx(_READ["capacites_connues"]).finditer(t):
        compared = rx(_NOT["capacite_comparee"]).search(t[max(0, m.start() - _NOT["fenetre"]):m.start()])
        if not compared and not negated_before(t, m.start()):
            return int(m.group(1)), int(m.group(1)), "stated"
    known = _READ["capacite_par_annee"].get(str(year))
    if not known:
        return None, None, "unknown"
    low, high = known.get("versions", {}).get(trim, known["defaut"])
    return low, high, "inferred"


def extract_soh(text: Optional[str]) -> Optional[Tuple[float, str]]:
    """(pourcentage, preuve) si l'annonce donne explicitement l'état de santé de la batterie."""
    t = normalize_text(text)
    for pattern in _READ["sante"]:
        m = rx(pattern).search(t)
        if m:
            value = float(m.group(1).replace(",", "."))
            if SOH_MIN <= value <= SOH_MAX:
                return value, m.group(0)
    return None


def extract_capacity_bars(text: Optional[str]) -> Optional[Tuple[int, str]]:
    """(barres sur 12, preuve) : « 11/12 barres », « 10 sur 12 barres », « 6 barres / 12 », « ÉTAT DE LA BATTERIE 7/12 », « autonomie 100 km 7/12 ».
    Les formes reconnues sont dans `leaf_settings.json` (« 12/12 mois » et une date n'y sont pas des jauges)."""
    m = first_match(SETTINGS["textes"]["barres"], normalize_text(text))
    if m:
        bars = int(m.group(1))
        if 1 <= bars <= 12:
            return bars, m.group(0)
    return None


def accident_flags(text: Optional[str]) -> List[str]:
    """Mots d'alerte (accident, reconstruit, pièces...) HORS négations (« jamais accidentée », « accident : aucun »)."""
    t = normalize_text(text)
    return [word for word, pattern in _READ["mots_alerte"].items()
            if any(not negated_before(t, m.start()) and not negated_after(t, m.end()) for m in rx(pattern).finditer(t))]


def detect_mentions(text: Optional[str]) -> Dict[str, bool]:
    """Équipement et faits AFFIRMÉS : « sans pneus d'hiver », « batterie jamais changée » et « batterie qui doit être changée » ne comptent pas."""
    t = normalize_text(text)
    return {k: any(not negated_before(t, m.start()) and not negated_after(t, m.end()) and not rx(_NOT["dedans"]).search(m.group(0))
                   for m in rx(pattern).finditer(t)) for k, pattern in _MENTIONS.items()}


def is_sold_title(title: Optional[str]) -> bool:
    """Titre qui dit que la voiture est VENDUE (« VENDU - Leaf 2016 »). « Vendue telle quelle », « vendue par... » ou « non vendue » : non."""
    t = normalize_text(title)
    return any(not negated_before(t, m.start()) for p in _READ["titre_vendue"] for m in rx(p).finditer(t))


def normalize_listing(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Complète une annonce brute (sortie d'une source) : champs absents déduits du titre/description,
    plus les champs dérivés (batterie, SOH annoncé + preuve, drapeaux). Ne modifie pas `raw`."""
    listing = dict(raw)
    equipment = " ".join(raw.get("equipment") or [])
    text = f"{raw.get('title') or ''} {raw.get('description') or ''} {equipment}"
    listing["year"] = raw.get("year") or parse_year(raw.get("title")) or parse_year(text)
    listing["km"] = raw.get("km") if raw.get("km") is not None else parse_km(text)
    listing["trim"] = raw.get("trim") or parse_trim(text)
    low, high, source = battery_info(listing["year"], listing["trim"], text)
    listing["battery_kwh_low"], listing["battery_kwh_high"], listing["battery_source"] = low, high, source
    soh = extract_soh(text)
    listing["soh_announced"], listing["soh_evidence"] = (soh if soh else (None, None))
    bars = extract_capacity_bars(text)
    listing["capacity_bars"], listing["capacity_bars_evidence"] = (bars if bars else (None, None))
    listing["accident_flags"] = accident_flags(text)
    # Indicateurs STRUCTURÉS de la fiche (AutoHebdo) : seul `True` compte ; `None`/`False` = pas d'information fiable.
    if raw.get("had_accident") is True:
        listing["accident_flags"].append("declared_accident")
    if raw.get("currently_damaged") is True:
        listing["accident_flags"].append("declared_damage")
    listing["mentions"] = detect_mentions(text)
    return listing
