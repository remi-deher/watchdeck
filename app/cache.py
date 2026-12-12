"""Small async cache facade with an in-memory fallback.

Redis is optional for local development.  A transient Redis outage must never
make an API request fail, so callers keep the same behaviour with a process
local cache until the connection is available again.
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable
from weakref import WeakValueDictionary

logger = logging.getLogger(__name__)

# Taches de rafraichissement en arriere-plan (voir Cache.get_or_refresh) : conservees
# ici pour eviter que asyncio ne les libere prematurement (une Task sans reference
# gardee peut etre garbage-collectee avant sa fin, avec un warning "Task was destroyed
# but it is pending").
_background_tasks: set[asyncio.Task] = set()
_refreshing_keys: set[str] = set()


def _spawn_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


class Cache:
    def __init__(self) -> None:
        self._memory: dict[str, tuple[str, float]] = {}
        self._redis = None
        self._attempted_connection = False
        self._retry_at = 0.0
        self._connection_lock = asyncio.Lock()
        self._cold_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._max_entries = max(1, int(os.getenv("CACHE_MAX_ENTRIES", "2048")))
        self._max_bytes = max(1, int(os.getenv("CACHE_MAX_BYTES", "16777216")))

    async def _client(self):
        async with self._connection_lock:
            return await self._connect()

    async def _connect(self):
        if self._redis is not None:
            return self._redis
        if time.monotonic() < self._retry_at:
            return None
        self._attempted_connection = True
        url = os.getenv("REDIS_URL")
        if not url:
            return None
        try:
            from redis.asyncio import Redis

            client = Redis.from_url(
                url, encoding="utf-8", decode_responses=True, socket_connect_timeout=1, socket_timeout=1
            )
            await client.ping()
            self._redis = client
            logger.info("Redis cache connected")
        except Exception as exc:
            self._retry_at = time.monotonic() + 10
            if "client" in locals():
                await client.aclose()
            logger.warning("Redis unavailable; using process-local cache: %s", exc)
        return self._redis

    async def _connection_failed(self, client):
        if client is self._redis:
            self._redis = None
            self._retry_at = time.monotonic() + 10
            try:
                await client.aclose()
            except Exception:
                pass

    async def get_json(self, key: str) -> dict[str, Any] | None:
        raw = None
        redis_checked = False
        client = await self._client()
        if client:
            try:
                raw = await client.get(key)
                redis_checked = True
            except Exception as exc:
                await self._connection_failed(client)
                logger.warning("Redis read failed: %s", exc)
        # Quand Redis repond, il est la source de verite partagee entre l'API et le
        # worker. Un MISS peut etre une invalidation faite par l'autre processus : ne
        # surtout pas ressusciter alors la copie memoire locale devenue obsolete.
        if raw is None and not redis_checked:
            memory_item = self._memory.get(key)
            if memory_item and memory_item[1] > time.monotonic():
                raw = memory_item[0]
            elif memory_item:
                self._memory.pop(key, None)
        return self._decode_json(raw)

    async def get_json_many(self, keys: list[str]) -> list[dict[str, Any] | None]:
        """Même contrat que `get_json`, pour plusieurs clés en un seul aller-retour Redis.

        Un MISS Redis ne relit pas la mémoire : une invalidation faite par un autre
        processus doit rester visible. Sans Redis, chaque clé retombe sur la mémoire.
        """
        if not keys:
            return []
        raws: list[Any] = [None] * len(keys)
        redis_checked = False
        client = await self._client()
        if client:
            try:
                raws = list(await client.mget(keys))
                redis_checked = True
            except Exception as exc:
                await self._connection_failed(client)
                logger.warning("Redis read failed: %s", exc)
        if not redis_checked:
            now = time.monotonic()
            for index, key in enumerate(keys):
                memory_item = self._memory.get(key)
                if memory_item and memory_item[1] > now:
                    raws[index] = memory_item[0]
                elif memory_item:
                    self._memory.pop(key, None)
        return [self._decode_json(raw) for raw in raws]

    @staticmethod
    def _decode_json(raw: Any) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None

    async def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        raw = json.dumps(value)
        now = time.monotonic()
        for expired in [k for k, (_, deadline) in self._memory.items() if deadline <= now]:
            self._memory.pop(expired, None)
        self._memory.pop(key, None)
        size = len(raw.encode("utf-8"))
        if ttl_seconds > 0 and size <= self._max_bytes:
            self._memory[key] = (raw, now + ttl_seconds)
        total = sum(len(value.encode("utf-8")) for value, _ in self._memory.values())
        while self._memory and (len(self._memory) > self._max_entries or total > self._max_bytes):
            oldest = next(iter(self._memory))
            total -= len(self._memory.pop(oldest)[0].encode("utf-8"))
        client = await self._client()
        if client:
            try:
                await client.set(key, raw, ex=ttl_seconds)
            except Exception as exc:
                await self._connection_failed(client)
                logger.warning("Redis write failed: %s", exc)

    async def get_or_refresh(
        self,
        key: str,
        soft_ttl_seconds: int,
        hard_ttl_seconds: int,
        compute_sync: Callable[[], Awaitable[Any]],
        compute_background: Callable[[], Awaitable[Any]] | None = None,
    ) -> Any:
        """Sert immediatement la derniere valeur connue (meme perimee, jusqu'a
        hard_ttl_seconds), et lance un recalcul en arriere-plan des qu'elle depasse
        soft_ttl_seconds -- l'appelant ne paie le cout du recalcul en direct qu'au
        tout premier appel (rien encore en cache). Pensee pour les pages qui doivent
        s'afficher "a peu pres fraiches" sans jamais bloquer sur un appel Sonarr/
        Radarr/Plex en direct (voir arr_orphans.py, calendar_api.py, metrics_api.py).

        `compute_background`, si fourni, doit etre autonome (ouvrir sa propre session
        DB, etc.) : la reponse HTTP d'origine est deja partie quand cette tache tourne,
        les ressources liees a la requete (ex: session DB injectee) peuvent deja etre
        fermees. A defaut, `compute_sync` est reutilise (correct uniquement si l'appelant
        n'utilise aucune ressource liee a la requete).
        """
        entry = await self.get_json(key)
        now = time.time()
        if entry is not None and "cached_at" in entry:
            age = now - entry["cached_at"]
            if age >= soft_ttl_seconds and key not in _refreshing_keys:
                _refreshing_keys.add(key)
                _spawn_background(self._refresh_and_release(key, hard_ttl_seconds, compute_background or compute_sync))
            return entry["value"]

        lock = self._cold_locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = await self.get_json(key)
            if entry is not None and "cached_at" in entry:
                return entry["value"]
            async with self._shared_cold_lock(key):
                entry = await self.get_json(key)
                if entry is not None and "cached_at" in entry:
                    return entry["value"]
                async with asyncio.timeout(90):
                    value = await compute_sync()
                    await self.set_json(key, {"value": value, "cached_at": time.time()}, ttl_seconds=hard_ttl_seconds)
                return value

    @asynccontextmanager
    async def _shared_cold_lock(self, key):
        # The lease outlives the bounded computation. Redis releases only our token.
        client = await self._client()
        lock = None
        if client is not None and hasattr(client, "lock"):
            candidate = client.lock("watchdeck:cold-lock:" + key, timeout=120, blocking_timeout=95, thread_local=False)
            try:
                acquired = await candidate.acquire()
            except Exception as exc:
                logger.warning("Redis lock unavailable; using local coordination: %s", exc)
            else:
                if not acquired:
                    raise TimeoutError("Cache computation still running")
                lock = candidate
        try:
            yield
        finally:
            if lock is not None:
                try:
                    await lock.release()
                except Exception:
                    logger.warning("Redis cache lease release failed", exc_info=True)

    async def _refresh_and_release(
        self, key: str, hard_ttl_seconds: int, compute: Callable[[], Awaitable[Any]]
    ) -> None:
        try:
            value = await compute()
            await self.set_json(key, {"value": value, "cached_at": time.time()}, ttl_seconds=hard_ttl_seconds)
        except Exception as exc:
            logger.warning("Rafraichissement en arriere-plan echoue pour %s: %s", key, exc)
        finally:
            _refreshing_keys.discard(key)

    async def mark_stale(self, key: str, hard_ttl_seconds: int) -> None:
        """Rend périmée une entrée de `get_or_refresh` sans l'effacer : le prochain lecteur
        reçoit encore l'ancienne valeur et déclenche le recalcul en arrière-plan."""
        entry = await self.get_json(key)
        if entry is not None and "cached_at" in entry:
            entry["cached_at"] = 0
            await self.set_json(key, entry, ttl_seconds=hard_ttl_seconds)

    async def delete(self, key: str) -> None:
        self._memory.pop(key, None)
        client = await self._client()
        if client:
            try:
                await client.delete(key)
            except Exception as exc:
                logger.warning("Redis delete failed: %s", exc)

    async def delete_prefix(self, prefix: str) -> None:
        for k in list(self._memory.keys()):
            if k.startswith(prefix):
                self._memory.pop(k, None)
        client = await self._client()
        if client:
            try:
                cursor = 0
                while True:
                    cursor, keys = await client.scan(cursor=cursor, match=f"{prefix}*", count=100)
                    if keys:
                        await client.delete(*keys)
                    if cursor == 0:
                        break
            except Exception as exc:
                logger.warning("Redis delete_prefix failed: %s", exc)

    async def close(self) -> None:
        if self._redis:
            await self._redis.aclose()


cache = Cache()
