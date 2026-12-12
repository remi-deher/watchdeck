"""Charge de fond : les passages planifiés ne réveillent l'interface que s'ils changent
quelque chose, la télémétrie rapide reste discrète, qBittorrent garde sa session."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app import jobs, write_tracker
from app.database import async_database_url
from app.services import arr_catalog, download_clients
from tests import async_support
from tests.test_jobs_realtime import FakeRedis


def _event_types(publish_mock) -> list[str]:
    return [call.args[0] for call in publish_mock.await_args_list]


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("UPDATE media_requests SET has_vf=$1 WHERE media_requests.id = $2", True),
        ('INSERT INTO "library_items" (title) VALUES ($1)', True),
        ("DELETE FROM notification_logs WHERE id = $1", True),
        ("WITH x AS (SELECT 1) UPDATE media_requests SET status = $1", True),
        ("SELECT media_requests.id FROM media_requests", False),
        ("INSERT INTO job_run_logs (job) VALUES ($1)", False),
        ("UPDATE sonarr_queue_observations SET seen = $1", False),
    ],
)
def test_only_writes_to_displayed_tables_count(statement, expected):
    assert write_tracker.statement_writes(statement) is expected


@pytest.mark.asyncio
async def test_writes_are_counted_per_task_through_the_async_driver():
    engine = create_async_engine(async_database_url(async_support.test_database_url()), poolclass=NullPool)
    write_tracker.install(engine)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("CREATE TEMP TABLE media_requests_probe (id int)"))
            with write_tracker.track_writes() as reads:
                await conn.execute(text("SELECT 1"))
            with write_tracker.track_writes() as writes:
                await conn.execute(text("INSERT INTO media_requests_probe VALUES (1)"))
            # Hors suivi, rien n'est compté nulle part.
            await conn.execute(text("INSERT INTO media_requests_probe VALUES (2)"))
            await conn.rollback()
    finally:
        await engine.dispose()
    assert reads == [0]
    assert writes == [1]


@pytest.mark.asyncio
async def test_scheduled_pass_without_change_announces_nothing():
    redis = FakeRedis()
    publish_mock = AsyncMock()
    with patch("app.jobs.publish", new=publish_mock), patch("app.jobs._log_job_run", new=AsyncMock()):
        await jobs._run(
            {"redis": redis},
            "new-vff",
            AsyncMock(return_value=None),
            interval_seconds=60,
            event_type="request.updated",
        )
    assert "request.updated" not in _event_types(publish_mock)
    # Télémétrie d'une minute : ni « en cours » ni « terminé » n'est annoncé.
    assert "job.updated" not in _event_types(publish_mock)


@pytest.mark.asyncio
async def test_scheduled_pass_that_reports_a_change_is_announced():
    redis = FakeRedis()
    publish_mock = AsyncMock()
    with patch("app.jobs.publish", new=publish_mock), patch("app.jobs._log_job_run", new=AsyncMock()):
        await jobs._run(
            {"redis": redis},
            "new-vff",
            AsyncMock(return_value={"changed": 1}),
            interval_seconds=60,
            event_type="request.updated",
        )
    assert "request.updated" in _event_types(publish_mock)


@pytest.mark.asyncio
async def test_manual_run_and_heartbeat_events_are_always_announced():
    redis = FakeRedis()
    publish_mock = AsyncMock()
    with patch("app.jobs.publish", new=publish_mock), patch("app.jobs._log_job_run", new=AsyncMock()):
        await jobs._run(
            {"redis": redis}, "new-vff", AsyncMock(return_value=None), force=True, event_type="request.updated"
        )
        await jobs._run(
            {"redis": redis},
            "sonarr-queue-monitor",
            AsyncMock(return_value={}),
            interval_seconds=60,
            event_type="download.updated",
        )
    types = _event_types(publish_mock)
    assert "request.updated" in types
    assert "download.updated" in types


@pytest.mark.asyncio
async def test_quiet_job_announces_failure_and_recovery():
    redis = FakeRedis()
    publish_mock = AsyncMock()
    with patch("app.jobs.publish", new=publish_mock), patch("app.jobs._log_job_run", new=AsyncMock()):
        with pytest.raises(RuntimeError):
            await jobs._run(
                {"redis": redis}, "playback-activity", AsyncMock(side_effect=RuntimeError("Plex")), interval_seconds=10
            )
        failed = [call.args[1]["status"] for call in publish_mock.await_args_list if call.args[0] == "job.updated"]
        redis.values.pop("watchdeck:jobs:last-scheduled:playback-activity", None)
        await jobs._run({"redis": redis}, "playback-activity", AsyncMock(return_value={}), interval_seconds=10)
        await_count = publish_mock.await_count
        redis.values.pop("watchdeck:jobs:last-scheduled:playback-activity", None)
        await jobs._run({"redis": redis}, "playback-activity", AsyncMock(return_value={}), interval_seconds=10)
    statuses = [call.args[1]["status"] for call in publish_mock.await_args_list if call.args[0] == "job.updated"]
    assert failed == ["failed"]
    assert statuses == ["failed", "complete"]
    assert publish_mock.await_count == await_count


@pytest.mark.parametrize(("interval", "window"), [(10, 8), (60, 55), (300, 295), (3600, 3595)])
def test_due_window_leaves_room_for_queue_latency(interval, window):
    assert jobs._due_window(interval) == window


@pytest.mark.asyncio
async def test_playback_collection_slows_down_when_idle_and_websocket_listens(monkeypatch):
    seen = []

    async def fake_run(ctx, name, function, **kwargs):
        seen.append(kwargs["interval_seconds"])
        return {}

    monkeypatch.setattr(jobs, "_run", fake_run)
    from app.services import playback_activity, plex_activity_ws

    monkeypatch.setattr(playback_activity, "playback_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(plex_activity_ws, "covers_all_servers", lambda: True)
    await jobs.job_playback_activity({})
    monkeypatch.setattr(playback_activity, "playback_busy", AsyncMock(return_value=True))
    await jobs.job_playback_activity({})
    monkeypatch.setattr(playback_activity, "playback_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(plex_activity_ws, "covers_all_servers", lambda: False)
    await jobs.job_playback_activity({})
    assert seen == [60, 10, 10]


def test_websocket_coverage_requires_every_followed_server(monkeypatch):
    from app.services import plex_activity_ws as ws

    monkeypatch.setattr(ws, "_listening", {None})
    monkeypatch.setattr(ws, "_wanted_secondary", {7})
    assert not ws.covers_all_servers()
    monkeypatch.setattr(ws, "_listening", {None, 7})
    assert ws.covers_all_servers()
    monkeypatch.setattr(ws, "_listening", set())
    monkeypatch.setattr(ws, "_wanted_secondary", set())
    assert not ws.covers_all_servers()


@pytest.mark.asyncio
async def test_qbittorrent_session_is_reused_then_renewed_after_forbidden():
    with patch("app.services.download_clients.qbittorrent_login", new=AsyncMock(return_value="sid-1")) as do_login:
        first = await download_clients.qbittorrent_auth_cookies(None, "http://seedbox:8080", "u", "p")
        second = await download_clients.qbittorrent_auth_cookies(None, "http://seedbox:8080/", "u", "p")
        assert first == second == {"SID": "sid-1"}
        assert do_login.await_count == 1

        forbidden = MagicMock(status_code=403)
        forbidden.request.url.path = "/api/v2/torrents/info"
        forbidden.request.url.__str__ = lambda self: "http://seedbox:8080/api/v2/torrents/info"
        await download_clients._forget_on_forbidden(forbidden)
        await download_clients.qbittorrent_auth_cookies(None, "http://seedbox:8080", "u", "p")
        assert do_login.await_count == 2

        # Un autre mot de passe est une autre session.
        await download_clients.qbittorrent_auth_cookies(None, "http://seedbox:8080", "u", "other")
        assert do_login.await_count == 3


@pytest.mark.asyncio
async def test_qbittorrent_statuses_are_read_in_one_request():
    answer = MagicMock(status_code=200)
    answer.raise_for_status = MagicMock()
    answer.json.return_value = [
        {"hash": "AAA", "name": "A", "progress": 1.0, "state": "uploading"},
        {"hash": "bbb", "name": "B", "progress": 0.5, "state": "downloading"},
    ]
    with (
        patch("app.services.download_clients.qbittorrent_auth_cookies", new=AsyncMock(return_value={})),
        patch("httpx.AsyncClient.get", new=AsyncMock(return_value=answer)) as get,
    ):
        statuses = await download_clients.get_torrent_statuses("qbittorrent", "http://q", "", "", ["aaa", "BBB", "ccc"])
    assert get.await_count == 1
    assert get.await_args.kwargs["params"] == {"hashes": "aaa|bbb|ccc"}
    assert statuses["aaa"]["progress"] == 100.0
    assert statuses["bbb"]["status"] == "downloading"
    assert "ccc" not in statuses


@pytest.mark.asyncio
async def test_catalog_drops_display_fields_nobody_reads():
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = [
        {"id": 1, "tvdbId": 9, "title": "S", "overview": "long", "alternateTitles": [{"title": "x"}], "seasons": []}
    ]
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch.object(arr_catalog, "ArrClient", return_value=client):
        catalog = await arr_catalog.get_catalog("sonarr", "http://sonarr", "key")
    assert catalog == [{"id": 1, "tvdbId": 9, "title": "S", "seasons": []}]


@pytest.mark.asyncio
async def test_stale_marked_orphans_are_served_while_refreshing(monkeypatch):
    from app.cache import cache
    from app.services import arr_orphans

    await cache.set_json(
        arr_orphans._ORPHAN_SHOWS_CACHE_KEY, {"value": [{"id": "old"}], "cached_at": time.time()}, ttl_seconds=900
    )
    await arr_orphans.mark_orphans_stale("sonarr")
    entry = await cache.get_json(arr_orphans._ORPHAN_SHOWS_CACHE_KEY)
    assert entry == {"value": [{"id": "old"}], "cached_at": 0}
