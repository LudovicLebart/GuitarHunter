"""Note Leaf sur 100, calculée EN CODE (jamais par l'IA) : fonctions PURES. Tous les réglages viennent de `leaf_settings.json`.

Une information absente n'est ni bonne ni mauvaise : la note est calculée trois fois (cas prudent, probable, favorable) et donne une FOURCHETTE.
Le résultat s'explique tout seul : points de chaque partie, points retirés avec leur extrait, ce qui manque, et la raison d'une exclusion.
« Bonne annonce » (même le cas prudent suffit) et « À questionner » (on ne sait pas encore) sont deux groupes distincts."""
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.leaf import signals
from backend.leaf.settings import SETTINGS, by_kwh

Triple = Tuple[float, float, float]                      # prudent, probable, favorable

_NOTE, _BATTERY, _MISSING = SETTINGS["note"], SETTINGS["batterie"], SETTINGS["textes"]["manques"]


def _line(value: float, zero: float, full: float) -> float:
    """0 à `zero`, 1 à `full`, droite entre les deux (les deux sens : `full` peut être plus petit que `zero`)."""
    return max(0.0, min(1.0, (value - zero) / (full - zero)))


def _points(part: str, values: Sequence[float]) -> Triple:
    p = _NOTE["parties"][part]
    return tuple(p["points"] * _line(v, p["zero"], p["plein"]) for v in values)


def _capacity(listing: Dict[str, Any], sig: Dict[str, Any]) -> Tuple[int, int]:
    if sig["swapped_kwh"]:
        return sig["swapped_kwh"], sig["swapped_kwh"]
    low, high = listing.get("battery_kwh_low"), listing.get("battery_kwh_high")
    known = _BATTERY["autonomie_neuve_km"]
    if str(low) not in known or str(high) not in known:
        low, high = _BATTERY["kwh_si_inconnu"]
    return low, high


def _health(listing: Dict[str, Any], bars: Optional[int], kwh: Tuple[int, int], replaced: bool) -> Tuple[Triple, Optional[str]]:
    """(santé en %, ce qui manque). Ordre de confiance : pourcentage écrit, barres, lecture d'une photo (à confirmer), hypothèse."""
    soh = listing.get("soh_announced")
    if soh is not None:
        return (float(soh),) * 3, None
    if bars is not None and str(bars) in _BATTERY["sante_par_barres"]:
        late = _BATTERY["barres_moins_sures"]
        if bars == 12 and (listing.get("year") or 0) >= late["annee_min"]:
            return tuple(late["sante_12_barres"]), None
        return tuple(_BATTERY["sante_par_barres"][str(bars)]), None
    if replaced:
        return tuple(_BATTERY["sante_supposee_remplacee"]), "preuve_batterie"
    low, high = (by_kwh(_BATTERY["sante_supposee"], k) for k in kwh)
    assumed = (low[0], (low[1] + high[1]) / 2, high[2])
    photo = (((listing.get("photos") or {}).get("facts") or {}).get("soh_photo") or {}).get("value")
    if photo:                                            # lue par un modèle sur une image : jamais une preuve, le cas prudent reste ouvert
        return (min(assumed[0], photo), float(photo), max(float(photo), assumed[1])), "sante_photo"
    return assumed, "sante"


def _cold_range(sig: Dict[str, Any], kwh: Tuple[int, int], health: Triple, health_written: bool) -> Triple:
    """Autonomie par grand froid (km). Dite pour l'hiver : prise telle quelle. Dite sans saison : retenue si la santé n'est pas écrite en %."""
    if sig["winter_km"]:
        lo, hi = sig["winter_km"]
        return (lo, (lo + hi) / 2, hi)
    new_low, new_high = (by_kwh(_BATTERY["autonomie_neuve_km"], k) for k in kwh)
    new = (new_low, (new_low + new_high) / 2, new_high)
    real = [n * h / 100 for n, h in zip(new, health)]
    if sig["range_km"] and not health_written:
        rule = _BATTERY["autonomie_annoncee"]
        lo, hi = sig["range_km"]
        said = [km * part for km, part in zip((lo, (lo + hi) / 2, hi), rule["parts"])]
        floor = new_low * rule["minimum_part_du_neuf"]
        real = [min(max(km, floor), real[2]) for km in said]      # un vendeur optimiste ne dépasse pas ce que la batterie permet
    return tuple(km * _BATTERY["facteur_grand_froid"] for km in real)


