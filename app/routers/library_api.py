import logging
from datetime import datetime
from html import escape
from typing import Optional

import httpx
import sqlalchemy
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.services.media_ref import media_ref

from ..cache import cache
from ..database import AsyncSessionLocal, get_db_async
from ..dependencies import current_user, require_admin, require_auth, require_moderator
from ..models import (
    ArrInstance,
    FulfillmentStatus,
    LibraryItem,
    LibraryItemLocation,
    MediaIssue,
    MediaRequest,
    PlexServer,
    PlexUser,
    RequestStatus,
    Settings,
    VfEpisodeStatus,
)
from ..services import deleted_media, radarr, request_quotas, sonarr
from ..services import seer as seer_service
from ..services.acquisition_routing import pick_media_arr, searching_instance
from ..services.diagnostics import record_event, update_request_context
from ..services.email_service import build_correction_email, send_correction_notification
from ..services.media_availability import media_availability
from ..services.media_response import AvailabilityRecord, MediaDetailResponse
from ..services.notification_policy import PSEUDO_REQUESTERS
from ..services.request_lifecycle import transition_request
from ..utils import (
    arr_image_url,
    async_get_or_404,
    identity_keys,
    now_utc_naive,
    unwrap_image_proxy,
    wrap_backdrop_proxy,
    wrap_image_proxy,
)
from .arr_shared import _resolve_arr_instance
from .issues_api import _serialize_issue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["library"], dependencies=[Depends(require_auth)])


class MediaAddRequest(BaseModel):
    title: str
    year: Optional[int] = None
    media_type: str  # "movie" | "show"
    tmdb_id: Optional[int] = None
    tvdb_id: Optional[int] = None
    imdb_id: Optional[str] = None
    poster_url: Optional[str] = None
    overview: Optional[str] = None
    quality_profile_id: Optional[int] = None
    root_folder: Optional[str] = None
    tag_ids: list[int] = Field(default_factory=list)
    seasons: Optional[list[int]] = None
    plex_user_id: Optional[str] = None
    instance_id: Optional[int] = None  # None = Seer ou instance par défaut
    use_seer: bool = False
    bypass_seer: bool = False
    auto_search: bool = False


async def _media_identity_filter(db: AsyncSession, item) -> list[MediaRequest]:
    """Retourne les demandes qui représentent le même média qu'un LibraryItem ou une demande."""
    conditions = []
    if isinstance(item, LibraryItem) and item.id is not None:
        conditions.append(MediaRequest.library_item_id == item.id)

    for key in identity_keys(item):
        kind = key[0]
        value = key[1] if len(key) > 1 else None
        if not value:
            continue
        col = {
            "guid": MediaRequest.plex_guid,
            "tmdb": MediaRequest.tmdb_id,
            "tvdb": MediaRequest.tvdb_id,
            "imdb": MediaRequest.imdb_id,
        }.get(kind)
        if col is not None:
            conditions.append(col == value)

    title = getattr(item, "title", None)
    media_type = getattr(item, "media_type", None)
    if title and media_type:
        title_cond = and_(
            MediaRequest.title.ilike(title),
            MediaRequest.media_type == media_type,
        )
        year = getattr(item, "year", None)
        if year:
            title_cond = and_(title_cond, MediaRequest.year == year)
        conditions.append(title_cond)

    if not conditions:
        return []

    rows = (await db.execute(select(MediaRequest).filter(or_(*conditions)))).scalars().all()
    matches = {req.id: req for req in rows}
    return sorted(matches.values(), key=lambda r: r.requested_at or datetime.min, reverse=True)


_SCHEDULE_SOFT_TTL = 60
_SCHEDULE_HARD_TTL = 900

_EMPTY_SCHEDULE_TIMELINE = {
    "first_aired": None,
    "next_episode_at": None,
    "last_aired_at": None,
    "ended_at": None,
    "series_status": None,
    "in_cinemas": None,
    "digital_release": None,
    "physical_release": None,
    "release_date": None,
}


def _schedule_cache_key(item) -> str:
    return (
        f"watchdeck:media-schedule:{item.media_type}:{item.arr_instance_id}:{item.arr_id}:{item.tvdb_id}:{item.tmdb_id}"
    )


async def _media_schedule_payload(db: AsyncSession, item) -> dict:
    """Calendrier Sonarr/Radarr (dates de sortie/diffusion) d'un media.

    Mis en cache (stale-while-revalidate, voir cache.py) : c'est le seul appel *arr en
    direct de la fiche detaillee (GET /media/detail), et il bloquait toute la page a
    chaque ouverture. Le reste du payload (demandes, mails, saisons, issues) reste une
    lecture DB pure, deja rapide.
    """
    key = _schedule_cache_key(item)
    item_id, item_cls = item.id, type(item)

    async def _background():
        async with AsyncSessionLocal() as fresh_db:
            fresh_item = await fresh_db.get(item_cls, item_id)
            if fresh_item is None:
                return {"timeline": _EMPTY_SCHEDULE_TIMELINE, "events": []}
            return await _compute_media_schedule(fresh_db, fresh_item)

    return await cache.get_or_refresh(
        key,
        _SCHEDULE_SOFT_TTL,
        _SCHEDULE_HARD_TTL,
        compute_sync=lambda: _compute_media_schedule(db, item),
        compute_background=_background,
    )


