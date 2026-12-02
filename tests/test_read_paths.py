"""Lectures groupées : backoffs Redis, catalogue *arr, épisodes Sonarr, disponibilité."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.cache import Cache
from app.routers.discover_api import _filter_availability


@pytest.mark.asyncio
async def test_get_json_many_reads_memory_together():
    from app.cache import cache

    await cache.set_json("read-a", {"n": 1}, 60)
    await cache.set_json("read-b", {"n": 2}, 60)
    assert await cache.get_json_many(["read-a", "missing", "read-b"]) == [{"n": 1}, None, {"n": 2}]


@pytest.mark.asyncio
async def test_get_json_many_uses_one_mget_and_ignores_stale_memory(monkeypatch):
    local = Cache()
    client = AsyncMock()
    client.mget = AsyncMock(return_value=['{"n": 1}', None])

    async def client_of(_self):
        return client

    monkeypatch.setattr(local, "_client", client_of.__get__(local, Cache))
    local._memory["b"] = ('{"n": 9}', time.monotonic() + 60)

    assert await local.get_json_many(["a", "b"]) == [{"n": 1}, None]
    client.mget.assert_awaited_once_with(["a", "b"])


@pytest.mark.asyncio
async def test_backoff_snapshots_share_one_read():
    from app.cache import cache
    from app.services.vf_upgrade_scanner import get_backoff_snapshots

    await cache.set_json(
        "watchdeck:vf_upgrade:no_result:library_item:1:movie:None:None",
        {"checked_at": "2026-12-02T08:00:00+00:00", "cooldown_hours": 6, "misses": 2},
        60,
    )
    with patch("app.services.vf_upgrade_scanner.cache.get_json_many", wraps=cache.get_json_many) as many:
        snapshots = await get_backoff_snapshots(
            [
                ("library_item", 1, "movie", None, None),
                ("library_item", 2, "movie", None, None),
            ]
        )
    many.assert_awaited_once()
    assert snapshots[0]["misses"] == 2
    assert snapshots[1] is None


@pytest.mark.asyncio
async def test_full_catalog_reads_share_one_download():
    from app.services.arr_common import get_all_media

    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value=[{"id": 3, "title": "Dune"}])
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.arr_catalog.ArrClient", return_value=client):
        first = await get_all_media("http://radarr.example", "key", resource="movie")
        second = await get_all_media("http://radarr.example", "key", resource="movie")
    assert first == second == [{"id": 3, "title": "Dune"}]
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_series_episodes_are_cached_per_series():
    from app.services.sonarr import get_episodes

    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value=[{"id": 8, "seasonNumber": 1}])
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.sonarr.ArrClient", return_value=client):
        first = await get_episodes("http://sonarr.example", "key", 424242)
        second = await get_episodes("http://sonarr.example", "key", 424242)
    assert first == second == [{"id": 8, "seasonNumber": 1}]
    client.get.assert_awaited_once()


def test_discover_availability_is_applied_on_the_page():
    class Presence:
        def __init__(self, plex):
            self.plex = plex

    def page():
        return {
            "items": [
                {"title": "Dans Plex", "availability": Presence("present"), "requested": False},
                {"title": "Demandé", "availability": Presence("absent"), "requested": True},
                {"title": "Nouveau", "availability": Presence("absent"), "requested": False},
            ]
        }

    assert [item["title"] for item in _filter_availability(page(), "available")["items"]] == ["Dans Plex"]
    assert [item["title"] for item in _filter_availability(page(), "requested")["items"]] == ["Demandé"]
    assert [item["title"] for item in _filter_availability(page(), "new")["items"]] == ["Nouveau"]
