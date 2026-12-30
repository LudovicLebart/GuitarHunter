"""Note Leaf : réglages, signaux du texte, calcul, annonces jumelles. Annonces INVENTÉES (dépôt public)."""
import json
import re
import unittest

from backend.leaf import normalize, note, signals, twins
from backend.leaf.settings import SETTINGS


def L(id_="a", title="2017 Nissan Leaf SV", description="", price=4000, **extra):
    raw = {"id": id_, "title": title, "description": description, "price": price, "city": "Ville-Test", **extra}
    out = normalize.normalize_listing(raw)
    for key in ("soh_announced", "capacity_bars"):
        if key in extra:
            out[key] = extra[key]
    return out


def codes(n):
    return [e["code"] for e in n["exclusions"]]


class TestSettings(unittest.TestCase):
    def test_parts_add_up_to_100_and_every_pattern_compiles(self):
        self.assertEqual(sum(p["points"] for p in SETTINGS["note"]["parties"].values()), 100)

        def walk(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in ("texte", "titre", "barres", "autonomie", "autonomie_hiver", "batterie_changee_pour", "commercant") and isinstance(v, list):
                        yield from v
                    elif k.startswith("cle_") or k == "km_visible":
                        yield v
                    else:
                        yield from walk(v)
            elif isinstance(node, list):
                for v in node:
                    yield from walk(v)
        patterns = list(walk(SETTINGS))
        self.assertGreater(len(patterns), 30)
        for p in patterns:
            re.compile(p)

    def test_text_patterns_are_written_without_accents(self):
        for rule in SETTINGS["exclusions"] + SETTINGS["penalites"]:
            for p in rule.get("texte", []) + rule.get("titre", []):
                self.assertEqual(p.lower().encode("ascii", "ignore").decode(), p.lower(), p)      # le texte comparé n'a ni accents ni majuscules

    def test_hypotheses_go_from_careful_to_favourable(self):
        b = SETTINGS["batterie"]
        for name in ("24", "30", "40"):
            self.assertEqual(sorted(b["sante_supposee"][name]), b["sante_supposee"][name])
        for n in range(1, 13):
            self.assertEqual(sorted(b["sante_par_barres"][str(n)]), b["sante_par_barres"][str(n)])

    def test_a_setting_change_changes_the_note(self):
        before = note.compute_note(L(km=100000))["score"]
        part = SETTINGS["note"]["parties"]["annee"]["par_annee"]
        saved = part["2017"]
        try:
            part["2017"] = saved + 3
            self.assertEqual(note.compute_note(L(km=100000))["score"], before + 3)
        finally:
            part["2017"] = saved


class TestSignals(unittest.TestCase):
    def reads(self, text, **extra):
        return signals.read({"title": "2016 Nissan Leaf", "description": text, "year": 2016, **extra})

    def test_breakdowns_are_exclusions_with_their_quote(self):
        for text, code in (("Ne démarre pas, vendue telle quelle", "EN_PANNE"), ("La batterie ne recharge plus.", "EN_PANNE"), ("Pour pièces ou export", "EN_PANNE"),
                           ("Véhicule non roulant", "EN_PANNE"), ("Car won't start", "EN_PANNE"), ("Une cellule de batterie doit être remplacée", "BATTERIE_DEFECTUEUSE"),
                           ("Passe en mode tortue", "BATTERIE_DEFECTUEUSE"), ("One bad cell", "BATTERIE_DEFECTUEUSE")):
            found = self.reads(text)["exclusions"]
            self.assertEqual([e["code"] for e in found], [code], text)
            self.assertIn(found[0]["evidence"], normalize.normalize_text(text))

    def test_healthy_wording_is_not_a_breakdown(self):
        for text in ("Démarre toujours, recharge normale", "Aucune cellule défectueuse", "Ne roule pas l'hiver, toujours au garage", "Véhicule en parfait état",
                     "Aucune réparation à prévoir", "Aucune rouille, antirouille chaque année", "0 rouille", "Rustproofed every year", "Câble de recharge inclus"):
            got = self.reads(text)
            self.assertEqual((got["exclusions"], got["penalties"]), ([], []), text)

    def test_penalties(self):
        self.assertEqual([p["code"] for p in self.reads("Rouille au bas de caisse. Module ABS besoin de réparation. Chargeur manquant.")["penalties"]],
                         ["ROUILLE", "REPARATION", "CABLE"])

    def test_a_battery_sold_alone_is_not_a_car(self):
        self.assertEqual([e["code"] for e in signals.read({"title": "Batterie 40 kWh Nissan Leaf", "description": "bon état", "year": None})["exclusions"]], ["PAS_UNE_VOITURE"])
        self.assertEqual(signals.read({"title": "Batterie neuve ! Leaf 2016", "description": "", "year": 2016})["exclusions"], [])      # une voiture, avec son année

    def test_announced_range(self):
        for text, wanted in (("Autonomie 120 km pour 100 % de charge", (120, 120)), ("Automonie 95 km", (95, 95)), ("autonomie réelle : 45-55 km", (45, 55)),
                             ("93800 km, 150km autonomie", (150, 150)), ("110 km d'autonomie", (110, 110)), ("100 à 120 km d'autonomie", (100, 120)),
                             ("Autonomie de 138 000 km", None), ("138 000 km. Autonomie parfaite", None)):
            self.assertEqual(self.reads(text)["range_km"], wanted, text)

    def test_winter_range_is_read_apart_and_winter_tires_are_not_a_range(self):
        got = self.reads("60 km d'autonomie l'hiver")
        self.assertEqual((got["winter_km"], got["range_km"]), ((60, 60), None))
        got = self.reads("Pneus d hiver Autonomie 120 km")
        self.assertEqual((got["winter_km"], got["range_km"]), (None, (120, 120)))

    def test_seller(self):
        self.assertEqual(self.reads("Financement disponible")["seller"], "commercant")
        self.assertEqual(self.reads("Financement disponible", seller_type="ownr")["seller"], "particulier")      # le champ de la source gagne
        self.assertIsNone(self.reads("Bonne voiture")["seller"])

    def test_capacity_bars(self):
        for text, bars in (("Autonomie environ 100km 7/12 bien équipée", 7), ("11/12 barres", 11), ("Batterie 10/ 12", 10), ("il reste 11 barres de batterie", 11)):
            self.assertEqual(normalize.extract_capacity_bars(text)[0], bars, text)
        for text in ("garantie 12/12 mois", "batterie garantie 7/12 mois", "Autonomie 100 km. Libre le 7/12", "autonomie 100 km 7/12/2026"):
            self.assertIsNone(normalize.extract_capacity_bars(text), text)


class TestNote(unittest.TestCase):
    def test_points_add_up_and_the_note_explains_itself(self):
        n = note.compute_note(L(km=100000, seller_type="ownr", description="LeafSpy SOH 88 %, pneus d'hiver, sièges chauffants"))
        self.assertAlmostEqual(sum(p["points"] for p in n["parts"]) - sum(p["points"] for p in n["penalties"]), n["score"], delta=0.6)
        self.assertEqual((n["missing"], n["group"]), ([], "BONNE"))
        self.assertTrue(all(p["detail"] and 0 <= p["low"] <= p["points"] <= p["high"] <= p["max"] for p in n["parts"]))
        self.assertEqual(json.loads(json.dumps(n)), n)

    def test_unknown_battery_gives_a_range_not_a_bad_note(self):
        unknown = note.compute_note(L(km=100000, seller_type="ownr"))
        self.assertEqual((unknown["missing"], unknown["group"]), (["santé de la batterie"], "A_QUESTIONNER"))
        bad = note.compute_note(L(km=100000, seller_type="ownr", capacity_bars=9))
        good = note.compute_note(L(km=100000, seller_type="ownr", capacity_bars=12))
        self.assertLess(unknown["low"], bad["score"])
        self.assertLess(bad["score"], unknown["score"])
        self.assertLess(unknown["score"], good["score"])
        self.assertEqual({s["bars"]: s["score"] for s in unknown["scenarios"]}[12], good["score"])       # « et si » = la vraie note avec cette jauge

    def test_no_null_value_is_stored(self):
        def walk(v):
            if isinstance(v, dict):
                for x in v.values():
                    walk(x)
            elif isinstance(v, list):
                for x in v:
                    walk(x)
            else:
                self.assertIsNotNone(v)
        walk(note.compute_note(L(title="Nissan Leaf")))

    def test_weak_battery_is_excluded_from_text_bars_or_percentage(self):
        self.assertEqual(codes(note.compute_note(L(capacity_bars=8))), ["BATTERIE_FAIBLE"])
        self.assertEqual(codes(note.compute_note(L(capacity_bars=9))), [])
        self.assertEqual(codes(note.compute_note(L(soh_announced=60))), ["BATTERIE_FAIBLE"])
        self.assertEqual(codes(note.compute_note(L(soh_announced=84.5, capacity_bars=8))), [])           # le pourcentage est plus précis que la jauge

    def test_photo_reading_never_excludes_and_stays_to_confirm(self):
        listing = {**L(km=100000), "photos": {"facts": {"soh_photo": {"value": 55, "photo": 2}}}}
        n = note.compute_note(listing)
        self.assertEqual(codes(n), [])
        self.assertIn("santé lue sur une photo, à confirmer", n["missing"])

    def test_taxes_decide_what_is_over_budget(self):
        private, dealer = (note.compute_note(L(price=4500, seller_type=t)) for t in ("ownr", "delr"))
        self.assertEqual((private["total"], codes(private)), (4949, []))
        self.assertEqual((dealer["total"], codes(dealer)), (5174, ["HORS_BUDGET"]))
        self.assertEqual((note.max_offer("particulier"), note.max_offer("commercant")), (4546, 4348))
        self.assertIn("4348 $", dealer["exclusions"][0]["evidence"])
        for kind in ("particulier", "commercant"):                                   # le prix à obtenir tient vraiment dans le budget
            self.assertLessEqual(note._total(note.max_offer(kind), kind)[1], 5000)

    def test_lower_price_is_always_better(self):
        scores = [note.compute_note(L(price=p, km=100000))["score"] for p in (1600, 2500, 3500, 4500)]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(len(set(scores)), 4)

    def test_replaced_battery_uses_the_new_capacity(self):
        n = note.compute_note(L(title="2016 Nissan Leaf", description="Batterie remplacée par une 40 kWh il y a trois ans"))
        self.assertIn("preuve du remplacement de la batterie", n["missing"])
        self.assertEqual(next(p for p in n["parts"] if p["key"] == "hiver")["points"], 30)

    def test_an_optimistic_seller_cannot_beat_physics(self):
        plain = note.compute_note(L(km=100000))
        bragging = note.compute_note(L(km=100000, description="Autonomie 390 km"))
        self.assertLessEqual(bragging["high"], plain["high"])

    def test_no_price_means_no_note(self):
        self.assertIsNone(note.compute_note(L(price=None)))
        self.assertIsNone(note.compute_note(L(price=0)))


class TestTwins(unittest.TestCase):
    def test_a_defect_admitted_in_one_ad_counts_for_the_other(self):
        a = L("a", "2016 Nissan Leaf", "139000 km autonomie 95km 7/12, rouille. Garage Zébulon Automobile", 2050)
        b = L("b", "2016 Nissan Leaf SL", "Belle occasion chez Zébulon Automobile, pneus d'hiver", 2050)
        n = twins.compute_notes([a, b])
        self.assertEqual((codes(n["a"]), codes(n["b"])), (["BATTERIE_FAIBLE"], ["BATTERIE_FAIBLE"]))
        self.assertEqual((n["a"]["exclusions"][0]["twin"], n["b"]["exclusions"][0]["twin"]), (False, True))
        self.assertEqual([p["twin"] for p in n["b"]["penalties"]], [True])
        self.assertNotIn("kilométrage", n["b"]["missing"])

    def test_same_price_city_and_year_are_not_enough(self):
        a = L("a", "2016 Nissan Leaf", "Batterie 7/12, voiture de ma mère", 3000)
        b = L("b", "2016 Nissan Leaf", "Très propre, entretenue chez le concessionnaire", 3000)
        self.assertEqual(twins.find_twins([a, b]), {})
        self.assertEqual(codes(twins.compute_notes([a, b])["b"]), [])

    def test_different_mileage_is_another_car(self):
        text = "Garage Zébulon Automobile vous présente cette Leaf"
        self.assertEqual(twins.find_twins([L("a", description=text, km=100000), L("b", description=text, km=140000)]), {})
        self.assertEqual(set(twins.find_twins([L("a", description=text, km=100000), L("b", description=text)])), {"a", "b"})


class TestReferenceSort(unittest.TestCase):
    """Mêmes SITUATIONS que le tri fait à la main le 2026-12-30, réécrites avec des annonces inventées : ce qui doit rester, et ce qui doit sortir
    avec sa raison. Le classement exact des vraies annonces se compare hors du dépôt."""
    KEPT = {
        "2017, particulier": L("k1", "2017 Nissan Leaf", "138,000 km", 4100, seller_type="ownr"),
        "2016 SV sous le budget": L("k2", "Nissan Leaf SV 2016", "113 000 km, batterie 30 kWh, sièges avant chauffants, câble inclus", 4450, seller_type="ownr"),
        "pas chère, très roulée": L("k3", "2016 Nissan Leaf", "Pneus d hiver, autonomie 120 km. Aucune réparation à prévoir", 2800, km=226000),
    }
    OUT = {
        "cellule": (L("o1", "2018 Nissan Leaf", "Très bon état. Cellule de batterie doit être remplacée", 4300), "BATTERIE_DEFECTUEUSE"),
        "ne recharge pas": (L("o2", "2016 Nissan Leaf", "Pour export ou pièces, batterie ne recharge pas", 1600), "EN_PANNE"),
        "ne démarre pas": (L("o3", "2016 Nissan Leaf", "Carrosserie propre. Ne démarre pas (vendue telle quelle)", 2400), "EN_PANNE"),
        "batterie seule": (L("o4", "Batterie 40 kw nissan leaf", "bon état, véhicule donneur 38000 km", 2600), "PAS_UNE_VOITURE"),
        "6 barres": (L("o5", "2016 Nissan Leaf", "Batterie : 6 barres sur 12", 2600), "BATTERIE_FAIBLE"),
        "commerçant trop cher": (L("o6", "2016 Nissan Leaf SV", "Financement disponible", 4750), "HORS_BUDGET"),
        "particulier trop cher": (L("o7", "2017 Nissan Leaf", "Aucune rouille", 4900, seller_type="ownr"), "HORS_BUDGET"),
    }

    def test_kept_and_excluded(self):
        for name, listing in self.KEPT.items():
            self.assertEqual(codes(note.compute_note(listing)), [], name)
        for name, (listing, code) in self.OUT.items():
            self.assertEqual(codes(note.compute_note(listing)), [code], name)

    def test_order_of_the_kept_ones(self):
        scores = [note.compute_note(l)["score"] for l in self.KEPT.values()]
        self.assertGreater(min(scores[:2]), scores[2])                               # 226 000 km : la moins bonne des trois malgré son prix


if __name__ == "__main__":
    unittest.main()
