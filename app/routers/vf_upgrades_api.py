"""Suggestions d'upgrade VF (MULTI/VFF/TRUEFRENCH...) trouvées via la recherche
interactive Sonarr/Radarr -- voir services/vf_upgrade_scanner.py pour le scan lui-même
(tâche de fond + recherche ponctuelle par fiche média)."""

import json
import logging
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from ..database import get_db_async
from ..dependencies import require_moderator
from ..job_queue import arq_enabled, enqueue_job
from ..models import (
    ArrInstance,
    LibraryItem,
    MediaRequest,
    RequestStatus,
    Settings,
    VfEpisodeStatus,
    VfUpgradeIgnoredSeries,
    VfUpgradeScanRun,
    VfUpgradeScanRunItem,
    VfUpgradeSuggestion,
)
from ..realtime import publish
from ..services import radarr, sonarr
from ..services.arr_language_config import (
    french_language_id,
    inspect_language_config,
    push_custom_format,
    recommended_custom_format,
)
from ..services.handling_problem import HandlingProblem, audit_problems
from ..services.request_lifecycle import transition_request
from ..services.vf_technical_guard import blocking_reasons
from ..services.vf_upgrade_lifecycle import (
    ACTIVE_UPGRADE_STATES,
    QueueCache,
    queue_matches,
    refresh_lifecycle,
    remember_attempt,
)
from ..services.vf_upgrade_notifications import notify_vf_upgrade
from ..services.vf_upgrade_scanner import (
    _load_ignored,
    _season_vf_status,
    classify_vf_target,
    get_backoff_snapshots,
    scan_single_target,
    scan_vf_upgrades,
    vf_upgrade_scan_state,
)
from ..services.work_ref import WorkRecord, task_work
from ..utils import now_utc_naive
from .arr_shared import _resolve_arr_instance

router = APIRouter(prefix="/api", tags=["vf-upgrades"], dependencies=[Depends(require_moderator)])
logger = logging.getLogger(__name__)


def _iso_utc(value) -> str | None:
    """Serialise un datetime naif UTC (voir now_utc_naive) avec le suffixe 'Z' -- sans
    lui, `new Date(...)` cote navigateur interprete la chaine comme une heure LOCALE,
    decalant l'affichage (et tout calcul de duree) de l'offset du fuseau du visiteur."""
    return value.isoformat() + "Z" if value else None


def _payload(row: VfUpgradeSuggestion) -> dict:
    return {
        "id": row.id,
        "source_type": row.source_type,
        "source_id": row.source_id,
        "scope": row.scope,
        "season_number": row.season_number,
        "episode_number": row.episode_number,
        "status": row.status,
        "arr_message": row.arr_message,
        "accepted_at": row.accepted_at.isoformat() if row.accepted_at else None,
        "queue_confirmed_at": row.queue_confirmed_at.isoformat() if row.queue_confirmed_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "failed_at": row.failed_at.isoformat() if row.failed_at else None,
        "retry_count": row.retry_count,
        "releases": json.loads(row.releases_json) if row.releases_json else [],
        "current_release_titles": (
            json.loads(row.current_release_titles_json) if row.current_release_titles_json else []
        ),
        "origin": row.origin,
        "target_kind": row.target_kind,
        "scanned_at": row.scanned_at.isoformat() if row.scanned_at else None,
    }


def _media_payload(media, source_type: str) -> dict:
    poster_kind = {
        "library_item": "library",
        "request": "request",
    }.get(source_type)
    from ..services.media_availability import media_availability
    from ..services.media_ref import media_ref
    from ..utils import wrap_backdrop_proxy

    return {
        **media_ref(media),
        "backdrop_url": wrap_backdrop_proxy(getattr(media, "art_url", None)),
        "availability": media_availability(media, library=media if source_type == "library_item" else None),
        "id": media.id,
        "source_type": source_type,
        "title": media.title,
        "year": media.year,
        "media_type": media.media_type,
        # Le navigateur ne doit joindre Plex ni recevoir son URL signee directement :
        # le proxy interne contourne aussi les certificats LAN non valides/publiquement
        # reconnus et applique le cache/redimensionnement commun aux autres grilles.
        "poster_url": (
            f"/api/image-proxy/{poster_kind}/{media.id}?width=500&quality=82&format=webp"
            if media.poster_url and poster_kind
            else None
        ),
        "has_vf": media.has_vf,
        "vf_category": media.vf_category,
        "vf_granularity": getattr(media, "vf_granularity", None),
        "fr_is_default": media.fr_is_default,
        "sub_fr_status": getattr(media, "sub_fr_status", None),
        "forced_fr_status": getattr(media, "forced_fr_status", None),
    }


def _qualify_audit_issues(item) -> list[str]:
    """Identifie les anomalies et opportunités configurables sur Plex (Mode PASTA)."""
    issues = []
    # 1. Audio FR présent mais pas par défaut
    if item.has_vf is True and item.fr_is_default is False:
        issues.append("audio_secondary")

    # 2. Sous-titres FR présents mais pas par défaut sur VO
    if (item.has_vf is not True) and getattr(item, "sub_fr_status", None) in ("not_default", "forced_not_default"):
        issues.append("sub_fr_not_default")

    # 3. Sous-titre forcé présent mais pas sélectionné par défaut sur média VF
    if item.has_vf is True and getattr(item, "forced_fr_status", None) == "not_default":
        issues.append("forced_sub_not_default")

    # 4. Série avec granularité partielle (saison ou épisode VO au milieu d'une série VF)
    if getattr(item, "media_type", None) == "show" and getattr(item, "vf_granularity", None) in (
        "episode_partial",
        "season_partial",
    ):
        issues.append("partial_vf")

    return issues


async def _reconcile_external_vf(
    db: AsyncSession,
    suggestion: VfUpgradeSuggestion,
    media,
    seasons: dict[int, dict[int, bool]] | None = None,
) -> bool:
    """Clot une opportunite VO devenue obsolete apres un remplacement externe.

    Le scanner audio Plex met bien ``has_vf``/``VfEpisodeStatus`` a jour lorsque le
    fichier est remplace hors de Watchdeck. En revanche, aucune transition de cycle de
    telechargement Watchdeck ne passe alors par ``_refresh_lifecycle`` : l'ancienne
    suggestion restait donc affichee indefiniment. On ne touche pas aux recherches dont
    la cible initiale etait deja VF (amelioration de qualite/VFF volontaire).
    """
    if suggestion.status not in ("pending", "waiting_release", "failed"):
        return False
    if suggestion.target_kind not in ("vo", "mixed", None):
        return False
    if suggestion.scope != "movie" and seasons is None:
        seasons = await _season_vf_status(db, suggestion.source_type, suggestion.source_id)
    target_kind = classify_vf_target(
        media,
        suggestion.scope,
        suggestion.season_number,
        suggestion.episode_number,
        seasons,
    )
    if target_kind != "vf":
        return False
    suggestion.status = "verified"
    suggestion.completed_at = now_utc_naive()
    suggestion.failed_at = None
    suggestion.arr_message = "VF detectee par l'analyse Plex apres une modification externe"
    return True


