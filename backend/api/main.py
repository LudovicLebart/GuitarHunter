"""Service API (FastAPI) — première tranche du Chantier A (bus de commandes uniquement).

Construit en isolation sur la branche `claude/firestore-postgres-migration`, sans toucher au
chemin Firestore existant (FIRESTORE_MIGRATION_PLAN.md §5.1). Rien n'est branché à la prod :
ni le frontend (`firestoreService.js`) ni le bot (`main.py`) n'appellent ce service pour
l'instant — bascule décidée séparément une fois toutes les tranches validées à parité.

Lancement local : uvicorn backend.api.main:app --reload
"""
import os
import asyncio
import decimal
import gzip
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional, Union

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware

try:  # orjson : 5 à 10x plus rapide que jsonable_encoder + json.dumps ; absent => repli identique en comportement
    import orjson
except ImportError:  # pragma: no cover - dépend de l'environnement
    orjson = None

from backend.url_guard import is_listing_url, is_storage_image_url
from backend.api.auth import get_admin_uid, get_current_uid, is_admin_uid, verify_token
from backend.api.db import DATABASE_URL, close_pool, get_pool, init_pool
from backend.api import (admin_repo, chat_claude, config_guard, chat_repo, cost_alert, index_version, input_guard, model_alerts, cities_repo, commands_repo, deals_repo, fiches_repo, leaf_config, leaf_repo, logs_repo, ops_read, restoration_repo,
                         shared_repo, usage_repo, users_repo)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_pool()
    version_task = asyncio.create_task(index_version.run_listener(DATABASE_URL))  # ETag/304 de /deals/index
    yield
    version_task.cancel()
    await asyncio.gather(version_task, return_exceptions=True)
    await close_pool()


app = FastAPI(title="Guitar Hunter API", lifespan=lifespan)
app.include_router(ops_read.router)   # lecture seule, protégée par OPS_READ_TOKEN (désactivée sans elle)

logger = logging.getLogger(__name__)

# Regroupement des notifications `deal_changes` par socket (voir `ws_deals`).
_NOTIFY_BATCH_DELAY_S = 0.25
_NOTIFY_BULK_THRESHOLD = 50
_INDEX_IDS_MAX = 200  # > _NOTIFY_BULK_THRESHOLD : au-delà de 50 ids le serveur envoie `bulk` (relecture complète)

# Connexions LISTEN des WebSockets : chacune est une vraie connexion Postgres HORS du pool. Sans plafond, un seul compte
# pouvait épuiser `max_connections` pour tout le monde (API, bot). Un onglet ouvre 3 à 5 sockets.
_WS_MAX_PER_USER = 15
_WS_MAX_TOTAL = 120
_ws_open: dict = {}          # connexion LISTEN -> (uid, rappel de terminaison)


async def _safe_send(websocket: WebSocket, data) -> None:
    """Envoi d'un push lancé en tâche (`loop.create_task`) : un socket déjà fermé ne doit pas laisser une exception orpheline."""
    try:
        await websocket.send_json(data)
    except Exception:
        logger.debug("push WebSocket abandonné (socket fermé)", exc_info=True)


async def _connect_listener(websocket: WebSocket, uid: str):
    """Connexion LISTEN dédiée au socket, ou `None` (socket refermé, code 1013) quand le plafond par compte ou global est
    atteint. Si Postgres coupe cette connexion (redémarrage, bascule HA), le socket est fermé (1011) pour que le client se
    reconnecte et relise : sans cela il restait ouvert mais muet, et le client se croyait à jour. Libérer avec `_close_listener`."""
    if len(_ws_open) >= _WS_MAX_TOTAL or sum(1 for u, _cb in _ws_open.values() if u == uid) >= _WS_MAX_PER_USER:
        await websocket.close(code=1013)  # try again later
        return None
    conn = await asyncpg.connect(DATABASE_URL)
    loop = asyncio.get_running_loop()

    def _on_terminated(_connection):
        async def _close():
            try:
                await websocket.close(code=1011)
            except Exception:
                pass  # déjà fermé côté client
        loop.create_task(_close())

    conn.add_termination_listener(_on_terminated)
    _ws_open[conn] = (uid, _on_terminated)
    return conn


async def _close_listener(conn) -> None:
    _uid, callback = _ws_open.pop(conn, (None, None))
    if callback is not None:
        try:
            conn.remove_termination_listener(callback)  # retiré AVANT close() : sinon on refermerait un socket déjà parti
        except Exception:
            pass
    await conn.close()

# Origines autorisées à lire les réponses (le navigateur bloque sinon les appels cross-origin
# du frontend, hébergé sur une origine différente). Auth par en-tête Authorization (pas de
# cookies) — allow_credentials=False, pas besoin d'assouplir vers "*".
ALLOWED_ORIGINS = [
    "https://ludoviclebart.github.io",
    "http://localhost:5173",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Server-Timing"],  # lisible par fetch() cross-origin (mesure de /deals/index)
)

# Compression des réponses HTTP (2026-09-27) : aucune n'était activée — le JSON de /deals/index
# (très répétitif, donc très compressible) partait en clair, coûteux sur la bande passante montante
# limitée d'un serveur résidentiel exposé via Tailscale Funnel. Sans effet sur les WebSockets
# (upgrades de connexion, jamais des réponses HTTP classiques — ce middleware ne s'y applique pas).
app.add_middleware(GZipMiddleware, minimum_size=1000)


# Un handler d'exception explicite passe par CORSMiddleware (contrairement à une exception non
# gérée, qui remonte jusqu'au ServerErrorMiddleware de Starlette — en dehors de CORSMiddleware,
# donc sans en-têtes CORS) : le navigateur ne peut alors plus distinguer une vraie panne réseau
# d'un 500 serveur, les deux se rapportant comme un `TypeError: Failed to fetch` générique côté
# fetch(). Trouvé le 2026-09-26 en investiguant un "Failed to fetch" systématique côté UI.
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Erreur non gérée sur %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Erreur interne du serveur."})


@app.get("/health")
async def health():
    return {"status": "ok"}


# --- Config utilisateur / botStatus (Phase A.2) --------------------------------------------
# Remplace onBotConfigUpdate/updateUserConfig (firestoreService.js). L'utilisateur (ligne
# `users`) est créé ici par `POST /users/me` (premier contact authentifié, appelé par le front après
# la connexion) ; le bot y pose la config par défaut au démarrage de son thread. Un GET avant ce
# premier contact renvoie 404.

@app.post("/users/me")
async def ensure_my_user(uid: str = Depends(get_current_uid)):
    """Crée la ligne `users` de l'appelant si elle n'existe pas (idempotent). Le bot découvre les
    utilisateurs en lisant cette table : sans cet appel, un nouvel inscrit n'aurait jamais de bot."""
    created = await users_repo.ensure_user_exists(get_pool(), uid, {})
    return {"created": created}


class UserConfigPatch(BaseModel):
    """Corps libre (mêmes clés que `scanConfig`/`exclusionKeywords`/`analysisConfig`, décidées
    côté frontend) — pas de schéma Pydantic strict, comme le blob JSONB `config` qui les reçoit."""
    model_config = {"extra": "allow"}


@app.get("/users/me/config")
async def get_my_config(uid: str = Depends(get_current_uid)):
    pool = get_pool()
    config = await users_repo.get_user_config(pool, uid)
    if config is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dossier Python introuvable.")
    return config


@app.patch("/users/me/config")
async def patch_my_config(body: UserConfigPatch, uid: str = Depends(get_current_uid)):
    patch = body.model_dump(exclude_unset=True)
    try:
        # revue R-6-3 ; en thread : json.dumps d'un corps de plusieurs Mo bloquerait la boucle d'événements
        await asyncio.to_thread(config_guard.validate_config_patch, patch)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    pool = get_pool()
    try:
        merged = await users_repo.update_user_config(pool, uid, patch, check_merged=config_guard.validate_merged_size)
    except ValueError as e:  # configuration fusionnée trop grosse
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dossier Python introuvable.")
    return merged


