"""Routage des demandes : une instance suiveuse cede toujours la recherche a son mandataire."""

import pytest

from app.models import ArrInstance, PlexUser
from app.services.acquisition_routing import find_active_media_arr, pick_media_arr, searching_instance


def _inst(id, arr_type="radarr", leader_id=None, is_default=False):
    return ArrInstance(
        id=id,
        name=f"I{id}",
        arr_type=arr_type,
        url="http://x",
        api_key="k",
        enabled=True,
        leader_id=leader_id,
        is_default=is_default,
    )


def test_searching_instance_returns_the_leader():
    leader, follower = _inst(1), _inst(2, leader_id=1)
    assert searching_instance(follower, [leader, follower]) is leader
    assert searching_instance(leader, [leader, follower]) is leader
    # Mandataire absent (desactive) : la suiveuse reprend la main.
    assert searching_instance(follower, [follower]) is follower
    assert searching_instance(None, []) is None


def test_pick_media_arr_never_picks_a_follower():
    leader, follower = _inst(1), _inst(2, leader_id=1, is_default=True)
    other_type = _inst(3, arr_type="sonarr")
    assert pick_media_arr([follower, leader, other_type], "radarr") is leader
    assert pick_media_arr([other_type], "radarr") is None
    default = _inst(4, is_default=True)
    assert pick_media_arr([leader, follower, default], "radarr") is default


@pytest.mark.asyncio
async def test_user_assigned_to_a_follower_goes_to_its_leader(async_database):
    async with async_database.session_factory() as db:
        leader = ArrInstance(name="Radarr local", arr_type="radarr", url="http://r1", api_key="k", enabled=True)
        db.add(leader)
        await db.flush()
        follower = ArrInstance(
            name="Radarr seedbox", arr_type="radarr", url="http://r2", api_key="k", enabled=True, leader_id=leader.id
        )
        db.add(follower)
        await db.flush()
        user = PlexUser(radarr_instance_id=follower.id)
        assert (await find_active_media_arr(db, "movie", user)).id == leader.id
        assert (await find_active_media_arr(db, "movie")).id == leader.id
