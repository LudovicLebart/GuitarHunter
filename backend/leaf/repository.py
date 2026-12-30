"""Accès Postgres du bot pour Leaf Hunter (pool SYNCHRONE `backend.pg_db`, comme `pg_repository.py`).

Tables : `vehicle_deals`, `user_vehicle_matches`, `vehicle_price_history` (voir `backend/api/schema.sql`). Ne touche à
AUCUNE table guitare. Le logger est passé par l'appelant (piège du logger : seul `bot.{uid8}` est visible dans l'app)."""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from psycopg.types.json import Jsonb

from backend.leaf.settings import SETTINGS

_CHECKS = SETTINGS["disponibilite"]

_COLUMNS = ("source", "source_id", "link", "title", "description", "year", "trim", "km", "battery_kwh_low",
            "battery_kwh_high", "battery_source", "soh_announced", "soh_evidence", "capacity_bars", "vin",
            "seller_type", "location", "latitude", "longitude", "distance_km", "verdict", "duplicate_of")
_ANALYSIS_KEYS = ("battery_score", "winter_fit", "equipment", "risk_flags", "mentions", "capacity_bars_evidence",
                  "detail_unavailable", "price_fit", "ai", "ai_stale", "photos", "verdict_reasons")
# `analysis.expert` (niveau 3) n'est jamais produit par le passage : il est CONSERVÉ d'un passage à l'autre ; `analysis.ai` aussi
# tant que le passage n'en fournit pas de nouvelle (IA éteinte, plafond atteint).
# `note` et `availability` sont écrites à part (`note_refresh.py`, `availability.py`), jamais par un passage.
_PRESERVED_ANALYSIS = ("ai", "expert", "photos", "note", "availability")


def listing_to_row(listing: Dict[str, Any]) -> Dict[str, Any]:
    """Annonce passée par le pipeline -> colonnes de `vehicle_deals` (la ville va dans `location`, l'URL dans `link`)."""
    row = {c: listing.get(c) for c in _COLUMNS}
    row["link"] = listing.get("url") or listing.get("link")
    row["location"] = listing.get("city") or listing.get("location")
    row["flags"] = list(listing.get("flags") or [])
    row["image_urls"] = list(listing.get("image_urls") or [])
    row["analysis"] = {k: listing[k] for k in _ANALYSIS_KEYS if listing.get(k) is not None}
    return row


