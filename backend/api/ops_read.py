"""Lecture seule des logs et de l'état des annonces pour le diagnostic (2026-12-08).

Permet à un agent (session Claude Code en nuage) de lire ce que le bot a fait sur le serveur sans
passer par un jeton Firebase (qui expire en 1 h et ne voit que les logs d'un utilisateur). Protégé par
un secret fixe : en-tête `Authorization: Bearer <OPS_READ_TOKEN>`. Si `OPS_READ_TOKEN` n'est pas défini
côté serveur, les routes n'existent pas (404). AUCUNE écriture. Module autonome (API de production).
"""
import hmac
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from backend.api.db import get_pool

MAX_IDS = 200


async def require_ops_token(authorization: Optional[str] = Header(None)) -> None:
    expected = os.environ.get("OPS_READ_TOKEN", "")
    if not expected:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")  # route désactivée : indiscernable d'une route absente
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Jeton invalide.")


router = APIRouter(prefix="/ops", tags=["ops"], dependencies=[Depends(require_ops_token)])


@router.get("/logs")
async def ops_logs(
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    contains: Optional[str] = Query(None, max_length=200, description="Sous-chaîne (insensible à la casse) à chercher dans le message"),
    level: Optional[str] = Query(None, max_length=20),
    user_prefix: Optional[str] = Query(None, max_length=40, description="Début de l'uid de l'utilisateur"),
    archive: bool = False,
    limit: int = Query(500, ge=1, le=5000),
):
    """Logs du bot (tous utilisateurs sauf filtre), du plus ancien au plus récent parmi les `limit` plus récents."""
    table = "logs_archive" if archive else "logs"
    where, args = [], []

    def add(clause, value):
        args.append(value)
        where.append(clause.format(n=len(args)))

    if since:
        add("created_at >= ${n}", since)
    if until:
        add("created_at <= ${n}", until)
    if contains:
        add("message ILIKE '%' || ${n} || '%'", contains)
    if level:
        add("level = ${n}", level.upper())
    if user_prefix:
        add("user_id LIKE ${n} || '%'", user_prefix)
    args.append(limit)
    sql = (f"SELECT id, user_id, level, created_at, message FROM {table}"
           f"{' WHERE ' + ' AND '.join(where) if where else ''} ORDER BY id DESC LIMIT ${len(args)}")
    rows = await get_pool().fetch(sql, *args)
    return [dict(r) for r in reversed(rows)]


@router.get("/deal-status")
async def ops_deal_status(ids: str = Query(..., description=f"Identifiants séparés par des virgules (max {MAX_IDS})")):
    """État des annonces : statut, verdict et motif de « vendue ». Ni titre ni URL."""
    id_list = [i.strip() for i in ids.split(",") if i.strip()][:MAX_IDS]
    rows = await get_pool().fetch(
        'SELECT id, status, verdict, sold_at, sold_notes, "timestamp" AS modified_at FROM guitar_deals WHERE id = ANY($1::text[])',
        id_list,
    )
    return [dict(r) for r in rows]
