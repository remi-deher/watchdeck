"""Règles communes de priorité entre *Arr et téléchargement direct."""

from sqlalchemy.future import select

from ..models import ArrInstance, MediaRequest, PlexUser


def arr_type_for_media(media_type: str) -> str:
    return "sonarr" if media_type == "show" else "radarr"


def searching_instance(instance: ArrInstance | None, enabled: list[ArrInstance]) -> ArrInstance | None:
    """L'instance qui lance vraiment la recherche : le mandataire d'une suiveuse.

    Une suiveuse ne cherche jamais (deux recherches sur une seedbox partagee = deux
    telechargements) ; elle recoit le media apres import. Mandataire desactive : la
    suiveuse reprend la main, faute de mieux.
    """
    if instance is None or instance.leader_id is None:
        return instance
    leader = next((i for i in enabled if i.id == instance.leader_id and i.arr_type == instance.arr_type), None)
    return leader or instance


def pick_media_arr(enabled: list[ArrInstance], arr_type: str) -> ArrInstance | None:
    """Sans choix explicite : l'instance par defaut, sinon la premiere qui ne suit personne."""
    candidates = sorted((i for i in enabled if i.arr_type == arr_type), key=lambda i: (not i.is_default, i.id))
    chosen = next((i for i in candidates if i.leader_id is None), candidates[0] if candidates else None)
    return searching_instance(chosen, enabled)


async def find_active_media_arr(db, media_type: str, user: PlexUser | None = None) -> ArrInstance | None:
    """Retourne toujours un *Arr compatible avant d'autoriser un client direct.

    Priorité : affectation utilisateur valide, instance par défaut, puis première
    instance active compatible ; une suiveuse cède toujours la place à son mandataire. Une instance active mais non marquée par défaut ne
    doit jamais être contournée au profit de Prowlarr/qBittorrent.
    """
    expected_type = arr_type_for_media(media_type)
    assigned_id = None
    if user:
        assigned_id = user.sonarr_instance_id if expected_type == "sonarr" else user.radarr_instance_id
    instances = list(
        (await db.execute(select(ArrInstance).filter(ArrInstance.arr_type == expected_type, ArrInstance.enabled)))
        .scalars()
        .all()
    )
    if assigned_id:
        assigned = (
            (
                await db.execute(
                    select(ArrInstance).filter(
                        ArrInstance.id == assigned_id,
                        ArrInstance.arr_type == expected_type,
                        ArrInstance.enabled,
                    )
                )
            )
            .scalars()
            .first()
        )
        if assigned:
            return searching_instance(assigned, instances)

    return pick_media_arr(instances, expected_type)


async def active_arr_for_request(db, request_id: int | None) -> ArrInstance | None:
    if not request_id:
        return None
    request = (await db.execute(select(MediaRequest).filter(MediaRequest.id == request_id))).scalars().first()
    if not request:
        return None
    return await find_active_media_arr(db, request.media_type)
