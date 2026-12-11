"""Tests unitaires pour app/services/sonarr.py — Sonarr service.

Tous les appels httpx sont mockés — aucune instance Sonarr réelle n'est requise.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from app.services.sonarr import (
    add_series,
    check_connection,
    get_calendar,
    get_releases,
    get_series_by_id,
    get_series_episode_stats,
    is_series_available,
    lookup_series,
)

URL = "http://sonarr.local:8989"
KEY = "testapikey"
ITEM = {"title": "Breaking Bad", "media_type": "show", "tvdb_id": "81189"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(status_code: int, json_data) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    return resp


def _make_error_response(status_code: int) -> MagicMock:
    resp = _make_response(status_code, {})
    resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
    return resp


# ---------------------------------------------------------------------------
# add_series
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_series_new():
    """Série inexistante → ajoutée, already_existed=False."""
    existing_resp = _make_response(200, [])  # liste vide
    add_resp = _make_response(201, {"id": 42, "titleSlug": "breaking-bad"})

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=existing_resp)
    client_mock.post = AsyncMock(return_value=add_resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        arr_id, already_existed, slug = await add_series(URL, KEY, 1, "/tv", ITEM)

    assert arr_id == 42
    assert already_existed is False
    assert slug == "breaking-bad"


@pytest.mark.asyncio
async def test_get_series_by_id_returns_root_folder_path():
    resp = _make_response(200, {"id": 42, "rootFolderPath": "/tv"})
    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        series = await get_series_by_id(URL, KEY, 42)

    assert series == {"id": 42, "rootFolderPath": "/tv"}


@pytest.mark.asyncio
async def test_get_series_by_id_returns_none_on_404():
    resp = _make_response(404, None)
    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        series = await get_series_by_id(URL, KEY, 999)

    assert series is None


@pytest.mark.asyncio
async def test_add_series_selected_seasons_payload():
    """Selection de saisons -> Sonarr recoit uniquement ces saisons monitorees."""
    existing_resp = _make_response(200, [])
    add_resp = _make_response(201, {"id": 42, "titleSlug": "breaking-bad"})

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=existing_resp)
    client_mock.post = AsyncMock(return_value=add_resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    item = {**ITEM, "seasons": [0, 3]}
    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        await add_series(URL, KEY, 1, "/tv", item)

    payload = client_mock.post.call_args.kwargs["json"]
    assert payload["seasons"] == [
        {"seasonNumber": 0, "monitored": True},
        {"seasonNumber": 3, "monitored": True},
    ]


@pytest.mark.asyncio
async def test_add_series_without_selection_disables_specials():
    """Un ajout par défaut surveille les saisons normales, pas les spéciaux."""
    existing_resp = _make_response(200, [])
    add_resp = _make_response(
        201,
        {
            "id": 42,
            "titleSlug": "breaking-bad",
            "seasons": [
                {"seasonNumber": 0, "monitored": True},
                {"seasonNumber": 1, "monitored": True},
            ],
        },
    )
    update_resp = _make_response(200, add_resp.json.return_value)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=existing_resp)
    client_mock.post = AsyncMock(return_value=add_resp)
    client_mock.put = AsyncMock(return_value=update_resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        await add_series(URL, KEY, 1, "/tv", ITEM)

    update_payload = client_mock.put.call_args.kwargs["json"]
    assert update_payload["seasons"] == [
        {"seasonNumber": 0, "monitored": False},
        {"seasonNumber": 1, "monitored": True},
    ]


@pytest.mark.asyncio
async def test_add_series_already_exists():
    """Série déjà dans Sonarr → retourne l'ID existant, already_existed=True."""
    existing_series = [{"id": 7, "tvdbId": 81189, "titleSlug": "breaking-bad"}]
    existing_resp = _make_response(200, existing_series)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=existing_resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        arr_id, already_existed, slug = await add_series(URL, KEY, 1, "/tv", ITEM)

    assert arr_id == 7
    assert already_existed is True
    assert slug == "breaking-bad"
    client_mock.post.assert_not_called()


@pytest.mark.asyncio
async def test_add_series_no_tvdb_id_lookup_success():
    """Pas de TVDB ID dans l'item → lookup par titre → série ajoutée."""
    item = {"title": "Breaking Bad", "media_type": "show"}  # pas de tvdb_id

    lookup_resp = _make_response(200, [{"tvdbId": 81189, "title": "Breaking Bad"}])
    existing_resp = _make_response(200, [])
    add_resp = _make_response(201, {"id": 99, "titleSlug": "breaking-bad"})

    client_mock = AsyncMock()
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    # GET appelé d'abord pour le lookup, puis pour la liste existante
    client_mock.get = AsyncMock(side_effect=[lookup_resp, existing_resp])
    client_mock.post = AsyncMock(return_value=add_resp)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        arr_id, already_existed, slug = await add_series(URL, KEY, 1, "/tv", item)

    assert arr_id == 99
    assert already_existed is False


