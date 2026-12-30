"""Verdict Leaf calculé EN CODE (jamais par l'IA) à partir des scores et drapeaux : fonction PURE.

CANDIDAT_FORT, A_VERIFIER, BATTERIE_DOUTEUSE, TROP_CHER, INCOMPLET. (HORS_CRITERES n'existe pas ici : une annonce hors critères
n'est jamais stockée.) Ce verdict est un tri pour l'utilisateur, pas une décision : il dit pourquoi (`reasons`)."""
from typing import Any, Dict, List

from backend.leaf.settings import SETTINGS

_RULE = SETTINGS["verdict"]                                       # valeurs : `leaf_settings.json`, jamais ici
SOH_DOUBTFUL_BELOW = _RULE["sante_douteuse_sous"]
BARS_DOUBTFUL_AT_OR_BELOW = _RULE["barres_douteuses_max"]          # jauge de capacité du tableau de bord : batterie nettement dégradée
SOH_STRONG_FROM = _RULE["sante_forte_des"]
TOO_EXPENSIVE_PCT = _RULE["trop_cher_pct"]                         # au-dessus du prix de marché estimé
CHEAP_ENOUGH_PCT = _RULE["prix_correct_pct"]                       # au plus au-dessus du marché pour un « candidat fort »

LABELS = {
    "CANDIDAT_FORT": "Candidat fort",
    "A_VERIFIER": "À vérifier",
    "BATTERIE_DOUTEUSE": "Batterie douteuse",
    "TROP_CHER": "Trop cher",
    "INCOMPLET": "Informations incomplètes",
}


def compute_verdict(listing: Dict[str, Any]) -> Dict[str, Any]:
    reasons: List[str] = []
    soh = listing.get("soh_announced")
    fit = listing.get("price_fit") or None
    winter = (listing.get("winter_fit") or {}).get("verdict")
    flags = set(listing.get("flags") or []) | set(listing.get("risk_flags") or [])
    has_accident_flag = any(f.startswith("accident:") or f == "ai_accident_mentioned" for f in flags)

    if soh is not None and soh < SOH_DOUBTFUL_BELOW:
        return {"verdict": "BATTERIE_DOUTEUSE", "reasons": [f"SOH annoncé {soh:.0f} % (sous {SOH_DOUBTFUL_BELOW:.0f} %)"]}
    photo_soh = ((listing.get("photos") or {}).get("facts") or {}).get("soh_photo")          # lu sur une photo : alerte seulement
    if soh is None and photo_soh and photo_soh["value"] < SOH_DOUBTFUL_BELOW:
        return {"verdict": "BATTERIE_DOUTEUSE", "reasons": [f"SOH {photo_soh['value']:.0f} % lu sur la photo n°{photo_soh['photo']} (à confirmer)"]}
    bars = listing.get("capacity_bars")
    if soh is None and bars is not None and bars <= BARS_DOUBTFUL_AT_OR_BELOW:
        return {"verdict": "BATTERIE_DOUTEUSE", "reasons": [f"jauge de capacité : {bars} barres sur 12 au tableau de bord"]}
    if fit and fit.get("delta_pct") is not None and fit["delta_pct"] >= TOO_EXPENSIVE_PCT:
        return {"verdict": "TROP_CHER", "reasons": [f"{fit['delta_pct']:.0f} % au-dessus du prix de marché estimé"]}
    missing = [name for name, value in (("année", listing.get("year")), ("kilométrage", listing.get("km"))) if value is None]
    if missing:
        return {"verdict": "INCOMPLET", "reasons": [f"{' et '.join(missing)} inconnu(s)"]}
    replaced_with_proof = bool((listing.get("mentions") or {}).get("battery_replaced")) and listing.get("battery_kwh_low") == 24
    strong_battery = soh is not None and soh >= SOH_STRONG_FROM
    if (strong_battery or replaced_with_proof) and winter in ("ok", "juste") and not has_accident_flag \
            and (not fit or fit.get("delta_pct") is None or fit["delta_pct"] <= CHEAP_ENOUGH_PCT):
        reasons.append(f"SOH annoncé {soh:.0f} %" if strong_battery else "batterie remplacée (preuve à demander)")
        reasons.append(f"autonomie hivernale {winter}")
        return {"verdict": "CANDIDAT_FORT", "reasons": reasons}
    if soh is None and photo_soh:
        reasons.append(f"SOH {photo_soh['value']:.0f} % lu sur la photo n°{photo_soh['photo']} : à confirmer avec LeafSpy")
    elif soh is None:
        reasons.append("SOH inconnu : à mesurer avec LeafSpy")
    if has_accident_flag:
        reasons.append("mention d'accident ou de dommage")
    return {"verdict": "A_VERIFIER", "reasons": reasons or ["rien d'anormal, mais rien de prouvé non plus"]}
