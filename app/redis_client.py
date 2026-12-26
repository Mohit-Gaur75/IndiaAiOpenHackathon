from __future__ import annotations
import asyncio
import math
import time
from collections import defaultdict
from typing import Any
import redis.asyncio as aioredis
from app.config import settings


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class _InMemoryPubSub:
    def __init__(self, bus: dict[str, set[asyncio.Queue]]):
        self._bus = bus
        self._queues: dict[str, asyncio.Queue] = {}

    async def subscribe(self, *channels: str) -> None:
        for ch in channels:
            q: asyncio.Queue = asyncio.Queue()
            self._queues[ch] = q
            self._bus[ch].add(q)

    async def unsubscribe(self, *channels: str) -> None:
        for ch in channels:
            q = self._queues.pop(ch, None)
            if q is not None:
                self._bus[ch].discard(q)

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 1.0) -> dict | None:
        if not self._queues:
            await asyncio.sleep(timeout)
            return None
        tasks = [asyncio.create_task(q.get()) for q in self._queues.values()]
        done, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        if not done:
            return None
        msg = next(iter(done)).result()
        return msg

    async def close(self) -> None:
        await self.unsubscribe(*list(self._queues.keys()))


class InMemoryRedis:
    """Async Redis-compatible in-memory store for zero-infra local dev & pytest."""

    def __init__(self) -> None:
        self._kv: dict[str, tuple[Any, float | None]] = {}
        self._hashes: dict[str, dict[str, str]] = defaultdict(dict)
        self._lists: dict[str, list[str]] = defaultdict(list)
        self._sets: dict[str, set[str]] = defaultdict(set)
        self._geos: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
        self._pubsub_bus: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._lock = asyncio.Lock()

    def _purge_if_expired(self, key: str) -> bool:
        item = self._kv.get(key)
        if item is None:
            return False
        _, exp = item
        if exp is not None and time.time() >= exp:
            del self._kv[key]
            return False
        return True

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        if not self._purge_if_expired(key):
            return None
        val, _ = self._kv[key]
        return str(val)

    async def set(self, key: str, value: Any, ex: int | None = None, nx: bool = False) -> bool:
        async with self._lock:
            if nx and self._purge_if_expired(key):
                return False
            exp = (time.time() + ex) if ex is not None else None
            self._kv[key] = (str(value), exp)
            return True

    async def setex(self, key: str, seconds: int, value: Any) -> bool:
        return await self.set(key, value, ex=seconds)

    async def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if self._purge_if_expired(k))

    async def delete(self, *keys: str) -> int:
        removed = 0
        for k in keys:
            if k in self._kv:
                del self._kv[k]
                removed += 1
            if k in self._hashes:
                del self._hashes[k]
                removed += 1
            if k in self._lists:
                del self._lists[k]
                removed += 1
            if k in self._sets:
                del self._sets[k]
                removed += 1
        return removed

    async def expire(self, key: str, seconds: int) -> bool:
        if key in self._kv:
            val, _ = self._kv[key]
            self._kv[key] = (val, time.time() + seconds)
            return True
        return False

    async def incr(self, key: str) -> int:
        async with self._lock:
            cur = 0
            exp = None
            if self._purge_if_expired(key):
                val, exp = self._kv[key]
                cur = int(val)
            cur += 1
            self._kv[key] = (str(cur), exp)
            return cur

    async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> int:
        data = dict(mapping or {})
        data.update(kwargs)
        for k, v in data.items():
            self._hashes[key][str(k)] = str(v)
        return len(data)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self._hashes.get(key, {}))

    async def lpush(self, key: str, *values: str) -> int:
        for v in values:
            self._lists[key].insert(0, str(v))
        return len(self._lists[key])

    async def rpop(self, key: str) -> str | None:
        lst = self._lists.get(key)
        if not lst:
            return None
        return lst.pop()

    async def brpop(self, keys: list[str] | str, timeout: float = 1.0) -> tuple[str, str] | None:
        key_list = [keys] if isinstance(keys, str) else list(keys)
        deadline = time.time() + timeout
        while True:
            for k in key_list:
                val = await self.rpop(k)
                if val is not None:
                    return (k, val)
            if time.time() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def llen(self, key: str) -> int:
        return len(self._lists.get(key, []))

    async def sadd(self, key: str, *values: str) -> int:
        before = len(self._sets[key])
        for v in values:
            self._sets[key].add(str(v))
        return len(self._sets[key]) - before

    async def sismember(self, key: str, value: str) -> bool:
        return str(value) in self._sets.get(key, set())

    async def smembers(self, key: str) -> set[str]:
        return set(self._sets.get(key, set()))

    async def geoadd(self, key: str, values: tuple[float, float, str] | list[Any]) -> int:
        # redis-py accepts [lng, lat, member, ...]
        added = 0
        for i in range(0, len(values), 3):
            lng, lat, member = float(values[i]), float(values[i + 1]), str(values[i + 2])
            if member not in self._geos[key]:
                added += 1
            self._geos[key][member] = (lng, lat)
        return added

    async def zrem(self, key: str, *members: str) -> int:
        removed = 0
        geo = self._geos.get(key, {})
        for m in members:
            if m in geo:
                del geo[m]
                removed += 1
        return removed

    async def geosearch(
        self,
        key: str,
        longitude: float,
        latitude: float,
        radius: float,
        unit: str = "km",
        sort: str = "ASC",
        withdist: bool = True,
        withcoord: bool = True,
        count: int | None = None,
    ) -> list[Any]:
        geo = self._geos.get(key, {})
        radius_km = radius / 1000.0 if unit == "m" else radius
        matches = []
        for member, (lng, lat) in geo.items():
            dist = _haversine_km(latitude, longitude, lat, lng)
            if dist <= radius_km:
                matches.append((member, dist, (lng, lat)))
        matches.sort(key=lambda x: x[1], reverse=(sort.upper() == "DESC"))
        if count is not None:
            matches = matches[:count]
        results = []
        for member, dist, coord in matches:
            if withdist and withcoord:
                results.append([member, dist, coord])
            elif withdist:
                results.append([member, dist])
            else:
                results.append(member)
        return results

    async def publish(self, channel: str, message: str) -> int:
        subs = list(self._pubsub_bus.get(channel, set()))
        for q in subs:
            await q.put({"type": "message", "channel": channel, "data": message})
        return len(subs)

    def pubsub(self) -> _InMemoryPubSub:
        return _InMemoryPubSub(self._pubsub_bus)

    async def close(self) -> None:
        return None


_redis_client: Any = None


async def get_redis() -> Any:
    global _redis_client
    if _redis_client is not None:
        return _redis_client

    if settings.USE_MEMORY_REDIS:
        _redis_client = InMemoryRedis()
        return _redis_client

    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await client.ping()
        _redis_client = client
    except Exception:
        # Fallback to in-memory Redis if external Redis isn't reachable
        await client.close()
        _redis_client = InMemoryRedis()
    return _redis_client


def set_redis_client(client: Any) -> None:
    global _redis_client
    _redis_client = client
