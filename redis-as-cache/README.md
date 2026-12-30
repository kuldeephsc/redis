# Redis as Cache

A small product API that sits in front of a deliberately slow database. Each database read waits 300 ms, so Redis is added as a cache to make repeated reads fast.

The app code stays the same in every stage. Only the Redis setup changes, so you can see how each setup handles failures.

## The idea in one picture

```
            ┌──────────────┐
request ──▶ │  app (API)   │
            └──┬───────┬───┘
   1. check    │       │  2. if not cached, read the slow database
      cache    ▼       ▼
          ┌───────┐  ┌────────┐
          │ Redis │  │ SQLite │   (300 ms per read)
          └───────┘  └────────┘
```

- **Hit:** the answer is in Redis. Fast (a few ms).
- **Miss:** the answer is not in Redis. The app reads SQLite, then stores the answer in Redis for next time.

## The three stages

Each stage adds protection against a failing Redis.

| Stage | Setup | What happens if the main Redis dies |
|---|---|---|
| 1 | One Redis | The app falls back to SQLite. Requests still work, but are slow. |
| 2 | One main Redis + two copies (replicas) | Cached reads may still work from a copy. New cache entries can't be written until the main Redis returns. |
| 3 | Stage 2 + three Sentinel watchers | Sentinel promotes a copy to be the new main Redis automatically. |

## Requirements

- Docker with Docker Compose
- Python 3 (only for `watch.py`)

On Windows PowerShell, open `http://localhost:8000/docs` in a browser instead of using the `curl` examples.

## Project files

