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
from ..models import ArrInstance
from . import arr_common, radarr, sonarr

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


async def _relay_to(follower: ArrInstance, item: dict) -> bool:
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
        return False
    return await arr_common.run_search_command(
        follower.url,
        follower.api_key,
        product=follower.arr_type.capitalize(),
        command=REFRESH_COMMAND,
        payload={},
        log_context=f"relais vers {follower.name}",
    )


async def relay_import(leader_id: int | None, arr_type: str, item: dict) -> dict[int, bool]:
    """Ajoute `item` (titre, année, tmdb_id / tvdb_id) sur chaque suiveuse de `leader_id`.

    Retourne, par suiveuse, si le relais a abouti. Une suiveuse injoignable n'empêche pas
    les autres ; l'échec est journalisé.
    """
    async with AsyncSessionLocal() as db:
        followers = await followers_of(db, leader_id, arr_type)
    results: dict[int, bool] = {}
    for follower in followers:
        try:
            results[follower.id] = await _relay_to(follower, item)
        except Exception as e:
            logger.warning(f"Relais de '{item.get('title')}' vers {follower.name} impossible : {e}")
            results[follower.id] = False
        if results[follower.id]:
            logger.info(f"'{item.get('title')}' relayé vers {follower.name}")
    return results