@router.get("/vf-upgrades")
async def list_vf_upgrades(source_type: str, source_id: int, db: AsyncSession = Depends(get_db_async)):
    """Suggestions VF en attente (ou déjà traitées) pour un média -- toutes portées
    confondues (film/saison/épisode), affichées sur la fiche média correspondante."""
    rows = (
        (
            await db.execute(
                select(VfUpgradeSuggestion).filter(
                    VfUpgradeSuggestion.source_type == source_type,
                    VfUpgradeSuggestion.source_id == source_id,
                )
            )
        )
        .scalars()
        .all()
    )
    model = MediaRequest if source_type == "request" else LibraryItem
    media = (await db.execute(select(model).filter(model.id == source_id))).scalars().first()
    if media:
        # Une fiche media ne porte que quelques suggestions : le rafraichissement reste
        # synchrone ici pour que l'utilisateur voie l'etat a jour juste apres un grab.
        # Le gros du travail est fait par le job de fond (voir reconcile_all), qui n'a
        # plus besoin qu'on ouvre une page pour faire avancer le cycle de vie.
        settings = (await db.execute(select(Settings))).scalars().first()
        queues = QueueCache()
        seasons = None
        for row in rows:
            try:
                if row.scope != "movie" and seasons is None:
                    seasons = await _season_vf_status(db, source_type, source_id)
                await _reconcile_external_vf(db, row, media, seasons)
                if media.arr_id:
                    await refresh_lifecycle(db, row, media, settings=settings, queues=queues)
            except Exception as exc:
                logger.warning("Suivi upgrade VF indisponible pour suggestion %s: %s", row.id, exc)
        await db.commit()
    suggestions = [_payload(row) for row in rows]
    snapshots = await get_backoff_snapshots(
        [(row.source_type, row.source_id, row.scope, row.season_number, row.episode_number) for row in rows]
    )
    for payload, snapshot in zip(suggestions, snapshots):
        payload["backoff"] = snapshot
    return {"suggestions": suggestions}


@router.get("/vf-upgrades/metrics")
async def vf_upgrade_metrics(db: AsyncSession = Depends(get_db_async)):
    rows = (
        await db.execute(
            select(VfUpgradeSuggestion.status, func.count(VfUpgradeSuggestion.id)).group_by(VfUpgradeSuggestion.status)
        )
    ).all()
    counts = {status: count for status, count in rows}

    # Nombre d'éléments bibliothèque sans VF et sans suggestion active
    active_suggestion_item_ids = set(
        (
            await db.execute(
                select(VfUpgradeSuggestion.source_id).filter(
                    VfUpgradeSuggestion.source_type == "library_item",
                    VfUpgradeSuggestion.status.in_(ACTIVE_UPGRADE_STATES + ("pending", "failed")),
                )
            )
        )
        .scalars()
        .all()
    )

    waiting_query = select(func.count(LibraryItem.id)).filter(
        LibraryItem.has_vf.is_(False),
    )
    if active_suggestion_item_ids:
        waiting_query = waiting_query.filter(LibraryItem.id.not_in(active_suggestion_item_ids))
    waiting_count = (await db.execute(waiting_query)).scalar() or 0

    counts["waiting_release"] = waiting_count

    return {
        "states": counts,
        "found": sum(v for k, v in counts.items() if k != "waiting_release"),
        "waiting_release": waiting_count,
        "accepted": sum(counts.get(s, 0) for s in ACTIVE_UPGRADE_STATES) + counts.get("verified", 0),
        "verified": counts.get("verified", 0),
        "failed": counts.get("failed", 0),
    }


_OPEN_SUGGESTION_STATUSES = ("pending", "failed", *ACTIVE_UPGRADE_STATES)
_HISTORY_SUGGESTION_STATUSES = ("verified", "dismissed", "grabbed")