async def _compute_media_schedule(db: AsyncSession, item) -> dict:
    timeline = dict(_EMPTY_SCHEDULE_TIMELINE)
    events: list[dict] = []

    if item.media_type == "show":
        try:
            inst = await _resolve_arr_instance(db, item.arr_instance_id, "sonarr")
            data = None
            series_id = None
            if item.tvdb_id:
                data = await sonarr.lookup_series(
                    inst.url,
                    inst.api_key,
                    tvdb_id=item.tvdb_id,
                    tmdb_id=item.tmdb_id,
                    imdb_id=item.imdb_id,
                )
                series_id = data.get("id") if data else None
            if not series_id and getattr(item, "source", None) != "seer" and item.arr_id:
                series_id = item.arr_id
                data = data or await sonarr.lookup_series(
                    inst.url,
                    inst.api_key,
                    arr_id=series_id,
                    tvdb_id=item.tvdb_id,
                    tmdb_id=item.tmdb_id,
                    imdb_id=item.imdb_id,
                )
            if data:
                timeline["first_aired"] = data.get("firstAired")
                timeline["next_episode_at"] = data.get("nextAiring")
                timeline["series_status"] = data.get("status")
                series_id = series_id or data.get("id")
            if series_id:
                episodes = await sonarr.get_episodes(inst.url, inst.api_key, series_id)
                dated = []
                for ep in episodes:
                    air = ep.get("airDateUtc") or ep.get("airDate")
                    if not air or ep.get("seasonNumber") == 0:
                        continue
                    dated.append(air)
                    events.append(
                        {
                            "type": "episode",
                            "date": air,
                            "title": item.title,
                            "subtitle": f"S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
                            + (f" — {ep.get('title')}" if ep.get("title") else ""),
                            "has_file": bool(ep.get("hasFile")),
                            "instance": inst.name,
                        }
                    )
                if dated:
                    timeline["last_aired_at"] = max(dated)
                    if timeline["series_status"] == "ended":
                        timeline["ended_at"] = max(dated)
        except Exception as e:
            logger.debug(f"media detail: calendrier Sonarr indisponible pour '{item.title}': {e}")
    else:
        try:
            inst = await _resolve_arr_instance(db, item.arr_instance_id, "radarr")
            data = await radarr.lookup_movie(
                inst.url, inst.api_key, arr_id=item.arr_id, tmdb_id=item.tmdb_id, imdb_id=item.imdb_id
            )
            if data:
                date_fields = [
                    ("in_cinemas", "Cinema", data.get("inCinemas")),
                    ("digital_release", "Digital", data.get("digitalRelease")),
                    ("physical_release", "Physique", data.get("physicalRelease")),
                ]
                for key, label, value in date_fields:
                    timeline[key] = value
                    if value:
                        events.append(
                            {
                                "type": "movie",
                                "date": value,
                                "title": item.title,
                                "subtitle": label,
                                "has_file": bool(data.get("hasFile")),
                                "instance": inst.name,
                            }
                        )
                timeline["release_date"] = (
                    timeline["in_cinemas"] or timeline["digital_release"] or timeline["physical_release"]
                )
        except Exception as e:
            logger.debug(f"media detail: calendrier Radarr indisponible pour '{item.title}': {e}")

    events.sort(key=lambda e: e["date"])
    return {"timeline": timeline, "events": events}


@router.get("/plex/sections")
async def plex_sections(db: AsyncSession = Depends(get_db_async)):
    """Liste les bibliothèques Plex locales (nom + type) pour la configuration VFF."""
    s = (await db.execute(select(Settings))).scalars().first()
    if not s or not s.plex_url or not s.plex_token:
        return []
    try:
        async with httpx.AsyncClient(timeout=10, verify=s.plex_verify_ssl) as client:
            r = await client.get(
                f"{s.plex_url.rstrip('/')}/library/sections",
                params={"X-Plex-Token": s.plex_token},
                headers={"Accept": "application/json"},
            )
            r.raise_for_status()
            dirs = r.json().get("MediaContainer", {}).get("Directory", [])
            return [{"name": d.get("title", ""), "type": d.get("type", "")} for d in dirs]
    except Exception as e:
        logger.warning(f"Plex sections fetch failed: {e}")
        return []


def _split_values(raw: Optional[str]) -> list[str]:
    return [value.strip() for value in (raw or "").split(",") if value.strip()]


class LibrarySeekPage(BaseModel):
    items: list[AvailabilityRecord]
    total: int
    limit: int
    has_more: bool
    next_cursor: Optional[str]