@app.websocket("/ws/users/me/config")
async def ws_user_config(websocket: WebSocket, token: str = Query(...)):
    try:
        uid = await asyncio.to_thread(verify_token, token)  # en thread : bloquant (certificats Google), voir auth.py
    except ValueError:
        await websocket.close(code=1008)
        return

    await websocket.accept()

    listen_conn = await _connect_listener(websocket, uid)
    if listen_conn is None:
        return
    listener_added = False
    try:
        loop = asyncio.get_running_loop()

        def _on_notify(connection, pid, channel, payload):
            data = json.loads(payload)
            if data.get("user_id") != uid:
                return
            loop.create_task(_safe_send(websocket, data))

        await listen_conn.add_listener("user_config_changes", _on_notify)
        listener_added = True
        try:
            await websocket.send_json({"type": "ready"})
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, OSError):  # OSError : uvicorn.ClientDisconnected ; RuntimeError : socket déjà fermé
            pass
    finally:
        if listener_added:
            await listen_conn.remove_listener("user_config_changes", _on_notify)
        await _close_listener(listen_conn)


class CommandCreate(BaseModel):
    type: str
    payload: Optional[Any] = None


class CommandOut(BaseModel):
    id: int
    type: str
    payload: Optional[Any] = None
    status: str
    # Message d'échec renseigné par le bot (`commands.error_message`) — le frontend
    # (useCities.js) l'affiche tel quel dans le bandeau d'erreur ; sans ce champ, tout échec
    # d'ADD_CITY retombait sur un message générique sans cause.
    error: Optional[str] = None


@app.post("/commands", response_model=CommandOut, status_code=status.HTTP_201_CREATED)
async def create_command(body: CommandCreate, uid: str = Depends(get_current_uid)):
    """Équivalent HTTP de `firestoreService.js::addCommand()` — même contrat (type, payload)."""
    # Revue R-6-1 : le bot ouvre cette adresse dans un navigateur du serveur ; seules les annonces
    # Facebook/Kijiji en https sont acceptées.
    if body.type == "SCAN_URL" and not is_listing_url(body.payload):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Adresse refusée : une annonce Facebook ou Kijiji en https est attendue.")
    try:  # revue de l'API : type connu, charge bornée
        input_guard.validate_command(body.type, body.payload)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    pool = get_pool()
    # Plafond de commandes en attente : chaque ANALYZE_DEAL/REANALYZE_ALL/REFRESH déclenche des appels payants.
    if await commands_repo.count_pending(pool, uid) >= input_guard.MAX_PENDING_COMMANDS:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Trop de commandes en attente : patiente le temps qu'elles soient traitées.")
    command_id = await commands_repo.create_command(pool, uid, body.type, body.payload)
    return CommandOut(id=command_id, type=body.type, payload=body.payload, status="pending")


