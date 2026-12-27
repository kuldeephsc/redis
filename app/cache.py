"""Cache-aside on Redis. REDIS_MODE picks the topology; the caching logic never changes.

single    one Redis does everything                          (stage 1)
replica   writes go to the primary, reads go to replicas     (stage 2)
sentinel  same, but Sentinel tells us who the primary is now (stage 3)
"""

import json
import os
import random
import time
import uuid

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisDown
from redis.exceptions import RedisError
from redis.retry import Retry
from redis.sentinel import Sentinel


MODE = os.getenv("REDIS_MODE", "single").lower()
OPTIONS = {
    "decode_responses": True,
    "retry": Retry(NoBackoff(), retries=0),
}
COOLDOWN = float(os.getenv("REDIS_COOLDOWN_SECONDS", "2"))
LOCK_MS = int(os.getenv("REDIS_LOCK_MS", "5000"))
TTL = int(os.getenv("CACHE_TTL_SECONDS", "60"))


# Delete the lock only if we still own it.
UNLOCK = "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end return 0"


def _hosts(name, default=""):
    pairs = [
        host.strip().rsplit(":", 1)
        for host in os.getenv(name, default).split(",")
        if host.strip()
    ]
    return [(host, int(port)) for host, port in pairs]


if MODE == "sentinel":
    _sentinel = Sentinel(
        _hosts("SENTINELS"), sentinel_kwargs=dict(OPTIONS), **OPTIONS
    )
    _name = os.getenv("SENTINEL_PRIMARY_NAME", "mycache")
    writer = _sentinel.master_for(_name)
    readers = [_sentinel.slave_for(_name)]
else:
    _host, _port = _hosts("REDIS_PRIMARY", "localhost:6379")[0]
    writer = Redis(host=_host, port=_port, **OPTIONS)
    readers = [
        Redis(host=host, port=port, **OPTIONS)
        for host, port in _hosts("REDIS_REPLICAS")
    ]


stats = {"hit": 0, "miss": 0, "bypass": 0}
_down_until = {}


def _call(client, command, *args, force=False, **kwargs):
    """Circuit breaker: after an error, skip this client for COOLDOWN seconds.

    Without it, every request would sit through the connection timeouts while Redis is down.
    """
    if not force and time.monotonic() < _down_until.get(client, 0):
        raise RedisDown("skipped, failed a moment ago")
    try:
        return getattr(client, command)(*args, **kwargs)
    except RedisError:
        _down_until[client] = time.monotonic() + COOLDOWN
        raise


def _read(key):
    """Try the replicas in random order, then the primary."""
    error = None
    for client in random.sample(readers, len(readers)) + [writer]:
        try:
            return _call(client, "get", key)
        except RedisError as exc:
            error = exc
    raise error


def get_or_load(key, loader):
    """Return (value, "hit" | "miss" | "bypass"). Works even if Redis is down."""
    token, lock = uuid.uuid4().hex, f"lock:{key}"
    try:
        cached = _read(key)
        if cached is None and not _call(
            writer, "set", lock, token, nx=True, px=LOCK_MS
        ):
            # Someone else is already loading this key. Wait for their result
            # rather than sending the same slow query (cache stampede).
            deadline = time.monotonic() + LOCK_MS / 1000
            while cached is None and time.monotonic() < deadline:
                time.sleep(0.05)
                cached = _read(key)
        if cached is not None:
            stats["hit"] += 1
            return json.loads(cached), "hit"
    except RedisError:
        stats["bypass"] += 1
        return loader(), "bypass"

    try:
        value = loader()
        try:
            # Random extra TTL, so keys loaded together do not all expire together.
            ttl = TTL + random.randint(0, TTL // 5)
            _call(writer, "set", key, json.dumps(value), ex=ttl)
        except RedisError:
            pass
    finally:
        try:
            _call(writer, "eval", UNLOCK, 1, lock, token)
        except RedisError:
            pass  # the lock expires by itself
    stats["miss"] += 1
    return value, "miss"


def invalidate(key) -> bool:
    """Call after a database write. False means the old value may live until its TTL."""
    try:
        _call(writer, "delete", key, force=True)  # always try: skipping would leave stale data
        return True
    except RedisError:
        return False


def topology():
    """Who is primary, and how far behind is each replica (0 bytes = in sync)?"""
    try:
        info = _call(writer, "info", "replication")
        sock = writer.connection_pool.get_connection()
        try:
            address = f"{sock.host}:{sock.port}"
        finally:
            writer.connection_pool.release(sock)
    except RedisError as exc:
        return {"mode": MODE, "primary": None, "error": type(exc).__name__}

    replicas = []
    for i in range(info["connected_slaves"]):
        replica = info[f"slave{i}"]
        replicas.append(
            {
                "address": f"{replica['ip']}:{replica['port']}",
                "state": replica["state"],
                "bytes_behind": info["master_repl_offset"] - replica["offset"],
            }
        )
    return {"mode": MODE, "primary": address, "replicas": replicas}