@router.get("/library", response_model=list[AvailabilityRecord] | LibrarySeekPage, response_model_exclude_unset=True)
async def list_library(
    query: Optional[str] = None,
    media_type: Optional[str] = None,
    media_types: Optional[str] = None,
    vf: Optional[str] = None,
    subtitle: Optional[str] = None,
    requesters: Optional[str] = None,
    decade: Optional[str] = None,
    sort: Optional[str] = None,
    genre: Optional[str] = None,
    audio_format: Optional[str] = None,
    release_type: Optional[str] = None,
    hi_res: Optional[str] = None,
    server_id: Optional[int] = None,
    limit: int = 200,
    offset: int = 0,
    paged: bool = False,
    cursor: Optional[str] = None,
    db: AsyncSession = Depends(get_db_async),
):
    """Return Plex library items for the SPA library browser (paginee via limit/offset)."""
    stmt = select(LibraryItem)
    if server_id is not None:
        stmt = stmt.filter(
            sqlalchemy.exists().where(
                LibraryItemLocation.library_item_id == LibraryItem.id,
                LibraryItemLocation.server_id == server_id,
            )
        )
    if query:
        stmt = stmt.filter(LibraryItem.title.ilike(f"%{query.strip()}%"))
    selected_types = [
        value for value in _split_values(media_types) if value in ("movie", "show", "artist", "album", "track")
    ]
    if media_type in ("movie", "show", "artist", "album", "track") and media_type not in selected_types:
        selected_types.append(media_type)
    if selected_types:
        stmt = stmt.filter(LibraryItem.media_type.in_(selected_types))
    if vf == "vf":
        stmt = stmt.filter(LibraryItem.has_vf.is_(True))
    elif vf == "vf_secondary":
        # VF presente mais pas la piste par defaut (film) ou pas sur TOUS les episodes
        # VF (serie) -- voir audio_analyzer.get_french_audio_state / plex_finder.scan_media_vf.
        stmt = stmt.filter(LibraryItem.has_vf.is_(True), LibraryItem.fr_is_default.is_(False))
    elif vf == "mixed":
        # Serie avec VF et VO melangees (au moins une saison/episode en VF sans que la
        # serie entiere le soit) -- has_vf reste False dans ce cas, vf_granularity est
        # le seul champ qui distingue ca d'une serie entierement en VO.
        stmt = stmt.filter(
            LibraryItem.has_vf.is_(False), LibraryItem.vf_granularity.in_(["season_partial", "episode_partial"])
        )
    elif vf == "vo":
        # vf_granularity vaut la chaine "none" (pas NULL) des qu'une serie entierement en
        # VO a ete scannee (voir audio_analyzer.compute_vf_granularity) -- NULL ne
        # subsiste que pour les films (jamais de notion de granularite par episode).
        stmt = stmt.filter(
            LibraryItem.has_vf.is_(False),
            sqlalchemy.or_(LibraryItem.vf_granularity.is_(None), LibraryItem.vf_granularity == "none"),
        )
    elif vf == "unchecked":
        stmt = stmt.filter(LibraryItem.has_vf.is_(None))
    if subtitle == "sub_fr_absent":
        stmt = stmt.filter(LibraryItem.sub_fr_status == "absent")
    elif subtitle == "sub_fr_no_track":
        stmt = stmt.filter(LibraryItem.sub_fr_status == "no_track")
    elif subtitle == "sub_fr_not_default":
        stmt = stmt.filter(LibraryItem.sub_fr_status == "not_default")
    elif subtitle == "forced_fr_not_default":
        stmt = stmt.filter(LibraryItem.forced_fr_status == "not_default")
    elif subtitle == "any_issue":
        stmt = stmt.filter(
            sqlalchemy.or_(
                LibraryItem.sub_fr_status.in_(["absent", "no_track", "not_default"]),
                LibraryItem.forced_fr_status == "not_default",
            )
        )
    if decade:
        decade_map = {
            "70s": (1970, 1979),
            "80s": (1980, 1989),
            "90s": (1990, 1999),
            "2000s": (2000, 2009),
            "2010s": (2010, 2019),
            "2020s": (2020, 2099),
        }
        if decade in decade_map:
            start_yr, end_yr = decade_map[decade]
            stmt = stmt.filter(LibraryItem.year >= start_yr, LibraryItem.year <= end_yr)
    if genre:
        stmt = stmt.filter(LibraryItem.genres.ilike(f"%{genre.strip()}%"))
    if audio_format:
        stmt = stmt.filter(
            LibraryItem.overview.ilike(f"%{audio_format.strip()}%")
            | LibraryItem.title.ilike(f"%{audio_format.strip()}%")
        )
    if release_type:
        stmt = stmt.filter(
            LibraryItem.overview.ilike(f"%{release_type.strip()}%")
            | LibraryItem.title.ilike(f"%{release_type.strip()}%")
        )
    if hi_res == "hi_res":
        stmt = stmt.filter(
            LibraryItem.overview.ilike("%24-bit%")
            | LibraryItem.overview.ilike("%hi-res%")
            | LibraryItem.overview.ilike("%flac%")
        )
    elif hi_res == "standard":
        stmt = stmt.filter(~LibraryItem.overview.ilike("%24-bit%"))
    selected_requesters = _split_values(requesters)
    if selected_requesters:
        stmt = stmt.filter(
            sqlalchemy.exists().where(
                MediaRequest.library_item_id == LibraryItem.id,
                MediaRequest.plex_user_id.in_(selected_requesters),
            )
        )
    order_clause = [LibraryItem.added_at.desc(), LibraryItem.title, LibraryItem.id]
    if sort == "title_asc":
        order_clause = [LibraryItem.title.asc(), LibraryItem.id]
    elif sort == "title_desc":
        order_clause = [LibraryItem.title.desc(), LibraryItem.id]
    elif sort == "year_desc":
        order_clause = [LibraryItem.year.desc().nulls_last(), LibraryItem.title, LibraryItem.id]
    elif sort == "added_desc":
        order_clause = [LibraryItem.added_at.desc().nulls_last(), LibraryItem.title, LibraryItem.id]

    from ..cursors import encode_cursor, scope_for, seek

    scope = scope_for(
        {
            "query": query,
            "media_type": media_type,
            "media_types": media_types,
            "vf": vf,
            "subtitle": subtitle,
            "requesters": requesters,
            "decade": decade,
            "sort": sort,
            "genre": genre,
            "audio_format": audio_format,
            "release_type": release_type,
            "hi_res": hi_res,
            "server_id": server_id,
        }
    )
    columns = [
        (LibraryItem.added_at, True, sort != "added_desc"),
        (LibraryItem.title, False, False),
        (LibraryItem.id, False, False),
    ]
    if sort in ("title_asc", "title_desc"):
        columns = [(LibraryItem.title, sort == "title_desc", False), (LibraryItem.id, False, False)]
    elif sort == "year_desc":
        columns = [(LibraryItem.year, True, False), (LibraryItem.title, False, False), (LibraryItem.id, False, False)]
    total = None
    if paged or cursor:
        total = (await db.execute(select(sqlalchemy.func.count()).select_from(stmt.subquery()))).scalar_one()
    if cursor:
        if offset:
            raise HTTPException(422, "Un curseur ne se combine pas avec offset.")
        stmt = stmt.where(seek(cursor, scope, columns))
    limit = min(max(limit, 1), 500)
    items = (
        (
            await db.execute(
                stmt.order_by(*order_clause).offset(max(offset, 0)).limit(limit + int(paged or bool(cursor)))
            )
        )
        .scalars()
        .all()
    )
    has_more = len(items) > limit
    items = items[:limit]
    requester_by_library: dict[int, tuple[Optional[str], Optional[str], Optional[str]]] = {}
    item_ids = [item.id for item in items]
    if item_ids:
        requester_rows = (
            await db.execute(
                select(
                    MediaRequest.library_item_id,
                    sqlalchemy.func.max(PlexUser.custom_name),
                    sqlalchemy.func.max(MediaRequest.plex_user),
                    sqlalchemy.func.max(MediaRequest.plex_user_id),
                )
                .outerjoin(PlexUser, PlexUser.plex_user_id == MediaRequest.plex_user_id)
                .filter(
                    MediaRequest.library_item_id.in_(item_ids),
                    # Import manuel / synchro *arr : pas de demandeur a afficher.
                    MediaRequest.plex_user_id.notin_(PSEUDO_REQUESTERS),
                )
                .group_by(MediaRequest.library_item_id)
            )
        ).all()
        requester_by_library = {row[0]: (row[1], row[2], row[3]) for row in requester_rows}
    servers_by_library = await _servers_by_library(db, item_ids)
    payload = [
        {
            "id": item.id,
            "title": item.title,
            "year": item.year,
            "media_type": item.media_type,
            **media_ref(item),
            "availability": media_availability(item, library=item),
            "poster_url": wrap_image_proxy(item.poster_url),
            "backdrop_url": wrap_backdrop_proxy(item.art_url),
            "art_url": wrap_backdrop_proxy(item.art_url),
            "genres": [g.strip() for g in (item.genres or "").split(",") if g.strip()],
            "overview": item.overview,
            "has_vf": item.has_vf,
            "vf_granularity": item.vf_granularity,
            "fr_is_default": item.fr_is_default,
            "sub_fr_status": item.sub_fr_status,
            "forced_fr_status": item.forced_fr_status,
            "arr_instance_id": item.arr_instance_id,
            "arr_id": item.arr_id,
            "added_at": item.added_at.isoformat() if item.added_at else None,
            "custom_name": requester_by_library.get(item.id, (None, None, None))[0],
            "plex_user": requester_by_library.get(item.id, (None, None, None))[1],
            "plex_user_id": requester_by_library.get(item.id, (None, None, None))[2],
            "server_ids": servers_by_library.get(item.id, []),
        }
        for item in items
    ]

    if paged or cursor:
        next_cursor = (
            encode_cursor(scope, [getattr(items[-1], col.key) for col, _, _ in columns]) if has_more and items else None
        )
        return {"items": payload, "total": total, "limit": limit, "has_more": has_more, "next_cursor": next_cursor}
    return payload


