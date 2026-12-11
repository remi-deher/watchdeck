"""Relais d'un import du mandataire vers ses suiveuses."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.future import select

from app.models import ArrInstance, DiagnosticEvent, MediaIssue, MediaRequest
from app.services import arr_relay
from app.services.handling_problem import report_problem
from app.services.operational_projection import build_media_history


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
        await arr_relay._relay_to(radarr_follower, {"title": "Inception", "tmdb_id": 27205})
        await arr_relay._relay_to(sonarr_follower, {"title": "Severance", "tvdb_id": 1})

    assert add_movie.call_args.kwargs["search"] is False
    assert add_movie.call_args.kwargs["monitored"] is False
    assert add_series.call_args.kwargs == {"search": False, "monitor_episodes": True}
    assert {c.kwargs["command"] for c in command.call_args_list} == {"RefreshMonitoredDownloads"}


@pytest.mark.asyncio
async def test_relay_refused_refresh_is_an_error():
    follower = _inst(id=2, name="Radarr seedbox", arr_type="radarr")
    with (
        patch.object(arr_relay.radarr, "add_movie", AsyncMock(return_value=(7, False, None))),
        patch.object(arr_relay.arr_common, "run_search_command", AsyncMock(return_value=False)),
        pytest.raises(RuntimeError),
    ):
        await arr_relay._relay_to(follower, {"title": "Inception", "tmdb_id": 27205})


@pytest.mark.asyncio
async def test_relay_import_isolates_a_failing_follower():
    a = _inst(id=2, name="A", arr_type="radarr")
    b = _inst(id=3, name="B", arr_type="radarr")
    with (
        patch.object(arr_relay, "followers_of", AsyncMock(return_value=[a, b])),
        patch.object(arr_relay, "relay_one", AsyncMock(side_effect=["down", None])),
    ):
        assert await arr_relay.relay_import(1, "radarr", {"title": "Inception"}) == {2: False, 3: True}


@pytest.mark.asyncio
async def test_failed_relay_opens_one_problem_and_success_closes_it(async_database):
    item = {"title": "Inception", "tmdb_id": 27205}
    async with async_database.session_factory() as db:
        follower = _inst(name="Radarr seedbox", arr_type="radarr")
        request = MediaRequest(
            plex_user_id="u1", plex_user="u1", title="Inception", media_type="movie", tmdb_id="27205"
        )
        db.add_all([follower, request])
        await db.commit()

        await arr_relay._record(db, follower, "radarr", item, "timeout")
        await arr_relay._record(db, follower, "radarr", item, "refused")
        issues = (await db.execute(select(MediaIssue).filter(MediaIssue.issue_type == "relay"))).scalars().all()
        assert len(issues) == 1
        issue = issues[0]
        assert (issue.status, issue.arr_instance_id, issue.request_id) == ("open", follower.id, request.id)
        assert "refused" in issue.message
        problem = report_problem(issue, can_retry=True)
        assert problem["urgency"] == "high" and problem["actions"][0]["key"] == "retry"

        await arr_relay._record(db, follower, "radarr", item, None)
        await db.refresh(issue)
        assert issue.status == "closed"

        events = (
            (await db.execute(select(DiagnosticEvent).filter(DiagnosticEvent.request_id == request.id))).scalars().all()
        )
        assert [e.action for e in events] == ["relay_failed", "relay_failed", "relayed"]
        history = build_media_history([], events, [])
        assert {(e["kind"], e["state"]) for e in history} == {("relay", "error"), ("relay", "completed")}
