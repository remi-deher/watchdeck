"""Relais d'un import du mandataire vers ses suiveuses."""

from unittest.mock import AsyncMock, patch

import pytest

from app.models import ArrInstance
from app.services import arr_relay


def _inst(**kw):
    base = dict(url="http://x", api_key="k", enabled=True, quality_profile_id=None, root_folder=None)
    return ArrInstance(**{**base, **kw})


@pytest.mark.asyncio
async def test_followers_of_only_lists_enabled_followers_of_a_leader(async_database):
    async with async_database.session_factory() as db:
        leader = _inst(name="Radarr local", arr_type="radarr")
        db.add(leader)
        await db.flush()
        on = _inst(name="Radarr seedbox", arr_type="radarr", leader_id=leader.id)
        off = _inst(name="Radarr off", arr_type="radarr", leader_id=leader.id, enabled=False)
        db.add_all([on, off])
        await db.flush()
        assert [f.id for f in await arr_relay.followers_of(db, leader.id, "radarr")] == [on.id]
        # Une suiveuse ne relaie pas (pas de boucle), ni un type qui ne correspond pas.
        assert await arr_relay.followers_of(db, on.id, "radarr") == []
        assert await arr_relay.followers_of(db, leader.id, "sonarr") == []
        assert await arr_relay.followers_of(db, None, "radarr") == []


@pytest.mark.asyncio
async def test_relay_adds_without_search_then_refreshes_downloads():
    radarr_follower = _inst(id=2, name="Radarr seedbox", arr_type="radarr", minimum_availability="released")
    sonarr_follower = _inst(id=3, name="Sonarr seedbox", arr_type="sonarr", follower_monitor=True)
    with (
        patch.object(arr_relay.radarr, "add_movie", AsyncMock(return_value=(7, False, None))) as add_movie,
        patch.object(arr_relay.sonarr, "add_series", AsyncMock(return_value=(None, True, None))) as add_series,
        patch.object(arr_relay.arr_common, "run_search_command", AsyncMock(return_value=True)) as command,
    ):
        assert await arr_relay._relay_to(radarr_follower, {"title": "Inception", "tmdb_id": 27205}) is True
        assert await arr_relay._relay_to(sonarr_follower, {"title": "Severance", "tvdb_id": 1}) is True

    assert add_movie.call_args.kwargs["search"] is False
    assert add_movie.call_args.kwargs["monitored"] is False
    assert add_series.call_args.kwargs == {"search": False, "monitor_episodes": True}
    assert {c.kwargs["command"] for c in command.call_args_list} == {"RefreshMonitoredDownloads"}


@pytest.mark.asyncio
async def test_relay_import_isolates_a_failing_follower():
    a = _inst(id=2, name="A", arr_type="radarr")
    b = _inst(id=3, name="B", arr_type="radarr")
    with (
        patch.object(arr_relay, "followers_of", AsyncMock(return_value=[a, b])),
        patch.object(arr_relay, "_relay_to", AsyncMock(side_effect=[RuntimeError("down"), True])),
    ):
        assert await arr_relay.relay_import(1, "radarr", {"title": "Inception"}) == {2: False, 3: True}
