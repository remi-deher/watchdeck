"""Catalogue de découverte TMDB (façon Overseerr).

Endpoints sous /api/discover/*. Chaque média renvoyé est annoté selon l'état
local (déjà dans la bibliothèque Plex, déjà demandé, disponible) en recoupant
les tmdb_id avec LibraryItem et MediaRequest.
"""

import asyncio
import json
import logging
from functools import partial
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy import func as sql_func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from ..cache import cache
from ..database import AsyncSessionLocal, get_db_async
from ..dependencies import _is_moderator, current_user, require_auth
from ..models import (
    LibraryItem,
    MediaRequest,
    PlaybackSession,
    PlexUser,
    RequestRequester,
    RequestSeasonStatus,
    Settings,
)
from ..serializers import request_status_value, serialize_media_request, serialize_media_summary
from ..services import tmdb
from ..services.media_annotate import annotate_media_items as _annotate
from ..services.media_annotate import annotate_page as _annotate_page
from ..services.media_annotate import annotate_rail_items as _annotate_rail
from ..utils import run_section_safe, wrap_backdrop_proxy, wrap_rail_poster

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/discover", tags=["discover"], dependencies=[Depends(require_auth)])

HOME_SECTIONS = (
    "hero",
    "trending",
    "popular_movies",
    "popular_tv",
    "upcoming",
    "recent_plex",
    "most_requested",
    "genre_action",
    "genre_scifi",
    "genre_animation",
    "genre_comedy",
    "genre_thriller",
    "genre_horror",
)
HOME_DEFAULT_SECTIONS = ",".join(HOME_SECTIONS)
HOME_CACHE_TTL_SECONDS = 30 * 60
# La sélection bouge peu. On la ressert tout de suite pendant une journée, et on
# la recalcule en arrière-plan passé une demi-heure.
SOURCES_SOFT_TTL_SECONDS = 30 * 60
SOURCES_HARD_TTL_SECONDS = 24 * 60 * 60
PERSONALIZATION_SEED_LIMIT = 3


@router.get("/status")
async def discover_status(db: AsyncSession = Depends(get_db_async)):
    """Indique si TMDB est configuré (pour l'affichage conditionnel de la page)."""
    s = (await db.execute(select(Settings))).scalars().first()
    return {"configured": bool(s and (s.tmdb_api_key or "").strip())}


@router.get("/requesters")
async def discover_requesters(request: Request, db: AsyncSession = Depends(get_db_async)):
    caller = current_user(request, db)
    if not caller:
        raise HTTPException(403, "Une session utilisateur est requise.")
    if not _is_moderator(caller):
        uid = caller.get("plex_user_id")
        user = (
            (await db.execute(select(PlexUser).filter(PlexUser.plex_user_id == uid, PlexUser.enabled)))
            .scalars()
            .first()
        )
        users = [user] if user else []
    else:
        users = (
            (await db.execute(select(PlexUser).filter(PlexUser.enabled).order_by(PlexUser.display_name)))
            .scalars()
            .all()
        )
    return [
        {
            "id": user.id,
            "plex_user_id": user.plex_user_id,
            "display_name": user.display_name,
            "custom_name": user.custom_name,
        }
        for user in users
    ]


def _guard(exc: Exception):
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, tmdb.TmdbNotConfigured):
        raise HTTPException(400, "Clé API TMDB non configurée (Paramètres → Connexions).")
    logger.warning("Erreur TMDB : %s", exc)
    raise HTTPException(502, "Le catalogue TMDB est temporairement indisponible.")


def _page_response(payload: dict, paginated: bool):
    """Garde les anciens bundles compatibles pendant un déploiement progressif."""
    return payload if paginated else payload["items"]


def _in_plex(item: dict) -> bool:
    raw = item.get("availability")
    plex = getattr(raw, "plex", None)
    if plex is None and isinstance(raw, dict):
        plex = raw.get("plex")
    return plex == "present"


