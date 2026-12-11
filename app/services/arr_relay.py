"""Relais d'un import du mandataire vers ses instances suiveuses.

Plusieurs *arr partagent un client de téléchargement (seedbox) : seul le mandataire
cherche (voir acquisition_routing). Quand il a importé un média, chaque suiveuse le
reçoit sans recherche et sans surveillance (rien à récupérer par RSS), puis on lui
fait relire tout de suite les téléchargements terminés : elle importe le fichier du
mandataire depuis le client, comme pour un téléchargement à elle.
"""

import logging

from sqlalchemy.future import select

from ..database import AsyncSessionLocal
from ..models import ArrInstance, MediaIssue, MediaRequest
from ..utils import now_utc_naive
from . import arr_common, radarr, sonarr
from .diagnostics import record_event

logger = logging.getLogger(__name__)

REFRESH_COMMAND = "RefreshMonitoredDownloads"


async def followers_of(db, leader_id: int | None, arr_type: str) -> list[ArrInstance]:
    """Suiveuses actives d'une instance ; vide si elle-même en suit une (un seul niveau)."""
    if not leader_id:
        return []
    leader = await db.get(ArrInstance, leader_id)
    if leader is None or leader.arr_type != arr_type or leader.leader_id is not None:
        return []
    return list(
        (
            await db.execute(
                select(ArrInstance).filter(
                    ArrInstance.leader_id == leader_id, ArrInstance.arr_type == arr_type, ArrInstance.enabled
                )
            )
        )
        .scalars()
        .all()
    )


async def _relay_to(follower: ArrInstance, item: dict) -> None:
    """Ajoute le media sur la suiveuse puis lui fait relire ses telechargements ; leve en cas d'echec."""
    if follower.arr_type == "radarr":
        arr_id, _, _ = await radarr.add_movie(
            follower.url,
            follower.api_key,
            follower.quality_profile_id,
            follower.root_folder,
            item,
            minimum_availability=follower.minimum_availability or "released",
            search=False,
            monitored=False,
        )
    else:
        arr_id, already, _ = await sonarr.add_series(
            follower.url,
            follower.api_key,
            follower.quality_profile_id,
            follower.root_folder,
            item,
            search=False,
            monitor_episodes=bool(follower.follower_monitor),
        )
        arr_id = arr_id or already
    if not arr_id:
        raise RuntimeError("média introuvable sur cette instance")
    refreshed = await arr_common.run_search_command(
        follower.url,
        follower.api_key,
        product=follower.arr_type.capitalize(),
        command=REFRESH_COMMAND,
        payload={},
        log_context=f"relais vers {follower.name}",
    )
    if not refreshed:
        raise RuntimeError("relecture des téléchargements refusée")


def _media_filter(model, arr_type: str, item: dict):
    """Meme media, par son identifiant externe (TVDB pour une serie, TMDB pour un film)."""
    if arr_type == "sonarr":
        return model.media_type.in_(("show", "series")), model.tvdb_id == str(item.get("tvdb_id"))
    return model.media_type == "movie", model.tmdb_id == str(item.get("tmdb_id"))


async def _record(db, follower: ArrInstance, arr_type: str, item: dict, error: str | None) -> None:
    """Trace le relais dans le parcours de la demande ; un echec devient un probleme a traiter.

    Un seul probleme ouvert par suiveuse et par media : un nouvel echec le met a jour, une
    reussite le clot.
    """
    if not item.get("tvdb_id" if arr_type == "sonarr" else "tmdb_id"):
        return
    request = (
        (
            await db.execute(
                select(MediaRequest)
                .filter(*_media_filter(MediaRequest, arr_type, item))
                .order_by(MediaRequest.requested_at.desc())
            )
        )
        .scalars()
        .first()
    )
    title = item.get("title") or (request.title if request else "")
    await record_event(
        db,
        category="arr",
        action="relay_failed" if error else "relayed",
        status="error" if error else "success",
        request=request,
        message=f"Relais vers {follower.name} impossible : {error}" if error else f"Relayé vers {follower.name}",
        details={"instance_id": follower.id, "instance": follower.name, "title": title},
    )
    issue = (
        (
            await db.execute(
                select(MediaIssue).filter(
                    MediaIssue.issue_type == "relay",
                    MediaIssue.arr_instance_id == follower.id,
                    MediaIssue.status != "closed",
                    *_media_filter(MediaIssue, arr_type, item),
                )
            )
        )
        .scalars()
        .first()
    )
    if error:
        message = f"{follower.name} n'a pas reçu le média : {error}"
        if issue is None:
            issue = MediaIssue(
                issue_type="relay",
                status="open",
                title=title,
                media_type="show" if arr_type == "sonarr" else "movie",
                tmdb_id=str(item["tmdb_id"]) if item.get("tmdb_id") else None,
                tvdb_id=str(item["tvdb_id"]) if item.get("tvdb_id") else None,
                imdb_id=item.get("imdb_id"),
                request_id=request.id if request else None,
                reporter_name="Watchdeck",
                arr_instance_id=follower.id,
            )
            db.add(issue)
        issue.message = message
        issue.updated_at = now_utc_naive()
    elif issue is not None:
        issue.status = "closed"
        issue.admin_note = issue.admin_note or "Relais réussi."
        issue.updated_at = now_utc_naive()
    await db.commit()


async def relay_one(follower: ArrInstance, item: dict) -> str | None:
    """Relaie vers une suiveuse et consigne le resultat ; retourne l'erreur, ou None."""
    error = None
    try:
        await _relay_to(follower, item)
        logger.info(f"'{item.get('title')}' relayé vers {follower.name}")
    except Exception as e:
        error = str(e) or e.__class__.__name__
        logger.warning(f"Relais de '{item.get('title')}' vers {follower.name} impossible : {error}")
    try:
        async with AsyncSessionLocal() as db:
            await _record(db, follower, follower.arr_type, item, error)
    except Exception as e:
        logger.warning(f"Relais vers {follower.name} : trace impossible ({e})")
    return error


async def relay_import(leader_id: int | None, arr_type: str, item: dict) -> dict[int, bool]:
    """Ajoute `item` (titre, année, tmdb_id / tvdb_id) sur chaque suiveuse de `leader_id`.

    Retourne, par suiveuse, si le relais a abouti. Une suiveuse injoignable n'empêche pas
    les autres ; l'échec devient un problème à traiter (voir `_record`).
    """
    async with AsyncSessionLocal() as db:
        followers = await followers_of(db, leader_id, arr_type)
    return {follower.id: await relay_one(follower, item) is None for follower in followers}