| File | What it does |
|---|---|
| `stage1-single.yaml` | Starts the app and one Redis. |
| `stage2-single.yaml` | Starts the app, one main Redis, and two replicas. |
| `stage3-single.yaml` | Same as Stage 2, plus three Sentinel watchers. |
| `sentinel.conf` | Sentinel settings: which Redis to watch and how to decide it is down. |
| `watch.py` | Sends steady requests and prints what the cache is doing. |
| `app/main.py` | The API endpoints. |
| `app/cache.py` | The caching logic (see [Where to look in the code](#where-to-look-in-the-code)). |
| `app/db.py` | The SQLite database and its 100 seeded products. |
| `app/Dockerfile` | Recipe for the app's container image. |
| `docs/images/` | Screenshots used below. |

## Quick start: see a cache miss, then a hit

Start Stage 1:

```bash
docker compose -f stage1-single.yaml up -d --build
```

Call the same product endpoint twice:

```bash
curl -i http://localhost:8000/products/1
curl -i http://localhost:8000/products/1
```

Look at the `X-Cache` header:

- First request: `X-Cache: miss` (about 300 ms, read from SQLite).
- Second request: `X-Cache: hit` (a few ms, read from Redis).

You can also open `http://localhost:8000/docs`, run `GET /products/{product_id}` twice, and set `product_id` to `1`.

First request, cache miss:

![Swagger response showing x-cache miss](docs/images/cache-miss.png)

Second request, cache hit:

![Swagger response showing x-cache hit](docs/images/cache-hit.png)

When you're done, stop and remove the containers:

```bash
docker compose -f stage1-single.yaml down
```

## Stage 1: one Redis

Start it:

```bash
docker compose -f stage1-single.yaml up -d --build
```

### Try: change a price

Updating a price saves to SQLite first, then deletes the cached copy. The next read is a miss and shows the new price:

```bash
curl -X PUT localhost:8000/product/1 \
  -H 'Content-Type: application/json' \
  -d '{"price": 42}'

curl -i localhost:8000/products/1   # X-Cache: miss, with price 42
```

### Try: stop Redis

Stop the Redis container. The app still answers by falling back to SQLite, and reports `X-Cache: bypass`:

```bash
docker compose -f stage1-single.yaml stop redis-1
curl -i localhost:8000/products/1   # X-Cache: bypass
docker compose -f stage1-single.yaml down
```

**Problem:** one Redis is a single point of failure. Without it, every request is slow.

## Stage 2: main Redis with replicas

Start it, then check the data and the replication status:

```bash
docker compose -f stage2-single.yaml up -d --build
curl localhost:8000/products/1
curl localhost:8000/topology      # shows the main Redis and replica lag
```

The cached key should be copied to all three Redis nodes. Replicas are read-only:

```bash
docker compose -f stage2-single.yaml exec redis-3 redis-cli get product:1
docker compose -f stage2-single.yaml exec redis-3 redis-cli set x 1   # READONLY error
```

### Try: stop the main Redis

```bash
docker compose -f stage2-single.yaml stop redis-1
curl -i localhost:8000/products/1   # may still be served from a replica
curl -i localhost:8000/products/2   # cannot be cached until the main Redis is back
docker compose -f stage2-single.yaml down
```

**Problem:** a person has to promote a replica by hand and change the app's settings.

## Stage 3: automatic failover with Sentinel

Start the system and the watcher script:

```bash
docker compose -f stage3-single.yaml up -d --build
python3 watch.py
```

`watch.py` sends a product request and a topology request every half second. It prints:

- the cache result (`hit`, `miss`, or `bypass`)
- the request time
- the current primary
- the number of replicas
- how far each replica is behind (`bytes_behind`)

To point it at another address, pass the base URL: `python3 watch.py http://localhost:8000`.

Run `watch.py` in one terminal and the commands below in a second terminal.

### Try: stop the main Redis

```bash
docker compose -f stage3-single.yaml stop redis-1
# Watch the output: Sentinel should promote a replica, and the primary shown should change.
docker compose -f stage3-single.yaml start redis-1   # the old primary rejoins as a replica
docker compose -f stage3-single.yaml down
```

Three Sentinels watch the primary. When two of them agree it is down (a **quorum**), they promote a replica. The app asks Sentinel who the primary is, so it follows the change without a restart.

## Glossary

| Term | Plain meaning |
|---|---|
| **Cache** | A fast copy of data, kept so you don't have to fetch the original each time. |
| **Cache hit / miss** | Hit: the answer was in the cache. Miss: it wasn't, so the database was used. |
| **TTL** | Time to live. How long a cached item lasts before it expires. |
| **Invalidate** | Delete a cached item so the next read fetches fresh data. |
| **Replica** | A copy of a Redis server that follows the main one. |
| **Replication lag** | How far a replica is behind the main server. |
| **Sentinel** | A watcher that detects a dead primary and promotes a replica. |
| **Quorum** | The number of watchers that must agree before taking action. |
| **Failover** | Switching to a new primary after the old one fails. |

## Design

This section has two parts. The **high-level design (HLD)** explains the overall system and the main decisions. The **low-level design (LLD)** explains how the code does it.

### High-level design (HLD)

#### Goals

- Make repeated product reads fast.
- Keep serving requests when Redis fails. Get slower, not broken.
- Recover from a dead primary Redis automatically (Stage 3).

#### Non-goals

- Strong consistency. Cached data can be briefly stale.
- Durable storage in Redis. The database is the source of truth.
- Production security. There are no passwords and no TLS in this lab.

#### Components

| Component | Role | Where it runs |
|---|---|---|
| Client | Sends requests (`curl`, Swagger UI, `watch.py`). | Your machine |
| API app | Serves the endpoints (FastAPI + uvicorn, port 8000). | `app` container |
| Cache layer | Decides hit, miss, or bypass (`app/cache.py`). | Inside the app |
| Primary Redis | Accepts writes and feeds the replicas. | `redis-1` |
| Replicas | Read-only copies of the primary. | `redis-2`, `redis-3` |
| Sentinels | Watch the primary and promote a replica if it dies. | `sentinel-1..3` |
| Database | SQLite file with a 300 ms delay per read (`app/db.py`). | Inside the app container |

#### Deployment (Stage 3)

```
Client ──► app :8000
            │  "who is the primary?"        ┌─ sentinel-1  172.28.5.21
            ├──────────────────────────────►├─ sentinel-2  172.28.5.22
            │                               └─ sentinel-3  172.28.5.23
            │                                       │ watch
            │  writes                               ▼
            ├──────────────►  redis-1  172.28.5.11  (primary)
            │                    │ replicates
            │                    ├──────────►  redis-2  172.28.5.12  (replica)
            │                    └──────────►  redis-3  172.28.5.13  (replica)
            │  reads (replicas first, then primary)
            └──────────────►  (replicas above)

app ──► SQLite  (on a miss, or on bypass)
network "cache": 172.28.5.0/24
```

#### Main flows

**Read (`GET /products/{id}`)**

1. Look for the product in Redis (a replica first, then the primary).
2. **Hit:** return it with `X-Cache: hit`.
3. **Miss:** read SQLite, store the result in Redis with a TTL, return it with `X-Cache: miss`.
4. **Bypass:** Redis is unreachable. Read SQLite and return with `X-Cache: bypass`.

**Write (`PUT /product/{id}`)**

1. Update the price in SQLite.
2. Delete the cached key in Redis.
3. Return whether the delete worked (`cache_invalidate`).

**Failover (Stage 3)**

1. The primary stops answering.
2. Sentinels notice after about 5 seconds (`down-after-milliseconds`).
3. At least 2 of the 3 Sentinels agree it is down (quorum).
4. Sentinel promotes a replica to primary and points the others to it.
5. The app's next Sentinel lookup returns the new primary. No restart is needed.

#### Key decisions and trade-offs

| Decision | Why | Trade-off |
|---|---|---|
| **Cache-aside** (the app manages the cache) | The app controls when data is loaded and cached. | The app code must handle misses. |
| **Delete on write**, not update | Deleting avoids racing writes that could store an old value. | The next read after a write is a miss. |
| **Asynchronous replication** | Writes stay fast. | Replicas can lag, and a crash can lose the last writes. |
| **No persistence** (`--save ""`, `--appendonly no`) | Fastest possible writes, and nothing extra on disk. | A restart empties the cache. |
| **LRU eviction** (`allkeys-lru`, 100 MB cap) | Keeps the most-used products in memory. | Rarely used products get evicted and reloaded. |
| **Sentinel**, not Redis Cluster | Adds automatic failover (availability). | It does not split data across machines (no sharding). |
| **Degrade to SQLite** on Redis failure | The API keeps working during an outage. | Requests are slow during the outage. |

#### Failure behavior

| What fails | What the client sees |
|---|---|
| One replica | Reads skip it for 2 seconds (circuit breaker) and use the others. |
| All Redis nodes (Stage 1 or any stage) | `X-Cache: bypass`. Responses are slow but correct. |
| Primary, Stage 2 | No automatic promotion. Cached reads may still hit a replica. Misses are answered from SQLite with `bypass`, and nothing is stored. |
| Primary, Stage 3 | Sentinel promotes a replica. Requests may be slow or fail briefly during the switch. |
| Cache delete fails on `PUT` | `"cache_invalidate": false`. The old price can be served until the TTL (60–72 s) expires. |
| Product does not exist | `404`, with the `X-Cache` header still set. |

### Low-level design (LLD)

#### API endpoints

| Method and path | Success | Errors | Notes |
|---|---|---|---|
| `GET /products/{product_id}` | `200` with `{"id", "name", "price"}` and `X-Cache` | `404 "No such product"` (with `X-Cache`) | Calls the cache layer. |
| `PUT /product/{product_id}` | `200` with `{"update": true, "cache_invalidate": bool}` | `404 "No such product"` | Body: `{"price": number}`. No invalidation happens when the product is missing. |
| `GET /stats` | Counters: `hit`, `miss`, `bypass` | None | Counts since this app process started. |
| `GET /topology` | `{"mode", "primary", "replicas": [{"address", "state", "bytes_behind"}]}` | Returns `primary: null` and an `error` name if Redis is unreachable | Used by `watch.py`. |

#### Data model

Redis keys:

| Key | Value | TTL |
|---|---|---|
| `product:{id}` | JSON string of the product (or `null`, see known issues) | `60 + random(0..12)` seconds |
| `lock:product:{id}` | Random token (uuid4 hex) | 5 seconds (`REDIS_LOCK_MS`), set with `NX` |

SQLite table:

```sql
CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY, name TEXT, price REAL)
```

On startup, products 1–100 are inserted with `INSERT OR IGNORE`. Restarting the app does not reset prices.

#### Configuration (environment variables)

| Variable | Default | Used by |
|---|---|---|
| `REDIS_MODE` | `single` | `single`, `replica`, or `sentinel`. Picks the topology. |
| `REDIS_PRIMARY` | `localhost:6379` | Primary address in `single` and `replica` modes. |
| `REDIS_REPLICAS` | empty | Comma-separated replica list (`replica` mode). |
| `SENTINELS` | empty | Comma-separated Sentinel list (`sentinel` mode). |
| `SENTINEL_PRIMARY_NAME` | `mycache` | Must match `sentinel monitor` in `sentinel.conf`. |
| `REDIS_COOLDOWN_SECONDS` | `2` | Circuit breaker cooldown. |
| `REDIS_LOCK_MS` | `5000` | Lock lifetime, and the maximum wait for another request's result. |
| `CACHE_TTL_SECONDS` | `60` | Base TTL before jitter is added. |
| `DB_PATH` | `/tmp/shop.db` | SQLite file location. |
| `DB_DELAY_SECOND` | `0.3` | Delay per database read, in seconds. |

#### `get_or_load` (the core algorithm)

Defined in [app/cache.py](app/cache.py).

```
get_or_load(key, loader):
    token = random uuid
    lock  = "lock:" + key
    try:
        cached = read(key)                         # replicas (shuffled), then primary
        if cached is None:
            got_lock = SET lock token NX PX 5000
            if not got_lock:                       # another request is loading it
                repeat for up to 5 s, every 50 ms:
                    cached = read(key)
        if cached is not None:
            hits += 1
            return (json.loads(cached), "hit")
    except RedisError:
        bypass += 1
        return (loader(), "bypass")                # SQLite only

    try:
        value = loader()                           # SQLite, about 300 ms
        try:
            SET key json.dumps(value) EX (60 + random(0..12))
        except RedisError:
            pass                                   # serve the value anyway
    finally:
        try:
            EVAL UNLOCK lock token                 # delete lock only if we own it
        except RedisError:
            pass                                   # the lock expires by itself
    misses += 1
    return (value, "miss")
```

Helpers:

- **`read(key)`** shuffles the replicas, tries each one, then tries the primary. It raises the last error only if every node failed.
- **`_call(client, command, ...)`** is the circuit breaker. After a `RedisError` on a client, it skips that client for `REDIS_COOLDOWN_SECONDS`. Skipped calls raise immediately, without waiting for a network timeout.
- **`UNLOCK`** is a Lua script. It runs as one atomic step on the Redis server: check that the lock still has our token, then delete it. This prevents deleting a lock that another request now owns.
- **`invalidate(key)`** deletes the key on the primary with `force=True`, which skips the circuit breaker so the delete is always attempted. It returns `True` or `False`.
- **`topology()`** reads `INFO replication` from the primary. For each replica, `bytes_behind = master_repl_offset − replica offset`.

#### Sentinel wiring

In `sentinel` mode, `writer = Sentinel.master_for(name)` and `readers = [Sentinel.slave_for(name)]`. Both clients ask Sentinel for the current address, so they follow a failover automatically. In `single` mode, `readers` is empty and every call goes to the one Redis.

#### Known issues found while writing this design

1. **Inconsistent path names.** Reads use `/products/{id}` and writes use `/product/{id}`. Both work, but one name would be clearer.
2. **Missing products are cached.** When the product does not exist, `loader()` returns `None`, and `json.dumps(None)` stores `"null"` with a TTL. Later reads count as `hit` and still return `404`. This may be intended, but it isn't documented.
3. **Stampede wait falls through.** If the wait for another request times out, the code still runs `loader()`. The lock limits duplicate loads, but it doesn't guarantee only one.
4. **Stats are not thread-safe.** The `stats` dict is updated from threads that FastAPI runs for `def` endpoints. Counts can be slightly off under load.
5. **Naming mismatch.** `DB_DELAY_SECOND` is singular, while the other time settings end in `_SECONDS` or `_MS`.
6. **Loader errors become HTTP 500.** If the database raises an error during a miss, the exception is not caught, so the request fails. The lock is still released.

## Where to look in the code

`app/cache.py` holds the caching logic:

- **Cache-aside:** read Redis, fall back to SQLite on a miss, then store the result with a TTL.
- **Invalidate on write:** delete the cached key after a database update.
- **Stampede lock:** when many requests miss on the same key, only one loads from the database; the others wait for its result.
- **TTL jitter:** add a small random amount to each TTL so keys loaded together don't expire together.
- **Circuit breaker:** after a Redis error, skip that server for a short cooldown instead of waiting for timeouts on every request.

`app/db.py` creates the SQLite table and seeds products 1–100. The default database file is `/tmp/shop.db` inside the app container.

## What "in sync" does and does not mean

Redis replication is asynchronous. The primary can confirm a write before the replicas have received it, so:

- A replica can briefly return an old value.
- A write made just before the primary crashes can be lost.
- If a price changes while there is no primary, the old cached price can stay until its TTL expires (60–72 seconds with the default settings). The update response shows `"cache_invalidate": false` when the Redis delete fails.

This is acceptable for a cache, because the database holds the real data. Don't keep the only copy of important data in Redis.

## Before real use

- Set a Redis password and use TLS. This lab has neither. Redis ports are only reachable inside the Docker network.
- Run Redis nodes on different machines. Here, one laptop failure takes everything down.
- Replace SQLite in `app/db.py` with your real database. Its data lives inside the app container and is lost when that container is removed.

## Ideas to extend it

1. Run two app containers behind Nginx and confirm they share the cache.
2. Graph the hit rate with Prometheus and Grafana.
3. Add Redis Cluster as stage 4. It splits data across several primaries when the cache outgrows one machine. For availability alone, Sentinel is enough.