@pytest.mark.asyncio
async def test_add_series_no_tvdb_id_lookup_fails():
    """Pas de TVDB ID et lookup échoue → retourne (None, False, None)."""
    item = {"title": "Série Introuvable", "media_type": "show"}

    client_mock = AsyncMock()
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)
    client_mock.get = AsyncMock(side_effect=Exception("timeout"))

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        arr_id, already_existed, slug = await add_series(URL, KEY, 1, "/tv", item)

    assert arr_id is None
    assert already_existed is False
    assert slug is None


# ---------------------------------------------------------------------------
# is_series_available
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_series_available_true():
    """episodeFileCount > 0 → disponible."""
    series_data = {
        "id": 7,
        "titleSlug": "breaking-bad",
        "statistics": {"episodeFileCount": 5},
    }
    resp = _make_response(200, series_data)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        available, arr_id, slug = await is_series_available(URL, KEY, arr_id=7)

    assert available is True
    assert arr_id == 7
    assert slug == "breaking-bad"


@pytest.mark.asyncio
async def test_is_series_available_false():
    """episodeFileCount == 0 → non disponible."""
    series_data = {
        "id": 7,
        "titleSlug": "breaking-bad",
        "statistics": {"episodeFileCount": 0},
    }
    resp = _make_response(200, series_data)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        available, arr_id, slug = await is_series_available(URL, KEY, arr_id=7)

    assert available is False


@pytest.mark.asyncio
async def test_get_series_episode_stats_includes_per_season_breakdown():
    """Le tableau seasons[] deja present dans la reponse Sonarr (statistics par saison)
    doit etre expose, pas jete comme avant -- saison 0 incluse si surveillee."""
    series_data = {
        "id": 7,
        "titleSlug": "breaking-bad",
        # Sonarr's global counters include the two downloaded specials. The
        # Availability counters must be based on monitored seasons only.
        "statistics": {"episodeFileCount": 8, "episodeCount": 8, "totalEpisodeCount": 15},
        "seasons": [
            {
                "seasonNumber": 0,
                "monitored": True,
                "statistics": {"episodeFileCount": 2, "episodeCount": 2, "totalEpisodeCount": 2},
            },
            {
                "seasonNumber": 1,
                "monitored": True,
                "statistics": {"episodeFileCount": 6, "episodeCount": 6, "totalEpisodeCount": 6},
            },
            {
                "seasonNumber": 2,
                "monitored": True,
                "statistics": {"episodeFileCount": 0, "episodeCount": 0, "totalEpisodeCount": 7},
            },
            {
                "seasonNumber": 3,
                "monitored": False,
                "statistics": {"episodeFileCount": 4, "episodeCount": 4, "totalEpisodeCount": 4},
            },
            {"seasonNumber": 4, "statistics": {"episodeFileCount": 99, "episodeCount": 99, "totalEpisodeCount": 99}},
        ],
    }
    resp = _make_response(200, series_data)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        stats = await get_series_episode_stats(URL, KEY, arr_id=7)

    assert stats["episode_file_count"] == 8
    assert stats["seasons"] == [
        {"season_number": 0, "episode_file_count": 2, "episode_count": 2, "total_episode_count": 2},
        {"season_number": 1, "episode_file_count": 6, "episode_count": 6, "total_episode_count": 6},
        {"season_number": 2, "episode_file_count": 0, "episode_count": 0, "total_episode_count": 7},
    ]


@pytest.mark.asyncio
async def test_is_series_available_not_found():
    """Série introuvable dans Sonarr → (False, None, None)."""
    resp = _make_response(404, {})
    resp.raise_for_status.side_effect = Exception("404")

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        available, arr_id, slug = await is_series_available(URL, KEY, arr_id=999)

    assert available is False
    assert arr_id is None


@pytest.mark.asyncio
async def test_is_series_available_by_tvdb_id():
    """Recherche par tvdb_id quand arr_id absent."""
    series_list = [
        {"id": 3, "tvdbId": 81189, "titleSlug": "breaking-bad", "statistics": {"episodeFileCount": 2}},
        {"id": 4, "tvdbId": 99999, "titleSlug": "other", "statistics": {"episodeFileCount": 0}},
    ]
    resp = _make_response(200, series_list)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        available, arr_id, slug = await is_series_available(URL, KEY, tvdb_id="81189")

    assert available is True
    assert arr_id == 3


# ---------------------------------------------------------------------------
# test_connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_success():
    resp = _make_response(200, {"version": "3.0.10"})

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        success, msg = await check_connection(URL, KEY)

    assert success is True
    assert "3.0.10" in msg


@pytest.mark.asyncio
async def test_connection_failure():
    client_mock = AsyncMock()
    client_mock.get = AsyncMock(side_effect=Exception("Connection refused"))
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        success, msg = await check_connection(URL, KEY)

    assert success is False
    assert msg == "Exception"