class LeafRepository:
    def __init__(self, pool, logger: Optional[logging.Logger] = None):
        self.pool = pool
        self.log = logger or logging.getLogger(__name__)

    def upsert_listing(self, listing: Dict[str, Any]) -> Dict[str, Any]:
        """Crée ou met à jour l'annonce. Retourne {'action': 'new'|'price_drop'|'price_up'|'unchanged',
        'previous_price'}. Une annonce revue redevient active ; chaque changement de prix ajoute un point d'historique."""
        deal_id, price = listing["id"], listing.get("price")
        row = listing_to_row(listing)
        with self.pool.connection() as conn:
            with conn.transaction():
                old = conn.execute("SELECT price, original_price, price_drop_amount FROM vehicle_deals WHERE id = %s "
                                   "FOR UPDATE", (deal_id,)).fetchone()
                previous = float(old["price"]) if old and old["price"] is not None else None
                if old is None:
                    action = "new"
                elif price is None or previous is None or float(price) == previous:
                    action = "unchanged"
                else:
                    action = "price_drop" if float(price) < previous else "price_up"
                drop = old["price_drop_amount"] if old else None
                if action == "price_drop":
                    drop = previous - float(price)
                elif action == "price_up":
                    drop = None
                original = old["original_price"] if old and old["original_price"] is not None else price
                bump = action != "unchanged"          # `timestamp` = dernier VRAI changement, pas le dernier passage
                if old is not None and listing.get("detail_unavailable"):
                    # Fiche illisible à CE passage (429...) : on ne dégrade pas ce qu'une lecture complète a déjà stocké
                    # (SOH et sa preuve, GPS, VIN, version, photos, scores, drapeaux) ; seuls le prix et la fraîcheur bougent.
                    conn.execute(
                        "UPDATE vehicle_deals SET price = %s, original_price = %s, price_drop_amount = %s, "
                        "\"timestamp\" = CASE WHEN %s OR status <> 'active' THEN now() ELSE \"timestamp\" END, "
                        "status = 'active', sold_at = NULL, last_seen_at = now() WHERE id = %s",
                        (price, original, drop, bump, deal_id))
                else:
                    params = {**{k: (Jsonb(v) if isinstance(v, (dict, list)) else v) for k, v in row.items()},
                              "id": deal_id, "price": price, "original_price": original, "price_drop_amount": drop}
                    cols = list(params)
                    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in ("id", "original_price", "analysis"))
                    kept_keys = ", ".join(f"'{k}', vehicle_deals.analysis->'{k}'" for k in _PRESERVED_ANALYSIS)   # constantes du module, jamais d'entrée externe
                    updates += f", analysis = jsonb_strip_nulls(jsonb_build_object({kept_keys})) || EXCLUDED.analysis"
                    conn.execute(
                        f"INSERT INTO vehicle_deals ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
                        f"ON CONFLICT (id) DO UPDATE SET {updates}, "
                        f"\"timestamp\" = CASE WHEN %(bump)s OR vehicle_deals.status <> 'active' THEN now() "
                        f"ELSE vehicle_deals.\"timestamp\" END, status = 'active', sold_at = NULL, last_seen_at = now()",
                        {**params, "bump": bump})
                if action in ("new", "price_drop", "price_up") and price is not None:
                    conn.execute("INSERT INTO vehicle_price_history (deal_id, price) VALUES (%s, %s)", (deal_id, price))
        return {"action": action, "previous_price": previous}

    def record_match(self, user_id: str, deal_id: str) -> bool:
        """Rend l'annonce visible pour l'utilisateur (et lève un retrait antérieur). True si le lien est NOUVEAU."""
        with self.pool.connection() as conn:
            row = conn.execute("INSERT INTO user_vehicle_matches (user_id, deal_id) VALUES (%s, %s) "
                               "ON CONFLICT (user_id, deal_id) DO UPDATE SET withdrawn = false "
                               "WHERE user_vehicle_matches.withdrawn RETURNING (xmax = 0) AS inserted",
                               (user_id, deal_id)).fetchone()
            return bool(row and row["inserted"])

    def touch_seen(self, deal_ids: Iterable[str]) -> int:
        """Annonce revue (même si elle ne passe pas les filtres d'un utilisateur : elle existe toujours) : met à jour
        `last_seen_at` et la réactive si elle était marquée vendue."""
        ids = list(deal_ids)
        if not ids:
            return 0
        with self.pool.connection() as conn:
            return conn.execute("UPDATE vehicle_deals SET last_seen_at = now(), status = 'active', sold_at = NULL "
                                "WHERE id = ANY(%s)", (ids,)).rowcount

    def mark_withdrawn(self, user_id: str, deal_ids: Iterable[str]) -> int:
        """Annonces déjà liées à CET utilisateur qui, revues, ne passent plus SES filtres/règles (prix hors budget, mot
        « accident », SOH sous le seuil...) : retirées de SA vue. Jamais de changement du statut global : l'annonce reste
        visible pour les autres utilisateurs. Le retrait est levé par `record_match` quand un passage la retient de nouveau."""
        ids = list(deal_ids)
        if not ids:
            return 0
        with self.pool.connection() as conn:
            return conn.execute("UPDATE user_vehicle_matches SET withdrawn = true "
                                "WHERE user_id = %s AND deal_id = ANY(%s) AND NOT withdrawn", (user_id, ids)).rowcount

    def mark_sold(self, deal_ids: Iterable[str]) -> int:
        ids = list(deal_ids)
        if not ids:
            return 0
        with self.pool.connection() as conn:
            return conn.execute("UPDATE vehicle_deals SET status = 'sold', sold_at = now(), \"timestamp\" = now() "
                                "WHERE id = ANY(%s) AND status <> 'sold'", (ids,)).rowcount

    def active_ids(self, source: Optional[str] = None) -> List[str]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT id FROM vehicle_deals WHERE status = 'active' AND (%s::text IS NULL OR source = %s)",
                                (source, source)).fetchall()
        return [r["id"] for r in rows]

    def get_vehicle(self, deal_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute("SELECT * FROM vehicle_deals WHERE id = %s", (deal_id,)).fetchone()

    def price_history(self, deal_id: str) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute("SELECT price, seen_at FROM vehicle_price_history WHERE deal_id = %s ORDER BY seen_at, id",
                                (deal_id,)).fetchall()

    def comparables(self) -> List[Dict[str, Any]]:
        """Annonces actives avec année, km et prix, pour la régression `scoring.price_fit`."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT year, km, price FROM vehicle_deals WHERE status = 'active' AND year IS NOT NULL "
                                "AND km IS NOT NULL AND price IS NOT NULL "
                                "AND (source <> 'facebook' OR last_seen_at > now() - make_interval(days => %s))",
                                (SETTINGS["scores"]["comparables_facebook_vus_depuis_jours"],)).fetchall()
        return [{"year": r["year"], "km": r["km"], "price": float(r["price"])} for r in rows]

    # ------------------------------------------------------------------ passages et configuration

    def get_leaf_config(self, user_id: str) -> Dict[str, Any]:
        """`users.config.leafConfig` brut ({} si absent : Leaf désactivé)."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT config FROM users WHERE uid = %s", (user_id,)).fetchone()
        cfg = (row or {}).get("config") or {}
        return cfg.get("leafConfig") or {}

    def record_run(self, user_id: str, source: str, outcome: str, detail: Optional[str] = None,
                   cards_seen: Optional[int] = None, kept: Optional[int] = None,
                   duration_ms: Optional[int] = None) -> None:
        """Un passage d'une source dans `scrape_runs` (source `leaf_<nom>`, distincte de `facebook`/`kijiji`)."""
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO scrape_runs (user_id, source, outcome, detail, cards_seen, kept, duration_ms) "
                         "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (user_id, f"leaf_{source}", outcome, detail, cards_seen, kept, duration_ms))

    def recent_outcomes(self, user_id: str, source: str, limit: int = 5) -> List[str]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT outcome FROM scrape_runs WHERE user_id = %s AND source = %s "
                                "ORDER BY created_at DESC, id DESC LIMIT %s", (user_id, f"leaf_{source}", limit)).fetchall()
        return [r["outcome"] for r in rows]

    def mark_stale_sold(self, days: int = _CHECKS["ancien_apres_jours"], facebook_days: int = _CHECKS["ancien_apres_jours_facebook"]) -> int:
        """Annonces actives non revues depuis `days` jours : marquées vendues (nettoyage `LEAF_CLEANUP`). Facebook a une fenêtre
        PLUS LONGUE (`facebook_days`) : le scan ne lit que les 20 plus récentes, une annonce plus ancienne mais toujours en ligne
        n'est plus revue, donc une courte fenêtre la vendrait à tort ; sans aucune règle, une annonce vendue resterait affichée
        pour toujours. Les annonces Facebook encore dans les 20 premières sont revues (`known_unchanged`) et ne vieillissent pas."""
        with self.pool.connection() as conn:
            return conn.execute(
                "UPDATE vehicle_deals SET status = 'sold', sold_at = now(), \"timestamp\" = now() WHERE status = 'active' AND "
                "last_seen_at < now() - make_interval(days => CASE WHEN source = 'facebook' THEN %s ELSE %s END)",
                (facebook_days, days)).rowcount

    def nearest_facebook_city(self, latitude: float, longitude: float, max_km: float) -> Optional[Dict[str, Any]]:
        """Ville du catalogue partagé (`cities`) la plus proche du point de référence, avec son identifiant Facebook
        (`COALESCE(fb_location_id, id)`, comme le scraper des guitares), dans un rayon de `max_km`. None si aucune."""
        from backend.leaf.geo import calculate_distance
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT id, name, latitude, longitude, COALESCE(fb_location_id, id) AS fb_id FROM cities "
                                "WHERE latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
        best = None
        for r in rows:
            d = calculate_distance(latitude, longitude, r["latitude"], r["longitude"])
            if d <= max_km and (best is None or d < best["distance_km"]):
                best = {"id": r["fb_id"], "name": r["name"], "distance_km": d,
                        "latitude": r["latitude"], "longitude": r["longitude"]}
        return best

    def known_unchanged(self, user_id: str, deal_id: str, price) -> bool:
        """Vrai si l'annonce est déjà stockée avec ce prix (inutile de rouvrir sa fiche : ~10 s pour Facebook). Le lien avec
        l'utilisateur est créé s'il manque, SANS lever un retrait existant (une annonce écartée par ses filtres le reste)."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT price FROM vehicle_deals WHERE id = %s AND status = 'active'", (deal_id,)).fetchone()
            if not row or row["price"] is None or price is None or float(row["price"]) != float(price):
                return False
            conn.execute("UPDATE vehicle_deals SET last_seen_at = now() WHERE id = %s", (deal_id,))      # la carte est toujours en ligne
            conn.execute("INSERT INTO user_vehicle_matches (user_id, deal_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user_id, deal_id))
            return True

    # ------------------------------------------------------------------ IA (niveau 2)

    def get_ai(self, deal_id: str) -> Optional[Dict[str, Any]]:
        """`analysis.ai` stockée de l'annonce (None si jamais analysée)."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT analysis->'ai' AS ai FROM vehicle_deals WHERE id = %s", (deal_id,)).fetchone()
        return (row or {}).get("ai")

    def get_photos(self, deal_id: str) -> Optional[Dict[str, Any]]:
        """`analysis.photos` stockée (lecture des captures d'écran), None si jamais lue."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT analysis->'photos' AS p FROM vehicle_deals WHERE id = %s", (deal_id,)).fetchone()
        return (row or {}).get("p")

    def count_ai_calls(self, action: str = "leaf_t2", hours: int = _CHECKS["fenetre_plafonds_h"], ok_only: bool = False) -> int:
        """Appels du modèle des dernières `hours` heures, pour le plafond quotidien. Par défaut tous (une tentative échouée est
        facturable) ; `ok_only` : seulement les réponses obtenues (plafond de l'Expert : un nouvel essai ne consomme pas deux places)."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT count(*) AS n FROM llm_usage WHERE action = %s AND created_at >= now() - make_interval(hours => %s) "
                               "AND (NOT %s OR ok)", (action, hours, ok_only)).fetchone()
        return int(row["n"])

    def get_visible_vehicle(self, user_id: str, deal_id: str) -> Optional[Dict[str, Any]]:
        """Annonce telle que l'utilisateur la voit (lien `user_vehicle_matches` obligatoire), ou None."""
        with self.pool.connection() as conn:
            return conn.execute("SELECT d.* FROM vehicle_deals d JOIN user_vehicle_matches m ON m.deal_id = d.id AND m.user_id = %s "
                                "WHERE d.id = %s", (user_id, deal_id)).fetchone()

    def store_expert(self, deal_id: str, opinion: Dict[str, Any]) -> None:
        """`analysis.expert` : conservé par les passages suivants (voir `_PRESERVED_ANALYSIS`)."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE vehicle_deals SET analysis = COALESCE(analysis, '{}'::jsonb) || jsonb_build_object('expert', %s::jsonb), "
                         "\"timestamp\" = now() WHERE id = %s", (Jsonb(opinion), deal_id))

    def vehicle_summaries(self) -> List[Dict[str, Any]]:
        """Annonces ACTIVES déjà stockées, au format lu par `dedup.same_vehicle` : sert à marquer les doublons ENTRE passages (et entre sources)."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT id, title, year, trim, km, vin, latitude, longitude, price, location, first_seen_at, duplicate_of "
                                "FROM vehicle_deals WHERE status = 'active'").fetchall()
        return [{**r, "price": float(r["price"]) if r["price"] is not None else None, "city": r["location"]} for r in rows]

    # ------------------------------------------------------------------ note et disponibilité

    def active_rows(self) -> List[Dict[str, Any]]:
        """Toutes les annonces actives, complètes, pour recalculer leurs notes (`note_refresh.refresh_notes`)."""
        with self.pool.connection() as conn:
            return conn.execute("SELECT * FROM vehicle_deals WHERE status = 'active' ORDER BY id").fetchall()

    def _merge_analysis(self, deal_id: str, key: str, value: Dict[str, Any]) -> None:
        """Écrit UNE clé de `analysis`. `timestamp` ne bouge pas : ce n'est pas un changement de l'annonce."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE vehicle_deals SET analysis = COALESCE(analysis, '{}'::jsonb) || jsonb_build_object(%s::text, %s::jsonb) "
                         "WHERE id = %s", (key, Jsonb(value), deal_id))

    def store_note(self, deal_id: str, note: Dict[str, Any]) -> None:
        self._merge_analysis(deal_id, "note", note)

    def store_availability(self, deal_id: str, state: str) -> None:
        """Résultat et date de la dernière vérification de la page (`online`, `gone`, `unknown`, `blocked`)."""
        self._merge_analysis(deal_id, "availability", {"state": state, "at": datetime.now(timezone.utc).isoformat()})

    def availability_rows(self, user_id: str, source: str) -> List[Dict[str, Any]]:
        """Annonces actives d'une source que l'utilisateur voit (ni écartées par ses filtres, ni rejetées à la main), avec leur note et la date
        de leur dernière vérification."""
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT d.id, d.source_id, d.link, d.last_seen_at, d.analysis->'note'->>'group' AS note_group, "
                "(d.analysis->'note'->>'score')::int AS note_score, (d.analysis->'availability'->>'at')::timestamptz AS checked_at "
                "FROM vehicle_deals d JOIN user_vehicle_matches m ON m.deal_id = d.id AND m.user_id = %s AND NOT m.withdrawn "
                "LEFT JOIN user_vehicle_state s ON s.deal_id = d.id AND s.user_id = m.user_id "
                "WHERE d.status = 'active' AND d.source = %s AND COALESCE(s.is_rejected, false) = false ORDER BY d.id",
                (user_id, source)).fetchall()

    def count_facebook_checks(self, hours: int = _CHECKS["fenetre_plafonds_h"]) -> int:
        """Pages Facebook ouvertes pour une vérification depuis `hours` heures, tous comptes confondus (Facebook ne voit qu'un serveur)."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT count(*) AS n FROM vehicle_deals WHERE source = 'facebook' AND "
                               "(analysis->'availability'->>'at')::timestamptz >= now() - make_interval(hours => %s)", (hours,)).fetchone()
        return int(row["n"])