@router.get("/vf-upgrades/dashboard")
async def vf_upgrade_dashboard(
    status: str | None = None,
    view: Literal["open", "history", "ignored"] | None = None,
    waiting_limit: Annotated[int, Query(ge=0, le=5000)] = 500,
    suggestions_limit: Annotated[int, Query(ge=0, le=5000)] = 200,
    suggestions_offset: Annotated[int, Query(ge=0)] = 0,
    db: AsyncSession = Depends(get_db_async),
):
    """Vue operationnelle globale des ameliorations VF, avec leur media parent.

    `waiting_limit` borne la liste des medias VO encore sans suggestion.
    `suggestions_limit` borne les suggestions elles-mêmes (releases, backoff) : sans
    elle, chaque ligne parsait `releases_json` et lisait Redis une fois. `view` restreint
    le lot à ce que l'onglet affiche (à traiter, historique, ignorés). La réponse porte
    les totaux pour que l'interface annonce le reste.
    """
    ignored = await _load_ignored(db)
    suggestion_query = select(VfUpgradeSuggestion)
    if status and status != "waiting_release":
        suggestion_query = suggestion_query.filter(VfUpgradeSuggestion.status == status)
    elif view == "open":
        suggestion_query = suggestion_query.filter(VfUpgradeSuggestion.status.in_(_OPEN_SUGGESTION_STATUSES))
    elif view == "history":
        suggestion_query = suggestion_query.filter(VfUpgradeSuggestion.status.in_(_HISTORY_SUGGESTION_STATUSES))
    elif view == "ignored":
        if ignored:
            suggestion_query = suggestion_query.filter(
                or_(
                    *[
                        and_(VfUpgradeSuggestion.source_type == source_type, VfUpgradeSuggestion.source_id == source_id)
                        for source_type, source_id in ignored
                    ]
                )
            )
        else:
            suggestion_query = suggestion_query.filter(VfUpgradeSuggestion.id.is_(None))

    suggestions_total = (await db.execute(select(func.count()).select_from(suggestion_query.subquery()))).scalar_one()
    rows: list[VfUpgradeSuggestion] = []
    if status != "waiting_release" and suggestions_limit:
        rows = list(
            (
                await db.execute(
                    suggestion_query.order_by(VfUpgradeSuggestion.updated_at.desc())
                    .offset(suggestions_offset)
                    .limit(suggestions_limit)
                )
            )
            .scalars()
            .all()
        )
    request_ids = {row.source_id for row in rows if row.source_type == "request"}
    library_ids = {row.source_id for row in rows if row.source_type == "library_item"}
    requests = (
        {
            item.id: item
            for item in (await db.execute(select(MediaRequest).filter(MediaRequest.id.in_(request_ids))))
            .scalars()
            .all()
        }
        if request_ids
        else {}
    )
    library = (
        {
            item.id: item
            for item in (await db.execute(select(LibraryItem).filter(LibraryItem.id.in_(library_ids)))).scalars().all()
        }
        if library_ids
        else {}
    )
    items = []
    backoff_targets: list[tuple[int, tuple]] = []
    vf_status_cache: dict[tuple[str, int], dict[int, dict[int, bool]]] = {}
    # Toutes les suggestions actives, pas seulement la page : un média déjà suivi ne
    # doit pas réapparaître dans la file VO parce que sa suggestion est hors page.
    active_library_item_ids = set(
        (
            await db.execute(
                select(VfUpgradeSuggestion.source_id).filter(
                    VfUpgradeSuggestion.source_type == "library_item",
                    VfUpgradeSuggestion.status.in_(_OPEN_SUGGESTION_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    status_rows = (
        await db.execute(select(VfUpgradeSuggestion.status, func.count()).group_by(VfUpgradeSuggestion.status))
    ).all()
    by_status = {row_status: count for row_status, count in status_rows}
    waiting_total = (
        await db.execute(select(func.count()).select_from(LibraryItem).filter(LibraryItem.has_vf.is_(False)))
    ).scalar_one()

    for row in rows:
        media = (requests if row.source_type == "request" else library).get(row.source_id)
        if not media:
            continue
        # Une demande deja liee a un LibraryItem fait doublon avec lui
        if row.source_type == "request" and getattr(media, "library_item_id", None) is not None:
            continue
        seasons = None
        if row.scope != "movie":
            cache_key = (row.source_type, row.source_id)
            if cache_key not in vf_status_cache:
                vf_status_cache[cache_key] = await _season_vf_status(db, *cache_key)
            seasons = vf_status_cache[cache_key]
        await _reconcile_external_vf(db, row, media, seasons)
        if status and status not in ("all", "waiting_release") and row.status != status:
            continue
        if row.origin != "auto" and row.status == "pending":
            target_kind = classify_vf_target(media, row.scope, row.season_number, row.episode_number, seasons)
            if target_kind not in {"vo", "mixed"}:
                continue
        # Le cycle de vie n'avance plus ici : il etait declenche par l'affichage de la
        # page, ce qui le figeait entre deux visites et imposait un appel HTTP complet
        # a la file *arr par suggestion. C'est desormais le job de fond
        # `job_vf_upgrade_lifecycle` qui s'en charge (voir reconcile_all).
        payload = _payload(row)
        items.append(
            {
                **payload,
                "media": _media_payload(media, row.source_type),
                "release_count": len(payload["releases"]),
                "backoff": None,
                "is_ignored": (row.source_type, row.source_id) in ignored,
            }
        )
        backoff_targets.append(
            (len(items) - 1, (row.source_type, row.source_id, row.scope, row.season_number, row.episode_number))
        )

    # 2. Médias VO / sans VF sans suggestion active (en attente de release chez les indexeurs)
    include_waiting = view != "history" and (not status or status in ("all", "waiting_release"))
    if include_waiting:
        waiting_stmt = (
            select(LibraryItem)
            .filter(
                LibraryItem.has_vf.is_(False),
            )
            .order_by(LibraryItem.title.asc())
        )

        if waiting_limit:
            # +len(actifs) : les medias deja porteurs d'une suggestion sont ecartes dans
            # la boucle ci-dessous, la marge evite qu'ils consomment le quota affiche.
            waiting_stmt = waiting_stmt.limit(waiting_limit + len(active_library_item_ids))
        else:
            waiting_stmt = waiting_stmt.limit(0)
        waiting_media = list((await db.execute(waiting_stmt)).scalars().all())
        for media in waiting_media:
            if media.id in active_library_item_ids:
                continue
            if view == "ignored" and ("library_item", media.id) not in ignored:
                continue
            if ("library_item", media.id) in ignored:
                # Ignore sans jamais avoir eu de suggestion (media VO jamais scanne) :
                # la ligne "waiting_release" habituelle disparaitrait sans etre remplacee
                # par une ligne dans `rows` -- synthese une entree "ignored" pour que le
                # media reste visible dans cet onglet plutot que de s'evaporer.
                items.append(
                    {
                        "id": f"ignored-{media.id}",
                        "source_type": "library_item",
                        "source_id": media.id,
                        "scope": "movie" if media.media_type == "movie" else "show",
                        "season_number": None,
                        "episode_number": None,
                        "status": "ignored",
                        "target_kind": "vo",
                        "origin": "auto",
                        "arr_message": None,
                        "scanned_at": None,
                        "updated_at": None,
                        "media": _media_payload(media, "library_item"),
                        "release_count": 0,
                        "releases_data": [],
                        "releases_json": "[]",
                        "current_release_titles": [],
                        "backoff": None,
                        "is_ignored": True,
                    }
                )
                continue
            scope = "movie" if media.media_type == "movie" else "show"
            target_kind = (
                "mixed" if getattr(media, "vf_granularity", None) in ("episode_partial", "season_partial") else "vo"
            )
            # Le backoff progressif (voir vf_upgrade_scanner._record_search_outcome) est
            # suivi par cible exacte (scope movie/season/episode) -- une serie ("show")
            # n'a pas de cle unique puisque le scanner traite chaque saison/episode
            # separement, seul le film a une correspondance directe ici.
            if scope == "movie":
                backoff_targets.append((len(items), ("library_item", media.id, "movie", None, None)))

            items.append(
                {
                    "id": f"waiting-{media.id}",
                    "source_type": "library_item",
                    "source_id": media.id,
                    "scope": scope,
                    "season_number": None,
                    "episode_number": None,
                    "status": "waiting_release",
                    "target_kind": target_kind,
                    "origin": "auto",
                    "arr_message": "Aucune release VF disponible pour le moment chez les indexeurs",
                    "scanned_at": media.vf_checked_at.isoformat() if media.vf_checked_at else None,
                    "updated_at": media.vf_checked_at.isoformat() if media.vf_checked_at else None,
                    "media": _media_payload(media, "library_item"),
                    "release_count": 0,
                    "releases_data": [],
                    "releases_json": "[]",
                    "current_release_titles": [],
                    "backoff": None,
                }
            )

    if backoff_targets:
        snapshots = await get_backoff_snapshots([target for _, target in backoff_targets])
        for (index, _), snapshot in zip(backoff_targets, snapshots):
            items[index]["backoff"] = snapshot

    await db.commit()
    return {
        "items": items,
        "scan": {**vf_upgrade_scan_state, "work": task_work("vf-upgrades", vf_upgrade_scan_state, scan=True)},
        "waiting_total": waiting_total,
        "waiting_limit": waiting_limit,
        "suggestions_total": suggestions_total,
        "suggestions_limit": suggestions_limit,
        "suggestions_offset": suggestions_offset,
        "has_more": suggestions_offset + len(rows) < suggestions_total,
        "counts": {
            "pending": by_status.get("pending", 0),
            "failed": by_status.get("failed", 0),
            "in_progress": sum(by_status.get(state, 0) for state in ACTIVE_UPGRADE_STATES),
            "history": sum(by_status.get(state, 0) for state in _HISTORY_SUGGESTION_STATUSES),
            "ignored": len(ignored),
            "waiting_release": waiting_total,
        },
    }


class AuditProblemRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    title: str
    media_type: str
    year: int | None
    poster_url: str | None
    backdrop_url: str | None
    has_vf: bool | None
    fr_is_default: bool | None
    sub_fr_status: str | None
    forced_fr_status: str | None
    issues: list[str]
    problems: list[HandlingProblem]


class AuditProblemCounts(BaseModel):
    total: int
    audio_secondary: int
    sub_fr_not_default: int
    forced_sub_not_default: int
    partial_vf: int


class AuditProblemsResponse(BaseModel):
    items: list[AuditProblemRecord]
    counts: AuditProblemCounts
    limit: int = 100
    offset: int = 0
    has_more: bool = False


def _audit_predicates():
    """Les quatre anomalies, en SQL : même règles que `_qualify_audit_issues`."""
    return {
        "audio_secondary": and_(LibraryItem.has_vf.is_(True), LibraryItem.fr_is_default.is_(False)),
        "sub_fr_not_default": and_(
            LibraryItem.has_vf.is_not(True),
            LibraryItem.sub_fr_status.in_(("not_default", "forced_not_default")),
        ),
        "forced_sub_not_default": and_(LibraryItem.has_vf.is_(True), LibraryItem.forced_fr_status == "not_default"),
        "partial_vf": and_(
            LibraryItem.media_type == "show",
            LibraryItem.vf_granularity.in_(("episode_partial", "season_partial")),
        ),
    }


@router.get("/vf-upgrades/audit", response_model=AuditProblemsResponse)
async def vf_upgrade_audit(
    issue_type: str | None = None,
    media_type: str | None = None,
    query: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: AsyncSession = Depends(get_db_async),
):
    """Audit des pistes Plex. Seules les anomalies sont lues, par pages.

    Les compteurs portent sur tout le filtre (recherche, type), pas sur la page,
    pour que les pastilles restent justes avant le défilement.
    """
    predicates = _audit_predicates()
    any_issue = or_(*predicates.values())
    scope = []
    if media_type:
        scope.append(LibraryItem.media_type == media_type)
    if query and query.strip():
        scope.append(LibraryItem.title.ilike(f"%{query.strip()}%"))

    count_row = (
        await db.execute(
            select(
                func.count().filter(any_issue),
                func.count().filter(predicates["audio_secondary"]),
                func.count().filter(predicates["sub_fr_not_default"]),
                func.count().filter(predicates["forced_sub_not_default"]),
                func.count().filter(predicates["partial_vf"]),
            )
            .select_from(LibraryItem)
            .where(*scope)
        )
    ).one()
    counts = {
        "total": count_row[0],
        "audio_secondary": count_row[1],
        "sub_fr_not_default": count_row[2],
        "forced_sub_not_default": count_row[3],
        "partial_vf": count_row[4],
    }
    page_filter = predicates.get(issue_type) if issue_type else any_issue
    if page_filter is None:
        page_filter = any_issue
    item_total = counts["total"]
    if issue_type and issue_type in predicates:
        item_total = (
            await db.execute(select(func.count()).select_from(LibraryItem).where(*scope, predicates[issue_type]))
        ).scalar_one()

    rows = list(
        (
            await db.execute(
                select(LibraryItem)
                .where(*scope, page_filter)
                .order_by(LibraryItem.title.asc(), LibraryItem.id.asc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    page_ids = [row.id for row in rows]
    active_by_id: dict[int, list[str]] = {}
    if page_ids:
        active_rows = (
            await db.execute(
                select(VfUpgradeSuggestion.source_id, VfUpgradeSuggestion.status).filter(
                    VfUpgradeSuggestion.source_type == "library_item",
                    VfUpgradeSuggestion.source_id.in_(page_ids),
                )
            )
        ).all()
        for sid, st in active_rows:
            active_by_id.setdefault(sid, []).append(st)

    items = []
    for row in rows:
        issues = _qualify_audit_issues(row)
        if not issues or (issue_type and issue_type not in issues):
            continue
        items.append(
            {
                **_media_payload(row, "library_item"),
                "issues": issues,
                "problems": audit_problems(row, issues),
                "arr_id": row.arr_id,
                "arr_instance_id": row.arr_instance_id,
                "suggestions_status": active_by_id.get(row.id, []),
                "added_at": row.added_at.isoformat() if row.added_at else None,
            }
        )

    return {
        "items": items,
        "counts": counts,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < item_total,
    }


class FixStreamsRequest(BaseModel):
    users: list[str] | None = None
    include_home_users: bool = True
    # Couples [saison, épisode] pouvant couvrir plusieurs saisons ; absent/vide = série entière.
    episodes: list[list[int]] | None = None
    mode: str = "auto"  # "auto" | "custom"
    audio_stream_id: int | None = None
    audio_language: str | None = None
    subtitle_stream_id: int | None = None
    subtitle_language: str | None = None
    subtitle_forced: bool | None = None


class FixStreamsBatchRequest(BaseModel):
    item_ids: list[int] | None = None
    users: list[str] | None = None
    include_home_users: bool = True


@router.get("/vf-upgrades/audit/plex-users")
async def vf_upgrade_audit_plex_users(
    db: AsyncSession = Depends(get_db_async),
):
    """Retourne la liste des utilisateurs du Plex Home détectés."""
    import asyncio

    from ..services.plex_stream_aligner import get_plex_users_list

    settings = (await db.execute(select(Settings))).scalars().first()
    if not settings or not settings.plex_url or not settings.plex_token:
        return {"users": [{"id": "admin", "name": "Admin", "title": "Administrateur", "is_admin": True}]}

    users = await asyncio.to_thread(
        get_plex_users_list,
        plex_url=settings.plex_url,
        plex_token=settings.plex_token,
    )
    return {"users": users}


def _parse_episode_refs(raw: list[str] | None) -> list[tuple[int, int]] | None:
    """Parse une liste de refs "saison:episode" (query string) en couples (int, int)."""
    if not raw:
        return None
    refs = []
    for item in raw:
        try:
            s_str, e_str = item.split(":", 1)
            refs.append((int(s_str), int(e_str)))
        except (ValueError, AttributeError):
            continue
    return refs or None


@router.get("/vf-upgrades/audit/{library_item_id}/preview")
async def vf_upgrade_audit_preview(
    library_item_id: int,
    episodes: list[str] | None = Query(default=None, description="Couples 'saison:episode', ex: 1:2"),
    db: AsyncSession = Depends(get_db_async),
):
    """Prévisualise les flux actuels vs flux cibles et les utilisateurs Plex disponibles."""
    import asyncio

    from ..services.plex_stream_aligner import preview_media_item_streams_blocking

    item = (await db.execute(select(LibraryItem).filter(LibraryItem.id == library_item_id))).scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Média introuvable")

    settings = (await db.execute(select(Settings))).scalars().first()
    if not settings or not settings.plex_url or not settings.plex_token:
        raise HTTPException(status_code=400, detail="Plex non configuré")

    lib_names = []
    if settings.vff_libraries:
        try:
            raw = json.loads(settings.vff_libraries)
            lib_names = [x["name"] if isinstance(x, dict) else str(x) for x in raw]
        except Exception:
            pass

    res = await asyncio.to_thread(
        preview_media_item_streams_blocking,
        plex_url=settings.plex_url,
        plex_token=settings.plex_token,
        library_names=lib_names,
        title=item.title,
        year=item.year,
        media_type=item.media_type,
        tmdb_id=item.tmdb_id,
        tvdb_id=item.tvdb_id,
        imdb_id=item.imdb_id,
        plex_guid=item.plex_guid,
        episode_refs=_parse_episode_refs(episodes),
    )

    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Erreur lors de la prévisualisation"))

    return res


@router.post("/vf-upgrades/audit/{library_item_id}/fix-streams")
async def vf_upgrade_audit_fix_streams(
    library_item_id: int,
    body: FixStreamsRequest | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    """Réaligne les pistes audio et sous-titres Plex (mode PASTA) pour ce média."""
    import asyncio

    from ..services.plex_stream_aligner import align_media_item_streams_blocking

    item = (await db.execute(select(LibraryItem).filter(LibraryItem.id == library_item_id))).scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Média introuvable")

    settings = (await db.execute(select(Settings))).scalars().first()
    if not settings or not settings.plex_url or not settings.plex_token:
        raise HTTPException(status_code=400, detail="Plex non configuré")

    lib_names = []
    if settings.vff_libraries:
        try:
            raw = json.loads(settings.vff_libraries)
            lib_names = [x["name"] if isinstance(x, dict) else str(x) for x in raw]
        except Exception:
            pass

    selected_users = body.users if body and body.users else None
    include_home_users = body.include_home_users if body else True
    episode_refs = [(pair[0], pair[1]) for pair in body.episodes] if body and body.episodes else None
    is_partial_scope = bool(episode_refs)

    res = await asyncio.to_thread(
        align_media_item_streams_blocking,
        plex_url=settings.plex_url,
        plex_token=settings.plex_token,
        library_names=lib_names,
        title=item.title,
        year=item.year,
        media_type=item.media_type,
        tmdb_id=item.tmdb_id,
        tvdb_id=item.tvdb_id,
        imdb_id=item.imdb_id,
        plex_guid=item.plex_guid,
        include_home_users=include_home_users,
        selected_users=selected_users,
        episode_refs=episode_refs,
        mode=body.mode if body else "auto",
        audio_stream_id=body.audio_stream_id if body else None,
        audio_language=body.audio_language if body else None,
        subtitle_stream_id=body.subtitle_stream_id if body else None,
        subtitle_language=body.subtitle_language if body else None,
        subtitle_forced=body.subtitle_forced if body else None,
    )

    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Erreur lors du réalignement"))

    # Statuts d'audit à l'échelle du média entier : ne les faire basculer à "ok" que si
    # l'alignement a bien couvert la série entière (une portée partielle laisse potentiellement
    # d'autres épisodes non alignés).
    if not is_partial_scope:
        if item.has_vf:
            item.fr_is_default = True
        if item.forced_fr_status == "not_default":
            item.forced_fr_status = "ok"
        if item.sub_fr_status in ("not_default", "forced_not_default"):
            item.sub_fr_status = "ok" if item.sub_fr_status == "not_default" else "forced_default"
    await db.commit()

    await publish(
        "vf_upgrade.updated",
        {
            "type": "streams_aligned",
            "item_id": library_item_id,
            "has_vf": item.has_vf,
            "fr_is_default": item.fr_is_default,
            "forced_fr_status": item.forced_fr_status,
            "sub_fr_status": item.sub_fr_status,
        },
    )

    return res


@router.post("/vf-upgrades/audit/fix-streams-batch")
async def vf_upgrade_audit_fix_streams_batch(
    body: FixStreamsBatchRequest | None = None,
    db: AsyncSession = Depends(get_db_async),
):
    """Réaligne les pistes audio et sous-titres Plex en masse pour une liste d'items ou toutes les anomalies éligibles."""
    import asyncio

    from ..services.plex_stream_aligner import align_media_item_streams_blocking

    settings = (await db.execute(select(Settings))).scalars().first()
    if not settings or not settings.plex_url or not settings.plex_token:
        raise HTTPException(status_code=400, detail="Plex non configuré")

    lib_names = []
    if settings.vff_libraries:
        try:
            raw = json.loads(settings.vff_libraries)
            lib_names = [x["name"] if isinstance(x, dict) else str(x) for x in raw]
        except Exception:
            pass

    stmt = select(LibraryItem)
    req_ids = body.item_ids if body and body.item_ids else None
    if req_ids:
        stmt = stmt.filter(LibraryItem.id.in_(req_ids))

    rows = list((await db.execute(stmt)).scalars().all())

    selected_users = body.users if body and body.users else None
    include_home_users = body.include_home_users if body else True

    processed = 0
    total_audio = 0
    total_subs = 0
    errors = []

    for item in rows:
        issues = _qualify_audit_issues(item)
        if not req_ids and not any(
            i in issues for i in ("audio_secondary", "forced_sub_not_default", "sub_fr_not_default")
        ):
            continue

        res = await asyncio.to_thread(
            align_media_item_streams_blocking,
            plex_url=settings.plex_url,
            plex_token=settings.plex_token,
            library_names=lib_names,
            title=item.title,
            year=item.year,
            media_type=item.media_type,
            tmdb_id=item.tmdb_id,
            tvdb_id=item.tvdb_id,
            imdb_id=item.imdb_id,
            plex_guid=item.plex_guid,
            include_home_users=include_home_users,
            selected_users=selected_users,
        )
        if res.get("success"):
            processed += 1
            total_audio += res.get("audio_changed", 0)
            total_subs += res.get("subtitles_changed", 0)
            if item.has_vf:
                item.fr_is_default = True
            if item.forced_fr_status == "not_default":
                item.forced_fr_status = "ok"
            if item.sub_fr_status in ("not_default", "forced_not_default"):
                item.sub_fr_status = "ok" if item.sub_fr_status == "not_default" else "forced_default"
        else:
            errors.append(f"{item.title}: {res.get('error')}")

    await db.commit()
    await publish("vf_upgrade.updated", {"type": "streams_aligned_batch", "processed": processed, "item_ids": req_ids})

    return {
        "success": True,
        "processed_items": processed,
        "audio_changed": total_audio,
        "subtitles_changed": total_subs,
        "errors": errors,
    }


@router.post("/vf-upgrades/scan-all")
async def trigger_all_vf_upgrade_scans():
    if vf_upgrade_scan_state.get("status") == "running":
        raise HTTPException(409, "Un scan d'ameliorations VF est deja en cours")
    if arq_enabled():
        job_id = await enqueue_job("job_vf_upgrade_scan", True)
        return {"queued": True, "job_id": job_id, "status": "queued"}
    return await scan_vf_upgrades(force=True)


class VfUpgradeMediaRef(BaseModel):
    source_type: str
    source_id: int


class VfUpgradeScanSelectionRequest(BaseModel):
    media: list[VfUpgradeMediaRef]


@router.post("/vf-upgrades/scan-selected")
async def trigger_vf_upgrade_scan_selected(body: VfUpgradeScanSelectionRequest):
    """Recherche immediate pour une selection de medias precise (cases a cocher de
    l'onglet "Releases & Téléchargements") -- construit les taches adaptatives (season
    pack / episodes / fallback) comme le scan de fond, mais restreintes a la selection
    et sans attendre le prochain cycle ni le cooldown (force=True implicite)."""
    if vf_upgrade_scan_state.get("status") == "running":
        raise HTTPException(409, "Un scan d'ameliorations VF est deja en cours")
    if not body.media:
        raise HTTPException(400, "Aucun media selectionne")
    only = {(m.source_type, m.source_id) for m in body.media}
    return await scan_vf_upgrades(force=True, only=only)


class VfUpgradeMaintenanceRequest(BaseModel):
    action: str


@router.post("/vf-upgrades/maintenance")
async def maintain_vf_upgrades(body: VfUpgradeMaintenanceRequest, db: AsyncSession = Depends(get_db_async)):
    settings = (await db.execute(select(Settings))).scalars().first()
    if body.action == "recompute":
        rows = (
            (
                await db.execute(
                    select(VfUpgradeSuggestion).filter(VfUpgradeSuggestion.status.in_(("failed", "dismissed")))
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.status = "pending"
            row.failed_at = None
            row.arr_message = None
            row.retry_count = 0
        await db.commit()
        await publish("vf_upgrade.updated", {"action": "recompute", "count": len(rows)}, admin_only=True)
        return {"updated": len(rows)}
    if body.action == "purge":
        retention = max(1, settings.vf_upgrade_history_retention_days if settings else 90)
        cutoff = now_utc_naive() - timedelta(days=retention)
        rows = (
            (
                await db.execute(
                    select(VfUpgradeSuggestion).filter(
                        VfUpgradeSuggestion.status.in_(("verified", "failed", "dismissed")),
                        VfUpgradeSuggestion.updated_at < cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            await db.delete(row)
        await db.commit()
        await publish("vf_upgrade.updated", {"action": "purge", "count": len(rows)}, admin_only=True)
        return {"deleted": len(rows)}
    raise HTTPException(400, "Action inconnue")


class VfUpgradeScanRequest(BaseModel):
    source_type: str
    source_id: int
    scope: str  # "movie" | "season" | "episode"
    season_number: int | None = None
    episode_number: int | None = None


@router.post("/vf-upgrades/scan")
async def trigger_vf_upgrade_scan(body: VfUpgradeScanRequest, db: AsyncSession = Depends(get_db_async)):
    """Recherche immédiate pour un film / une saison / un épisode précis (bouton
    "Chercher" de la fiche média) -- bypasse le cooldown et les statuts grabbed/dismissed."""
    try:
        releases = await scan_single_target(
            db, body.source_type, body.source_id, body.scope, body.season_number, body.episode_number
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {
        "found": len(releases),
        "raw_found": getattr(releases, "raw_count", len(releases)),
        "releases": releases,
    }


class VfUpgradeGrabRequest(BaseModel):
    guid: str
    indexer_id: int
    # Un clic manuel d'un moderateur peut outrepasser les rejets de profil *arr.
    # Les protections contre un doublon actif restent, elles, toujours obligatoires.
    force: bool = False


@router.post("/vf-upgrades/{suggestion_id}/grab")
async def grab_vf_upgrade(suggestion_id: int, body: VfUpgradeGrabRequest, db: AsyncSession = Depends(get_db_async)):
    """Grab d'une release choisie dans la liste proposée -- marque la suggestion
    "grabbed", jamais re-proposée ensuite (voir vf_upgrade_scanner._skip_statuses)."""
    suggestion = (
        (await db.execute(select(VfUpgradeSuggestion).filter(VfUpgradeSuggestion.id == suggestion_id)))
        .scalars()
        .first()
    )
    if not suggestion:
        raise HTTPException(404, "Suggestion introuvable")

    model = MediaRequest if suggestion.source_type == "request" else LibraryItem
    media = (await db.execute(select(model).filter(model.id == suggestion.source_id))).scalars().first()
    if not media:
        raise HTTPException(404, "Media introuvable")

    if suggestion.status in ACTIVE_UPGRADE_STATES or suggestion.status == "verified":
        raise HTTPException(409, "Cet upgrade a deja ete accepte par *arr ou est encore en cours")

    releases = json.loads(suggestion.releases_json) if suggestion.releases_json else []
    selected = next((release for release in releases if release.get("guid") == body.guid), None)
    if not selected:
        raise HTTPException(400, "Release absente de cette suggestion")
    settings = (await db.execute(select(Settings))).scalars().first()
    if (
        not body.force
        and (not settings or settings.vf_upgrade_block_arr_rejected)
        and (selected.get("rejected") or selected.get("rejections"))
    ):
        raise HTTPException(409, "Release refusee par le profil *arr: " + ", ".join(selected.get("rejections") or []))
    # Garde-fou technique (voir vf_technical_guard) : une recherche manuelle affiche
    # volontairement les releases qui degraderaient la qualite, mais les prendre exige
    # une confirmation explicite. Les reglages sont reevalues ici plutot que de se fier
    # au verdict fige au moment du scan, qui a pu etre calcule avec d'autres protections.
    if not body.force and selected.get("vf_technical"):
        reasons = blocking_reasons(settings, selected["vf_technical"])
        if reasons:
            raise HTTPException(409, "Regression technique refusee: " + " ; ".join(reasons))

    arr_type = "radarr" if suggestion.scope == "movie" else "sonarr"
    inst = await _resolve_arr_instance(db, media.arr_instance_id, arr_type)
    svc = radarr if arr_type == "radarr" else sonarr
    existing_queue = await svc.get_queue(inst.url, inst.api_key)
    if any(queue_matches(item, suggestion, media.arr_id) for item in existing_queue):
        suggestion.status = "downloading"
        suggestion.queue_confirmed_at = suggestion.queue_confirmed_at or now_utc_naive()
        suggestion.arr_message = f"Un telechargement est deja actif dans {inst.name}"
        await db.commit()
        await publish(
            "vf_upgrade.updated",
            {"id": suggestion.id, "status": suggestion.status, "action": "queue_matched"},
            admin_only=True,
        )
        raise HTTPException(409, suggestion.arr_message)
    ok, msg, stale = await svc.grab_release(inst.url, inst.api_key, body.guid, body.indexer_id)
    if not ok and stale:
        # Le resultat de recherche a expire cote *arr (voir grab_release) : on
        # considere notre propre suggestion valide jusqu'au prochain cycle de scan
        # automatique, mais un grab la relance explicitement -- une seule relance
        # silencieuse suffit a repeupler le cache *arr avant de retenter le grab.
        try:
            await scan_single_target(
                db,
                suggestion.source_type,
                suggestion.source_id,
                suggestion.scope,
                suggestion.season_number,
                suggestion.episode_number,
            )
        except ValueError as e:
            logger.warning(f"vf-upgrades grab: relance de recherche impossible ({e})")
        else:
            ok, msg, stale = await svc.grab_release(inst.url, inst.api_key, body.guid, body.indexer_id)
    if not ok:
        raise HTTPException(500, msg)

    suggestion.status = "accepted"
    suggestion.grabbed_release_guid = body.guid
    # Memorise pour que la relance automatique apres echec enchaine sur le candidat
    # suivant plutot que de reproposer celui-ci (voir vf_upgrade_lifecycle).
    remember_attempt(suggestion, body.guid)
    suggestion.arr_message = msg or f"Release acceptee par {inst.name}"
    suggestion.accepted_at = now_utc_naive()

    queue = await svc.get_queue(inst.url, inst.api_key)
    if any(queue_matches(item, suggestion, media.arr_id) for item in queue):
        suggestion.status = "downloading"
        suggestion.queue_confirmed_at = now_utc_naive()
        suggestion.arr_message = f"Release acceptee par {inst.name}; telechargement confirme dans la file"

    if suggestion.source_type == "request":
        req = media
        if req.status not in (RequestStatus.available,):
            await transition_request(db, req, "submitted", source=arr_type)
            settings = (await db.execute(select(Settings))).scalars().first()
            from ..services.notification_policy import dispatch_transition_notification

            await dispatch_transition_notification(settings, req, db, "submitted")

    await notify_vf_upgrade(
        db,
        settings,
        "accepted",
        media_title=media.title,
        media_type=getattr(media, "media_type", None),
        scope=suggestion.scope,
        season_number=suggestion.season_number,
        episode_number=suggestion.episode_number,
        detail=suggestion.arr_message,
    )
    await db.commit()
    await publish(
        "vf_upgrade.updated",
        {
            "id": suggestion.id,
            "status": suggestion.status,
            "source_type": suggestion.source_type,
            "source_id": suggestion.source_id,
            "scope": suggestion.scope,
            "action": "grab",
        },
        admin_only=True,
    )
    return {"success": True, "accepted": True, "status": suggestion.status, "message": suggestion.arr_message}


@router.post("/vf-upgrades/{suggestion_id}/dismiss")
async def dismiss_vf_upgrade(suggestion_id: int, db: AsyncSession = Depends(get_db_async)):
    """Ignore une suggestion -- ne sera plus jamais re-proposée par le scan de fond,
    seul un nouveau clic manuel sur "Chercher" peut la faire réapparaître."""
    suggestion = (
        (await db.execute(select(VfUpgradeSuggestion).filter(VfUpgradeSuggestion.id == suggestion_id)))
        .scalars()
        .first()
    )
    if not suggestion:
        raise HTTPException(404, "Suggestion introuvable")
    suggestion.status = "dismissed"
    await db.commit()
    await publish(
        "vf_upgrade.updated",
        {
            "id": suggestion.id,
            "status": "dismissed",
            "source_type": suggestion.source_type,
            "source_id": suggestion.source_id,
            "action": "dismiss",
        },
        admin_only=True,
    )
    return {"success": True}


@router.post("/vf-upgrades/{suggestion_id}/restore")
async def restore_vf_upgrade(suggestion_id: int, db: AsyncSession = Depends(get_db_async)):
    """Annule un `dismiss` et remet la suggestion dans la file à traiter.

    Sans cet inverse, « Ignorer » était irréversible depuis l'interface : la suggestion
    disparaissait de la liste et seule une relance manuelle de la recherche pouvait la
    faire revenir. C'est l'action la plus répétée de la page (une par ligne), et la plus
    facile à déclencher par erreur -- elle a donc besoin d'un retour arrière.
    """
    suggestion = (
        (await db.execute(select(VfUpgradeSuggestion).filter(VfUpgradeSuggestion.id == suggestion_id)))
        .scalars()
        .first()
    )
    if not suggestion:
        raise HTTPException(404, "Suggestion introuvable")
    if suggestion.status != "dismissed":
        # Rien à annuler : la suggestion a déjà évolué (acceptée, relancée…). On ne
        # l'écrase pas, au risque de défaire un travail postérieur.
        raise HTTPException(409, "Cette suggestion n'est plus ignorée.")
    suggestion.status = "pending"
    await db.commit()
    await publish(
        "vf_upgrade.updated",
        {
            "id": suggestion.id,
            "status": "pending",
            "source_type": suggestion.source_type,
            "source_id": suggestion.source_id,
            "action": "restore",
        },
        admin_only=True,
    )
    return {"success": True}


class VfUpgradeIgnoreRequest(BaseModel):
    source_type: str
    source_id: int
    ignored: bool


@router.post("/vf-upgrades/ignore")
async def set_vf_upgrade_ignored(body: VfUpgradeIgnoreRequest, db: AsyncSession = Depends(get_db_async)):
    """Ignore (ou reactive) un media entier -- contrairement au dismiss par suggestion,
    ceci arrete le scan de fond pour TOUT le media (toutes saisons/episodes), pas
    seulement la cible exacte deja proposee (voir VfUpgradeIgnoredSeries)."""
    if body.source_type not in ("request", "library_item"):
        raise HTTPException(400, "source_type invalide")

    existing = (
        (
            await db.execute(
                select(VfUpgradeIgnoredSeries).filter(
                    VfUpgradeIgnoredSeries.source_type == body.source_type,
                    VfUpgradeIgnoredSeries.source_id == body.source_id,
                )
            )
        )
        .scalars()
        .first()
    )

    if body.ignored:
        if not existing:
            db.add(VfUpgradeIgnoredSeries(source_type=body.source_type, source_id=body.source_id))
        # Fait disparaitre immediatement les suggestions actives (sans attendre le
        # prochain cycle de scan) -- les etats deja en vol (accepted/downloading/...)
        # sont laisses intacts, un grab en cours ne doit pas etre interrompu.
        await db.execute(
            update(VfUpgradeSuggestion)
            .filter(
                VfUpgradeSuggestion.source_type == body.source_type,
                VfUpgradeSuggestion.source_id == body.source_id,
                VfUpgradeSuggestion.status.in_(("pending", "waiting_release", "failed")),
            )
            .values(status="dismissed")
        )
    elif existing:
        await db.delete(existing)

    await db.commit()
    await publish(
        "vf_upgrade.updated",
        {
            "source_type": body.source_type,
            "source_id": body.source_id,
            "action": "ignore" if body.ignored else "unignore",
        },
        admin_only=True,
    )
    return {"success": True, "ignored": body.ignored}


@router.get("/vf-upgrades/arr-language-config")
async def vf_upgrade_arr_language_config(db: AsyncSession = Depends(get_db_async)):
    """Diagnostic « mon Sonarr/Radarr sait-il recuperer une VF tout seul ? ».

    Repond avec les custom formats francais et les profils reels de chaque instance
    activee (voir services/arr_language_config.py). Une instance dont un profil est
    « native » n'a pas besoin de la recherche interactive de Watchdeck pour la majorite
    de sa bibliotheque : son RSS sync s'en charge en continu, sans appel indexeur.
    """
    # Restreint a Sonarr/Radarr : les autres instances declarees (Prowlarr, par exemple)
    # n'exposent pas /api/v3/customformat et remonteraient un diagnostic « illisible »
    # qui n'a aucun sens pour elles.
    instances = (
        (
            await db.execute(
                select(ArrInstance).filter(ArrInstance.enabled, ArrInstance.arr_type.in_(("sonarr", "radarr")))
            )
        )
        .scalars()
        .all()
    )
    results = []
    for inst in instances:
        entry = {"id": inst.id, "name": inst.name, "arr_type": inst.arr_type}
        try:
            entry.update(await inspect_language_config(inst.url, inst.api_key))
        except Exception as exc:
            logger.warning("Config langue *arr illisible pour '%s': %s", inst.name, exc)
            entry.update({"verdict": "unknown", "error": str(exc)[:300]})
        results.append(entry)
    return {"instances": results, "recommended_custom_format": recommended_custom_format()}


@router.post("/vf-upgrades/arr-language-config/{instance_id}/custom-format")
async def vf_upgrade_install_custom_format(instance_id: int, db: AsyncSession = Depends(get_db_async)):
    """Cree le custom format « VF (Watchdeck) » sur une instance.

    Le score reste a attribuer par l'utilisateur dans son profil : c'est lui qui decide
    si *arr remplacera un fichier VO existant, et ce choix n'appartient pas a Watchdeck.
    """
    inst = (
        (await db.execute(select(ArrInstance).filter(ArrInstance.id == instance_id, ArrInstance.enabled)))
        .scalars()
        .first()
    )
    if not inst:
        raise HTTPException(404, "Instance *arr introuvable ou desactivee")
    payload = recommended_custom_format(await french_language_id(inst.url, inst.api_key))
    try:
        created = await push_custom_format(inst.url, inst.api_key, payload)
    except Exception as exc:
        raise HTTPException(502, f"{inst.name} a refuse le custom format : {exc}") from exc
    return {
        "success": True,
        "custom_format": {"id": created.get("id"), "name": created.get("name")},
        "next_step": (
            f"Attribue-lui un score positif dans les profils de qualite de {inst.name}, "
            "et verifie que « Upgrade Until Custom Format Score » est renseigne."
        ),
    }


@router.get("/vf-upgrades/scan-status", response_model=WorkRecord)
async def vf_upgrade_scan_status():
    return {**vf_upgrade_scan_state, "work": task_work("vf-upgrades", vf_upgrade_scan_state, scan=True)}


@router.get("/vf-upgrades/scan-runs")
async def vf_upgrade_scan_runs(limit: int = Query(default=20, ge=1, le=200), db: AsyncSession = Depends(get_db_async)):
    """Historique des cycles du scanner d'ameliorations VF (voir VfUpgradeScanRun) --
    complementaire de /scan-status qui ne donne que l'etat instantane du cycle en cours."""
    rows = (
        (await db.execute(select(VfUpgradeScanRun).order_by(VfUpgradeScanRun.started_at.desc()).limit(limit)))
        .scalars()
        .all()
    )
    return {
        "runs": [
            {
                "id": row.id,
                "started_at": _iso_utc(row.started_at),
                "finished_at": _iso_utc(row.finished_at),
                "status": row.status,
                "trigger": row.trigger,
                "tasks_total": row.tasks_total,
                "tasks_scanned": row.tasks_scanned,
                "tasks_errored": row.tasks_errored,
                "suggestions_found": row.suggestions_found,
                "error": row.error,
            }
            for row in rows
        ]
    }


@router.get("/vf-upgrades/scan-runs/{run_id}/items")
async def vf_upgrade_scan_run_items(run_id: int, db: AsyncSession = Depends(get_db_async)):
    """Detail par media d'un cycle de scan (voir VfUpgradeScanRunItem) -- utilise en
    complement de /scan-runs pour afficher, au clic sur un cycle, la progression en
    direct (cycle en cours) ou le detail complet (cycle termine)."""
    run = (await db.execute(select(VfUpgradeScanRun).filter(VfUpgradeScanRun.id == run_id))).scalars().first()
    if not run:
        raise HTTPException(404, "Cycle de scan introuvable")
    items = (
        (
            await db.execute(
                select(VfUpgradeScanRunItem)
                .filter(VfUpgradeScanRunItem.run_id == run_id)
                .order_by(VfUpgradeScanRunItem.started_at.asc(), VfUpgradeScanRunItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "run": {
            "id": run.id,
            "status": run.status,
            "tasks_total": run.tasks_total,
            "tasks_scanned": run.tasks_scanned,
            "tasks_errored": run.tasks_errored,
        },
        "items": [
            {
                "id": item.id,
                "source_type": item.source_type,
                "source_id": item.source_id,
                "scope": item.scope,
                "season_number": item.season_number,
                "episode_number": item.episode_number,
                "title": item.title,
                "status": item.status,
                "release_count": item.release_count,
                "started_at": _iso_utc(item.started_at),
                "finished_at": _iso_utc(item.finished_at),
            }
            for item in items
        ],
    }