def _matches_availability(item: dict, availability: str) -> bool:
    """Même règle que le filtre Disponibilité d'Explorer (`useDiscoverCatalog`)."""
    in_plex = _in_plex(item)
    if availability == "available":
        return in_plex
    if availability == "requested":
        return bool(item.get("requested")) and not in_plex
    if availability == "new":
        return not item.get("requested") and not in_plex
    return True


def _filter_availability(payload: dict, availability: str | None) -> dict:
    if availability not in {"available", "requested", "new"}:
        return payload
    payload["items"] = [item for item in payload.get("items") or [] if _matches_availability(item, availability)]
    return payload


async def _discovery_region(db: AsyncSession) -> str:
    settings = (await db.execute(select(Settings))).scalars().first()
    region = ((settings.tmdb_region if settings else None) or tmdb.REGION).strip().upper()
    return region if len(region) == 2 and region.isalpha() else tmdb.REGION


async def _fetch_home_section(db: AsyncSession, section: str, region: str) -> dict:
    """Charge une section TMDB brute et la partage via Redis (avec repli mémoire).

    Les annotations locales ne sont volontairement pas mises en cache : une demande ou
    un import Plex doit changer le badge dès la requête suivante.
    """
    cache_key = f"watchdeck:discover:home:v3:{region}:{section}"
    cached = await cache.get_json(cache_key)
    if cached and isinstance(cached.get("payload"), dict):
        return cached["payload"]

    if section == "trending":
        payload = await tmdb.trending(db, "all", "day", 1)
    elif section == "popular_movies":
        payload = await tmdb.popular(db, "movie", 1, region)
    elif section == "popular_tv":
        payload = await tmdb.popular(db, "show", 1, region)
    elif section == "upcoming":
        payload = await tmdb.coming_soon(db, "all", 1, region)
    elif section in tmdb.GENRE_RAIL_MAPPING:
        payload = await tmdb.discover_genre_rail(db, section, 1, region)
    else:  # pragma: no cover - garde interne, la validation HTTP filtre déjà ces valeurs
        raise ValueError(f"Section d'accueil inconnue: {section}")

    await cache.set_json(cache_key, {"payload": payload}, ttl_seconds=HOME_CACHE_TTL_SECONDS)
    return payload