# ---------------------------------------------------------------------------
# get_calendar
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_calendar_success():
    episodes = [
        {
            "seasonNumber": 2,
            "episodeNumber": 5,
            "airDateUtc": "2026-07-10T00:00:00Z",
            "title": "Episode Title",
            "hasFile": False,
            "monitored": True,
            "series": {"title": "Breaking Bad", "tvdbId": 81189},
        }
    ]
    resp = _make_response(200, episodes)

    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=resp)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        result = await get_calendar(URL, KEY, "2026-07-01T00:00:00", "2026-07-31T00:00:00")

    assert len(result) == 1
    assert result[0]["series"]["title"] == "Breaking Bad"
    call_kwargs = client_mock.get.call_args
    assert call_kwargs.kwargs["params"]["includeSeries"] == "true"


@pytest.mark.asyncio
async def test_get_calendar_failure_returns_empty_list():
    client_mock = AsyncMock()
    client_mock.get = AsyncMock(side_effect=Exception("timeout"))
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        result = await get_calendar(URL, KEY, "2026-07-01", "2026-07-31")

    assert result == []


@pytest.mark.asyncio
async def test_get_releases_series_only_fans_out_per_season():
    """Sonarr ne sait pas chercher au niveau de la série entière : sans season_number
    ni episode_id, on doit interroger chaque saison (hors spéciaux) et fusionner."""
    episodes = [
        {"seasonNumber": 0, "episodeNumber": 1},
        {"seasonNumber": 1, "episodeNumber": 1},
        {"seasonNumber": 1, "episodeNumber": 2},
        {"seasonNumber": 2, "episodeNumber": 1},
    ]

    async def fake_arr_common_get_releases(url, api_key, *, params, product, log_context):
        season = params["seasonNumber"]
        return [{"title": f"Release S{season}", "seasonNumber": season}]

    with (
        patch("app.services.sonarr.get_episodes", new=AsyncMock(return_value=episodes)),
        patch("app.services.sonarr.arr_common.get_releases", new=fake_arr_common_get_releases),
    ):
        result = await get_releases(URL, KEY, series_id=42)

    titles = {r["title"] for r in result}
    assert titles == {"Release S1", "Release S2"}


@pytest.mark.asyncio
async def test_get_releases_series_only_failure_returns_empty_list():
    with patch("app.services.sonarr.get_episodes", new=AsyncMock(side_effect=Exception("boom"))):
        result = await get_releases(URL, KEY, series_id=42)

    assert result == []


@pytest.mark.asyncio
async def test_get_releases_series_only_falls_back_to_specials():
    """Une serie composee uniquement de specials (saison 0) doit quand meme etre
    cherchee : sans ce repli, la liste de saisons serait vide et la recherche
    interactive ne renverrait jamais rien pour ce type de serie."""
    episodes = [{"seasonNumber": 0, "episodeNumber": 1}, {"seasonNumber": 0, "episodeNumber": 2}]

    async def fake_get_releases(url, api_key, *, params, product, log_context):
        return [{"title": f"Special S{params['seasonNumber']}"}]

    with (
        patch("app.services.sonarr.get_episodes", new=AsyncMock(return_value=episodes)),
        patch("app.services.sonarr.arr_common.get_releases", new=fake_get_releases),
    ):
        result = await get_releases(URL, KEY, series_id=42)

    assert [r["title"] for r in result] == ["Special S0"]


@pytest.mark.asyncio
async def test_get_releases_series_only_without_episodes_returns_empty_list():
    """Serie sans aucun episode connu de Sonarr : rien a interroger, on ne doit pas
    appeler l'indexeur a vide."""
    called = False

    async def fake_get_releases(*_args, **_kwargs):
        nonlocal called
        called = True
        return []

    with (
        patch("app.services.sonarr.get_episodes", new=AsyncMock(return_value=[])),
        patch("app.services.sonarr.arr_common.get_releases", new=fake_get_releases),
    ):
        result = await get_releases(URL, KEY, series_id=42)

    assert result == []
    assert not called, "Aucune requete ne doit partir vers l'indexeur sans saison a chercher"


def test_queue_record_keeps_release_title():
    """Le nom de la release sert a extraire la qualite et a nommer le fichier bloque."""
    from app.services.sonarr import _normalize_queue_record

    record = _normalize_queue_record({"id": 1, "title": "Show.S01E13.1080p-GRP"}, "Show — S01E13")

    assert record["release_title"] == "Show.S01E13.1080p-GRP"
    assert record["title"] == "Show — S01E13"


@pytest.mark.asyncio
async def test_add_series_for_a_follower_monitors_no_episode():
    """Suiveuse sans surveillance : aucun episode, present ou a venir, n'est surveille."""
    client_mock = AsyncMock()
    client_mock.get = AsyncMock(return_value=_make_response(200, []))
    client_mock.post = AsyncMock(return_value=_make_response(201, {"id": 42}))
    client_mock.put = AsyncMock(return_value=_make_response(202, {"id": 42}))
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.arr_http_client.httpx.AsyncClient", return_value=client_mock):
        await add_series(URL, KEY, 1, "/tv", ITEM, search=False, monitor_episodes=False)

    payload = client_mock.post.call_args.kwargs["json"]
    assert payload["addOptions"] == {"searchForMissingEpisodes": False, "monitor": "none"}
    assert payload["monitorNewItems"] == "none"
