import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from ..database import get_db_async
from ..dependencies import current_user, require_auth, require_moderator
from ..models import ArrInstance, LibraryItem, MediaIssue, MediaRequest
from ..services import radarr, sonarr
from ..services.handling_problem import (
    RELAY_ISSUE,
    REPORT_TYPES,
    IssueResponse,
    IssuesResponse,
    issue_media_refs,
    report_problem,
)
from ..services.media_ref import media_ref
from ..utils import async_get_or_404, now_utc_naive, wrap_backdrop_proxy, wrap_image_proxy
from .arr_shared import _resolve_arr_instance

logger = logging.getLogger(__name__)

#: Vocabulaire unique des statuts. « resolved » a disparu : l'interface ne l'ecrivait
#: jamais et ne le proposait pas, il faisait doublon avec « closed » (migration 0017).
ISSUE_STATUSES = frozenset({"open", "investigating", "closed"})

router = APIRouter(prefix="/api", tags=["issues"], dependencies=[Depends(require_auth)])


class MediaIssueCreate(BaseModel):
    library_id: Optional[int] = None
    request_id: Optional[int] = None
    issue_type: str = Field(..., min_length=2, max_length=50)
    message: Optional[str] = Field(default=None, max_length=2000)


class MediaIssueUpdate(BaseModel):
    status: Optional[str] = None
    admin_note: Optional[str] = Field(default=None, max_length=2000)


def _serialize_issue(issue: MediaIssue, media_obj=None, *, retry_obj=None, fallback_media=None) -> dict:
    media = media_ref(media_obj)
    if media:
        fallback = media_ref(fallback_media) or {}
        media["poster_url"] = media["poster_url"] or fallback.get("poster_url")
        media["backdrop_url"] = media["backdrop_url"] or fallback.get("backdrop_url")
        media["poster_url"] = wrap_image_proxy(media["poster_url"])
        media["backdrop_url"] = wrap_backdrop_proxy(media["backdrop_url"])
    target = retry_obj or media_obj
    can_retry = bool(target and target.arr_id and target.arr_instance_id)
    if issue.issue_type == RELAY_ISSUE:
        # Relais bloque : on relance le relais vers la suiveuse, pas une recherche.
        can_retry = bool(issue.arr_instance_id)
    return {
        # L'affiche vient du media rattache, pas du signalement : elle est resolue a
        # part (voir `issue_media_refs`) pour eviter une requete par ligne.
        "poster_url": (media or {}).get("poster_url"),
        "media": media,
        "problem": report_problem(issue, can_retry=can_retry),
        "id": issue.id,
        "created_at": issue.created_at.isoformat() if issue.created_at else None,
        "updated_at": issue.updated_at.isoformat() if issue.updated_at else None,
        "status": issue.status,
        "issue_type": issue.issue_type,
        "message": issue.message,
        "reporter_plex_user_id": issue.reporter_plex_user_id,
        "reporter_name": issue.reporter_name,
        "library_item_id": issue.library_item_id,
        "request_id": issue.request_id,
        "title": issue.title,
        "media_type": issue.media_type,
        "admin_note": issue.admin_note,
    }


@router.post("/media/issues", response_model=IssueResponse)
async def create_media_issue(
    body: MediaIssueCreate,
    request: Request,
    db: AsyncSession = Depends(get_db_async),
):
    if not body.library_id and not body.request_id:
        raise HTTPException(400, "library_id or request_id is required")
    if body.issue_type.strip() == RELAY_ISSUE:
        raise HTTPException(422, "Type de signalement réservé à Watchdeck")
    library_item = (
        (await db.execute(select(LibraryItem).filter(LibraryItem.id == body.library_id))).scalars().first()
        if body.library_id
        else None
    )
    media_request = (
        (await db.execute(select(MediaRequest).filter(MediaRequest.id == body.request_id))).scalars().first()
        if body.request_id
        else None
    )
    if body.library_id and not library_item:
        raise HTTPException(404, "Library item not found")
    if body.request_id and not media_request:
        raise HTTPException(404, "Request not found")

    media_obj = library_item or media_request
    user = current_user(request, db)
    issue = MediaIssue(
        issue_type=body.issue_type.strip(),
        message=(body.message or "").strip() or None,
        reporter_plex_user_id=user.get("plex_user_id") if user else None,
        reporter_name=user.get("username") if user else None,
        library_item_id=library_item.id if library_item else None,
        request_id=media_request.id if media_request else None,
        title=media_obj.title,
        media_type=media_obj.media_type,
        tmdb_id=getattr(media_obj, "tmdb_id", None),
        tvdb_id=getattr(media_obj, "tvdb_id", None),
        imdb_id=getattr(media_obj, "imdb_id", None),
    )
    db.add(issue)
    await db.commit()
    await db.refresh(issue)
    return _serialize_issue(
        issue,
        media_obj,
        retry_obj=library_item if library_item and library_item.arr_id else media_request,
        fallback_media=media_request if library_item else None,
    )


