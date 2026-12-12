"""Versioned real-time events backed by Redis Streams with a local fallback."""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Any
from weakref import WeakKeyDictionary

from .utils import now_utc

logger = logging.getLogger(__name__)
STREAM_KEY = "watchdeck:events:v1"
EVENT_TYPES = {
    "storage.updated",
    "request.updated",
    "download.updated",
    "health.updated",
    "job.updated",
    "notification.updated",
    "activity.updated",
    "library.analytics.updated",
    "vff.updated",
    "vf_upgrade.updated",
    "fileflows.updated",
    # L'import complet remplace toute la base : les onglets ouverts affichent alors des
    # donnees qui n'existent plus (et, depuis le cache SWR, pourraient les repeindre au
    # prochain montage). Voir le consommateur dans App.vue.
}
_subscribers: set[asyncio.Queue] = set()


_publishers: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[Any, ...], Any]] = WeakKeyDictionary()


def _publisher(url):
    from redis.asyncio import Redis

    pools = _publishers.setdefault(asyncio.get_running_loop(), {})
    key = (url, Redis.from_url)
    if key not in pools:
        pools[key] = Redis.from_url(
            url, encoding="utf-8", decode_responses=True, socket_connect_timeout=2, socket_timeout=2, max_connections=20
        )
    return pools[key]


async def close_publishers():
    for client in _publishers.pop(asyncio.get_running_loop(), {}).values():
        await client.aclose()


def _allowed(event: dict[str, Any], user: dict[str, Any]) -> bool:
    is_admin = bool(user.get("is_owner") or user.get("role") == "admin")
    if event.get("admin_only"):
        return is_admin
    target = event.get("user_id")
    if target is None or is_admin:
        return True
    return str(target) in {str(user.get("id")), str(user.get("plex_user_id"))}


async def publish(
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    user_id: str | int | None = None,
    admin_only: bool = False,
) -> str:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported event type: {event_type}")
    event = {
        "version": 1,
        "type": event_type,
        "occurred_at": now_utc().isoformat(),
        "user_id": user_id,
        "admin_only": admin_only,
        "payload": payload or {},
    }
    raw = json.dumps(event, ensure_ascii=True)
    redis_url = os.getenv("REDIS_URL")
    if redis_url:
        try:
            redis = _publisher(redis_url)
            # Le flux suffit : les lecteurs (voir _StreamHub) le lisent directement.
            event_id = await redis.xadd(STREAM_KEY, {"event": raw}, maxlen=1000, approximate=True)
            return str(event_id)
        except Exception as exc:
            logger.warning("Redis event publish failed; using local subscribers: %s", exc)
    event_id = f"local-{int(now_utc().timestamp() * 1000)}"
    event["id"] = event_id
    for queue in tuple(_subscribers):
        queue.put_nowait(event)
    return event_id


def make_request_payload(req: Any, action: str = "updated") -> dict[str, Any]:
    status_str = req.status.value if hasattr(req.status, "value") else str(req.status)
    return {
        "action": action,
        "request_id": req.id,
        "status": status_str,
        "media_type": getattr(req, "media_type", None),
        "tmdb_id": str(req.tmdb_id) if getattr(req, "tmdb_id", None) is not None else None,
        "tvdb_id": str(req.tvdb_id) if getattr(req, "tvdb_id", None) is not None else None,
        "arr_id": getattr(req, "arr_id", None),
        "arr_instance_id": getattr(req, "arr_instance_id", None),
        "has_vf": getattr(req, "has_vf", None),
        "title": getattr(req, "title", None),
    }


async def publish_request_event(req: Any, action: str = "updated") -> str:
    payload = make_request_payload(req, action)
    user_id = getattr(req, "plex_user_id", None)
    return await publish("request.updated", payload, user_id=user_id)


_HEARTBEAT_SECONDS = 15
_SUBSCRIBER_QUEUE_SIZE = 1000