def _equipment(listing: Dict[str, Any]) -> Tuple[Triple, List[str]]:
    rule, cap = _NOTE["equipement"], _NOTE["parties"]["equipement"]["points"]
    mentions, seen, points = listing.get("mentions") or {}, [], 0
    if listing.get("trim") in rule["versions_mieux_equipees"]:
        points += rule["points_version"]
        seen.append(f"version {listing['trim']}")
    for key, value in rule["points_mentions"].items():
        if mentions.get(key):
            points += value
            seen.append(rule["libelles_mentions"].get(key, key))
    sure = min(points, cap)
    return (sure, sure, min(points + rule["points_possibles_non_dits"], cap)), seen


def _total(price: float, kind: Optional[str]) -> Triple:
    tax = SETTINGS["taxes"]
    private, dealer = price * (1 + tax["tvq"]), price * (1 + tax["tps"] + tax["tvq"])
    return {"commercant": (dealer,) * 3, "particulier": (private,) * 3}.get(kind, (dealer, private, private))


def max_offer(kind: Optional[str]) -> int:
    """Prix demandé le plus haut qui tient dans le budget une fois les taxes ajoutées."""
    return int(_NOTE["besoin"]["budget_total"] / (_total(1.0, kind)[1]))


def _battery_exclusion(listing: Dict[str, Any], bars: Optional[int], from_twin: bool) -> Optional[Dict[str, Any]]:
    soh, evidence = listing.get("soh_announced"), None
    if soh is not None and float(soh) < _BATTERY["exclusion_sante_sous"]:
        evidence = f"santé de {float(soh):.0f} %"
    elif soh is None and bars is not None and bars <= _BATTERY["exclusion_barres_max"]:
        evidence = f"{bars} barres sur 12"
    if not evidence:
        return None
    return {"code": "BATTERIE_FAIBLE", "label": SETTINGS["exclusions_calculees"]["BATTERIE_FAIBLE"], "evidence": evidence, "twin": from_twin}


def _group(low: int, likely: int, high: int, excluded: bool) -> str:
    g = _NOTE["groupes"]
    if excluded:
        return "ECARTEE"
    if low >= g["bonne_si_prudente_atteint"]:
        return "BONNE"
    if high >= g["questionner_si_favorable_atteint"] and likely >= g["questionner_si_probable_atteint"]:
        return "A_QUESTIONNER"
    return "FAIBLE"