async def _servers_by_library(db: AsyncSession, item_ids: list[int]) -> dict[int, list[int]]:
    """Serveurs Plex ou chaque media a ete vu (voir LibraryItemLocation)."""
    if not item_ids:
        return {}
    rows = (
        await db.execute(
            select(LibraryItemLocation.library_item_id, LibraryItemLocation.server_id)
            .filter(LibraryItemLocation.library_item_id.in_(item_ids))
            .distinct()
        )
    ).all()
    out: dict[int, list[int]] = {}
    for library_item_id, server_id in rows:
        out.setdefault(library_item_id, []).append(server_id)
    for ids in out.values():
        ids.sort()
    return out


@router.get("/library-servers")
async def library_servers(db: AsyncSession = Depends(get_db_async)):
    """Serveurs Plex actifs qui portent au moins un media, pour le filtre de la Bibliotheque."""
    rows = (
        await db.execute(
            select(PlexServer.id, PlexServer.name, PlexServer.is_primary, sqlalchemy.func.count(LibraryItemLocation.id))
            .join(LibraryItemLocation, LibraryItemLocation.server_id == PlexServer.id)
            .filter(PlexServer.enabled)
            .group_by(PlexServer.id, PlexServer.name, PlexServer.is_primary)
        )
    ).all()
    servers = [
        {"id": server_id, "name": name, "is_primary": is_primary, "item_count": count}
        for server_id, name, is_primary, count in rows
    ]
    return sorted(servers, key=lambda s: (not s["is_primary"], s["name"].lower(), s["id"]))


@router.get("/library-genres")
async def library_genres(media_type: Optional[str] = None, limit: int = 12, db: AsyncSession = Depends(get_db_async)):
    """Genres les plus representes pour un type de media, pour construire les rangees
    par genre du hub bibliotheque (voir LibraryView.vue isMovieShowHub)."""
    stmt = select(LibraryItem.genres).filter(LibraryItem.genres.is_not(None))
    if media_type in ("movie", "show", "artist", "album", "track"):
        stmt = stmt.filter(LibraryItem.media_type == media_type)
    rows = (await db.execute(stmt)).scalars().all()
    counts: dict[str, int] = {}
    for raw in rows:
        for g in raw.split(","):
            g = g.strip()
            if g:
                counts[g] = counts.get(g, 0) + 1
    top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [{"genre": g, "count": c} for g, c in top]


@router.get("/library/{item_id}", response_model=AvailabilityRecord)
async def get_library_item(item_id: int, db: AsyncSession = Depends(get_db_async)):
    """Détail d'un élément de bibliothèque (pour la modale : identité + lien *arr)."""
    item = await async_get_or_404(db, LibraryItem, item_id, "Library item not found")
    from ..serializers import serialize_library_item

    return serialize_library_item(item)


@router.get("/media/detail", response_model=MediaDetailResponse, response_model_exclude_unset=True)
async def media_detail(
    library_id: Optional[int] = None,
    request_id: Optional[int] = None,
    core: bool = False,
    db: AsyncSession = Depends(get_db_async),
):
    """Détail média unifié pour la modale Bibliothèque."""
    from ..services.media_detail import build_media_detail

    return await build_media_detail(
        db,
        library_id=library_id,
        request_id=request_id,
        identity_filter=_media_identity_filter,
        schedule_payload=_media_schedule_payload,
        issue_serializer=_serialize_issue,
        core_only=core,
    )


class LibraryRequesterBody(BaseModel):
    plex_user_id: str


@router.post("/library/{item_id}/requesters", dependencies=[Depends(require_moderator)])
async def add_library_requester(item_id: int, body: LibraryRequesterBody, db: AsyncSession = Depends(get_db_async)):
    """Rattache un demandeur à un média de bibliothèque qui n'a encore aucune demande
    (ajout direct dans Sonarr/Radarr, ou média déjà présent dans Plex).

    La fiche détail ajoutait les co-demandeurs en modifiant les demandes existantes : sans
    demande, la boucle ne faisait rien et le clic sur « Ajouter » restait sans effet. On
    crée donc ici une demande déjà disponible, adossée au LibraryItem. Aucun mail n'est
    envoyé : le rattrapage éventuel passe, comme pour un co-demandeur classique, par
    `POST /requests/{id}/notify-user` après confirmation de l'administrateur. L'origine
    technique `library` (voir notification_policy.TECHNICAL_ORIGINS) et les indicateurs
    d'envoi posés évitent qu'un cycle automatique n'annonce après coup une disponibilité
    ancienne."""
    item = await async_get_or_404(db, LibraryItem, item_id, "Library item not found")
    uid = (body.plex_user_id or "").strip()
    user = (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == uid))).scalars().first() if uid else None
    if not user:
        raise HTTPException(400, "Utilisateur introuvable.")
    if item.media_type not in ("movie", "show"):
        raise HTTPException(400, "Seuls les films et les séries peuvent avoir un demandeur.")

    existing = await _media_identity_filter(db, item)
    if existing:
        # Course avec une synchronisation qui vient de créer la demande : l'interface doit
        # alors passer par PUT /requests/{id}/requesters, qui gère l'ordre des demandeurs.
        raise HTTPException(409, "Ce média a déjà une demande, rechargez la fiche.")

    now = now_utc_naive()
    req = MediaRequest(
        plex_user_id=uid,
        plex_user=user.display_name or uid,
        title=item.title,
        year=item.year,
        media_type=item.media_type,
        tmdb_id=item.tmdb_id,
        tvdb_id=item.tvdb_id,
        imdb_id=item.imdb_id,
        plex_guid=item.plex_guid,
        status=RequestStatus.available,
        fulfillment_status=FulfillmentStatus.completed,
        source="library",
        library_item_id=item.id,
        arr_instance_id=item.arr_instance_id,
        arr_id=item.arr_id,
        arr_slug=item.arr_slug,
        poster_url=item.poster_url,
        overview=item.overview,
        requested_at=now,
        available_at=item.added_at or now,
        available_mail_sent=True,
        has_vf=item.has_vf,
        vf_category=item.vf_category,
        vf_checked_at=item.vf_checked_at,
        vf_available_at=item.vf_available_at,
        vf_granularity=item.vf_granularity,
        fr_is_default=item.fr_is_default,
        vf_available_mail_sent=item.has_vf is True,
        vo_only_mail_sent=item.has_vf is False,
    )
    db.add(req)
    await db.commit()
    return {"ok": True, "request_id": req.id, "requester_ids": [uid]}


