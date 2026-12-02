"""Recherche de releases VF (MULTI/VFF/TRUEFRENCH...) pour upgrader un média encore VO
ou partiellement VF, via la recherche interactive Sonarr/Radarr.

Distinct du scan VF (`vff_scanner.py`, qui lit ce que Plex a déjà) : ce module interroge
les indexeurs pour proposer un candidat d'UPGRADE, jamais grabbé automatiquement --
l'utilisateur valide manuellement depuis la fiche média (voir routers/vf_upgrades_api.py).

Granularité adaptative, pour rester dans le même ordre de grandeur de coût que le scan VF
(voir les correctifs de performance de la même session) :
- saison entièrement VO -> une seule recherche de season pack ;
- saison mixte (déjà partiellement VF) -> recherche uniquement les épisodes encore VO de
  CETTE saison, jamais toute la saison ;
- film -> une recherche.

La recherche interactive Sonarr/Radarr interroge les indexeurs en direct (plusieurs
secondes par appel, contrairement aux lectures de catalogue) : contrairement au scan VF,
elle n'est PAS parallélisable à haute concurrence sans risquer de saturer les indexeurs.
Concurrence modeste (voir `_SEARCH_CONCURRENCY`) et plafond par passage
(`_MAX_SEARCHES_PER_RUN`) pour qu'un cycle reste borné en durée -- le reste attend le
prochain cycle (cooldown, voir `_COOLDOWN`).
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import zip_longest
from typing import Any, Optional

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from ..cache import cache
from ..database import AsyncSessionLocal
from ..models import (
    ArrInstance,
    LibraryItem,
    MediaRequest,
    Settings,
    VfEpisodeStatus,
    VfUpgradeIgnoredSeries,
    VfUpgradeScanRun,
    VfUpgradeScanRunItem,
    VfUpgradeSuggestion,
)
from ..utils import now_utc, now_utc_naive
from . import radarr, sonarr
from .release_matching import (
    french_release_evidence,
    release_identity_mismatch,
    release_is_french,
    release_is_subtitle_only,
    release_matches_target,
)
from .vf_technical_guard import annotate, current_file_profile

logger = logging.getLogger(__name__)

vf_upgrade_scan_state: dict[str, Any] = {
    "status": "idle",
    "started_at": None,
    "finished_at": None,
    "items_scanned": 0,
    "items_errored": 0,
    "total_items": 0,
    "suggestions_found": 0,
    "error": None,
}
_CURRENT_FILES_CACHE_TTL = 60
_current_files_cache: dict[tuple, tuple[float, list[dict]]] = {}
_current_files_inflight: dict[tuple, asyncio.Task] = {}


def _setting(settings: Settings | None, name: str, default):
    value = getattr(settings, name, None) if settings is not None else None
    return default if value is None else value


def _order_tasks(tasks: list["_SearchTask"], settings: Settings | None) -> list["_SearchTask"]:
    """Applique la priorite configuree (mixed/vo/vf), puis a categorie egale, le
    `priority_tier` de chaque tache : les season packs de series terminees passent
    devant leur propre fallback episodique (meilleure couverture pour un cout de
    recherche identique -- voir _sonarr_season_tasks et _build_show_tasks)."""
    priority = [
        value.strip().lower()
        for value in _setting(settings, "vf_upgrade_priority", "mixed,vo,vf").split(",")
        if value.strip().lower() in {"mixed", "vo", "vf"}
    ]
    priority.extend(value for value in ("mixed", "vo", "vf") if value not in priority)
    priority_rank = {value: index for index, value in enumerate(priority)}
    return sorted(tasks, key=lambda task: (priority_rank.get(task.target_kind, len(priority_rank)), task.priority_tier))


@dataclass
class _SearchTask:
    source_type: str
    source_id: int
    scope: str  # "movie" | "season" | "episode"
    arr_type: str
    inst: ArrInstance
    arr_id: Optional[int] = None  # movie_id, series_id
    episode_id: Optional[int] = None  # Sonarr episode id (numeric), scope "episode"
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    title: str = ""
    target_kind: str = "vo"  # "mixed" | "vo" | "vf"
    current_release_titles: list[str] = field(default_factory=list)
    # Rang secondaire au sein d'une meme categorie target_kind (plus petit = prioritaire).
    # 1 = season pack d'une serie terminee (meilleure couverture par recherche) ;
    # 2 = fallback episodique recent d'une serie en cours de diffusion ;
    # 3 = tout le reste (season pack "continuing", fallback de secours "ended").
    priority_tier: int = 3


class ReleaseResults(list):
    """Liste compatible avec les appelants existants, enrichie du volume indexeur brut."""

    def __init__(self, values=(), *, raw_count: int = 0):
        super().__init__(values)
        self.raw_count = raw_count


def _file_release_title(item: dict) -> str | None:
    title = (item.get("sceneName") or item.get("releaseTitle") or "").strip()
    if title:
        return title
    path = (item.get("relativePath") or item.get("path") or "").strip()
    if not path:
        return None
    filename = re.split(r"[/\\]", path)[-1]
    return re.sub(r"\.[a-z0-9]{2,5}$", "", filename, flags=re.IGNORECASE)


async def _current_files_in_scope(task: _SearchTask) -> list[dict]:
    """Enregistrements *arr des fichiers en place dans la portee de la tache.

    Une seule lecture par media (cache + deduplication des appels concurrents) alimente
    a la fois les titres affiches et le comparatif technique (voir vf_technical_guard) :
    le profil du fichier en place se lit dans ces memes enregistrements, il n'y a donc
    aucun appel supplementaire a faire pour l'obtenir.
    """
    try:
        cache_key = (task.arr_type, task.inst.id, task.arr_id)
        cached = _current_files_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < _CURRENT_FILES_CACHE_TTL:
            files = cached[1]
        else:
            query = _current_files_inflight.get(cache_key)
            if query is None:
                call = (
                    radarr.get_movie_files(task.inst.url, task.inst.api_key, task.arr_id)
                    if task.arr_type == "radarr"
                    else sonarr.get_episode_files(task.inst.url, task.inst.api_key, task.arr_id)
                )
                query = asyncio.create_task(call)
                _current_files_inflight[cache_key] = query
            try:
                files = await query
                _current_files_cache[cache_key] = (time.monotonic(), files)
            finally:
                if _current_files_inflight.get(cache_key) is query:
                    _current_files_inflight.pop(cache_key, None)
        if task.arr_type == "sonarr":
            if task.scope == "episode":
                files = [item for item in files if task.episode_id in (item.get("episodeIds") or [])]
            elif task.scope == "season":
                files = [item for item in files if item.get("seasonNumber") == task.season_number]
        return list(files)
    except Exception as exc:
        logger.warning("VF upgrade : fichiers actuels indisponibles pour '%s': %s", task.title, exc)
        return []


def _current_release_titles_from(files: list[dict]) -> list[str]:
    return list(dict.fromkeys(title for item in files if (title := _file_release_title(item))))


async def _resolve_instance_for(db: AsyncSession, obj, arr_type: str, instances=None) -> Optional[ArrInstance]:
    """Instance *arr pour `obj` (MediaRequest ou LibraryItem) -- requête DB seule, aucun
    appel réseau (même séparation que `vff_scanner._resolve_sonarr_instance_for`, pour
    pouvoir résoudre toutes les instances séquentiellement puis paralléliser les
    recherches elles-mêmes sans partager l'AsyncSession entre coroutines)."""
    arr_instance_id = getattr(obj, "arr_instance_id", None)
    if instances is not None:
        candidates = [i for i in instances if i.arr_type == arr_type and i.enabled]
        return next((i for i in candidates if i.id == arr_instance_id), None) or next(
            (i for i in candidates if i.is_default), None
        )

    inst = None
    if arr_instance_id:
        inst = (
            (
                await db.execute(
                    select(ArrInstance).filter(
                        ArrInstance.id == arr_instance_id, ArrInstance.arr_type == arr_type, ArrInstance.enabled
                    )
                )
            )
            .scalars()
            .first()
        )
    if not inst:
        inst = (
            (
                await db.execute(
                    select(ArrInstance).filter(
                        ArrInstance.arr_type == arr_type, ArrInstance.enabled, ArrInstance.is_default
                    )
                )
            )
            .scalars()
            .first()
        )
    return inst


async def _recent_scan_keys(db: AsyncSession, settings: Settings | None = None) -> set[tuple]:
    """{(source_type, source_id, scope, season_number, episode_number)} déjà scannés dans
    la fenêtre de cooldown -- une seule requête plutôt qu'une par candidat."""
    now = now_utc_naive()
    regular_cutoff = now - timedelta(hours=max(1, _setting(settings, "vf_upgrade_cooldown_hours", 24)))
    retry_cutoff = now - timedelta(hours=max(1, _setting(settings, "vf_upgrade_retry_hours", 6)))
    rows = (
        await db.execute(
            select(
                VfUpgradeSuggestion.source_type,
                VfUpgradeSuggestion.source_id,
                VfUpgradeSuggestion.scope,
                VfUpgradeSuggestion.season_number,
                VfUpgradeSuggestion.episode_number,
                VfUpgradeSuggestion.status,
                VfUpgradeSuggestion.scanned_at,
            ).filter(VfUpgradeSuggestion.scanned_at.isnot(None))
        )
    ).all()
    return {
        tuple(row[:5]) for row in rows if row.scanned_at > (retry_cutoff if row.status == "failed" else regular_cutoff)
    }


async def _skip_statuses(db: AsyncSession, settings: Settings | None = None) -> set[tuple]:
    """{(source_type, source_id, scope, season_number, episode_number)} à ne jamais
    re-scanner en tâche de fond : déjà grabbée, ou explicitement ignorée par
    l'utilisateur -- seul le bouton "Chercher" (force=True) passe outre."""
    rows = (
        await db.execute(
            select(
                VfUpgradeSuggestion.source_type,
                VfUpgradeSuggestion.source_id,
                VfUpgradeSuggestion.scope,
                VfUpgradeSuggestion.season_number,
                VfUpgradeSuggestion.episode_number,
            ).filter(
                VfUpgradeSuggestion.status.in_(
                    (
                        "grabbed",
                        "accepted",
                        "downloading",
                        "importing",
                        "awaiting_verification",
                        "verified",
                        "dismissed",
                    )
                )
            )
        )
    ).all()
    skipped = {tuple(r) for r in rows}
    max_retries = max(0, _setting(settings, "vf_upgrade_max_retries", 3))
    exhausted = (
        await db.execute(
            select(
                VfUpgradeSuggestion.source_type,
                VfUpgradeSuggestion.source_id,
                VfUpgradeSuggestion.scope,
                VfUpgradeSuggestion.season_number,
                VfUpgradeSuggestion.episode_number,
            ).filter(
                VfUpgradeSuggestion.status == "failed",
                VfUpgradeSuggestion.retry_count >= max_retries,
            )
        )
    ).all()
    return skipped | {tuple(r) for r in exhausted}


async def _load_ignored(db: AsyncSession) -> set[tuple[str, int]]:
    """{(source_type, source_id)} explicitement ignores par l'utilisateur (voir
    VfUpgradeIgnoredSeries) : exclus avant meme la construction des taches, contrairement
    a `_skip_statuses` qui n'agit qu'au niveau d'une cible exacte deja scannee."""
    rows = (await db.execute(select(VfUpgradeIgnoredSeries.source_type, VfUpgradeIgnoredSeries.source_id))).all()
    return {(r.source_type, r.source_id) for r in rows}


async def _build_movie_tasks(
    db: AsyncSession,
    force: bool,
    skip: set,
    recent: set,
    settings: Settings | None = None,
    only: set[tuple[str, int]] | None = None,
    ignored: set[tuple[str, int]] | None = None,
) -> list[_SearchTask]:
    instances = (await db.execute(select(ArrInstance).where(ArrInstance.enabled))).scalars().all()
    tasks: list[_SearchTask] = []
    for model in (MediaRequest, LibraryItem):
        rows = (
            (await db.execute(select(model).filter(model.media_type == "movie", model.arr_id.isnot(None))))
            .scalars()
            .all()
        )
        source_type = "request" if model is MediaRequest else "library_item"
        if only is not None:
            rows = [r for r in rows if (source_type, r.id) in only]
        if ignored:
            rows = [r for r in rows if (source_type, r.id) not in ignored]
        for row in rows:
            # Une demande deja liee a un LibraryItem (voir _link_request_to_library_item,
            # vff_scanner.py) fait doublon avec lui : meme film, meme arr_id, mais un titre
            # fige au moment de la demande (jamais resynchronise si l'utilisateur renomme le
            # fichier dans Plex ensuite) et un has_vf qui peut diverger. Sans ce filtre, les
            # deux lignes produisent chacune leur propre suggestion pour le meme film.
            if model is MediaRequest and getattr(row, "library_item_id", None) is not None:
                continue
            if row.has_vf is True and not _setting(settings, "vf_upgrade_include_vf", False):
                continue
            if row.has_vf is True and _setting(settings, "vf_upgrade_protect_existing_vf", True):
                continue
            if row.has_vf is not True and not _setting(settings, "vf_upgrade_include_vo", True):
                continue
            # arr_id d'une demande Seer est l'ID interne Seer, pas celui de Radarr --
            # meme choix que _trigger_vf_search (vff_scanner.py), qui exclut ces demandes
            # plutot que de risquer une recherche sur le mauvais film.
            if getattr(row, "source", None) == "seer":
                continue
            key = (source_type, row.id, "movie", None, None)
            if not force and (key in skip or key in recent):
                continue
            inst = await _resolve_instance_for(db, row, "radarr", instances)
            if not inst:
                continue
            tasks.append(
                _SearchTask(
                    source_type=source_type,
                    source_id=row.id,
                    scope="movie",
                    arr_type="radarr",
                    inst=inst,
                    arr_id=row.arr_id,
                    title=row.title,
                    target_kind="vf" if row.has_vf is True else "vo",
                )
            )
    return tasks


async def _season_vf_status(db: AsyncSession, source_type: str, source_id: int) -> dict[int, dict[int, bool]]:
    """{season_number: {episode_number: has_vf}} d'une série, épisodes connus de
    Sonarr/TheTVDB uniquement (voir VfEpisodeStatus.is_known_episode -- un épisode
    fantôme Plex n'a pas de release Sonarr à chercher)."""
    rows = (
        (
            await db.execute(
                select(VfEpisodeStatus).filter(
                    VfEpisodeStatus.source_type == source_type,
                    VfEpisodeStatus.source_id == source_id,
                    VfEpisodeStatus.is_known_episode.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    out: dict[int, dict[int, bool]] = {}
    for r in rows:
        out.setdefault(r.season_number, {})[r.episode_number] = bool(r.has_vf)
    return out


def classify_vf_target(
    media,
    scope: str,
    season_number: int | None = None,
    episode_number: int | None = None,
    seasons: dict[int, dict[int, bool]] | None = None,
) -> str:
    """Classe une cible avec les donnees du dernier scan audio Plex.

    Une recherche manuelle reste toujours autorisee. Cette classification determine
    seulement si son resultat represente une vraie amelioration VF a conserver dans le
    dashboard.
    """
    if scope == "movie":
        return "vf" if media.has_vf is True else "vo"
    episodes = (seasons or {}).get(season_number or -1, {})
    if scope == "episode":
        if episode_number not in episodes:
            return "unknown"
        return "vf" if episodes[episode_number] else "vo"
    if not episodes:
        return "unknown"
    values = list(episodes.values())
    if all(values):
        return "vf"
    if any(values):
        return "mixed"
    return "vo"


def _series_is_ended(series_data: dict) -> bool:
    status = (series_data.get("status") or "").lower()
    return status == "ended" or bool(series_data.get("ended"))


async def _series_meta(inst: ArrInstance, arr_id: int, series_cache: dict, series_data: dict | None = None) -> dict:
    """Statut "ended" + stats par saison + episodes bruts d'une serie Sonarr, mis en
    cache pour la duree du scan (evite les appels lookup_series/get_episodes redondants
    quand une meme serie est traversee plusieurs fois -- season pack, fallback
    episodique, saison mixte terminee, etc.)."""
    key = (inst.id, arr_id)
    meta = series_cache.get(key)
    if meta is None:
        if series_data is None:
            try:
                series_data = await sonarr.lookup_series(inst.url, inst.api_key, arr_id=arr_id)
            except Exception as exc:
                logger.debug("VF upgrade : statut Sonarr indisponible pour arr_id=%s : %s", arr_id, exc)
                series_data = None
        seasons_by_number = {}
        if series_data:
            stats = sonarr.aggregate_monitored_episode_stats(series_data)
            seasons_by_number = {s["season_number"]: s for s in stats.get("seasons", [])}
        meta = {
            "ended": _series_is_ended(series_data) if series_data else False,
            "seasons": seasons_by_number,
            "episodes": None,
        }
        series_cache[key] = meta
    return meta


async def _season_finished_airing(inst: ArrInstance, arr_id: int, season_number: int, series_cache: dict) -> bool:
    """True si la serie est terminee, ou si CETTE saison n'a plus d'episode a venir
    (episode_count == total_episode_count cote Sonarr) -- une saison ancienne d'une
    serie encore en cours (ex. saison 3 sur 5) compte comme terminee elle aussi."""
    meta = await _series_meta(inst, arr_id, series_cache)
    if meta["ended"]:
        return True
    season_stats = meta["seasons"].get(season_number)
    if not season_stats:
        return False
    total = season_stats.get("total_episode_count") or 0
    return total > 0 and season_stats.get("episode_count") == total


def _mixed_priority_tiers(settings: Settings | None) -> tuple[int, int]:
    """(tier_ended, tier_continuing) pour le season pack "ended" et le fallback
    episodique "continuing" (voir _sonarr_season_tasks / _build_show_tasks). Par
    defaut l'efficacite prime (season pack termine = tier 1, couverture maximale pour
    une seule recherche) ; vf_upgrade_prioritize_continuing inverse pour privilegier la
    fraicheur (episodes recents d'une serie en cours = tier 1)."""
    if _setting(settings, "vf_upgrade_prioritize_continuing", False):
        return 2, 1
    return 1, 2


async def _series_episodes(inst: ArrInstance, arr_id: int, series_cache: dict) -> list[dict]:
    meta = await _series_meta(inst, arr_id, series_cache)
    if meta["episodes"] is None:
        try:
            meta["episodes"] = await sonarr.get_episodes(inst.url, inst.api_key, arr_id)
        except Exception as exc:
            logger.debug("VF upgrade : episodes Sonarr indisponibles pour arr_id=%s : %s", arr_id, exc)
            meta["episodes"] = []
    return meta["episodes"]


def _recent_episodes(episodes: list[dict], max_age_days: int, limit: int) -> list[dict]:
    """Episodes avec fichier, diffuses dans les `max_age_days` derniers jours, les plus
    recents d'abord, plafonnes a `limit` -- fenetre pertinente pour une serie en cours de
    diffusion (un season pack MULTI n'existe generalement pas avant la fin de saison)."""
    now = now_utc()
    dated: list[tuple[datetime, dict]] = []
    for ep in episodes:
        if not ep.get("hasFile") or not ep.get("episodeNumber") or not ep.get("id"):
            continue
        air = ep.get("airDateUtc")
        if not air:
            continue
        try:
            air_dt = datetime.fromisoformat(air.replace("Z", "+00:00"))
        except ValueError:
            continue
        if (now - air_dt).days > max_age_days:
            continue
        dated.append((air_dt, ep))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    return [ep for _, ep in dated[:limit]]


def _last_episodes(episodes: list[dict], limit: int) -> list[dict]:
    """Filet de securite fallback pour une serie terminee : les derniers episodes par
    numero, plafonnes a `limit` (le season pack reste la recherche principale)."""
    candidates = [ep for ep in episodes if ep.get("hasFile") and ep.get("episodeNumber") and ep.get("id")]
    candidates.sort(key=lambda ep: ep.get("episodeNumber") or 0, reverse=True)
    return candidates[:limit]


async def _sonarr_season_tasks(
    row,
    inst: ArrInstance,
    source_type: str,
    force: bool,
    skip: set,
    recent: set,
    settings: Settings | None = None,
    series_cache: dict | None = None,
) -> list[_SearchTask]:
    """Crée des tâches de recherche à partir de la structure Sonarr quand aucun statut Plex
    n'est disponible (série jamais scannée). Une tâche season-pack par saison avec fichiers ;
    si `vf_upgrade_episodic_fallback` est activé, ajoute aussi des tâches par épisode pour
    couvrir les releases MULTI épisodiques sans season pack indexé.

    Le fallback est adapte au statut de diffusion (voir _series_meta) : une serie terminee
    n'a besoin que d'un filet de securite (derniers episodes), le season pack couvrant deja
    l'essentiel ; une serie en cours de diffusion, ou un season pack MULTI existe rarement,
    privilegie les episodes recemment diffuses."""
    tasks: list[_SearchTask] = []
    series_cache = series_cache if series_cache is not None else {}
    try:
        series_data = await sonarr.lookup_series(inst.url, inst.api_key, arr_id=row.arr_id)
        if not series_data:
            return tasks
        stats = sonarr.aggregate_monitored_episode_stats(series_data)
        seasons_with_files = [
            s for s in stats.get("seasons", []) if s.get("season_number") and s.get("episode_file_count", 0) > 0
        ]
    except Exception as exc:
        logger.debug("VF upgrade : impossible de lire les saisons Sonarr pour '%s' : %s", row.title, exc)
        return tasks

    meta = await _series_meta(inst, row.arr_id, series_cache, series_data=series_data)
    ended = meta["ended"]
    tier_ended, tier_continuing = _mixed_priority_tiers(settings)
    episodic_fallback = _setting(settings, "vf_upgrade_episodic_fallback", True)
    fallback_limit = max(0, _setting(settings, "vf_upgrade_episodic_fallback_limit", 5))
    fallback_days = max(1, _setting(settings, "vf_upgrade_episodic_fallback_days", 30))

    # Un seul appel Sonarr pour tous les épisodes de la série (peu importe le nombre de saisons).
    all_episodes: list[dict] = []
    if episodic_fallback and seasons_with_files and fallback_limit > 0:
        all_episodes = await _series_episodes(inst, row.arr_id, series_cache)

    for season_info in seasons_with_files:
        sn = season_info["season_number"]
        key_pack = (source_type, row.id, "season", sn, None)
        if force or (key_pack not in skip and key_pack not in recent):
            tasks.append(
                _SearchTask(
                    source_type=source_type,
                    source_id=row.id,
                    scope="season",
                    arr_type="sonarr",
                    inst=inst,
                    arr_id=row.arr_id,
                    season_number=sn,
                    title=f"{row.title} - Saison {sn}",
                    target_kind="vo",
                    priority_tier=tier_ended if ended else 3,
                )
            )

        if not episodic_fallback or fallback_limit <= 0:
            continue
        season_eps = [ep for ep in all_episodes if ep.get("seasonNumber") == sn]
        chosen = (
            _recent_episodes(season_eps, fallback_days, fallback_limit)
            if not ended
            else _last_episodes(season_eps, fallback_limit)
        )
        for ep in chosen:
            ep_num = ep["episodeNumber"]
            ep_id = ep["id"]
            key_ep = (source_type, row.id, "episode", sn, ep_num)
            if force or (key_ep not in skip and key_ep not in recent):
                tasks.append(
                    _SearchTask(
                        source_type=source_type,
                        source_id=row.id,
                        scope="episode",
                        arr_type="sonarr",
                        inst=inst,
                        arr_id=row.arr_id,
                        episode_id=ep_id,
                        season_number=sn,
                        episode_number=ep_num,
                        title=f"{row.title} - S{sn:02d}E{ep_num:02d}",
                        target_kind="vo",
                        priority_tier=tier_continuing if not ended else 3,
                    )
                )
    return tasks


async def _build_show_tasks(
    db: AsyncSession,
    force: bool,
    skip: set,
    recent: set,
    settings: Settings | None = None,
    series_cache: dict | None = None,
    only: set[tuple[str, int]] | None = None,
    ignored: set[tuple[str, int]] | None = None,
) -> list[_SearchTask]:
    instances = (await db.execute(select(ArrInstance).where(ArrInstance.enabled))).scalars().all()
    tasks: list[_SearchTask] = []
    series_cache = series_cache if series_cache is not None else {}
    for model in (MediaRequest, LibraryItem):
        rows = (
            (await db.execute(select(model).filter(model.media_type == "show", model.arr_id.isnot(None))))
            .scalars()
            .all()
        )
        source_type = "request" if model is MediaRequest else "library_item"
        if only is not None:
            rows = [r for r in rows if (source_type, r.id) in only]
        if ignored:
            rows = [r for r in rows if (source_type, r.id) not in ignored]
        seasons_by_id: dict[int, dict[int, dict[int, bool]]] = {}
        identifiers = [row.id for row in rows]
        for offset in range(0, len(identifiers), 1000):
            statuses = (
                (
                    await db.execute(
                        select(VfEpisodeStatus).where(
                            VfEpisodeStatus.source_type == source_type,
                            VfEpisodeStatus.source_id.in_(identifiers[offset : offset + 1000]),
                            VfEpisodeStatus.is_known_episode.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for status in statuses:
                seasons_by_id.setdefault(status.source_id, {}).setdefault(status.season_number, {})[
                    status.episode_number
                ] = bool(status.has_vf)
        for row in rows:
            # Voir le meme garde-fou dans _build_movie_tasks : une demande deja liee a un
            # LibraryItem fait doublon avec lui.
            if model is MediaRequest and getattr(row, "library_item_id", None) is not None:
                continue
            if getattr(row, "source", None) == "seer":
                continue
            # Instance resolue en premier : necessaire aussi pour le fallback Sonarr (#Fix1).
            inst = await _resolve_instance_for(db, row, "sonarr", instances)
            if not inst:
                continue
            seasons = seasons_by_id.get(row.id, {})
            if not seasons:
                # Fix #1 : aucun statut Plex (serie jamais scannee ou fichiers recemment
                # importes). On interroge directement Sonarr pour decouvrir les saisons
                # disponibles et creer des taches season-pack + episode fallback.
                tasks.extend(
                    await _sonarr_season_tasks(row, inst, source_type, force, skip, recent, settings, series_cache)
                )
                continue
            # Statut de diffusion mis en cache pour la duree du scan (voir _series_meta) --
            # determine si le fallback episodique d'une saison VO privilegie les episodes
            # recents (serie en cours) ou sert de simple filet de securite (serie terminee).
            series_ended = (await _series_meta(inst, row.arr_id, series_cache))["ended"]
            tier_ended, tier_continuing = _mixed_priority_tiers(settings)
            episode_ids_needed: dict[int, list[int]] = {}
            vo_fallback_needed: dict[int, list[int]] = {}
            for sn, eps in seasons.items():
                if not eps:
                    continue
                if all(eps.values()):
                    if not _setting(settings, "vf_upgrade_include_vf", False):
                        continue
                    if _setting(settings, "vf_upgrade_protect_existing_vf", True):
                        continue
                    key = (source_type, row.id, "season", sn, None)
                    if force or (key not in skip and key not in recent):
                        tasks.append(
                            _SearchTask(
                                source_type=source_type,
                                source_id=row.id,
                                scope="season",
                                arr_type="sonarr",
                                inst=inst,
                                arr_id=row.arr_id,
                                season_number=sn,
                                title=f"{row.title} - Saison {sn}",
                                target_kind="vf",
                            )
                        )
                    continue
                if not any(eps.values()):
                    if not _setting(settings, "vf_upgrade_include_vo", True):
                        continue
                    # Saison entierement VO : season pack en priorite -- couverture maximale
                    # pour une seule recherche, surtout rentable pour une serie terminee
                    # (voir priority_tier, applique par _order_tasks).
                    key = (source_type, row.id, "season", sn, None)
                    if force or (key not in skip and key not in recent):
                        tasks.append(
                            _SearchTask(
                                source_type=source_type,
                                source_id=row.id,
                                scope="season",
                                arr_type="sonarr",
                                inst=inst,
                                arr_id=row.arr_id,
                                season_number=sn,
                                title=f"{row.title} - Saison {sn}",
                                priority_tier=tier_ended if series_ended else 3,
                            )
                        )
                    # Fix #4 : fallback episodique pour capturer les MULTI sans season pack.
                    # Filtre/plafonne plus loin (voir _recent_episodes/_last_episodes) une
                    # fois le detail Sonarr des episodes disponible.
                    if (
                        _setting(settings, "vf_upgrade_episodic_fallback", True)
                        and _setting(settings, "vf_upgrade_episodic_fallback_limit", 5) > 0
                    ):
                        for en, _has_vf in eps.items():
                            key_ep = (source_type, row.id, "episode", sn, en)
                            if not force and (key_ep in skip or key_ep in recent):
                                continue
                            vo_fallback_needed.setdefault(sn, []).append(en)
                    continue
                if not _setting(settings, "vf_upgrade_include_mixed", True):
                    continue
                # Saison mixte (au moins 1 episode deja VF) dont la diffusion est
                # terminee (serie entiere ou juste cette saison) : un season pack
                # couvre en une recherche les episodes VO restants, plutot que de les
                # chercher un par un -- rentable uniquement une fois la saison figee
                # (sinon un pack MULTI complet n'existe generalement pas encore).
                season_finished = await _season_finished_airing(inst, row.arr_id, sn, series_cache)
                mixed_wants_season = (
                    _setting(settings, "vf_upgrade_mixed_mode", "episodes") == "season" or season_finished
                )
                if mixed_wants_season and not _setting(settings, "vf_upgrade_protect_existing_vf", True):
                    key = (source_type, row.id, "season", sn, None)
                    if force or (key not in skip and key not in recent):
                        tasks.append(
                            _SearchTask(
                                source_type=source_type,
                                source_id=row.id,
                                scope="season",
                                arr_type="sonarr",
                                inst=inst,
                                arr_id=row.arr_id,
                                season_number=sn,
                                title=f"{row.title} - Saison {sn}",
                                target_kind="mixed",
                            )
                        )
                    continue
                # Saison mixte : seulement les episodes encore VO de CETTE saison.
                missing = [en for en, has_vf in eps.items() if not has_vf]
                pending_keys = [
                    en
                    for en in missing
                    if force
                    or (
                        (source_type, row.id, "episode", sn, en) not in skip
                        and (source_type, row.id, "episode", sn, en) not in recent
                    )
                ]
                if pending_keys:
                    episode_ids_needed.setdefault(sn, []).extend(pending_keys)

            if episode_ids_needed or vo_fallback_needed:
                try:
                    episodes = await _series_episodes(inst, row.arr_id, series_cache)
                except Exception as e:
                    logger.warning(f"VF upgrade : episodes Sonarr indisponibles pour '{row.title}': {e}")
                    episodes = []
                by_season_ep = {
                    (ep.get("seasonNumber"), ep.get("episodeNumber")): ep.get("id")
                    for ep in episodes
                    if ep.get("id") is not None
                }
                for sn, ens in episode_ids_needed.items():
                    for en in ens:
                        episode_id = by_season_ep.get((sn, en))
                        if not episode_id:
                            continue
                        tasks.append(
                            _SearchTask(
                                source_type=source_type,
                                source_id=row.id,
                                scope="episode",
                                arr_type="sonarr",
                                inst=inst,
                                episode_id=episode_id,
                                season_number=sn,
                                episode_number=en,
                                title=f"{row.title} - S{sn:02d}E{en:02d}",
                                target_kind="mixed",
                                priority_tier=0,
                            )
                        )
                # Fallback VO plafonne/filtre : episodes recents pour une serie en cours de
                # diffusion, derniers episodes en filet de securite pour une serie terminee
                # (voir _recent_episodes/_last_episodes -- meme logique que _sonarr_season_tasks).
                fallback_limit = max(0, _setting(settings, "vf_upgrade_episodic_fallback_limit", 5))
                fallback_days = max(1, _setting(settings, "vf_upgrade_episodic_fallback_days", 30))
                for sn, ens in vo_fallback_needed.items():
                    season_eps = [
                        ep for ep in episodes if ep.get("seasonNumber") == sn and ep.get("episodeNumber") in ens
                    ]
                    chosen = (
                        _recent_episodes(season_eps, fallback_days, fallback_limit)
                        if not series_ended
                        else _last_episodes(season_eps, fallback_limit)
                    )
                    for ep in chosen:
                        tasks.append(
                            _SearchTask(
                                source_type=source_type,
                                source_id=row.id,
                                scope="episode",
                                arr_type="sonarr",
                                inst=inst,
                                episode_id=ep["id"],
                                season_number=sn,
                                episode_number=ep["episodeNumber"],
                                title=f"{row.title} - S{sn:02d}E{ep['episodeNumber']:02d}",
                                target_kind="vo",
                                priority_tier=tier_continuing if not series_ended else 3,
                            )
                        )
    return tasks


async def _search_task(
    task: _SearchTask, settings: Settings | None = None, *, filter_technical: bool = True
) -> list[dict]:
    """Recherche interactive pour une cible, filtrée et notée.

    `filter_technical` : un scan de fond n'a aucune raison de retenir une release qui
    degraderait la qualite -- ce ne serait pas une amelioration. Une recherche manuelle
    sur une fiche media, elle, doit toujours montrer ce que les indexeurs ont (voir
    `scan_single_target`) : la release y reste visible, marquee `vf_technical_blocked`,
    et c'est le grab qui refuse de la prendre sans confirmation explicite.
    """
    if task.arr_type == "radarr":
        release_call = radarr.get_releases(task.inst.url, task.inst.api_key, task.arr_id)
    elif task.scope == "episode":
        release_call = sonarr.get_releases(task.inst.url, task.inst.api_key, episode_id=task.episode_id)
    else:
        release_call = sonarr.get_releases(
            task.inst.url, task.inst.api_key, series_id=task.arr_id, season_number=task.season_number
        )
    releases, current_files = await asyncio.gather(release_call, _current_files_in_scope(task))
    task.current_release_titles = _current_release_titles_from(current_files)
    # Profil du fichier en place, pour refuser un gain de langue paye par une
    # regression technique (voir vf_technical_guard et les quatre reglages
    # vf_upgrade_protect_* / vf_upgrade_allow_technical_downgrade).
    current_profile = current_file_profile(current_files)
    matched = []
    markers = [
        value.strip().lower()
        for value in _setting(settings, "vf_upgrade_markers", "truefrench,vff,multi,vfi,vfq").split(",")
        if value.strip()
    ]
    preferences = [
        value.strip().lower()
        for value in _setting(settings, "vf_upgrade_preference", "truefrench,vff,multi,vfi,vfq").split(",")
        if value.strip()
    ]
    # Fix #2 : word-boundary pour éviter les faux positifs ("multimedia", "multiple", etc.)
    _marker_re = (
        re.compile(r"\b(?:" + "|".join(re.escape(m) for m in markers) + r")\b", re.IGNORECASE) if markers else None
    )

    # Fix #3 : compteurs de rejet pour le logging debug
    _rej: dict[str, int] = {
        "identity": 0,
        "target": 0,
        "not_fr": 0,
        "subs": 0,
        "marker": 0,
        "vfq": 0,
        "confidence": 0,
        "seed": 0,
        "size": 0,
        "technical": 0,
    }
    accept_vfq = _setting(settings, "vf_upgrade_accept_vfq", False)

    for release in releases:
        rel_title = release.get("title") or ""
        if release_identity_mismatch(release):
            # *arr a lui-meme identifie une mauvaise serie/film (voir
            # release_identity_mismatch) -- l'indexeur a mal matche la requete de
            # recherche, la release ne correspond pas du tout au media cible.
            _rej["identity"] += 1
            continue
        matches_target, _mismatch_reason = release_matches_target(
            rel_title, task.scope, task.season_number, task.episode_number
        )
        if not matches_target:
            _rej["target"] += 1
            continue
        if not release_is_french(release):
            _rej["not_fr"] += 1
            continue
        # VOSTFR / MULTiSUBS : le francais n'y est qu'en sous-titres (voir
        # release_is_subtitle_only), meme si un "MULTI" ou une langue declaree dit le contraire.
        if release_is_subtitle_only(release):
            _rej["subs"] += 1
            continue
        enriched = {**release, **french_release_evidence(release)}
        title = rel_title.lower()
        # Fix #2 : correspondance exacte de mot (pas de sous-chaîne)
        if _marker_re and not _marker_re.search(title) and not release.get("languages"):
            _rej["marker"] += 1
            continue
        # Doublage quebecois : un vrai doublage francais, mais rarement celui qu'attend
        # une bibliotheque francaise -- refuse par defaut plutot que confondu avec une VFF
        # (voir french_release_evidence). Un marqueur VFF/TRUEFRENCH sur la meme release
        # la fait sortir de cette categorie en amont.
        if enriched["vf_kind"] == "vfq" and not accept_vfq:
            _rej["vfq"] += 1
            continue
        if enriched["vf_confidence"] < _setting(settings, "vf_upgrade_min_confidence", 0):
            _rej["confidence"] += 1
            continue
        # Un torrent a 0 seed n'a personne pour l'uploader : *arr le grabberait quand
        # meme (il n'a pas cette notion) mais le telechargement resterait bloque a 0%
        # indefiniment. Ne s'applique pas au usenet, qui n'a pas ce concept.
        if release.get("protocol") == "torrent" and not release.get("seeders"):
            _rej["seed"] += 1
            continue
        size_gb = (release.get("size") or 0) / (1024**3)
        min_size = _setting(settings, "vf_upgrade_min_size_gb", None)
        max_size = _setting(settings, "vf_upgrade_max_size_gb", None)
        if min_size is not None and size_gb < min_size:
            _rej["size"] += 1
            continue
        if max_size is not None and size_gb > max_size:
            _rej["size"] += 1
            continue
        # Comparatif technique toujours attache (l'interface l'affiche meme quand rien
        # ne bloque) ; seul l'ecartement depend des reglages de protection.
        annotate(enriched, current_profile, settings)
        if enriched["vf_technical_blocked"] and filter_technical:
            _rej["technical"] += 1
            logger.info(
                "VF search '%s' : '%s' ecartee -- %s",
                task.title,
                rel_title,
                " ; ".join(enriched["vf_technical_reasons"]),
            )
            continue
        enriched["vf_preference_rank"] = next(
            (index for index, marker in enumerate(preferences) if marker in title), len(preferences)
        )
        matched.append(enriched)

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "VF search '%s' : %d/%d retenus — rejets: identite=%d cible=%d non_fr=%d soustitres=%d marker=%d vfq=%d "
            "conf=%d seed=%d taille=%d technique=%d",
            task.title,
            len(matched),
            len(releases),
            _rej["identity"],
            _rej["target"],
            _rej["not_fr"],
            _rej["subs"],
            _rej["marker"],
            _rej["vfq"],
            _rej["confidence"],
            _rej["seed"],
            _rej["size"],
            _rej["technical"],
        )
    elif not matched and releases:
        logger.info(
            "VF search '%s' : 0/%d retenus (identite=%d, non_fr=%d, soustitres=%d, marker=%d, vfq=%d, cible=%d, seed=%d, "
            "taille=%d, technique=%d)",
            task.title,
            len(releases),
            _rej["identity"],
            _rej["not_fr"],
            _rej["subs"],
            _rej["marker"],
            _rej["vfq"],
            _rej["target"],
            _rej["seed"],
            _rej["size"],
            _rej["technical"],
        )

    # Une release que le profil *arr refuse deja (`rejected`, renvoye par la recherche
    # interactive) reste proposee -- l'utilisateur peut forcer le grab -- mais passe
    # derriere toutes les autres : sans ce rang, le meilleur marqueur VF remontait en
    # tete de liste pour finir sur un 409 au moment du grab.
    matched.sort(
        key=lambda release: (
            1 if release.get("vf_technical_blocked") else 0,
            1 if (release.get("rejected") or release.get("rejections")) else 0,
            release.get("vf_preference_rank", 99),
            -release.get("vf_confidence", 0),
            -release.get("custom_format_score", 0),
        )
    )
    return ReleaseResults(matched, raw_count=len(releases))


_NO_RESULT_CACHE_PREFIX = "watchdeck:vf_upgrade:no_result:"


def _no_result_cache_key(task: "_SearchTask") -> str:
    return (
        f"{_NO_RESULT_CACHE_PREFIX}{task.source_type}:{task.source_id}:{task.scope}:"
        f"{task.season_number}:{task.episode_number}"
    )


async def _no_result_backoff_active(task: "_SearchTask") -> bool:
    """True si cette cible a echoue recemment et son cooldown progressif (voir
    _record_search_outcome) n'est pas encore ecoule.

    Sans ce filtre, une recherche restee bredouille est retentee a chaque passage
    (jusqu'a `vf_upgrade_max_searches_per_run` fois par cycle) pour rien : la plupart
    des cibles sans VF disponible le restent pendant des heures, ce qui gaspille le
    budget de recherches au detriment des cibles qui pourraient, elles, avoir une
    nouvelle release. Le cooldown grandit avec le nombre d'echecs consecutifs plutot
    qu'avec l'age de l'episode : une VF postee quelques heures apres la VO (upload
    tardif d'un indexeur) reste trouvee des le 1er ou 2e cycle, alors qu'une serie au
    doublage regulierement tardif (ex. simulcast) voit ses recherches s'espacer
    naturellement apres plusieurs echecs."""
    cached = await cache.get_json(_no_result_cache_key(task))
    if not cached:
        return False
    checked_at = cached.get("checked_at")
    cooldown_hours = cached.get("cooldown_hours")
    if not checked_at or not cooldown_hours:
        return False
    try:
        checked_dt = datetime.fromisoformat(checked_at)
    except ValueError:
        return False
    return (now_utc() - checked_dt) < timedelta(hours=cooldown_hours)


async def _record_search_outcome(task: "_SearchTask", found: bool, settings: Settings | None) -> None:
    """Met a jour le compteur d'echecs consecutifs de la cible : remis a zero (cle
    supprimee) des qu'une release est trouvee, sinon cooldown double a chaque echec
    (plafonne), voir _no_result_backoff_active."""
    key = _no_result_cache_key(task)
    if found:
        await cache.delete(key)
        return
    cached = await cache.get_json(key)
    misses = (cached.get("misses", 0) if cached else 0) + 1
    base_hours = max(1, _setting(settings, "vf_upgrade_no_result_backoff_base_hours", 6))
    max_hours = max(base_hours, _setting(settings, "vf_upgrade_no_result_backoff_max_hours", 48))
    cooldown_hours = min(base_hours * (2 ** (misses - 1)), max_hours)
    await cache.set_json(
        key,
        {"misses": misses, "checked_at": now_utc().isoformat(), "cooldown_hours": cooldown_hours},
        ttl_seconds=int(cooldown_hours * 3600),
    )


def _backoff_cache_key(
    source_type: str,
    source_id: int,
    scope: str,
    season_number: int | None,
    episode_number: int | None,
) -> str:
    return f"{_NO_RESULT_CACHE_PREFIX}{source_type}:{source_id}:{scope}:{season_number}:{episode_number}"


def _backoff_from_cached(cached: dict[str, Any] | None) -> dict[str, Any] | None:
    if not cached:
        return None
    checked_at = cached.get("checked_at")
    cooldown_hours = cached.get("cooldown_hours")
    misses = cached.get("misses")
    if not checked_at or not cooldown_hours or not misses:
        return None
    try:
        checked_dt = datetime.fromisoformat(checked_at)
    except ValueError:
        return None
    next_check_at = checked_dt + timedelta(hours=cooldown_hours)
    return {
        "checked_at": checked_at,
        "misses": misses,
        "cooldown_hours": cooldown_hours,
        "next_check_at": next_check_at.isoformat(),
        "on_cooldown": now_utc() < next_check_at,
    }


async def get_backoff_snapshots(
    targets: list[tuple[str, int, str, int | None, int | None]],
) -> list[dict[str, Any] | None]:
    """Etat du backoff pour plusieurs cibles, en une lecture Redis (MGET).

    Même résultat que `get_backoff_snapshot` appelée en boucle : None si la cible
    n'a jamais échoué ou vient de trouver une release (clé supprimée).
    """
    if not targets:
        return []
    raws = await cache.get_json_many([_backoff_cache_key(*target) for target in targets])
    return [_backoff_from_cached(raw) for raw in raws]


async def get_backoff_snapshot(
    source_type: str,
    source_id: int,
    scope: str,
    season_number: int | None = None,
    episode_number: int | None = None,
) -> dict[str, Any] | None:
    """Etat du backoff progressif pour UNE cible precise (voir _record_search_outcome),
    pour affichage cote fiche media -- "derniere recherche restee bredouille il y a Xh,
    prochaine tentative dans Yh". None si la cible n'a jamais echoue ou vient de trouver
    une release (cle supprimee)."""
    snapshots = await get_backoff_snapshots([(source_type, source_id, scope, season_number, episode_number)])
    return snapshots[0]


async def _persist_result(
    db: AsyncSession,
    task: _SearchTask,
    releases: list[dict],
    now,
    settings: Settings | None = None,
    *,
    origin: str = "auto",
) -> bool:
    """Upsert (ou supprime si plus rien trouvé) la suggestion pour `task`. Retourne True
    si une suggestion avec des releases existe après l'opération."""
    existing = (
        (
            await db.execute(
                select(VfUpgradeSuggestion).filter(
                    VfUpgradeSuggestion.source_type == task.source_type,
                    VfUpgradeSuggestion.source_id == task.source_id,
                    VfUpgradeSuggestion.scope == task.scope,
                    VfUpgradeSuggestion.season_number == task.season_number,
                    VfUpgradeSuggestion.episode_number == task.episode_number,
                )
            )
        )
        .scalars()
        .first()
    )

    if (
        existing
        and existing.status == "failed"
        and existing.grabbed_release_guid
        and _setting(settings, "vf_upgrade_blacklist_failed", True)
    ):
        releases = [release for release in releases if release.get("guid") != existing.grabbed_release_guid]

    if not releases:
        # Plus rien de VF disponible chez l'indexeur (delisting, etc) : on ne garde pas
        # une suggestion "pending" perimee. Une suggestion deja grabbee/ignoree n'est
        # jamais atteinte ici (filtree en amont par _skip_statuses).
        if existing and existing.status == "pending" and (origin == "auto" or existing.origin != "auto"):
            await db.delete(existing)
        return False

    if existing:
        existing.releases_json = json.dumps(releases)
        existing.current_release_titles_json = json.dumps(task.current_release_titles)
        existing.target_kind = task.target_kind
        # Un scan automatique est la provenance la plus forte. Une recherche manuelle
        # ne doit pas transformer en resultat manuel une suggestion deja automatique.
        if origin == "auto" or existing.origin in (None, "legacy"):
            existing.origin = origin
        existing.scanned_at = now
        existing.updated_at = now
        # Une recherche manuelle explicite rouvre uniquement un ancien resultat
        # ignore/echec; un telechargement actif ou valide reste protege du doublon.
        if existing.status in ("dismissed", "failed"):
            existing.status = "pending"
            existing.failed_at = None
    else:
        db.add(
            VfUpgradeSuggestion(
                source_type=task.source_type,
                source_id=task.source_id,
                scope=task.scope,
                season_number=task.season_number,
                episode_number=task.episode_number,
                releases_json=json.dumps(releases),
                current_release_titles_json=json.dumps(task.current_release_titles),
                origin=origin,
                target_kind=task.target_kind,
                status="pending",
                scanned_at=now,
                updated_at=now,
            )
        )
        # Seule une suggestion reellement nouvelle est annoncee : une opportunite deja
        # connue serait sinon renotifiee a chaque cycle tant qu'elle n'est pas traitee.
        from .vf_upgrade_notifications import notify_vf_upgrade

        try:
            await notify_vf_upgrade(
                db,
                settings,
                "found",
                media_title=task.title,
                media_type="movie" if task.scope == "movie" else "show",
                scope=task.scope,
                season_number=task.season_number,
                episode_number=task.episode_number,
                detail=f"{len(releases)} release(s) VF candidate(s) — meilleure : {releases[0].get('title')}",
            )
        except Exception as exc:
            logger.warning("Notification VF 'trouvee' non expediee pour '%s' : %s", task.title, exc)
    return True


async def scan_vf_upgrades(force: bool = False, only: set[tuple[str, int]] | None = None) -> dict[str, Any]:
    """Scan complet (films + séries) : construit les tâches de recherche adaptatives,
    les exécute avec une concurrence bornée, et persiste les suggestions VF trouvées.

    `force` : ignore le cooldown 24h ET les statuts grabbed/dismissed -- utilisé par le
    bouton "Chercher" d'une fiche média précise (voir routers/vf_upgrades_api.py), jamais
    par le cycle de fond.

    `only` : restreint le scan a des medias precis ({(source_type, source_id)}) -- utilise
    par la selection multiple de l'onglet "Releases & Téléchargements" (voir
    /vf-upgrades/scan-selected), toujours combine a force=True cote appelant.
    """
    vf_upgrade_scan_state.update(
        status="running",
        started_at=now_utc().isoformat(),
        finished_at=None,
        items_scanned=0,
        items_errored=0,
        total_items=0,
        suggestions_found=0,
        error=None,
    )
    db: AsyncSession = AsyncSessionLocal()
    run: VfUpgradeScanRun | None = None
    try:
        settings = (await db.execute(select(Settings))).scalars().first()
        if not settings or not settings.vff_enabled or not _setting(settings, "vf_upgrade_enabled", True):
            vf_upgrade_scan_state["status"] = "idle"
            return {"status": "idle", "reason": "vff_disabled"}

        run = VfUpgradeScanRun(trigger="selection" if only is not None else ("manual" if force else "auto"))
        db.add(run)
        await db.commit()

        retention_cutoff = now_utc_naive() - timedelta(
            days=max(1, _setting(settings, "vf_upgrade_history_retention_days", 90))
        )
        expired = (
            (
                await db.execute(
                    select(VfUpgradeSuggestion).filter(
                        VfUpgradeSuggestion.status.in_(("verified", "failed", "dismissed")),
                        VfUpgradeSuggestion.updated_at < retention_cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in expired:
            await db.delete(row)

        skip = set() if force else await _skip_statuses(db, settings)
        recent = set() if force else await _recent_scan_keys(db, settings)
        # L'ignore explicite bloque meme un scan force (force=True bypasse skip/recent,
        # mais pas le choix delibere de l'utilisateur d'exclure ce media) -- seul un
        # "Reactiver" leve le blocage.
        ignored = await _load_ignored(db)

        movie_tasks = await _build_movie_tasks(db, force, skip, recent, settings, only=only, ignored=ignored)
        # Cache par run : evite de relancer lookup_series/get_episodes pour la meme serie
        # entre la creation du season pack, du fallback episodique et le tri par priorite.
        show_tasks = await _build_show_tasks(
            db, force, skip, recent, settings, series_cache={}, only=only, ignored=ignored
        )
        # Intercalage plutot que concatenation : sans lui, une bibliotheque avec plus de
        # films VO que de series VO monopolise le plafond par passage indefiniment (le
        # cooldown fait juste tourner le MEME sous-ensemble de films en boucle), les
        # series n'etant jamais scannees. Chaque categorie avance a son rythme.
        tasks: list[_SearchTask] = []
        for pair in zip_longest(movie_tasks, show_tasks):
            tasks.extend(t for t in pair if t is not None)

        tasks = _order_tasks(tasks, settings)

        if not force:
            # Filtre les cibles encore en cooldown progressif (voir _no_result_backoff_active)
            # avant de plafonner au budget du passage -- sinon elles occuperaient des places
            # qui reviennent aux cibles jamais tentees ou dont le cooldown vient d'expirer.
            blocked = await asyncio.gather(*(_no_result_backoff_active(t) for t in tasks))
            tasks = [t for t, is_blocked in zip(tasks, blocked) if not is_blocked]
            tasks = tasks[: max(1, settings.vf_upgrade_max_searches_per_run or 40)]
        vf_upgrade_scan_state["total_items"] = len(tasks)
        if not tasks:
            vf_upgrade_scan_state["status"] = "idle"
            vf_upgrade_scan_state["finished_at"] = now_utc().isoformat()
            run.status = "success"
            run.finished_at = now_utc_naive()
            await db.commit()
            return {"status": "idle", "scanned": 0}

        run.tasks_total = len(tasks)
        # Une ligne "running" par tache, visible immediatement via /scan-runs/{id}/items :
        # l'onglet historique peut ainsi distinguer, pendant un cycle en cours, ce qui est
        # deja passe de ce qui est en train d'etre cherche.
        run_items = [
            VfUpgradeScanRunItem(
                run_id=run.id,
                source_type=t.source_type,
                source_id=t.source_id,
                scope=t.scope,
                season_number=t.season_number,
                episode_number=t.episode_number,
                title=t.title,
                status="running",
            )
            for t in tasks
        ]
        db.add_all(run_items)
        await db.commit()

        semaphore = asyncio.Semaphore(max(1, min(25, settings.vf_upgrade_search_concurrency or 3)))
        stagger_seconds = max(0, settings.vf_upgrade_search_stagger_ms or 0) / 1000
        # Serialise les seuls acces DB (la session n'est pas thread/task-safe pour des
        # ecritures concurrentes) -- les appels indexeurs, eux, restent paralleles sous
        # le semaphore ci-dessus, la section critique ne fait que persister le resultat.
        db_lock = asyncio.Lock()
        found_count = 0
        error_count = 0

        async def _run_task(task: _SearchTask, item: VfUpgradeScanRunItem) -> tuple[_SearchTask, list[dict]]:
            nonlocal found_count, error_count
            releases: list[dict] = []
            # Un indexeur injoignable (timeout, 429 Prowlarr, service HS) n'est PAS une
            # absence de VF : le confondre avec un resultat vide penalisait deux fois la
            # cible -- le backoff progressif doublait son cooldown (jusqu'a 48h) et
            # `_persist_result` supprimait la suggestion "pending" encore valide. Une
            # panne d'indexeur d'une nuit mettait ainsi en quarantaine des cibles
            # parfaitement legitimes. On isole donc l'echec technique : statut "error",
            # ni backoff, ni ecriture sur la suggestion existante.
            failed = False
            async with semaphore:
                try:
                    releases = await _search_task(task, settings)
                except Exception as e:
                    logger.warning(f"VF upgrade : recherche echouee pour '{task.title}': {e}")
                    failed = True
            async with db_lock:
                item_now = now_utc_naive()
                if failed:
                    error_count += 1
                    item.status = "error"
                    item.release_count = 0
                    item.finished_at = item_now
                    await db.commit()
                    vf_upgrade_scan_state["items_scanned"] += 1
                    vf_upgrade_scan_state["items_errored"] = error_count
                    return task, []
                if not force:
                    await _record_search_outcome(task, bool(releases), settings)
                if await _persist_result(db, task, releases, item_now, settings, origin="auto"):
                    found_count += 1
                item.status = "found" if releases else "no_result"
                item.release_count = len(releases)
                item.finished_at = item_now
                await db.commit()
                vf_upgrade_scan_state["items_scanned"] += 1
            return task, releases

        pending = []
        for t, item in zip(tasks, run_items):
            pending.append(asyncio.ensure_future(_run_task(t, item)))
            if stagger_seconds:
                # Lance la tache puis attend avant la suivante -- sans bloquer sur sa fin :
                # plusieurs recherches restent ainsi en vol simultanement (empilees dans la
                # limite du semaphore) meme avec un rythme de lancement volontairement lent.
                await asyncio.sleep(stagger_seconds)
        await asyncio.gather(*pending)
        found = found_count

        now = now_utc_naive()
        run.tasks_scanned = len(tasks)
        run.tasks_errored = error_count
        run.suggestions_found = found
        # Un cycle dont chaque recherche a echoue n'est pas un succes : le distinguer
        # evite de faire croire a l'onglet historique qu'il n'y avait simplement rien a
        # trouver alors que les indexeurs etaient injoignables.
        run.status = "degraded" if error_count and error_count == len(tasks) else "success"
        run.finished_at = now
        await db.commit()

        vf_upgrade_scan_state["status"] = "idle"
        vf_upgrade_scan_state["finished_at"] = now_utc().isoformat()
        vf_upgrade_scan_state["suggestions_found"] = found
        vf_upgrade_scan_state["items_errored"] = error_count
        logger.info(
            f"VF upgrade : {len(tasks)} recherche(s), {found} suggestion(s) VF trouvee(s), {error_count} erreur(s)"
        )
        from ..realtime import publish

        await publish(
            "vf_upgrade.updated",
            {"action": "scan_completed", "scanned": len(tasks), "found": found, "errors": error_count},
            admin_only=True,
        )
        return {"status": "idle", "scanned": len(tasks), "found": found, "errors": error_count}
    except Exception as e:
        vf_upgrade_scan_state["status"] = "failed"
        vf_upgrade_scan_state["error"] = str(e)
        logger.exception("VF upgrade scan : echec")
        if run is not None and run.id is not None:
            try:
                run.status = "failed"
                run.error = str(e)[:2000]
                run.finished_at = now_utc_naive()
                await db.execute(
                    update(VfUpgradeScanRunItem)
                    .filter(VfUpgradeScanRunItem.run_id == run.id, VfUpgradeScanRunItem.status == "running")
                    .values(status="error", finished_at=now_utc_naive())
                )
                await db.commit()
            except Exception:
                logger.warning("VF upgrade scan : impossible d'enregistrer l'echec du run en base")
        raise
    finally:
        await db.close()


async def scan_single_target(
    db: AsyncSession,
    source_type: str,
    source_id: int,
    scope: str,
    season_number: Optional[int] = None,
    episode_number: Optional[int] = None,
) -> list[dict]:
    """Recherche immediate pour UNE cible precise (bouton "Chercher" d'une fiche media) --
    toujours force=True implicite (bypass cooldown/statut), pas de plafond de volume
    puisque c'est une action explicite sur un seul scope."""
    model = MediaRequest if source_type == "request" else LibraryItem
    row = (await db.execute(select(model).filter(model.id == source_id))).scalars().first()
    if not row or not row.arr_id:
        raise ValueError("Media non lie a Sonarr/Radarr")

    if scope == "movie":
        inst = await _resolve_instance_for(db, row, "radarr")
        if not inst:
            raise ValueError("Instance Radarr introuvable")
        task = _SearchTask(
            source_type=source_type,
            source_id=source_id,
            scope="movie",
            arr_type="radarr",
            inst=inst,
            arr_id=row.arr_id,
            title=row.title,
            target_kind=classify_vf_target(row, "movie"),
        )
    else:
        inst = await _resolve_instance_for(db, row, "sonarr")
        if not inst:
            raise ValueError("Instance Sonarr introuvable")
        episode_id = None
        if scope == "episode":
            episodes = await sonarr.get_episodes(inst.url, inst.api_key, row.arr_id)
            episode_id = next(
                (
                    ep.get("id")
                    for ep in episodes
                    if ep.get("seasonNumber") == season_number and ep.get("episodeNumber") == episode_number
                ),
                None,
            )
            if not episode_id:
                raise ValueError("Episode introuvable cote Sonarr")
        seasons = await _season_vf_status(db, source_type, source_id)
        task = _SearchTask(
            source_type=source_type,
            source_id=source_id,
            scope=scope,
            arr_type="sonarr",
            inst=inst,
            arr_id=row.arr_id,
            episode_id=episode_id,
            season_number=season_number,
            episode_number=episode_number,
            title=row.title,
            target_kind=classify_vf_target(row, scope, season_number, episode_number, seasons),
        )

    settings = (await db.execute(select(Settings))).scalars().first()
    if settings and not _setting(settings, "vf_upgrade_enabled", True):
        raise ValueError("Ameliorations VF desactivees")
    releases = await _search_task(task, settings, filter_technical=False)

    # Invalidation du cache des releases interactives pour garantir la synchronisation
    await cache.delete_prefix("watchdeck:releases:")

    # La modale reçoit toujours les releases. Seules les recherches qui corrigent une
    # cible VO ou mixte alimentent le tableau global des améliorations.
    if task.target_kind in {"vo", "mixed"}:
        await _persist_result(db, task, releases, now_utc_naive(), settings, origin="manual")
        await db.commit()

    from ..realtime import publish

    await publish(
        "vf_upgrade.updated",
        {
            "action": "single_scan_completed",
            "source_type": source_type,
            "source_id": source_id,
            "scope": scope,
        },
        admin_only=True,
    )
    return releases