async def _recent_plex_section(db: AsyncSession, limit: int = 20) -> dict:
    rows = (
        (
            await db.execute(
                select(LibraryItem).order_by(LibraryItem.added_at.desc(), LibraryItem.id.desc()).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [serialize_media_summary(row) for row in rows],
        "page": 1,
        "total_pages": 1,
        "total_results": len(rows),
    }


async def _most_requested_section(db: AsyncSession, limit: int = 20) -> dict:
    counts = (
        select(RequestRequester.request_id, sql_func.count().label("n"))
        .group_by(RequestRequester.request_id)
        .having(sql_func.count() > 1)
        .subquery()
    )
    rows = (
        await db.execute(
            select(MediaRequest, counts.c.n)
            .join(counts, counts.c.request_id == MediaRequest.id)
            .order_by(counts.c.n.desc(), MediaRequest.id.desc())
            .limit(limit)
        )
    ).all()
    items = [serialize_media_summary(row, requester_count=count) for row, count in rows]
    return {"items": items, "page": 1, "total_pages": 1, "total_results": len(items)}


def _media_key(item: dict) -> tuple[str, str]:
    return item.get("media_type") or "", str(item.get("tmdb_id") or "")


def _merge_unique_media(groups: list[list[dict]], excluded: set[tuple[str, str]], limit: int = 20) -> list[dict]:
    merged: list[dict] = []
    seen = set(excluded)
    for group in groups:
        for item in group:
            key = _media_key(item)
            if not key[1] or key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


async def _personalization_seeds(db: AsyncSession, plex_user_id: str, limit: int = PERSONALIZATION_SEED_LIMIT):
    sessions = (
        (
            await db.execute(
                select(PlaybackSession)
                .filter(
                    PlaybackSession.plex_user_id == plex_user_id,
                    PlaybackSession.ended_at.isnot(None),
                )
                .order_by(PlaybackSession.started_at.desc(), PlaybackSession.id.desc())
                .limit(60)
            )
        )
        .scalars()
        .all()
    )
    if not sessions:
        return [], set()

    candidate_titles: set[str] = set()
    for session in sessions:
        if session.media_type not in ("movie", "show", "episode"):
            continue
        media_type = "show" if session.media_type in ("show", "episode") else "movie"
        title = session.grandparent_title if media_type == "show" else session.title
        if title and title.strip():
            candidate_titles.add(title.casefold().strip())

    if not candidate_titles:
        return [], set()

    library_stmt = select(
        LibraryItem.id,
        LibraryItem.media_type,
        LibraryItem.title,
        LibraryItem.year,
        LibraryItem.tmdb_id,
    ).filter(
        LibraryItem.tmdb_id.isnot(None),
        func.lower(func.trim(LibraryItem.title)).in_(list(candidate_titles)),
    )
    library_rows = (await db.execute(library_stmt)).all()
    library_by_identity = {
        (row.media_type, row.title.casefold().strip(), row.year): row
        for row in library_rows
        if row.title and row.tmdb_id
    }
    library_by_title = {
        (row.media_type, row.title.casefold().strip()): row for row in library_rows if row.title and row.tmdb_id
    }
    seeds: list[dict] = []
    seed_keys: set[tuple[str, str]] = set()
    watched: set[tuple[str, str]] = set()
    for session in sessions:
        # Une ecoute de musique n'est pas un film vu : elle faussait les recommandations.
        if session.media_type not in ("movie", "show", "episode"):
            continue
        media_type = "show" if session.media_type in ("show", "episode") else "movie"
        title = session.grandparent_title if media_type == "show" else session.title
        if not title:
            continue
        row = library_by_identity.get((media_type, title.casefold().strip(), session.year))
        if not row:
            # Les imports Tautulli ne fournissent pas toujours l'année : le titre reste
            # un repli raisonnable, limité aux médias déjà identifiés dans Plex.
            row = library_by_title.get((media_type, title.casefold().strip()))
        if not row:
            continue
        key = (row.media_type, str(row.tmdb_id))
        watched.add(key)
        if key not in seed_keys and len(seeds) < limit:
            seeds.append(
                {
                    "tmdb_id": row.tmdb_id,
                    "media_type": row.media_type,
                    "title": row.title,
                    "year": row.year,
                    "library_id": row.id,
                }
            )
            seed_keys.add(key)
    return seeds, watched


async def _personalized_sections(
    db: AsyncSession,
    plex_user_id: str,
    *,
    hide_available: bool = False,
    hide_watched: bool = False,
) -> dict:
    seeds, watched = await _personalization_seeds(db, plex_user_id)
    if not seeds:
        return {"available": False, "seeds": [], "sections": {}}
    excluded = watched if hide_watched else {_media_key(seed) for seed in seeds}

    recommendation_groups: list[list[dict]] = []
    series_groups: list[list[dict]] = []
    genre_counts: dict[int, int] = {}

    sem = asyncio.Semaphore(5)

    async def _fetch_seed_detail(seed: dict):
        async with sem:
            try:
                detail = await tmdb.detail(db, seed["media_type"], int(seed["tmdb_id"]))
                return seed, detail
            except Exception as exc:
                logger.warning("Recommandations TMDB indisponibles pour %s: %s", seed["tmdb_id"], exc)
                return seed, None

    seed_results = await asyncio.gather(*(_fetch_seed_detail(s) for s in seeds))
    for seed, detail in seed_results:
        if not detail:
            continue
        recommendations = detail.get("recommendations") or detail.get("similar") or []
        recommendation_groups.append(recommendations)
        if seed["media_type"] == "show" and detail.get("next_episode_to_air"):
            series_groups.append([detail])
        for item in recommendations:
            for genre_id in item.get("genre_ids") or []:
                genre_counts[int(genre_id)] = genre_counts.get(int(genre_id), 0) + 1

    recommended = _merge_unique_media(recommendation_groups, excluded)
    # Cette rangée conserve volontairement la série déjà présente : elle signale
    # précisément son prochain épisode, même quand les contenus vus sont masqués.
    followed_series = _merge_unique_media(series_groups, set(), 12)
    preferred_genre = max(genre_counts, key=genre_counts.get) if genre_counts else None
    region = await _discovery_region(db)

    preferred_coro = (
        run_section_safe(
            tmdb.discover(db, "all", preferred_genre, "popularity.desc", 1, region),
            section_name="genres préférés",
            default={},
            logger=logger,
        )
        if preferred_genre
        else None
    )
    popular_coro = run_section_safe(
        tmdb.popular(db, "all", 1, region),
        section_name="jamais vus",
        default={},
        logger=logger,
    )

    if preferred_coro:
        (preferred_payload, _), (popular_payload, _) = await asyncio.gather(preferred_coro, popular_coro)
    else:
        preferred_payload = {}
        popular_payload, _ = await popular_coro

    preferred = _merge_unique_media([preferred_payload.get("items", [])], excluded) if preferred_payload else []
    popular = _merge_unique_media([popular_payload.get("items", [])], excluded) if popular_payload else []

    all_items = [*recommended, *preferred, *popular, *followed_series]
    await _annotate(db, all_items)
    if hide_available:
        for items in (recommended, preferred, popular):
            items[:] = [item for item in items if item.get("availability", {}).get("plex") != "present"]
    return {
        "available": True,
        "seeds": seeds,
        "sections": {
            "recommended": {"items": recommended},
            "preferred_genres": {"items": preferred},
            "unwatched_popular": {"items": popular},
            "followed_series": {"items": followed_series},
        },
    }


@router.get("/personalized")
async def get_personalized(
    request: Request,
    hide_available: bool = False,
    hide_watched: bool = False,
    db: AsyncSession = Depends(get_db_async),
):
    caller = current_user(request, db)
    plex_user_id = caller.get("plex_user_id") if caller else None
    if not plex_user_id:
        return {"available": False, "seeds": [], "sections": {}}
    try:
        return await _personalized_sections(
            db,
            plex_user_id,
            hide_available=hide_available,
            hide_watched=hide_watched,
        )
    except Exception as exc:
        logger.warning("Personnalisation Découvrir indisponible: %s", exc)
        return {
            "available": True,
            "seeds": [],
            "sections": {},
            "error": "Les recommandations personnalisées sont temporairement indisponibles.",
        }


@router.get("/home")
async def get_home(
    sections: str = Query(HOME_DEFAULT_SECTIONS, min_length=1),
    db: AsyncSession = Depends(get_db_async),
):
    """Retourne les blocs de l'accueil, sans coupler leur disponibilité.

    `hero` réutilise les 5 premiers résultats de `trending` (carrousel "à la une") : le
    demander avec la rangée Tendances ne provoque donc aucun second appel externe.
    """
    requested = list(dict.fromkeys(part.strip() for part in sections.split(",") if part.strip()))
    invalid = [section for section in requested if section not in HOME_SECTIONS]
    if not requested or invalid:
        allowed = ", ".join(HOME_SECTIONS)
        raise HTTPException(422, f"Sections invalides. Valeurs acceptées : {allowed}.")

    region = await _discovery_region(db)
    external_sections = {"trending", "popular_movies", "popular_tv", "upcoming", *tmdb.GENRE_RAIL_MAPPING.keys()}
    source_names = list(
        dict.fromkeys(
            "trending" if section == "hero" else section
            for section in requested
            if section == "hero" or section in external_sections
        )
    )
    payloads: dict[str, dict] = {}
    errors: dict[str, str] = {}

    async def _load_section_safe(name: str, coro):
        payload, err = await run_section_safe(
            coro,
            section_name=name,
            default=None,
            logger=logger,
            log_message="Section Découvrir indisponible: %s",
        )
        return name, payload, err

    tasks = [_load_section_safe(source, _fetch_home_section(db, source, region)) for source in source_names]
    if "recent_plex" in requested:
        tasks.append(_load_section_safe("recent_plex", _recent_plex_section(db)))
    if "most_requested" in requested:
        tasks.append(_load_section_safe("most_requested", _most_requested_section(db)))

    results = await asyncio.gather(*tasks)
    for name, payload, err in results:
        if err is not None:
            errors[name] = err
        else:
            payloads[name] = payload

    all_items = [
        item for source, payload in payloads.items() if source in external_sections for item in payload.get("items", [])
    ]
    await _annotate(db, all_items)

    result: dict[str, dict] = {}
    for section in requested:
        source = "trending" if section == "hero" else section
        if source in errors:
            result[section] = {"error": errors[source], "items": []}
            continue
        payload = payloads[source]
        result[section] = {"items": payload.get("items", [])[:5]} if section == "hero" else payload

    return {"sections": result}


async def _refresh_sources(region: str) -> list[dict]:
    """Recalcule la sélection sur une session à part : celle de la requête est déjà rendue."""
    async with AsyncSessionLocal() as fresh:
        return await tmdb.discovery_sources(fresh, region)


@router.get("/sources")
async def get_sources(db: AsyncSession = Depends(get_db_async)):
    """Liste des plateformes, réseaux et studios.

    Stale-while-revalidate : la dernière liste connue part tout de suite, le
    recalcul TMDB se fait derrière. Seule la toute première construction attend.
    """
    region = await _discovery_region(db)
    cache_key = f"watchdeck:discover:sources:v2:{region}"
    items: list[dict] = []
    try:
        items = await cache.get_or_refresh(
            cache_key,
            SOURCES_SOFT_TTL_SECONDS,
            SOURCES_HARD_TTL_SECONDS,
            compute_sync=lambda: tmdb.discovery_sources(db, region),
            compute_background=partial(_refresh_sources, region),
        )
    except Exception as exc:
        _guard(exc)
    return {"region": region, "items": items}


# Sections disponibles pour la page d'accueil d'un provider SVOD
PROVIDER_HOME_SECTIONS = (
    "hero",
    "movies",
    "shows",
    "genre_action",
    "genre_scifi",
    "genre_animation",
    "genre_comedy",
    "genre_thriller",
    "genre_horror",
)


@router.get("/source/provider/{source_id}/home")
async def get_provider_home(
    source_id: int,
    sections: str = Query(",".join(PROVIDER_HOME_SECTIONS), min_length=1),
    db: AsyncSession = Depends(get_db_async),
):
    """Retourne les sections de la page d'accueil filtrées sur un provider SVOD.

    Chaque section est filtrée via watch_providers={source_id} pour ne montrer
    que le contenu disponible sur cette plateforme. La disposition est identique
    à l'accueil global mais contextualisée au provider.
    """
    requested = list(dict.fromkeys(part.strip() for part in sections.split(",") if part.strip()))
    invalid = [s for s in requested if s not in PROVIDER_HOME_SECTIONS]
    if not requested or invalid:
        allowed = ", ".join(PROVIDER_HOME_SECTIONS)
        raise HTTPException(422, f"Sections invalides. Valeurs acceptées : {allowed}.")

    region = await _discovery_region(db)

    async def _fetch_provider_section(section: str) -> dict:
        cache_key = f"watchdeck:discover:provider_home:v1:{region}:{source_id}:{section}"
        cached = await cache.get_json(cache_key)
        if cached and isinstance(cached.get("payload"), dict):
            return cached["payload"]

        if section in ("movies", "hero"):
            payload = await tmdb.discover_by_source(db, "provider", source_id, "movie", 1, region)
        elif section == "shows":
            payload = await tmdb.discover_by_source(db, "provider", source_id, "show", 1, region)
        elif section in tmdb.GENRE_RAIL_MAPPING:
            payload = await tmdb.discover_genre_rail_by_provider(db, section, source_id, 1, region)
        else:
            raise ValueError(f"Section provider inconnue: {section}")

        await cache.set_json(cache_key, {"payload": payload}, ttl_seconds=HOME_CACHE_TTL_SECONDS)
        return payload

    payloads: dict[str, dict] = {}
    errors: dict[str, str] = {}

    async def _load_provider_section(section: str):
        payload, err = await run_section_safe(
            _fetch_provider_section(section),
            section_name=section,
            default=None,
            logger=logger,
            log_message="Section Découvrir indisponible: %s",
        )
        return section, payload, err

    # hero réutilise movies
    source_sections = list(dict.fromkeys("movies" if s == "hero" else s for s in requested))
    results = await asyncio.gather(*(_load_provider_section(s) for s in source_sections))
    for section, payload, err in results:
        if err is not None:
            errors[section] = err
        else:
            payloads[section] = payload

    # Annoter tous les items en une seule passe
    all_items = [item for payload in payloads.values() for item in payload.get("items", [])]
    await _annotate(db, all_items)

    result: dict[str, dict] = {}
    for section in requested:
        source = "movies" if section == "hero" else section
        if source in errors:
            result[section] = {"error": errors[source], "items": []}
            continue
        payload = payloads[source]
        result[section] = {"items": payload.get("items", [])[:5]} if section == "hero" else payload

    return {"sections": result}


@router.get("/source/{kind}/{source_id}")
async def get_source_media(
    kind: Literal["provider", "network", "company"],
    source_id: int,
    media_type: Literal["all", "movie", "show"] = "all",
    sort_by: Literal["popularity.desc", "primary_release_date.desc", "vote_average.desc"] = "popularity.desc",
    page: int = Query(1, ge=1, le=500),
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    region = await _discovery_region(db)
    cache_key = f"watchdeck:discover:source:v3:{region}:{kind}:{source_id}:{media_type}:{sort_by}:{page}"
    try:
        cached = await cache.get_json(cache_key)
        if cached and isinstance(cached.get("payload"), dict):
            payload = cached["payload"]
        else:
            payload = await tmdb.discover_by_source(db, kind, source_id, media_type, page, region, sort_by=sort_by)
            await cache.set_json(cache_key, {"payload": payload}, ttl_seconds=HOME_CACHE_TTL_SECONDS)
        return _filter_availability(await _annotate_page(db, payload), availability)
    except Exception as exc:
        _guard(exc)


@router.get("/trending")
async def get_trending(
    media_type: Literal["all", "movie", "show"] = "all",
    window: Literal["day", "week"] = "week",
    page: int = Query(1, ge=1, le=500),
    paginated: bool = False,
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        payload = await _annotate_page(db, await tmdb.trending(db, media_type, window, page))
        return _page_response(_filter_availability(payload, availability), paginated)
    except Exception as e:
        _guard(e)


@router.get("/popular")
async def get_popular(
    media_type: Literal["all", "movie", "show"] = "movie",
    page: int = Query(1, ge=1, le=500),
    paginated: bool = False,
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        payload = await _annotate_page(db, await tmdb.popular(db, media_type, page, await _discovery_region(db)))
        return _page_response(_filter_availability(payload, availability), paginated)
    except Exception as e:
        _guard(e)


@router.get("/coming-soon")
async def get_coming_soon(
    media_type: Literal["all", "movie", "show"] = "movie",
    page: int = Query(1, ge=1, le=500),
    paginated: bool = False,
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        payload = await _annotate_page(
            db,
            await tmdb.coming_soon(db, media_type, page, await _discovery_region(db)),
        )
        return _page_response(_filter_availability(payload, availability), paginated)
    except Exception as e:
        _guard(e)


@router.get("/genres")
async def get_genres(media_type: Literal["all", "movie", "show"] = "movie", db: AsyncSession = Depends(get_db_async)):
    try:
        return await tmdb.genres(db, media_type)
    except Exception as e:
        _guard(e)


@router.get("/discover")
async def get_discover(
    media_type: Literal["all", "movie", "show"] = "movie",
    genre: Optional[int] = None,
    sort_by: Literal["popularity.desc", "vote_average.desc", "primary_release_date.desc"] = "popularity.desc",
    page: int = Query(1, ge=1, le=500),
    paginated: bool = False,
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        payload = await _annotate_page(
            db,
            await tmdb.discover(db, media_type, genre, sort_by, page, await _discovery_region(db)),
        )
        return _page_response(_filter_availability(payload, availability), paginated)
    except Exception as e:
        _guard(e)


@router.get("/search")
async def get_search(
    query: str = Query(..., min_length=1, max_length=200),
    media_type: Literal["all", "movie", "show"] = "all",
    page: int = Query(1, ge=1, le=500),
    paginated: bool = False,
    availability: Literal["available", "requested", "new"] | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        payload = await _annotate_page(db, await tmdb.search(db, query, page, media_type))
        return _page_response(_filter_availability(payload, availability), paginated)
    except Exception as e:
        _guard(e)


@router.get("/detail")
async def get_detail(
    media_type: Literal["movie", "show"],
    tmdb_id: Optional[int] = None,
    tvdb_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db_async),
):
    try:
        if not tmdb_id and tvdb_id:
            resolved_tmdb = await tmdb.find_by_external_id(db, "tvdb_id", tvdb_id)
            if resolved_tmdb:
                tmdb_id = resolved_tmdb
            else:
                raise HTTPException(404, "Identifiant TVDB non trouve sur TMDB.")

        if not tmdb_id:
            raise HTTPException(400, "tmdb_id ou tvdb_id requis.")

        d = await tmdb.detail(db, media_type, tmdb_id)
        # Le navigateur ne doit pas interroger directement le CDN TMDB : le proxy
        # fournit une origine de même site et garde les images en cache local.
        d["poster_url"] = wrap_rail_poster(d.get("poster_url"))
        d["backdrop_url"] = wrap_backdrop_proxy(d.get("backdrop_url"))
        await _annotate(db, [d])
        if d.get("request_id"):
            req = (await db.execute(select(MediaRequest).filter(MediaRequest.id == d["request_id"]))).scalars().first()
            if req:
                users = {
                    u.plex_user_id: (u.custom_name or u.display_name or u.plex_user_id)
                    for u in (await db.execute(select(PlexUser))).scalars().all()
                }
                serialized = serialize_media_request(req, users)
                d["requesters"] = serialized["requesters"]
                d["requester_ids"] = serialized["requester_ids"]
                d["episodes_available_count"] = serialized["episodes_available_count"]
                d["episodes_aired_count"] = serialized["episodes_aired_count"]
                d["episodes_total_count"] = serialized["episodes_total_count"]
                if req.media_type == "show":
                    season_rows = (
                        (
                            await db.execute(
                                select(RequestSeasonStatus)
                                .filter(RequestSeasonStatus.request_id == req.id)
                                .order_by(RequestSeasonStatus.season_number)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    d["seasons"] = [
                        {
                            "season_number": row.season_number,
                            "episodes_available_count": row.episodes_available_count,
                            "episodes_total_count": row.episodes_total_count,
                            "status": row.status,
                        }
                        for row in season_rows
                    ]
        d["recommendations"] = await _annotate_rail(db, d.get("recommendations", []))
        d["similar"] = await _annotate_rail(db, d.get("similar", []))
        if d.get("saga"):
            d["saga"]["items"] = await _annotate_rail(db, d["saga"].get("items", []))
        return d
    except Exception as e:
        _guard(e)


@router.get("/person/{person_id}")
async def get_person(person_id: int, db: AsyncSession = Depends(get_db_async)):
    try:
        payload = await tmdb.person_detail(db, person_id)
        payload["credits"] = await _annotate(db, payload.get("credits", []))
        return payload
    except Exception as e:
        _guard(e)