@app.get("/commands/{command_id}", response_model=CommandOut)
async def get_command(command_id: int, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    row = await commands_repo.get_command(pool, uid, command_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Commande introuvable.")
    return CommandOut(id=row["id"], type=row["type"], payload=row["payload"], status=row["status"],
                      error=row["error_message"])


class UsageIn(BaseModel):
    """Usage d'un appel Gemini fait par le chat (navigateur). Bornes larges mais finies : l'endpoint
    est authentifié, pas public, mais un client buggé ne doit pas pouvoir polluer la table."""
    model: str
    action: str
    deal_id: Optional[str] = None
    images: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    thoughts_tokens: int = 0
    latency_ms: Optional[int] = None
    ok: bool = True
    error_type: Optional[str] = None


@app.post("/usage", status_code=status.HTTP_204_NO_CONTENT)
async def post_usage(body: UsageIn, uid: str = Depends(get_current_uid)):
    """Chantier C-0 : enregistre l'usage d'un tour de chat. Jamais bloquant côté client
    (appel fire-and-forget) ; ici, validation minimale puis insertion."""
    row = body.model_dump()
    for k in ("images", "input_tokens", "cached_tokens", "output_tokens", "thoughts_tokens"):
        if not 0 <= row[k] <= 5_000_000:
            raise HTTPException(status_code=422, detail=f"{k} hors bornes")
    if len(row["model"]) > 100 or len(row["action"]) > 60 or len(row["error_type"] or "") > 40:
        raise HTTPException(status_code=422, detail="model/action/error_type trop longs")
    # Le navigateur ne déclare que des tours Gemini : les tours Claude seront enregistrés par le serveur lui-même (le coût et
    # l'alerte ne doivent pas reposer sur un chiffre qu'un client peut inventer). Les lus du cache ne dépassent jamais l'entrée.
    if row["model"].startswith("claude"):
        raise HTTPException(status_code=422, detail="Les tours Claude sont enregistrés par le serveur.")
    row["cached_tokens"] = min(row["cached_tokens"], row["input_tokens"])
    if not row["ok"]:  # échec d'un modèle vu du navigateur : alerte si la cause est à traiter ou se répète
        model_alerts.report_failure(usage_repo.provider_of(row["model"]), row["model"], row["error_type"], source="browser")
    pool = get_pool()
    await usage_repo.add_usage(pool, uid, row)
    today = await pool.fetchval("SELECT (now() AT TIME ZONE 'America/Toronto')::date::text")
    await cost_alert.maybe_alert(pool, today)


@app.get("/logs")
async def list_logs(limit: int = Query(100, ge=1, le=1000), uid: str = Depends(get_current_uid)):
    """Derniers logs du bot de l'utilisateur (LogViewer), du plus ancien au plus récent. Pas de
    WebSocket : le frontend poll toutes les 3s, cadence du flush de `PostgresHandler`."""
    return await logs_repo.list_logs(get_pool(), uid, limit)


# --- Deals (tranche 2) --------------------------------------------------------------------
# Remplace onDealsIndexUpdate/fetchDealsByIds/rejectDeal/deleteDeal/toggleDealFavorite/
# toggleDealPurchased/setDealClassification (firestoreService.js). Chat et plan de
# restauration : tranches suivantes, pas dans ce périmètre.

def _json_default(value):
    """`default` d'orjson : `Decimal` (colonnes NUMERIC) comme `jsonable_encoder` (float)."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    raise TypeError(f"Type non sérialisable : {type(value).__name__}")


def to_columnar(data: list[dict]) -> dict:
    """Forme colonnaire d'une liste de lignes de MÊMES clés : `{"cols": [...], "rows": [[...], ...]}`.
    Mesuré le 2026-11-04 : ~58 noms de clés (17 octets en moyenne) répétés à chaque ligne = plus de 8 Mo
    sur 15,7 Mo d'index. Le client (`src/utils/indexColumnar.js`) reconstruit exactement les mêmes objets."""
    cols = list(data[0].keys()) if data else []
    return {"cols": cols, "rows": [[d.get(c) for c in cols] for d in data]}  # .get : une ligne aux clés différentes donne null, pas une 500


def encode_rows_json(rows, accept_gzip: bool, columnar: bool = False) -> tuple[bytes, bool, int]:
    """Corps JSON (éventuellement gzippé) d'une liste de lignes — CPU pur, à appeler HORS de la boucle
    d'événements (`asyncio.to_thread`). Mesuré le 2026-11-03 sur 8 444 annonces (16,5 Mo) :
    `jsonable_encoder` 0,95 s + gzip niveau 9 0,40 s bloquaient toute l'API (3 index simultanés =>
    `/health` figé ~1,1 s par passage). Niveau 4 : ~3x moins cher pour une taille quasi identique.

    orjson est strict (clé non-str, type inconnu => TypeError) : au moindre refus on retombe sur
    `jsonable_encoder`, plus lent mais permissif, plutôt que de renvoyer une 500 sur toute la liste.
    Retourne (corps, gzippé?, taille brute avant gzip)."""
    data = [dict(r) for r in rows]
    if columnar:
        data = to_columnar(data)
    body = None
    if orjson is not None:
        try:
            body = orjson.dumps(data, default=_json_default)
        except (TypeError, ValueError):
            logger.warning("encode_rows_json: orjson a refusé une valeur, repli sur jsonable_encoder", exc_info=True)
    if body is None:
        body = json.dumps(jsonable_encoder(data), ensure_ascii=False).encode("utf-8")
    raw_len = len(body)
    if accept_gzip:
        return gzip.compress(body, 4), True, raw_len
    return body, False, raw_len


async def rows_json_response(request: Request, rows, columnar: bool = False) -> tuple[Response, int]:
    """Réponse JSON d'une liste de lignes SANS bloquer la boucle (voir `encode_rows_json`). `Content-Encoding`
    posé ici : GZipMiddleware laisse passer une réponse déjà encodée (même principe que _SSE_HEADERS)."""
    accept_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
    body, gzipped, raw_len = await asyncio.to_thread(encode_rows_json, rows, accept_gzip, columnar)
    headers = {"Vary": "Accept-Encoding"}
    if gzipped:
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers), raw_len


@app.get("/deals")
async def list_deals(request: Request, status_filter: Optional[str] = Query(None, alias="status"), favorite: bool = False, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    rows = await deals_repo.list_deals(pool, uid, status=status_filter, favorite_only=favorite)
    return (await rows_json_response(request, rows))[0]


class DealIdsBody(BaseModel):
    ids: list[str]


@app.post("/deals/by-ids")
async def get_deals_by_ids(request: Request, body: DealIdsBody, uid: str = Depends(get_current_uid)):
    try:
        input_guard.validate_deal_ids(body.ids)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    pool = get_pool()
    rows = await deals_repo.get_deals_by_ids(pool, uid, body.ids)
    return (await rows_json_response(request, rows))[0]


# Déclaré AVANT /deals/{deal_id} : un chemin dynamique à un segment intercepterait sinon
# silencieusement "index" comme un deal_id (même piège déjà rencontré sur PATCH .../order vs
# .../{item_id}, tranche 4 restauration — voir JOURNAL.md).
@app.get("/deals/index")
async def list_deals_index(request: Request, status_filter: Optional[str] = Query(None, alias="status"), favorite: bool = False, perf: bool = False, ids: Optional[str] = Query(None), fmt: Optional[str] = Query(None, alias="format"), uid: str = Depends(get_current_uid)):
    """Version allégée de `GET /deals` (2026-09-26) : exclut les colonnes lourdes (images,
    texte de raisonnement IA, overrides détaillés) — mesuré à 34 Mo/7210 annonces sur `GET /deals`,
    téléchargés et parsés en entier à chaque chargement de page. `apiService.js::onDealsIndexUpdate`
    consomme désormais cet endpoint pour peupler la liste/les stats ; les documents complets
    restent chargés à la demande via `POST /deals/by-ids`, seulement pour les annonces visibles
    (mécanisme déjà existant côté frontend, `useDealsManager.js::loadedDeals`).

    `?format=columnar` (2026-11-04) : `{"cols": [...], "rows": [[...]]}` au lieu d'un tableau d'objets
    (sans les noms de clés répétés par ligne) ; sans ce paramètre, l'ancienne forme est inchangée.

    `?perf=1` (2026-10-13, diagnostic opt-in) : réponse mesurée — en-têtes `Server-Timing` (`sql`,
    `ser`, `raw`, `rows`) et une ligne de log. Sans ce paramètre, chemin et en-têtes inchangés."""
    pool = get_pool()
    if fmt not in (None, "objects", "columnar"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "format : 'columnar' ou 'objects'.")
    columnar = fmt == "columnar"
    # ETag/304 (2026-11-04) : seulement pour la lecture COMPLÈTE sans filtre ni diagnostic. La version est lue AVANT le SQL :
    # un changement survenu pendant la lecture donne une version plus récente au prochain appel, jamais un 304 à tort.
    etag = None
    if ids is None and status_filter is None and not favorite and not perf:
        etag = index_version.etag_for(uid, "col" if columnar else "obj")
    cache_headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Accept-Encoding"} if etag else {}
    if etag and index_version.matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
    id_list = None
    if ids is not None:  # `?ids=a,b,c` : synchronisation incrémentale (le client ne relit que les annonces notifiées)
        id_list = [i.strip() for i in ids.split(",") if i.strip()]
        if len(id_list) > _INDEX_IDS_MAX:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Au plus {_INDEX_IDS_MAX} ids par lecture incrémentale.")
    # Le diagnostic coûte une sérialisation tamponnée en mémoire sur l'unique worker : réservé aux ADMINS (claim `admin`) ;
    # pour tout autre utilisateur `?perf=1` est ignoré en silence (chemin normal, aucune erreur côté client).
    if perf and not await asyncio.to_thread(is_admin_uid, uid):
        perf = False
    t0 = time.perf_counter()
    rows = await deals_repo.list_deals_index(pool, uid, status=status_filter, favorite_only=favorite, ids=id_list)
    if not perf:
        response = (await rows_json_response(request, rows, columnar))[0]
        response.headers.update(cache_headers)
        return response
    t_sql = time.perf_counter()
    response, raw_bytes = await rows_json_response(request, rows, columnar)  # MÊME chemin que la production : la mesure décrit ce que reçoivent les clients
    t_ser = time.perf_counter()
    sql_ms, ser_ms = (t_sql - t0) * 1000, (t_ser - t_sql) * 1000
    response.headers["Server-Timing"] = f'sql;dur={sql_ms:.0f}, ser;dur={ser_ms:.0f}, raw;desc="{raw_bytes}", rows;desc="{len(rows)}"'
    origin = request.headers.get("origin")
    if origin in ALLOWED_ORIGINS:       # la même liste que CORS : un front de test autorisé reçoit aussi ses mesures
        response.headers["Timing-Allow-Origin"] = origin
    logger.info("GET /deals/index?perf=1: %d annonces, sql=%.0f ms, sérialisation=%.0f ms, brut=%.1f Mo", len(rows), sql_ms, ser_ms, raw_bytes / 1e6)
    return response


@app.get("/deals/{deal_id}")
async def get_deal(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    row = await deals_repo.get_deal(pool, uid, deal_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return dict(row)


@app.patch("/deals/{deal_id}/favorite")
async def patch_favorite(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    new_value = await deals_repo.toggle_favorite(pool, uid, deal_id)
    if new_value is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {"isFavorite": new_value}


class PurchasedBody(BaseModel):
    purchasePrice: Optional[float] = None
    confirmUnpurchase: bool = False  # exigé pour DÉSACHETER (efface prix, date et revente)


@app.patch("/deals/{deal_id}/purchased")
async def patch_purchased(deal_id: str, body: PurchasedBody, uid: str = Depends(get_current_uid)):
    try:
        input_guard.check_money(body.purchasePrice, "purchasePrice")
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    pool = get_pool()
    new_value = await deals_repo.toggle_purchased(pool, uid, deal_id, body.purchasePrice, body.confirmUnpurchase)
    if new_value is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    if new_value == "confirmation_required":
        raise HTTPException(status.HTTP_428_PRECONDITION_REQUIRED, "Annuler un achat efface le prix, la date et la revente : confirmation requise.")
    if new_value == "locked_by_other_user":
        # Achat GLOBAL (2026-09-19) : un autre utilisateur a déjà acheté cette annonce partagée.
        raise HTTPException(status.HTTP_409_CONFLICT, "Cette annonce a déjà été achetée par un autre utilisateur.")
    return {"isPurchased": new_value}


class UserSaleBody(BaseModel):
    salePrice: Optional[float] = None
    soldAt: Optional[datetime] = None


@app.patch("/deals/{deal_id}/user-sale")
async def patch_user_sale(deal_id: str, body: UserSaleBody, uid: str = Depends(get_current_uid)):
    """Revente par l'acheteur (2026-10-10) : `salePrice` absent/null annule la revente."""
    try:
        input_guard.check_money(body.salePrice, "salePrice")
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Le prix de vente doit être positif.")
    pool = get_pool()
    result = await deals_repo.set_user_sale(pool, uid, deal_id, body.salePrice, body.soldAt)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    if result == "not_purchaser":
        raise HTTPException(status.HTTP_409_CONFLICT, "Seul l'acheteur peut déclarer la revente.")
    return {"userSalePrice": body.salePrice}


class ClassificationBody(BaseModel):
    classificationPath: Optional[str] = None


@app.patch("/deals/{deal_id}/classification")
async def patch_classification(deal_id: str, body: ClassificationBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    found = await deals_repo.set_classification(pool, uid, deal_id, body.classificationPath)
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {"manualClassification": body.classificationPath}


class GalleryImageBody(BaseModel):
    url: str


@app.post("/deals/{deal_id}/gallery")
async def add_gallery_image(deal_id: str, body: GalleryImageBody, uid: str = Depends(get_current_uid)):
    if not is_storage_image_url(body.url):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "URL refusée : seules les photos du stockage du projet sont acceptées.")
    pool = get_pool()
    found = await deals_repo.add_gallery_image(pool, uid, deal_id, body.url)
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {"status": "ok"}


class AnalysisOverridesBody(BaseModel):
    """Corps libre (sous-ensemble quelconque des colonnes `aiAnalysis` promues, voir
    `deals_repo.py::apply_manual_analysis_overrides`) — pas de schéma Pydantic strict, la
    whitelist réelle est appliquée côté repository."""
    model_config = {"extra": "allow"}


@app.patch("/deals/{deal_id}/analysis-overrides")
async def patch_analysis_overrides(deal_id: str, body: AnalysisOverridesBody, uid: str = Depends(get_current_uid)):
    fields = body.model_dump(exclude_unset=True)
    try:  # correction GLOBALE : valeurs bornées (un type faux donnait une 500 SQL, un texte énorme gonflait la ligne)
        input_guard.validate_analysis_overrides(fields)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    pool = get_pool()
    found = await deals_repo.apply_manual_analysis_overrides(pool, uid, deal_id, fields)
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {"status": "ok"}


@app.patch("/deals/{deal_id}/reject")
async def patch_reject(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    found = await deals_repo.reject_deal(pool, uid, deal_id)
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {"status": "rejected"}


@app.delete("/deals/{deal_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_deal(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    deleted = await deals_repo.delete_deal(pool, uid, deal_id)
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")


# --- Temps réel (remplace onDealsIndexUpdate) ----------------------------------------------
# Le navigateur ne peut pas poser d'en-tête Authorization sur une connexion WebSocket native
# -> le token Firebase est passé en paramètre de requête (?token=...), vérifié avant accept().

@app.websocket("/ws/deals")
async def ws_deals(websocket: WebSocket, token: str = Query(...)):
    try:
        uid = await asyncio.to_thread(verify_token, token)  # en thread : bloquant (certificats Google), voir auth.py
    except ValueError:
        await websocket.close(code=1008)  # policy violation
        return

    await websocket.accept()

    # Connexion dédiée à ce socket (pas le pool applicatif) : LISTEN doit tenir sur UNE
    # connexion vivante en continu, incompatible avec un pool qui recycle ses connexions.
    listen_conn = await _connect_listener(websocket, uid)
    if listen_conn is None:
        return
    # `listener_added` + le try englobant dès ici (pas seulement autour de la boucle de
    # réception) : si add_listener() ou send_json() lève (ex: client déconnecté juste après
    # accept()) avant d'atteindre le try/finally plus bas, listen_conn ne serait jamais fermée
    # — fuite de connexion Postgres réelle trouvée en revue de code, hors du pool borné
    # (max_size=10), qui finit par épuiser les connexions disponibles côté serveur.
    listener_added = False
    pending_ids: set = set()
    flush_handle = None
    try:
        loop = asyncio.get_running_loop()
        pool = get_pool()

        # Regroupement des notifications (2026-10-13) : le trigger émet UN NOTIFY par ligne
        # écrite (un UPDATE de milliers de lignes = des milliers de messages), et chacun coûtait
        # une requête de visibilité au pool (max 10) — qui affamait aussi `/deals/index`. On
        # accumule les ids pendant `_NOTIFY_BATCH_DELAY_S`, puis UNE requête `ANY($2)` et un
        # message par id visible ; au-delà de `_NOTIFY_BULK_THRESHOLD` ids visibles, un seul
        # message `{"type": "bulk"}` (le client relit de toute façon l'index complet).
        async def _flush_pending():
            nonlocal flush_handle
            flush_handle = None
            ids = list(pending_ids)
            pending_ids.clear()
            if not ids:
                return
            try:
                # 2026-09-19 (catalogue partagé) : le trigger ne pousse plus `user_id` (une annonce
                # peut concerner PLUSIEURS utilisateurs) — c'est ici, pas dans le trigger, que se
                # décide qui est concerné : uniquement les utilisateurs dont le scan a matché ce
                # deal_id (voir `deals_repo._is_visible`, même logique).
                rows = await pool.fetch(
                    "SELECT deal_id FROM user_deal_matches WHERE user_id = $1 AND deal_id = ANY($2::text[])",
                    uid, ids,
                )
                visible = [r["deal_id"] for r in rows]
                if len(visible) > _NOTIFY_BULK_THRESHOLD:
                    await websocket.send_json({"type": "bulk"})
                else:
                    for deal_id in visible:
                        await websocket.send_json({"id": deal_id})
            except Exception:
                # Socket fermé entre-temps ou pool indisponible : le client rattrape de toute
                # façon (reconnexion + relecture complète au "ready").
                logger.debug("ws_deals: envoi groupé abandonné", exc_info=True)

        def _on_notify(connection, pid, channel, payload):
            nonlocal flush_handle
            deal_id = json.loads(payload).get("id")
            if deal_id is None:
                return
            pending_ids.add(deal_id)
            if flush_handle is None:
                flush_handle = loop.call_later(_NOTIFY_BATCH_DELAY_S, lambda: loop.create_task(_flush_pending()))

        # Si Postgres coupe cette connexion LISTEN (redémarrage, timeout), le WebSocket resterait
        # ouvert mais muet : le client se croirait à jour sans l'être. On ferme le socket pour
        # qu'il se reconnecte (le "ready" suivant déclenche une relecture complète).
        async def _close_ws_after_pg_loss():
            try:
                await websocket.close(code=1011)
            except Exception:
                pass  # déjà fermé côté client

        def _on_pg_terminated(connection):
            loop.create_task(_close_ws_after_pg_loss())

        listen_conn.add_termination_listener(_on_pg_terminated)
        await listen_conn.add_listener("deal_changes", _on_notify)
        listener_added = True
        # Accusé de réception explicite : entre l'établissement de la connexion WS (accept())
        # et l'enregistrement effectif du LISTEN ci-dessus, une notification Postgres émise
        # entre-temps ne serait jamais délivrée (Postgres ne rejoue pas les NOTIFY manqués).
        # Le client attend ce message avant de déclencher une action censée produire un push,
        # au lieu de deviner un délai arbitraire.
        try:
            await websocket.send_json({"type": "ready"})
            while True:
                await websocket.receive_text()  # ne sert qu'à détecter la déconnexion du client
        except (WebSocketDisconnect, RuntimeError, OSError):
            # RuntimeError : socket déjà fermé côté serveur (connexion LISTEN coupée, voir
            # `_on_pg_terminated`) — Starlette lève alors au lieu de WebSocketDisconnect.
            pass
    finally:
        if flush_handle is not None:
            flush_handle.cancel()
        if listener_added:
            await listen_conn.remove_listener("deal_changes", _on_notify)
            # Retiré AVANT close() : fermer nous-mêmes la connexion déclencherait sinon le
            # listener de terminaison (fermeture inutile d'un socket déjà parti).
            listen_conn.remove_termination_listener(_on_pg_terminated)
        await _close_listener(listen_conn)


# --- Chat (tranche 3) ----------------------------------------------------------------------
# Remplace onDealChatUpdate/addDealChatMessage/replaceDealChatMessage/markChatMessage*
# (firestoreService.js). `deal_chat` n'a pas de user_id propre (FK vers guitar_deals) : chaque
# route vérifie la VISIBILITÉ du deal parent (pas la propriété/achat — corrigé 2026-09-27, le
# chat avait été réservé à l'acheteur par erreur en même temps que le plan de restauration, qui
# lui reste réservé à l'acheteur ou aux favoris : voir `_require_plan_access` plus bas).

async def _require_plan_access(pool, deal_id: str, uid: str) -> None:
    """Plan de restauration personnel (2026-10-11) : acheteur de l'annonce, ou utilisateur qui la
    voit et l'a mise en favori (préparation avant achat)."""
    if not await restoration_repo.has_plan_access(pool, deal_id, uid):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")


async def _require_deal_visible(pool, deal_id: str, uid: str) -> None:
    if not await chat_repo.is_deal_visible(pool, deal_id, uid):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")


class ClaudeChatIn(BaseModel):
    """Tour de chat sur Claude : la conversation arrive déjà au format Anthropic (voir `src/utils/claudeChat.js`)."""
    model: str
    system: str
    tools: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]]
    action: str = "chat_turn"


class OpusConsultIn(BaseModel):
    """Consultation d'Opus : un dossier autonome rédigé par Sonnet, jamais la conversation complète."""
    brief: str
    images: list[dict[str, Any]] = Field(default_factory=list)


# `Content-Encoding: identity` : GZipMiddleware ne touche pas à une réponse déjà « encodée » et ne retient donc pas le flux.
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Content-Encoding": "identity"}


async def _enforce_chat_cap(pool, uid: str) -> None:
    """Revue R-6-4 : refuse (429) un tour de chat quand l'utilisateur a déjà dépensé son plafond du jour."""
    if await cost_alert.user_today_chat_cost(pool, uid) >= cost_alert.USER_DAILY_CAP_USD:
        if await asyncio.to_thread(is_admin_uid, uid):
            return
        # `code` : lu par le frontend (`classifyChatError`) pour ne pas relancer un refus qui ne se lève pas en attendant.
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, {
            "code": "daily_cap",
            "message": f"Plafond de {cost_alert.USER_DAILY_CAP_USD:.0f} $ atteint pour aujourd'hui : le chat reprendra demain.",
        })


_CHAT_MAX_CONCURRENT = 2
_chat_inflight: dict = {}   # uid -> instants (monotonic) de départ des flux en cours


def _chat_acquire(uid: str) -> None:
    """Le plafond de dépense ne voit un tour qu'une fois enregistré (fin du flux) : des flux PARALLÈLES passaient donc tous
    sous le plafond. Au plus `_CHAT_MAX_CONCURRENT` flux simultanés par compte (429 au-delà) ; un flux jamais démarré expire
    avec le délai de l'appel pour ne pas bloquer le compte."""
    now = time.monotonic()
    live = [t for t in _chat_inflight.get(uid, []) if now - t < chat_claude.CHAT_TIMEOUT_S + 60]
    if len(live) >= _CHAT_MAX_CONCURRENT:
        _chat_inflight[uid] = live
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Un tour de chat est déjà en cours : attends sa fin avant d'en lancer un autre.")
    live.append(now)
    _chat_inflight[uid] = live


async def _release_after(uid: str, stream):
    try:
        async for chunk in stream:
            yield chunk
    finally:
        started = _chat_inflight.get(uid)
        if started:
            started.pop(0)
            if not started:
                _chat_inflight.pop(uid, None)


@app.post("/deals/{deal_id}/chat/claude")
async def chat_claude_turn(deal_id: str, body: ClaudeChatIn, uid: str = Depends(get_current_uid)):
    """Un tour de chat sur Claude, en SSE (texte au fil de l'eau, puis le message final et l'usage)."""
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    await _enforce_chat_cap(pool, uid)
    try:
        req = chat_claude.validate_chat(body.system, body.tools, body.messages, body.model)
    except chat_claude.ChatRequestError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    _chat_acquire(uid)
    return StreamingResponse(_release_after(uid, chat_claude.event_stream(pool, uid, deal_id, body.action, req)),
                             media_type="text/event-stream", headers=_SSE_HEADERS)


@app.post("/deals/{deal_id}/chat/consult-opus")
async def chat_consult_opus(deal_id: str, body: OpusConsultIn, uid: str = Depends(get_current_uid)):
    """Consultation d'Opus sur le dossier préparé par l'assistant : sans outils, réponse plafonnée, en SSE."""
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    await _enforce_chat_cap(pool, uid)
    try:
        req = chat_claude.validate_consult(body.brief, body.images)
    except chat_claude.ChatRequestError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    _chat_acquire(uid)
    return StreamingResponse(_release_after(uid, chat_claude.event_stream(pool, uid, deal_id, "chat_consult_opus", req, consult=True)),
                             media_type="text/event-stream", headers=_SSE_HEADERS)


@app.get("/deals/{deal_id}/chat")
async def list_chat(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    rows = await chat_repo.list_messages(pool, deal_id, uid)
    return [dict(r) for r in rows]


MAX_CHAT_PARTS_BYTES = 2_000_000  # une photo base64 de 1024 px pèse ~200 ko ; large marge pour 6 photos


def _check_chat_payload(role, parts) -> None:
    """Revue R-6-5 : le rôle d'un message ne peut être que `user` ou `model`, et son contenu reste borné."""
    if role is not None and role not in ("user", "model"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Rôle de message invalide.")
    if len(json.dumps(parts, default=str)) > MAX_CHAT_PARTS_BYTES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Message trop volumineux.")


def _check_chat_extras(body) -> None:
    try:
        input_guard.validate_chat_extras(body.displayText, body.restorationProposals, body.photoRecall, body.requalificationProposal)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))


class ChatMessageCreate(BaseModel):
    role: str
    parts: Any
    displayText: Optional[str] = None
    attachedImagePartIndices: Optional[list[int]] = None
    restorationProposals: Optional[list[dict]] = None
    photoRecall: Optional[dict] = None
    isError: bool = False
    requalificationProposal: Optional[dict] = None


@app.post("/deals/{deal_id}/chat", status_code=status.HTTP_201_CREATED)
async def create_chat_message(deal_id: str, body: ChatMessageCreate, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    _check_chat_payload(body.role, body.parts)
    _check_chat_extras(body)
    message_id = await chat_repo.add_message(
        pool, deal_id, body.role, body.parts, body.displayText,
        body.attachedImagePartIndices, body.restorationProposals,
        body.photoRecall, body.isError, body.requalificationProposal, uid,
    )
    return {"id": message_id}


class ChatMessageReplace(BaseModel):
    parts: Any
    displayText: Optional[str] = None
    restorationProposals: Optional[list[dict]] = None
    photoRecall: Optional[dict] = None
    isError: bool = False
    requalificationProposal: Optional[dict] = None


async def _require_chat_message_found(found: bool) -> None:
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message introuvable pour cette annonce.")


@app.patch("/deals/{deal_id}/chat/{message_id}")
async def replace_chat_message(deal_id: str, message_id: int, body: ChatMessageReplace, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    _check_chat_payload(None, body.parts)
    _check_chat_extras(body)
    found = await chat_repo.replace_message(
        pool, deal_id, message_id, body.parts, body.displayText,
        body.restorationProposals, body.photoRecall, body.isError, body.requalificationProposal, uid,
    )
    await _require_chat_message_found(found)
    return {"status": "ok"}


class GalleryMarkBody(BaseModel):
    partIndex: int
    url: str


@app.patch("/deals/{deal_id}/chat/{message_id}/gallery")
async def mark_gallery(deal_id: str, message_id: int, body: GalleryMarkBody, uid: str = Depends(get_current_uid)):
    if not is_storage_image_url(body.url):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "URL refusée : seules les photos du stockage du projet sont acceptées.")
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    found = await chat_repo.mark_added_to_gallery(pool, deal_id, message_id, body.partIndex, body.url, uid)
    await _require_chat_message_found(found)
    return {"status": "ok"}


class RestorationProposalStatusBody(BaseModel):
    proposalIndex: int
    status: str
    # L'id d'étape est un ENTIER depuis Postgres (BIGSERIAL, renvoyé tel quel par POST /restoration-plan) ;
    # `Optional[str]` rejetait ce que le front envoie (422) : l'étape était créée puis la proposition
    # restait « non appliquée » (erreur affichée, doublon à chaque nouveau clic).
    itemId: Optional[Union[int, str]] = None


@app.patch("/deals/{deal_id}/chat/{message_id}/restoration-proposal")
async def mark_restoration_proposal(deal_id: str, message_id: int, body: RestorationProposalStatusBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    found = await chat_repo.mark_restoration_proposal_status(pool, deal_id, message_id, body.proposalIndex, body.status, body.itemId, uid)
    await _require_chat_message_found(found)
    return {"status": "ok"}


class RequalificationStatusBody(BaseModel):
    status: str


@app.patch("/deals/{deal_id}/chat/{message_id}/requalification-proposal")
async def mark_requalification_proposal(deal_id: str, message_id: int, body: RequalificationStatusBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_deal_visible(pool, deal_id, uid)
    found = await chat_repo.mark_requalification_proposal_status(pool, deal_id, message_id, body.status, uid)
    await _require_chat_message_found(found)
    return {"status": "ok"}


@app.websocket("/ws/deals/{deal_id}/chat")
async def ws_deal_chat(websocket: WebSocket, deal_id: str, token: str = Query(...)):
    try:
        uid = await asyncio.to_thread(verify_token, token)  # en thread : bloquant (certificats Google), voir auth.py
    except ValueError:
        await websocket.close(code=1008)
        return

    # Vérifié via une connexion à part (avant accept()) : le pool applicatif normal convient
    # ici, contrairement à listen_conn qui doit rester dédiée à LISTEN pour toute la durée du socket.
    # Visibilité (pas propriété/achat) : voir _require_deal_visible, même correctif 2026-09-27.
    pool = get_pool()
    if not await chat_repo.is_deal_visible(pool, deal_id, uid):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    listen_conn = await _connect_listener(websocket, uid)
    if listen_conn is None:
        return
    listener_added = False  # voir ws_deals : évite la fuite de connexion si accept/LISTEN échoue avant le try/finally
    try:
        loop = asyncio.get_running_loop()

        def _on_notify(connection, pid, channel, payload):
            data = json.loads(payload)
            if data.get("deal_id") != deal_id:
                return  # canal partagé entre toutes les annonces, filtré ici
            if data.get("user_id") not in (None, uid):
                return  # fil d'un autre utilisateur (R-6-5) ; None = message commun d'avant le fil par utilisateur
            loop.create_task(_safe_send(websocket, data))

        await listen_conn.add_listener("chat_changes", _on_notify)
        listener_added = True
        try:
            await websocket.send_json({"type": "ready"})  # voir ws_deals : évite la course accept/LISTEN
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, OSError):  # OSError : uvicorn.ClientDisconnected ; RuntimeError : socket déjà fermé
            pass
    finally:
        if listener_added:
            await listen_conn.remove_listener("chat_changes", _on_notify)
        await _close_listener(listen_conn)


# --- Leaf Hunter (phase 4) : annonces de Nissan Leaf d'occasion --------------------------------------------------
# Lecture/préférences sur `vehicle_*` (voir leaf_repo.py, autonome). Visibilité par `user_vehicle_matches`. Accès réservé
# aux uid de `LEAF_ALLOWED_UIDS` (liste séparée par des virgules) si la variable est définie ; sinon tout utilisateur connecté
# (il ne verra que ses propres annonces liées).

def _leaf_uid(uid: str = Depends(get_current_uid)) -> str:
    allowed = [u.strip() for u in os.getenv("LEAF_ALLOWED_UIDS", "").split(",") if u.strip()]
    if allowed and uid not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Leaf Hunter n'est pas activé pour ce compte.")
    return uid


@app.get("/leaf/deals")
async def leaf_list_deals(includeSold: bool = False, includeRejected: bool = False, uid: str = Depends(_leaf_uid)):
    return [dict(r) for r in await leaf_repo.list_deals(get_pool(), uid, includeSold, includeRejected)]


@app.get("/leaf/runs")
async def leaf_list_runs(limit: int = Query(20, ge=1, le=100), uid: str = Depends(_leaf_uid)):
    return await leaf_repo.list_runs(get_pool(), uid, limit)


@app.get("/leaf/deals/{deal_id}")
async def leaf_get_deal(deal_id: str, uid: str = Depends(_leaf_uid)):
    pool = get_pool()
    row = await leaf_repo.get_deal(pool, uid, deal_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return {**dict(row), "priceHistory": await leaf_repo.price_history(pool, uid, deal_id)}


@app.get("/leaf/config")
async def leaf_get_config(uid: str = Depends(_leaf_uid)):
    """Réglages de recherche EFFECTIFS (valeurs par défaut incluses). Le bot relit la configuration à chaque passage."""
    return leaf_config.effective(await leaf_repo.get_config(get_pool(), uid))


@app.put("/leaf/config")
async def leaf_put_config(body: leaf_config.LeafConfigIn, uid: str = Depends(_leaf_uid)):
    """Enregistre les réglages (valeurs hors bornes refusées en 422). S'applique au passage suivant du bot."""
    pool = get_pool()
    await leaf_repo.set_config(pool, uid, leaf_config.to_stored(body))
    return leaf_config.effective(await leaf_repo.get_config(pool, uid))


@app.get("/leaf/prompts")
async def leaf_get_prompts(uid: str = Depends(_leaf_uid)):
    """Prompts personnalisés (`null` = défaut) et prompts par défaut, pour l'éditeur de la page. Seules les INSTRUCTIONS sont éditables : le
    format JSON et le garde-fou des preuves sont toujours ajoutés/appliqués par le bot."""
    stored = (await leaf_repo.get_config(get_pool(), uid)).get("prompts")
    return {"prompts": leaf_config.normalize_prompts(stored), "defaults": leaf_config.DEFAULT_PROMPTS}


@app.put("/leaf/prompts")
async def leaf_put_prompts(body: leaf_config.PromptsIn, uid: str = Depends(_leaf_uid)):
    pool = get_pool()
    await leaf_repo.set_config(pool, uid, {"prompts": leaf_config.normalize_prompts(body.model_dump())})
    stored = (await leaf_repo.get_config(pool, uid)).get("prompts")
    return {"prompts": leaf_config.normalize_prompts(stored), "defaults": leaf_config.DEFAULT_PROMPTS}


class LeafStateBody(BaseModel):
    isFavorite: Optional[bool] = None
    isRejected: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=5000)
    checklist: Optional[dict[str, Any]] = None


@app.patch("/leaf/deals/{deal_id}/state")
async def leaf_set_state(deal_id: str, body: LeafStateBody, uid: str = Depends(_leaf_uid)):
    """Met à jour SEULEMENT les champs fournis (un champ absent du corps n'est pas touché)."""
    fields = {col: getattr(body, attr) for attr, col in
              (("isFavorite", "is_favorite"), ("isRejected", "is_rejected"), ("notes", "notes"), ("checklist", "checklist"))
              if attr in body.model_fields_set}
    if not fields:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Aucun champ à mettre à jour.")
    for col in ("is_favorite", "is_rejected"):
        if col in fields and fields[col] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{col} ne peut pas être nul.")
    row = await leaf_repo.set_state(get_pool(), uid, deal_id, **fields)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    return dict(row)


# --- Fiches techniques de restauration (lot C) -------------------------------------------------
# Lecture seule de la base commune marques/fiches (voir fiches_repo.py) ; chargement par
# backend/scripts/seed_guitar_fiches.py. Catalogue partagé : toute personne connectée peut lire les fiches.

@app.get("/fiches")
async def list_fiches(categorie: Optional[str] = None, uid: str = Depends(get_current_uid)):
    return await fiches_repo.list_fiches(get_pool(), categorie)


@app.get("/fiches/{slug}")
async def get_fiche(slug: str, uid: str = Depends(get_current_uid)):
    fiche = await fiches_repo.get_fiche(get_pool(), slug)
    if fiche is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Fiche introuvable.")
    return fiche


class DealFichesSearch(BaseModel):
    q: Optional[str] = Field(None, max_length=2000)      # la question en cours dans le chat
    limit: int = Field(5, ge=1, le=20)


# POST et non GET : la QUESTION de la personne est dans le corps de la requête. Dans l'URL (`?q=…`) elle serait écrite en clair
# dans les journaux d'accès (uvicorn, Tailscale Funnel) ; un corps n'y figure pas. C'est une recherche, sans effet de bord.
@app.post("/deals/{deal_id}/fiches/search")
async def search_deal_fiches(deal_id: str, body: DealFichesSearch, uid: str = Depends(get_current_uid)):
    """Fiches utiles pour une annonce et la question `q` en cours dans le chat, classées par pertinence : voir
    `fiches_repo.fiches_for_deal`. Visible comme le chat (toute personne qui voit l'annonce) ; les fiches liées aux
    ÉTAPES du plan et leurs libellés ne sont prises en compte que pour qui a accès au plan (acheteur, ou favori) et ne
    portent que SES propres étapes (le plan est personnel). Appelée à chaque question (pas à chaque frappe : le client
    doit temporiser) ; trois lectures indépendantes en parallèle, puis le plan, puis une seule requête de métadonnées."""
    q, limit = body.q, body.limit
    pool = get_pool()
    visible, plan_access, deal_texts = await asyncio.gather(
        chat_repo.is_deal_visible(pool, deal_id, uid), restoration_repo.has_plan_access(pool, deal_id, uid),
        fiches_repo.deal_text(pool, deal_id))
    if not visible:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce introuvable.")
    steps = await restoration_repo.list_step_refs(pool, deal_id, uid) if plan_access else []
    return await fiches_repo.fiches_for_deal(
        pool, q=q, step_slugs=[s["fiche_slug"] for s in steps if s["fiche_slug"]],
        step_labels=[s["label"] for s in steps if s["label"]], deal_texts=deal_texts, limit=limit)


# --- Plan de restauration (tranche 4) --------------------------------------------------------
# Remplace onRestorationPlanUpdate/addRestorationItem/updateRestorationItem/deleteRestorationItem/
# reorderRestorationItems/backfillRestorationOrder/addRestorationItemPhoto/removeRestorationItemPhoto
# (firestoreService.js). Même absence de user_id propre que deal_chat -> même vérification via
# _require_plan_access (acheteur ou favori, plan personnel par utilisateur — 2026-10-11).

@app.get("/deals/{deal_id}/restoration-plan")
async def list_restoration_plan(deal_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    items = [dict(r) for r in await restoration_repo.list_items(pool, deal_id, uid)]
    # Une fiche retirée de la base (`--prune`) laisse son slug sur l'étape : on ne renvoie jamais un lien mort.
    linked = {i["fiche_slug"] for i in items if i.get("fiche_slug")}
    if linked:
        known = await fiches_repo.existing_slugs(pool, linked)
        for item in items:
            if item.get("fiche_slug") and item["fiche_slug"] not in known:
                item["fiche_slug"] = None
    return items


class RestorationItemCreate(BaseModel):
    label: str
    category: Optional[str] = None
    estimatedCost: Optional[float] = None
    notes: Optional[str] = None
    source: str = "user"
    proposedByMessageId: Optional[int] = None
    order: Optional[int] = None
    ficheSlug: Optional[str] = None


def _check_restoration_fields(label, category, notes, estimated_cost, actual_cost) -> None:
    try:
        input_guard.validate_restoration_item(label, category, notes, estimated_cost, actual_cost)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))


async def _require_known_fiche(pool, slug: Optional[str]) -> None:
    """Un lien d'étape vers une fiche doit viser une fiche qui existe (`None` = pas de lien / effacer le lien)."""
    if slug is not None and slug not in await fiches_repo.existing_slugs(pool, [slug]):
        raise HTTPException(status_code=422, detail="Fiche technique inconnue.")


@app.post("/deals/{deal_id}/restoration-plan", status_code=status.HTTP_201_CREATED)
async def create_restoration_item(deal_id: str, body: RestorationItemCreate, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    _check_restoration_fields(body.label, body.category, body.notes, body.estimatedCost, None)
    await _require_known_fiche(pool, body.ficheSlug)
    item_id = await restoration_repo.add_item(
        pool, deal_id, uid, body.label, body.category, body.estimatedCost, body.notes,
        body.source, body.proposedByMessageId, body.order, body.ficheSlug,
    )
    return {"id": item_id}


class RestorationReorderBody(BaseModel):
    orderedItemIds: list[int]


# Enregistrée AVANT les routes /{item_id} ci-dessous : Starlette matche les routes dans leur
# ordre de déclaration, et "order" collerait sinon sur le pattern {item_id} (échouant la
# validation int -> 422) plutôt que sur cette route dédiée.
@app.patch("/deals/{deal_id}/restoration-plan/order")
async def reorder_restoration_items(deal_id: str, body: RestorationReorderBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    await restoration_repo.reorder_items(pool, deal_id, uid, body.orderedItemIds)
    return {"status": "ok"}


class RestorationItemPatch(BaseModel):
    label: Optional[str] = None
    category: Optional[str] = None
    status: Optional[str] = None
    estimatedCost: Optional[float] = None
    actualCost: Optional[float] = None
    notes: Optional[str] = None
    ficheSlug: Optional[str] = None


async def _require_restoration_item_found(found: bool) -> None:
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Étape introuvable pour cette annonce.")


@app.patch("/deals/{deal_id}/restoration-plan/{item_id}")
async def patch_restoration_item(deal_id: str, item_id: int, body: RestorationItemPatch, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    patch = body.model_dump(exclude_unset=True)
    _check_restoration_fields(patch.get("label"), patch.get("category"), patch.get("notes"),
                              patch.get("estimatedCost"), patch.get("actualCost"))
    if patch.get("ficheSlug") is not None:
        # L'étape d'abord : 404 si elle n'existe pas (un patch vide ne fait que vérifier), puis 422 si la fiche est inconnue.
        await _require_restoration_item_found(await restoration_repo.update_item(pool, deal_id, uid, item_id, {}))
        await _require_known_fiche(pool, patch["ficheSlug"])
    found = await restoration_repo.update_item(pool, deal_id, uid, item_id, patch)
    await _require_restoration_item_found(found)
    return {"status": "ok"}


@app.delete("/deals/{deal_id}/restoration-plan/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_restoration_item(deal_id: str, item_id: int, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    found = await restoration_repo.delete_item(pool, deal_id, uid, item_id)
    await _require_restoration_item_found(found)


class RestorationPhotoBody(BaseModel):
    url: str


@app.post("/deals/{deal_id}/restoration-plan/{item_id}/photos")
async def add_restoration_photo(deal_id: str, item_id: int, body: RestorationPhotoBody, uid: str = Depends(get_current_uid)):
    if not is_storage_image_url(body.url):  # comme la galerie : seules les photos du stockage du projet
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "URL refusée : seules les photos du stockage du projet sont acceptées.")
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    found = await restoration_repo.add_photo(pool, deal_id, uid, item_id, body.url)
    await _require_restoration_item_found(found)
    return {"status": "ok"}


@app.delete("/deals/{deal_id}/restoration-plan/{item_id}/photos")
async def remove_restoration_photo(deal_id: str, item_id: int, body: RestorationPhotoBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_plan_access(pool, deal_id, uid)
    found = await restoration_repo.remove_photo(pool, deal_id, uid, item_id, body.url)
    await _require_restoration_item_found(found)
    return {"status": "ok"}


@app.websocket("/ws/deals/{deal_id}/restoration-plan")
async def ws_restoration_plan(websocket: WebSocket, deal_id: str, token: str = Query(...)):
    try:
        uid = await asyncio.to_thread(verify_token, token)  # en thread : bloquant (certificats Google), voir auth.py
    except ValueError:
        await websocket.close(code=1008)
        return

    pool = get_pool()
    if not await restoration_repo.has_plan_access(pool, deal_id, uid):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    listen_conn = await _connect_listener(websocket, uid)
    if listen_conn is None:
        return
    listener_added = False  # voir ws_deals : évite la fuite de connexion si accept/LISTEN échoue avant le try/finally
    try:
        loop = asyncio.get_running_loop()

        def _on_notify(connection, pid, channel, payload):
            data = json.loads(payload)
            if data.get("deal_id") != deal_id or data.get("user_id") != uid:
                return  # canal partagé entre toutes les annonces et tous les utilisateurs, filtré ici
            loop.create_task(_safe_send(websocket, data))

        await listen_conn.add_listener("restoration_plan_changes", _on_notify)
        listener_added = True
        try:
            await websocket.send_json({"type": "ready"})  # voir ws_deals : évite la course accept/LISTEN
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, OSError):  # OSError : uvicorn.ClientDisconnected ; RuntimeError : socket déjà fermé
            pass
    finally:
        if listener_added:
            await listen_conn.remove_listener("restoration_plan_changes", _on_notify)
        await _close_listener(listen_conn)


# --- Dashboard Administrateur (2026-10-11) -----------------------------------------------------
# Remplace `AdminDashboard.jsx` lisant/écrivant Firestore directement (règle `isAdmin()`) : toutes
# les routes exigent le custom claim Firebase `admin` (`auth.get_admin_uid`).

@app.get("/admin/users")
async def admin_list_users(_admin: str = Depends(get_admin_uid)):
    return await admin_repo.list_admin_users(get_pool())


@app.get("/admin/chat-cost")
async def admin_chat_cost(days: int = Query(30, ge=1, le=365), _admin: str = Depends(get_admin_uid)):
    """Instrument de coût du chat : par jour, modèle et utilisateur + alerte à 2 $ par jour (jamais bloquante)."""
    return await admin_repo.chat_cost(get_pool(), days)


@app.post("/admin/users/{target_uid}/pause", status_code=status.HTTP_202_ACCEPTED)
async def admin_pause_user(target_uid: str, _admin: str = Depends(get_admin_uid)):
    if not await admin_repo.pause_user(get_pool(), target_uid):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable.")
    return {"status": "STOP_BOT envoyé"}


class ScanFrequencyBody(BaseModel):
    minutes: int


@app.patch("/admin/users/{target_uid}/scan-frequency")
async def admin_set_scan_frequency(target_uid: str, body: ScanFrequencyBody, _admin: str = Depends(get_admin_uid)):
    lo, hi = config_guard.SCAN_BOUNDS["frequency"]  # mêmes bornes que PATCH /users/me/config
    if not lo <= body.minutes <= hi:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"La fréquence doit être entre {lo} et {hi} minutes.")
    if not await admin_repo.set_scan_frequency(get_pool(), target_uid, body.minutes):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable.")
    return {"scanFrequency": body.minutes}


@app.delete("/admin/users/{target_uid}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete_user(target_uid: str, admin_uid: str = Depends(get_admin_uid)):
    if target_uid == admin_uid:
        raise HTTPException(status.HTTP_409_CONFLICT, "Un administrateur ne peut pas supprimer ses propres données.")
    result = await admin_repo.delete_user_data(get_pool(), target_uid)
    if result == "not_found":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable.")
    if result == "bot_active":
        raise HTTPException(status.HTTP_409_CONFLICT, "Le bot de cet utilisateur est en cours de scan : mets-le en pause d'abord.")


# --- Villes (tranche 5) -----------------------------------------------------------------------
# Remplace onCitiesUpdate/deleteCity/toggleCityScannable/setCityKijijiRadius (firestoreService.js).
# L'ajout d'une ville passe déjà par la commande ADD_CITY (tranche 1, table `commands`) — le
# catalogue partagé lui-même reste écrit par bot.py côté Firestore jusqu'à la bascule, rien à
# construire ici pour ce chemin (voir cities_repo.py).

@app.get("/cities")
async def list_cities(uid: str = Depends(get_current_uid)):
    pool = get_pool()
    rows = await cities_repo.list_cities_for_user(pool, uid)
    return [dict(r) for r in rows]


async def _require_city_exists(pool, city_id: str) -> None:
    if not await cities_repo.city_exists(pool, city_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ville introuvable dans le catalogue.")


@app.delete("/cities/{city_id}/pref", status_code=status.HTTP_204_NO_CONTENT)
async def delete_city_pref(city_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_city_exists(pool, city_id)
    await cities_repo.delete_city_pref(pool, uid, city_id)


@app.patch("/cities/{city_id}/scannable")
async def toggle_city_scannable(city_id: str, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_city_exists(pool, city_id)
    new_value = await cities_repo.toggle_scannable(pool, uid, city_id)
    return {"isScannable": new_value}


class KijijiRadiusBody(BaseModel):
    radiusKm: Optional[float] = None


@app.patch("/cities/{city_id}/kijiji-radius")
async def set_city_kijiji_radius(city_id: str, body: KijijiRadiusBody, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    await _require_city_exists(pool, city_id)
    await cities_repo.set_kijiji_radius(pool, uid, city_id, body.radiusKm)
    return {"kijijiRadiusKm": body.radiusKm}


@app.websocket("/ws/cities")
async def ws_cities(websocket: WebSocket, token: str = Query(...)):
    try:
        uid = await asyncio.to_thread(verify_token, token)  # en thread : bloquant (certificats Google), voir auth.py
    except ValueError:
        await websocket.close(code=1008)
        return

    await websocket.accept()

    listen_conn = await _connect_listener(websocket, uid)
    if listen_conn is None:
        return
    # Deux flags distincts (voir ws_deals pour le raisonnement) : chaque add_listener() peut
    # échouer indépendamment, remove_listener() ne doit être tenté que sur celui qui a réussi.
    pref_listener_added = False
    catalog_listener_added = False
    try:
        loop = asyncio.get_running_loop()

        def _on_pref_notify(connection, pid, channel, payload):
            data = json.loads(payload)
            if data.get("user_id") != uid:
                return  # canal partagé entre tous les utilisateurs, filtré ici
            loop.create_task(_safe_send(websocket, {"type": "city_pref_changed", "cityId": data["city_id"]}))

        def _on_catalog_notify(connection, pid, channel, payload):
            data = json.loads(payload)
            # Catalogue partagé : diffusé à tous les clients connectés, pas de filtrage par uid.
            loop.create_task(_safe_send(websocket, {"type": "catalog_changed", "cityId": data["city_id"]}))

        await listen_conn.add_listener("city_prefs_changes", _on_pref_notify)
        pref_listener_added = True
        await listen_conn.add_listener("cities_catalog_changes", _on_catalog_notify)
        catalog_listener_added = True
        try:
            await websocket.send_json({"type": "ready"})  # voir ws_deals : évite la course accept/LISTEN
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, OSError):  # OSError : uvicorn.ClientDisconnected ; RuntimeError : socket déjà fermé
            pass
    finally:
        if pref_listener_added:
            await listen_conn.remove_listener("city_prefs_changes", _on_pref_notify)
        if catalog_listener_added:
            await listen_conn.remove_listener("cities_catalog_changes", _on_catalog_notify)
        await _close_listener(listen_conn)


# --- Annonces partagées (tranche 6, dernière) -----------------------------------------------
# Remplace createSharedDeal/getSharedDeal (firestoreService.js). Pas de temps réel : SharedDealPage
# fait un getDoc ponctuel, jamais un onSnapshot — rien à répliquer côté WebSocket ici.
# Écriture réservée à un utilisateur authentifié QUELCONQUE (pas au propriétaire du deal — vérifié
# dans firestore.rules : `allow write: if request.auth != null`), lecture publique sans auth.

class SharedDealCreate(BaseModel):
    title: Optional[str] = None
    price: Optional[float] = None
    location: Optional[str] = None
    link: Optional[str] = None
    description: Optional[str] = None
    storageImageUrls: list[str] = []
    imageUrls: list[str] = []
    verdict: Optional[str] = None
    scores: dict = {}
    analysis: Optional[str] = None
    tier3_summary: Optional[str] = None
    # Analyse IA complète (résumé, fiche technique, raisonnement détaillé, valeur estimée…) :
    # la page partagée affiche le même rapport que la modale de l'app.
    aiAnalysis: dict = {}
    priceDropAmount: Optional[float] = None
    sharedAt: Optional[str] = None


@app.put("/shared-deals/{deal_id}", status_code=status.HTTP_204_NO_CONTENT)
async def upsert_shared_deal(deal_id: str, body: SharedDealCreate, uid: str = Depends(get_current_uid)):
    pool = get_pool()
    # Le partage est PUBLIC : seule une personne qui voit l'annonce peut publier son instantané (sinon n'importe quel compte
    # écrasait le lien de quelqu'un d'autre), et le contenu est borné (lien d'annonce, photos https, taille).
    await _require_deal_visible(pool, deal_id, uid)
    snapshot = body.model_dump()
    try:
        input_guard.validate_shared_snapshot(snapshot)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    await shared_repo.upsert_shared_deal(pool, deal_id, snapshot)


@app.get("/shared-deals/{deal_id}")
async def get_shared_deal(deal_id: str):
    pool = get_pool()
    row = await shared_repo.get_shared_deal(pool, deal_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Annonce partagée introuvable.")
    return row["snapshot"]