def _decode(event_id: str, fields: dict) -> dict[str, Any] | None:
    try:
        event = json.loads(fields["event"])
    except (KeyError, TypeError, json.JSONDecodeError):
        return None
    event["id"] = event_id
    return event


def _stream_id(value: str) -> tuple[int, int]:
    millis, _, sequence = value.partition("-")
    return int(millis), int(sequence or 0)


class _StreamHub:
    """Un seul lecteur Redis par processus, redistribué à chaque connexion SSE.

    Avant, chaque onglet ouvert tenait sa propre connexion Redis en `XREAD` bloquant. Le
    lecteur démarre avec le premier abonné et s'arrête avec le dernier.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.queues: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None

    def attach(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_SIZE)
        self.queues.add(queue)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._read())
        return queue

    def detach(self, queue: asyncio.Queue) -> None:
        self.queues.discard(queue)
        if not self.queues and self.task is not None:
            self.task.cancel()
            self.task = None

    async def _read(self) -> None:
        from redis.asyncio import Redis

        redis = Redis.from_url(self.url, encoding="utf-8", decode_responses=True, socket_connect_timeout=2)
        cursor = "$"
        try:
            while self.queues:
                try:
                    rows = await redis.xread({STREAM_KEY: cursor}, count=100, block=_HEARTBEAT_SECONDS * 1000)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Lecture du flux temps reel impossible : %s", exc)
                    await asyncio.sleep(1)
                    continue
                for _, messages in rows or []:
                    for event_id, fields in messages:
                        cursor = event_id
                        event = _decode(event_id, fields)
                        if event is None:
                            continue
                        for queue in tuple(self.queues):
                            try:
                                queue.put_nowait(event)
                            except asyncio.QueueFull:
                                logger.warning("Abonne temps reel trop lent : evenement %s ignore", event_id)
        finally:
            await redis.aclose()


_hubs: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _StreamHub]] = WeakKeyDictionary()


def _hub(url: str) -> _StreamHub:
    hubs = _hubs.setdefault(asyncio.get_running_loop(), {})
    if url not in hubs:
        hubs[url] = _StreamHub(url)
    return hubs[url]


async def _replay(url: str, after: str) -> AsyncIterator[dict[str, Any]]:
    """Évènements du flux postérieurs à `after` (reprise après reconnexion)."""
    redis = _publisher(url)
    cursor = after
    while True:
        rows = await redis.xrange(STREAM_KEY, min=f"({cursor}", count=100)
        if not rows:
            return
        for event_id, fields in rows:
            cursor = event_id
            event = _decode(event_id, fields)
            if event is not None:
                yield event
        if len(rows) < 100:
            return


async def subscribe(last_event_id: str | None, user: dict[str, Any]) -> AsyncIterator[dict[str, Any] | None]:
    """Yield permitted events; ``None`` is a heartbeat."""
    redis_url = os.getenv("REDIS_URL")
    if redis_url:
        hub = _hub(redis_url)
        # Abonné avant la reprise : rien ne se perd entre les deux, les doublons sont écartés.
        queue = hub.attach()
        try:
            last_seen: tuple[int, int] | None = None
            if last_event_id and last_event_id != "$" and not last_event_id.startswith("local-"):
                async for event in _replay(redis_url, last_event_id):
                    last_seen = _stream_id(event["id"])
                    if _allowed(event, user):
                        yield event
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield None
                    continue
                if last_seen is not None and _stream_id(event["id"]) <= last_seen:
                    continue
                if _allowed(event, user):
                    yield event
        finally:
            hub.detach(queue)
    else:
        local: asyncio.Queue = asyncio.Queue(maxsize=100)
        _subscribers.add(local)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(local.get(), timeout=15)
                    if _allowed(event, user):
                        yield event
                except asyncio.TimeoutError:
                    yield None
        finally:
            _subscribers.discard(local)