def compute_note(listing: Dict[str, Any], twins: Sequence[Dict[str, Any]] = (), _bars: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Note complète, prête à stocker (`analysis.note`) et à afficher. None sans prix. `twins` : annonces qui semblent être la MÊME voiture
    (voir `twins.py`) ; un défaut avoué dans l'une vaut pour l'autre, et la note le dit. `_bars` : simulation « et si la jauge montre N barres »."""
    price = listing.get("price")
    if not isinstance(price, (int, float)) or price <= 0:
        return None
    sig, missing = signals.read(listing), []
    twin_signals = [(t, signals.read(t)) for t in twins]
    exclusions = [{**e, "twin": False} for e in sig["exclusions"]]
    penalties = [{**p, "twin": False} for p in sig["penalties"]]
    for _, other in twin_signals:
        exclusions += [{**e, "twin": True} for e in other["exclusions"] if e["code"] not in {x["code"] for x in exclusions}]
        penalties += [{**p, "twin": True} for p in other["penalties"] if p["code"] not in {x["code"] for x in penalties}]

    # --- batterie
    bars, bars_from_twin = (_bars if _bars is not None else listing.get("capacity_bars")), False
    if bars is None and listing.get("soh_announced") is None:
        known = [t for t, _ in twin_signals if t.get("soh_announced") is not None or t.get("capacity_bars") is not None]
        if known:
            listing = {**listing, "soh_announced": known[0].get("soh_announced")}
            bars, bars_from_twin = known[0].get("capacity_bars"), True
    replaced = bool((listing.get("mentions") or {}).get("battery_replaced") or sig["swapped_kwh"])
    kwh = _capacity(listing, sig)
    health, gap = _health(listing, bars, kwh, replaced)
    if gap:
        missing.append(gap)
    if kwh[0] != kwh[1]:
        missing.append("kwh")
    cold = _cold_range(sig, kwh, health, listing.get("soh_announced") is not None)

    # --- coût, kilométrage, équipement, année
    total = _total(float(price), sig["seller"])
    if sig["seller"] is None:
        missing.append("vendeur")
    km = listing.get("km")
    if km is None:
        km = next((t["km"] for t in twins if t.get("km") is not None), None)
    kms = (km,) * 3 if km is not None else tuple(SETTINGS["km_supposes"]["valeurs"])
    if km is None:
        missing.append("km")
    equipment, seen = _equipment(listing)
    year_points = _NOTE["parties"]["annee"]["par_annee"].get(str(listing.get("year")), 0)

    trip = _NOTE["besoin"]["trajet_km"]
    details = {
        "hiver": f"environ {cold[1]:.0f} km à {_BATTERY['temperature_grand_froid']} °C pour {trip} km par jour",
        "sante": f"{health[1]:.0f} %" + ("" if not gap else " supposés" if gap != "sante_photo" else " lus sur une photo"),
        "cout": f"{total[1]:.0f} $ au minimum" + (" chez un commerçant" if sig["seller"] == "commercant" else ""),
        "km": f"{km} km" if km is not None else "inconnu",
        "equipement": ", ".join(seen) or "rien d'écrit",
        "annee": str(listing.get("year") or "inconnue"),
    }
    raw = {"hiver": _points("hiver", cold), "sante": _points("sante", health), "cout": _points("cout", total), "km": _points("km", kms),
           "equipement": equipment, "annee": (year_points,) * 3}
    lost = sum(p["points"] for p in penalties)
    low, likely, high = (max(0, round(sum(v[i] for v in raw.values()) - lost)) for i in range(3))

    weak = _battery_exclusion(listing, bars, bars_from_twin)
    if weak:
        exclusions.append(weak)
    if total[1] > _NOTE["besoin"]["budget_total"]:
        exclusions.append({"code": "HORS_BUDGET", "label": SETTINGS["exclusions_calculees"]["HORS_BUDGET"], "twin": False,
                           "evidence": f"{total[1]:.0f} $ avec les taxes ; à négocier à {max_offer(sig['seller'])} $ ou moins"})
    note = {
        "version": _NOTE["version"], "score": likely, "low": low, "high": high, "group": _group(low, likely, high, bool(exclusions)),
        "parts": [{"key": k, "label": _NOTE["parties"][k]["libelle"], "points": round(v[1], 1), "low": round(v[0], 1), "high": round(v[2], 1),
                   "max": _NOTE["parties"][k]["points"], "detail": details[k]} for k, v in raw.items()],
        "penalties": penalties, "exclusions": exclusions, "missing": [_MISSING[m] for m in missing],
        "total": round(total[1]), "max_offer": max_offer(sig["seller"]),
    }
    if sig["seller"]:                                    # jamais de valeur nulle : la base les retire, et la note semblerait changée à chaque passage
        note["seller"] = sig["seller"]
    note["group_label"] = _NOTE["libelles_groupes"][note["group"]]
    if _bars is None and "sante" in missing and not exclusions:
        note["scenarios"] = [{"bars": n, "score": compute_note(listing, twins, n)["score"]} for n in _NOTE["scenarios_barres"]]
    return note