@router.get("/library-metrics")
async def library_metrics(media_type: Optional[str] = None, db: AsyncSession = Depends(get_db_async)):
    """Compteurs rapides de la bibliotheque, exploitables par une UI ou un dashboard."""
    from sqlalchemy import case, func

    lib_filter = []
    req_filter = []
    if media_type in ("movie", "show", "artist"):
        lib_filter.append(LibraryItem.media_type == media_type)
        req_filter.append(MediaRequest.media_type == media_type)

    lib = (
        await db.execute(
            select(
                func.count(LibraryItem.id),
                func.sum(case((LibraryItem.media_type == "movie", 1), else_=0)),
                func.sum(case((LibraryItem.media_type == "show", 1), else_=0)),
                func.sum(case((LibraryItem.media_type == "artist", 1), else_=0)),
                func.sum(case((LibraryItem.has_vf.is_(True), 1), else_=0)),
                func.sum(case((LibraryItem.has_vf.is_(False), 1), else_=0)),
                func.sum(case((LibraryItem.has_vf.is_(None), 1), else_=0)),
                func.sum(
                    case(
                        (
                            sqlalchemy.and_(
                                LibraryItem.has_vf.is_(False), LibraryItem.vf_granularity == "season_partial"
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                func.sum(
                    case(
                        (
                            sqlalchemy.and_(
                                LibraryItem.has_vf.is_(False), LibraryItem.vf_granularity == "episode_partial"
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
            ).filter(*lib_filter)
        )
    ).one()

    request_total = (await db.execute(select(func.count(MediaRequest.id)).filter(*req_filter))).scalar() or 0
    status_rows = (
        await db.execute(
            select(MediaRequest.status, func.count(MediaRequest.id)).filter(*req_filter).group_by(MediaRequest.status)
        )
    ).all()
    status_counts = {"failed": 0, "pending": 0, "sent_to_arr": 0, "available": 0}
    for status, count in status_rows:
        key = status.value if hasattr(status, "value") else status
        if key in status_counts:
            status_counts[key] = count

    plex_anomaly = (
        await db.execute(
            select(func.count(MediaRequest.id)).filter(
                *req_filter,
                MediaRequest.status == "available",
                MediaRequest.library_item_id.is_(None),
                MediaRequest.is_downloading.is_not(True),
            )
        )
    ).scalar() or 0

    secondary = (
        await db.execute(
            select(func.count(func.distinct(VfEpisodeStatus.source_id)), func.count(VfEpisodeStatus.id))
            .join(LibraryItem, LibraryItem.id == VfEpisodeStatus.source_id)
            .filter(
                VfEpisodeStatus.source_type == "library_item",
                VfEpisodeStatus.has_vf.is_(True),
                VfEpisodeStatus.fr_is_default.is_(False),
                *lib_filter,
            )
        )
    ).one()

    return {
        "media_type": media_type if media_type in ("movie", "show", "artist") else "all",
        "total": lib[0] or 0,
        "by_type": {
            "movie": lib[1] or 0,
            "show": lib[2] or 0,
            "artist": lib[3] or 0,
        },
        "vf": {
            "complete": lib[4] or 0,
            "pending": lib[5] or 0,
            "unchecked": lib[6] or 0,
            "season_partial": lib[7] or 0,
            "episode_partial": lib[8] or 0,
            "secondary_default": {
                "media": secondary[0] or 0,
                "episodes": secondary[1] or 0,
            },
        },
        "requests": {
            "total": request_total,
            "by_status": status_counts,
        },
        "plex_anomaly": plex_anomaly,
    }


async def _recheck_library_item(db: AsyncSession, item: LibraryItem) -> dict:
    """Revérifie un média de la bibliothèque sur chaque serveur Plex suivi.

    Absent de tous (chaque serveur ayant répondu) : il est retiré tout de suite, sans
    attendre le prochain scan complet, seul autre moment où une suppression dans Plex
    est remarquée. En cas de doute, rien n'est retiré.
    """
    from ..services.plex_sync import check_library_item_in_plex, remove_library_items

    present = await check_library_item_in_plex(db, item)
    if present is None:
        raise HTTPException(502, "Impossible de vérifier ce média sur tous les serveurs Plex. Réessayez plus tard.")
    if present:
        return {"found": True, "already_in_library": True, "library_id": item.id}
    title = item.title
    await remove_library_items(db, [item], source="plex_recheck")
    await db.commit()
    logger.info("Recheck Plex : '%s' n'est plus dans Plex, retiré de la bibliothèque", title)
    return {"found": False, "removed": True, "title": title}


@router.post("/media/recheck-plex")
async def recheck_plex(
    request_id: Optional[int] = None,
    library_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db_async),
    _: None = Depends(require_moderator),
):
    """Revérifie si un média (souvent une « anomalie Plex ») est désormais indexé par Plex.

    Cas d'usage : Sonarr/Radarr a bien importé le fichier (demande « disponible »)
    mais Plex ne le trouvait pas. On relance une recherche ciblée (GUID > IDs
    externes > titre) dans les bibliothèques configurées ; si le média est trouvé,
    on crée le LibraryItem correspondant et on y rattache les demandes — il cesse
    alors d'être une anomalie.
    """
    import asyncio

    from ..services.media_matching import find_library_item_by_ids as _find_library_item_by_ids
    from ..services.plex_finder import connect, find_item_in_libraries
    from ..services.vff_scanner import _parse_vff_libraries
    from ..utils import now_utc_naive

    if not request_id and not library_id:
        raise HTTPException(400, "request_id or library_id is required")

    if library_id:
        item = await async_get_or_404(db, LibraryItem, library_id, "Library item not found")
        return await _recheck_library_item(db, item)
    media = await async_get_or_404(db, MediaRequest, request_id, "Request not found")

    settings = (await db.execute(select(Settings))).scalars().first()
    if not settings or not settings.plex_url or not settings.plex_token:
        raise HTTPException(400, "Plex non configuré")
    libs = _parse_vff_libraries(settings)
    if not libs:
        raise HTTPException(400, "Aucune bibliothèque Plex configurée")

    if media.media_type == "movie":
        lib_names = [lib["name"] for lib in libs if lib["kind"] == "movie"]
    else:
        lib_names = [lib["name"] for lib in libs if lib["kind"] == "series"]

    def _search():
        plex = connect(settings.plex_url, settings.plex_token)
        return find_item_in_libraries(
            plex,
            lib_names,
            media.title,
            media.year,
            media.tmdb_id,
            media.tvdb_id,
            media.imdb_id,
            plex_guid=media.plex_guid,
        )

    try:
        found = await asyncio.to_thread(_search)
    except Exception as e:
        logger.warning(f"Recheck Plex échoué pour {media.title!r}: {e}")
        raise HTTPException(502, f"Erreur de connexion Plex : {e}")

    if not found:
        return {"found": False}

    # Extraire les identifiants externes du média Plex trouvé
    tmdb_id = tvdb_id = imdb_id = None
    for g in getattr(found, "guids", []) or []:
        gid = g.id or ""
        if gid.startswith("tmdb://"):
            tmdb_id = gid.split("tmdb://")[-1]
        elif gid.startswith("tvdb://"):
            tvdb_id = gid.split("tvdb://")[-1]
        elif gid.startswith("imdb://"):
            imdb_id = gid.split("imdb://")[-1]
    plex_guid = getattr(found, "guid", None)
    now = now_utc_naive()

    lib_item = await _find_library_item_by_ids(
        db, plex_guid, tmdb_id, tvdb_id, imdb_id, found.title, getattr(found, "year", None), media.media_type
    )
    if not lib_item:
        thumb = getattr(found, "thumb", None)
        added = getattr(found, "addedAt", None)
        if added and added.tzinfo:
            added = added.replace(tzinfo=None)
        lib_item = LibraryItem(
            title=found.title,
            year=getattr(found, "year", None),
            media_type=media.media_type,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            imdb_id=imdb_id,
            plex_guid=plex_guid,
            poster_url=(f"{settings.plex_url.rstrip('/')}{thumb}" if thumb else unwrap_image_proxy(media.poster_url)),
            overview=getattr(found, "summary", None) or media.overview,
            added_at=added,
            arr_instance_id=media.arr_instance_id,
            arr_id=media.arr_id,
            arr_slug=media.arr_slug,
            has_vf=None,
            created_at=now,
            updated_at=now,
        )
        db.add(lib_item)
        await db.flush()

    # Rattacher toutes les demandes qui représentent ce média
    for req in await _media_identity_filter(db, lib_item):
        req.library_item_id = lib_item.id
    if media.library_item_id != lib_item.id:
        media.library_item_id = lib_item.id
    await db.commit()

    return {"found": True, "library_id": lib_item.id}


@router.get("/media/capabilities")
async def media_capabilities(db: AsyncSession = Depends(get_db_async)):
    """Retourne les services disponibles pour orienter le flux de recherche côté frontend."""
    s = (await db.execute(select(Settings))).scalars().first()
    instances = (await db.execute(select(ArrInstance).filter(ArrInstance.enabled))).scalars().all()
    arr_types = {i.arr_type for i in instances}
    return {
        "has_sonarr": "sonarr" in arr_types,
        "has_radarr": "radarr" in arr_types,
        "has_prowlarr": "prowlarr" in arr_types,
        "has_seer": bool(s and s.seer_send_requests and s.seer_url and s.seer_api_key),
        "seer_fallback_arr": bool(s and s.seer_fallback_arr),
    }


@router.get("/media/lookup")
async def media_lookup(query: str, type: str = "movie", db: AsyncSession = Depends(get_db_async)):
    """Cherche un titre via l'API Sonarr ou Radarr et retourne les métadonnées enrichies."""
    instances = (await db.execute(select(ArrInstance).filter(ArrInstance.enabled))).scalars().all()
    arr_type = "sonarr" if type == "show" else "radarr"
    inst = next((i for i in instances if i.arr_type == arr_type and i.is_default), None)
    if not inst:
        inst = next((i for i in instances if i.arr_type == arr_type), None)

    if not inst:
        return []

    base = inst.url.rstrip("/")
    headers = {"X-Api-Key": inst.api_key}
    endpoint = "/api/v3/series/lookup" if arr_type == "sonarr" else "/api/v3/movie/lookup"

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{base}{endpoint}", params={"term": query}, headers=headers)
            r.raise_for_status()
            results = r.json()
    except Exception as e:
        logger.warning(f"Media lookup failed ({arr_type}): {e}")
        return []

    def _poster(item: dict) -> Optional[str]:
        for img in item.get("images", []):
            if img.get("coverType") == "poster":
                remote = img.get("remoteUrl") or img.get("url", "")
                if remote:
                    return arr_image_url(remote, base)
        return None

    normalized = []
    for item in results[:10]:
        if arr_type == "sonarr":
            normalized.append(
                {
                    "title": item.get("title", ""),
                    "year": item.get("year"),
                    "overview": item.get("overview", ""),
                    "poster": _poster(item),
                    "tvdb_id": item.get("tvdbId"),
                    "tmdb_id": None,
                    "media_type": "show",
                    "already_added": item.get("id") is not None,
                    "arr_id": item.get("id"),
                    "arr_instance_id": inst.id,
                    "status": item.get("status", ""),
                }
            )
        else:
            normalized.append(
                {
                    "title": item.get("title", ""),
                    "year": item.get("year"),
                    "overview": item.get("overview", ""),
                    "poster": _poster(item),
                    "tmdb_id": item.get("tmdbId"),
                    "tvdb_id": None,
                    "media_type": "movie",
                    "already_added": item.get("id") is not None,
                    "arr_id": item.get("id"),
                    "arr_instance_id": inst.id,
                    "status": item.get("status", ""),
                }
            )
    return normalized


async def _needs_approval(
    db: AsyncSession,
    settings: Optional[Settings],
    caller: Optional[dict],
    plex_user_id: Optional[str],
    body: Optional["MediaAddRequest"] = None,
) -> bool:
    """Détermine si une demande doit passer par la file de validation admin.

    Jamais pour un admin/owner/modérateur (ni un appel token API) : si un
    admin/modérateur redemande lui-même un média qu'il a supprimé, c'est déjà la
    décision consciente qui lève le blocage — pas la peine d'en exiger une
    seconde. Sinon, en attente si l'approbation est activée globalement et
    l'utilisateur pas auto-approuvé, OU si ce média a été supprimé par un admin
    (voir app.services.deleted_media) — peu importe alors le réglage
    d'auto-approbation, un humain doit revalider.
    """
    if not caller or caller.get("is_owner") or caller.get("role") in ("admin", "moderator"):
        return False
    if body and await deleted_media.is_tombstoned(
        db,
        body.media_type,
        tmdb_id=str(body.tmdb_id) if body.tmdb_id is not None else None,
        tvdb_id=str(body.tvdb_id) if body.tvdb_id is not None else None,
        imdb_id=body.imdb_id,
    ):
        return True
    pu = None
    if plex_user_id:
        pu = (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == plex_user_id))).scalars().first()
    return request_quotas.needs_approval(settings, pu)


async def _enforce_request_quota(db: AsyncSession, settings, caller: dict, body: "MediaAddRequest") -> None:
    """Refuse une nouvelle demande quand le quota du compte est atteint (HTTP 429).

    Redemander un media deja connu ne cree pas de nouvelle demande : le quota ne s'applique
    donc qu'aux medias encore absents des demandes."""
    if body.media_type not in request_quotas.QUOTA_MEDIA_TYPES:
        return
    uid = body.plex_user_id
    if not uid:
        return
    user = (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == uid))).scalars().first()
    if request_quotas.is_exempt(user, caller):
        return
    filters = []
    if body.tmdb_id:
        filters.append(MediaRequest.tmdb_id == str(body.tmdb_id))
    if body.tvdb_id:
        filters.append(MediaRequest.tvdb_id == str(body.tvdb_id))
    if filters and (await db.execute(select(MediaRequest.id).filter(or_(*filters)).limit(1))).first():
        return
    state = await request_quotas.quota_state(db, settings, user, uid, body.media_type)
    if state.exceeded:
        raise HTTPException(429, request_quotas.exceeded_message(state))


async def _create_pending_request(db: AsyncSession, body: "MediaAddRequest") -> dict:
    """Enregistre une demande en attente de validation (aucune soumission à *arr)."""
    tmdb_str = str(body.tmdb_id) if body.tmdb_id else None
    tvdb_str = str(body.tvdb_id) if body.tvdb_id else None

    existing = None
    if tmdb_str:
        existing = (await db.execute(select(MediaRequest).filter(MediaRequest.tmdb_id == tmdb_str))).scalars().first()
    if not existing and tvdb_str:
        existing = (await db.execute(select(MediaRequest).filter(MediaRequest.tvdb_id == tvdb_str))).scalars().first()
    if not existing and not tmdb_str and not tvdb_str:
        existing = (
            (
                await db.execute(
                    select(MediaRequest).filter(
                        MediaRequest.title == body.title, MediaRequest.media_type == body.media_type
                    )
                )
            )
            .scalars()
            .first()
        )
    if existing:
        # Média déjà connu : on ne recrée pas de doublon en attente.
        return {
            "ok": True,
            "pending_approval": True,
            "already_existed": True,
            "id": existing.id,
            "request_id": existing.id,
        }

    user_id = body.plex_user_id or "manual"
    user_label = user_id
    pu = (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == user_id))).scalars().first()
    if pu:
        user_label = pu.custom_name or pu.display_name or pu.plex_user_id

    req = MediaRequest(
        plex_user_id=user_id,
        plex_user=user_label,
        title=body.title,
        year=body.year,
        media_type=body.media_type,
        tmdb_id=tmdb_str,
        tvdb_id=tvdb_str,
        imdb_id=body.imdb_id,
        status=RequestStatus.pending_approval,
        source="user_request",
        poster_url=unwrap_image_proxy(body.poster_url),
        overview=body.overview,
        requested_at=now_utc_naive(),
    )
    db.add(req)
    await db.commit()
    return {
        "ok": True,
        "pending_approval": True,
        "already_existed": False,
        "id": req.id,
        "request_id": req.id,
    }


@router.post("/media/add")
async def media_add(body: MediaAddRequest, request: Request, db: AsyncSession = Depends(get_db_async)):
    """Ajoute un média via Seer (prioritaire) ou directement dans Sonarr/Radarr.

    Contrôle d'accès : un utilisateur 'user' ne peut demander que pour lui-même
    (le plex_user_id de la session prime sur le corps de requête). Si l'approbation
    est activée et que cet utilisateur n'est pas auto-approuvé, la demande est mise
    en file d'attente (pending_approval) sans être envoyée à *arr.
    """
    s = (await db.execute(select(Settings))).scalars().first()

    caller = current_user(request, db)
    caller_is_admin = bool(caller and (caller.get("is_owner") or caller.get("role") == "admin"))
    caller_is_moderator = bool(caller_is_admin or (caller and caller.get("role") == "moderator"))
    if not caller_is_admin and caller:
        # Un 'user' demande forcément pour lui-même : on ignore body.plex_user_id. Sans
        # identite en session, on refuse plutot que de laisser choisir le demandeur (et
        # donc contourner la validation en se faisant passer pour un compte auto-approuve).
        if not caller.get("plex_user_id"):
            raise HTTPException(403, "Impossible d'identifier le compte demandeur.")
        body.plex_user_id = caller["plex_user_id"]
    if caller and not caller_is_moderator:
        # Les reglages d'acquisition (instance, profil, dossier, tags, contournement de
        # Seer) relevent de la moderation : un simple utilisateur suit le routage
        # configure par l'administrateur.
        body.quality_profile_id = None
        body.root_folder = None
        body.tag_ids = []
        body.instance_id = None
        body.use_seer = False
        body.bypass_seer = False
    item = body.model_dump()

    if caller and not caller_is_moderator:
        await _enforce_request_quota(db, s, caller, body)

    pending = await _needs_approval(db, s, caller, body.plex_user_id, body)
    if pending:
        return await _create_pending_request(db, body)

    arr_id = None
    already = False
    via = None
    chosen_instance_id = None  # instance *arr choisie (pour le suivi de statut)
    chosen_slug = None

    seer_eligible = s and s.seer_send_requests and s.seer_url and s.seer_api_key
    if not body.bypass_seer and (body.use_seer or (not body.instance_id and seer_eligible)):
        if not seer_eligible:
            raise HTTPException(400, "Seer n'est pas configuré.")
        try:
            seer_id, already, _ = await seer_service.request_media(s.seer_url, s.seer_api_key, item)
            arr_id = seer_id
            via = "seer"
        except Exception as e:
            if body.use_seer or not s.seer_fallback_arr:
                raise HTTPException(502, f"Erreur Seer : {e}")
            logger.warning(f"Seer failed, falling back to arr: {e}")

    if via is None:
        instances = (await db.execute(select(ArrInstance).filter(ArrInstance.enabled))).scalars().all()
        arr_type = "sonarr" if body.media_type == "show" else "radarr"

        if body.instance_id:
            inst = next((i for i in instances if i.id == body.instance_id and i.arr_type == arr_type), None)
            if not inst:
                raise HTTPException(400, f"Instance {body.instance_id} introuvable ou désactivée.")
            # Une suiveuse ne cherche pas : la demande part vers son mandataire.
            inst = searching_instance(inst, list(instances))
        else:
            inst = pick_media_arr(list(instances), arr_type)

        if not inst:
            raise HTTPException(400, "Aucune instance Sonarr/Radarr configurée et Seer non activé.")

        base = inst.url.rstrip("/")
        headers = {"X-Api-Key": inst.api_key}

        qp_id = body.quality_profile_id
        rf = body.root_folder
        if not qp_id or not rf:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    if not qp_id:
                        qp_resp = await client.get(f"{base}/api/v3/qualityprofile", headers=headers)
                        profiles = qp_resp.json()
                        qp_id = profiles[0]["id"] if profiles else 1
                    if not rf:
                        rf_resp = await client.get(f"{base}/api/v3/rootfolder", headers=headers)
                        folders = rf_resp.json()
                        rf = folders[0]["path"] if folders else "/"
            except Exception as e:
                raise HTTPException(502, f"Impossible de récupérer la config {arr_type}: {e}")

        search_triggered = False
        try:
            if arr_type == "sonarr":
                item["seasons"] = body.seasons
                arr_id, already, chosen_slug = await sonarr.add_series(
                    inst.url, inst.api_key, qp_id, rf, item, tag_ids=body.tag_ids
                )
                if already and body.auto_search and isinstance(arr_id, int):
                    search_triggered = await sonarr.search_series(inst.url, inst.api_key, arr_id)
                elif body.auto_search and not already:
                    search_triggered = True
            else:
                arr_id, already, chosen_slug = await radarr.add_movie(
                    inst.url, inst.api_key, qp_id, rf, item, tag_ids=body.tag_ids
                )
                if already and body.auto_search and isinstance(arr_id, int):
                    search_triggered = await radarr.search_movie(inst.url, inst.api_key, arr_id)
                elif body.auto_search and not already:
                    search_triggered = True
            via = arr_type
            chosen_instance_id = inst.id
        except Exception as e:
            raise HTTPException(502, f"Erreur {arr_type} : {e}")
    else:
        search_triggered = False

    tmdb_str = str(body.tmdb_id) if body.tmdb_id else None
    tvdb_str = str(body.tvdb_id) if body.tvdb_id else None
    # Priorité aux identifiants certains (tmdb/tvdb) ; le titre n'est utilisé qu'en
    # dernier recours, quand aucun identifiant n'est disponible.
    existing = None
    if tmdb_str:
        existing = (await db.execute(select(MediaRequest).filter(MediaRequest.tmdb_id == tmdb_str))).scalars().first()
    if tvdb_str and not existing:
        existing = (await db.execute(select(MediaRequest).filter(MediaRequest.tvdb_id == tvdb_str))).scalars().first()
    if not existing and not tmdb_str and not tvdb_str:
        existing = (
            (
                await db.execute(
                    select(MediaRequest).filter(
                        MediaRequest.title == body.title,
                        MediaRequest.media_type == body.media_type,
                    )
                )
            )
            .scalars()
            .first()
        )

    # Source de suivi : "seer" → suivi par seer_sync (interroge Overseerr) ;
    # sinon → suivi par check_arr_statuses via l'instance *arr enregistrée.
    source_val = "seer" if via == "seer" else "manual_search"

    request_row = existing
    if not existing:
        user_id = body.plex_user_id or "manual"
        user_label = "Recherche manuelle"
        if body.plex_user_id:
            pu = (
                (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == body.plex_user_id)))
                .scalars()
                .first()
            )
            if pu:
                user_label = pu.display_name or pu.plex_user_id
        req = MediaRequest(
            plex_user_id=user_id,
            plex_user=user_label,
            title=body.title,
            year=body.year,
            media_type=body.media_type,
            tmdb_id=tmdb_str,
            tvdb_id=tvdb_str,
            imdb_id=body.imdb_id,
            status=RequestStatus.pending,
            source=source_val,
            arr_id=arr_id if isinstance(arr_id, int) else None,
            arr_slug=chosen_slug,
            arr_instance_id=chosen_instance_id,
            poster_url=unwrap_image_proxy(body.poster_url),
            overview=body.overview,
        )
        db.add(req)
        await db.flush()
        request_row = req
        await transition_request(db, req, "submitted", source=via)
        await db.commit()
        update_request_context(req, request_source=source_val)
        await record_event(
            db,
            category="request",
            action="created",
            request=req,
            message="Demande créée.",
            details={"source": source_val, "tmdb_id": tmdb_str, "tvdb_id": tvdb_str, "imdb_id": body.imdb_id},
        )
        await db.commit()
        from ..services.notification_policy import dispatch_transition_notification

        await dispatch_transition_notification(s, req, db, "submitted")
    else:
        # Ré-attache le contexte de suivi à une demande existante qui n'en avait pas
        # (ancienne demande manuelle, ou média re-demandé), pour que le statut repasse.
        if chosen_instance_id and not existing.arr_instance_id:
            existing.arr_instance_id = chosen_instance_id
        if chosen_slug and not existing.arr_slug:
            existing.arr_slug = chosen_slug
        if isinstance(arr_id, int) and not existing.arr_id:
            existing.arr_id = arr_id
        if via == "seer" and existing.source != "seer":
            existing.source = "seer"
        if body.poster_url and not existing.poster_url:
            existing.poster_url = unwrap_image_proxy(body.poster_url)
        if body.overview and not existing.overview:
            existing.overview = body.overview
        # Ré-attribue un demandeur réel si la demande était orpheline ("manual")
        if body.plex_user_id and existing.plex_user_id == "manual":
            existing.plex_user_id = body.plex_user_id
            pu = (
                (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == body.plex_user_id)))
                .scalars()
                .first()
            )
            existing.plex_user = (pu.display_name or pu.plex_user_id) if pu else body.plex_user_id
        if existing.status in (RequestStatus.failed, RequestStatus.pending):
            await transition_request(db, existing, "submitted", source=via)
        await db.commit()
        from ..services.notification_policy import dispatch_transition_notification

        await dispatch_transition_notification(s, existing, db, "submitted")

    return {
        "ok": True,
        "via": via,
        "already_existed": already,
        "id": arr_id,
        "request_id": request_row.id if request_row else None,
        "search_triggered": search_triggered,
    }