@router.get("/media/issues", response_model=IssuesResponse, dependencies=[Depends(require_moderator)])
async def list_media_issues(
    status: Optional[str] = "open",
    issue_type: Optional[str] = None,
    db: AsyncSession = Depends(get_db_async),
):
    """Signalements filtres, avec la liste des types disponibles pour les filtrer.

    `types` couvre toute la table et non la selection courante : choisir un type ne
    doit pas faire disparaitre les autres du menu.
    """
    q = select(MediaIssue)
    # `open` reste le defaut -- c'est ce qu'on veut voir en arrivant --, mais il fallait
    # alors un moyen explicite de demander tout : omettre le parametre renvoyait le
    # defaut, si bien que le filtre « Tous » de l'interface ne montrait que les ouverts.
    if status and status != "all":
        q = q.filter(MediaIssue.status == status)
    if issue_type:
        q = q.filter(MediaIssue.issue_type == issue_type)
    issues = (await db.execute(q.order_by(MediaIssue.created_at.desc()).limit(200))).scalars().all()
    media = await issue_media_refs(db, list(issues))
    types = (await db.execute(select(MediaIssue.issue_type).distinct().order_by(MediaIssue.issue_type))).scalars().all()
    return {
        "items": [
            _serialize_issue(issue, media[issue.id][0], retry_obj=media[issue.id][1], fallback_media=media[issue.id][2])
            for issue in issues
        ],
        "types": [value for value in types if value],
        "type_labels": {value: REPORT_TYPES.get(value, value) for value in types if value},
    }


@router.patch("/media/issues/{issue_id}", response_model=IssueResponse, dependencies=[Depends(require_moderator)])
async def update_media_issue(issue_id: int, body: MediaIssueUpdate, db: AsyncSession = Depends(get_db_async)):
    issue = await async_get_or_404(db, MediaIssue, issue_id, "Issue not found")
    if body.status is not None:
        if body.status not in ISSUE_STATUSES:
            raise HTTPException(400, "Invalid issue status")
        issue.status = body.status
    if body.admin_note is not None:
        issue.admin_note = body.admin_note
    issue.updated_at = now_utc_naive()
    await db.commit()
    await db.refresh(issue)
    media = (await issue_media_refs(db, [issue]))[issue.id]
    return _serialize_issue(issue, media[0], retry_obj=media[1], fallback_media=media[2])


async def _retry_relay(db: AsyncSession, issue: MediaIssue) -> dict:
    """Relance le relais vers la suiveuse ; reussi, le probleme se clot de lui-meme (arr_relay)."""
    from ..services.arr_relay import relay_one

    follower = await db.get(ArrInstance, issue.arr_instance_id) if issue.arr_instance_id else None
    if follower is None or not follower.enabled:
        raise HTTPException(status_code=400, detail="Instance suiveuse introuvable ou désactivée")
    item = {"title": issue.title, "tmdb_id": issue.tmdb_id, "tvdb_id": issue.tvdb_id, "imdb_id": issue.imdb_id}
    error = await relay_one(follower, item)
    if error:
        return {"success": False, "message": f"Relais vers {follower.name} impossible : {error}"}
    return {"success": True, "message": f"Relayé vers {follower.name}"}


@router.post("/media/issues/{issue_id}/retry", dependencies=[Depends(require_moderator)])
async def retry_issue_media_search(issue_id: int, db: AsyncSession = Depends(get_db_async)):
    issue = await async_get_or_404(db, MediaIssue, issue_id, "Issue not found")
    if issue.issue_type == RELAY_ISSUE:
        return await _retry_relay(db, issue)
    arr_id = None
    arr_instance_id = None

    if issue.library_item_id:
        lib_item = (
            (await db.execute(select(LibraryItem).filter(LibraryItem.id == issue.library_item_id))).scalars().first()
        )
        if lib_item:
            arr_id = lib_item.arr_id
            arr_instance_id = lib_item.arr_instance_id

    if not arr_id and issue.request_id:
        req = (await db.execute(select(MediaRequest).filter(MediaRequest.id == issue.request_id))).scalars().first()
        if req:
            arr_id = req.arr_id
            arr_instance_id = req.arr_instance_id

    if not arr_id or not arr_instance_id:
        raise HTTPException(status_code=400, detail="Média non associé à une instance Sonarr/Radarr")

    try:
        if issue.media_type in ("show", "series"):
            inst = await _resolve_arr_instance(db, arr_instance_id, "sonarr")
            success = await sonarr.search_series(inst.url, inst.api_key, arr_id)
        else:
            inst = await _resolve_arr_instance(db, arr_instance_id, "radarr")
            success = await radarr.search_movie(inst.url, inst.api_key, arr_id)
        return {"success": success}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Erreur d'appel *arr : {e}")
