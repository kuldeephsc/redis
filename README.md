# Redis as Cache

A small product API with a deliberately slow database (300 ms per read by default) and Redis in front of it. The app code stays the same in every stage; only the Redis setup grows.

| Stage | Setup | If the primary Redis dies |
|---|---|---|
| 1 | One Redis | The app can fall back to SQLite, but reads are slow. |
| 2 | 1 primary + 2 replicas | Existing cached reads may still work; new cache entries cannot be written until the primary returns. |
| 3 | Stage 2 + 3 Sentinels | Sentinel can promote a replica automatically. |

You need Docker with Compose and Python 3 to run `watch.py`. On Windows PowerShell, use `http://localhost:8000/docs` to try the API instead of the `curl` examples.

## Quick start: see a cache miss, then a hit

From the project root, build and start Stage 1:

```bash
docker compose -f stage1-single.yaml up -d --build
```

Call the same product endpoint twice. The first request loads SQLite and caches the result (`miss`); the second should return the cached result (`hit`):

```bash
curl -i http://localhost:8000/products/1
curl -i http://localhost:8000/products/1
```

Look for `x-cache: miss` on the first response and `x-cache: hit` on the second. You can also open `http://localhost:8000/docs` and execute `GET /products/{product_id}` twice with `product_id` set to `1`.

### Screenshots

First request: cache miss.

![Swagger response showing x-cache miss](docs/images/cache-miss.png)

Second request: cache hit.

![Swagger response showing x-cache hit](docs/images/cache-hit.png)

When finished, stop and remove the Stage 1 containers:

```bash
docker compose -f stage1-single.yaml down
```

## Current setup blockers

The current project files need this fix before the Stage 3 Compose example can run:

- `sentinel.conf` is empty. Stage 3 needs Sentinel configuration for the primary `mycache` at `172.28.5.11:6379`.

The commands below use the filenames that are actually in this folder.

## Stage 1: single instance

After fixing the blockers above, start stage 1:

```bash
docker compose -f stage1-single.yaml up -d --build
curl -i localhost:8000/products/1      # X-Cache: miss, about 300 ms
curl -i localhost:8000/products/1      # X-Cache: hit, a few ms
```

Change a product’s price. The API updates SQLite, then deletes the cached copy:

```bash
curl -X PUT localhost:8000/product/1 \
  -H 'Content-Type: application/json' \
  -d '{"price": 42}'
curl -i localhost:8000/products/1      # miss, with the new price
```

Stop Redis. The app falls back to SQLite and returns `X-Cache: bypass`:

```bash
docker compose -f stage1-single.yaml stop redis-1
curl -i localhost:8000/products/1
docker compose -f stage1-single.yaml down
```

**Problem:** one Redis is a single point of failure.

## Stage 2: replicas kept in sync

```bash
docker compose -f stage2-single.yaml up -d --build
curl localhost:8000/products/1
curl localhost:8000/topology  # reports replica lag
```

The same cached key should be replicated to all three Redis nodes. Replicas do not accept writes:

```bash
docker compose -f stage2-single.yaml exec redis-3 redis-cli get product:1
docker compose -f stage2-single.yaml exec redis-3 redis-cli set x 1  # READONLY error
```

Stop the primary. Product 1 may still be served from a replica, but a missing product cache entry cannot be written until the primary is available:

```bash
docker compose -f stage2-single.yaml stop redis-1
curl -i localhost:8000/products/1
curl -i localhost:8000/products/2
docker compose -f stage2-single.yaml down
```

**Problem:** someone has to promote a replica by hand and reconfigure the app.

## Stage 3: automatic failover with Sentinel

```bash
docker compose -f stage3-single.yaml up -d --build
python3 watch.py
```

`watch.py` sends a product request and a topology request every half second. It prints the cache result, request time, current primary, replica count, and replica lag. You can give it another API base URL as its first argument, for example `python3 watch.py http://localhost:8000`.

Stage 3 cannot start until `sentinel.conf` has valid configuration. Run the watcher in one terminal and the failover commands below in a second terminal.

Once Sentinel is configured, the intended failover demonstration is:

```bash
docker compose -f stage3-single.yaml stop redis-1
# Observe Sentinel promote a replica, then restart the old primary:
docker compose -f stage3-single.yaml start redis-1
docker compose -f stage3-single.yaml down
```

Three Sentinels monitor the primary. When a quorum agrees it is down, they can promote a replica. The app asks Sentinel for the current primary.

## Where to look in the code

`app/cache.py` holds the Redis caching logic:

- **Cache-aside:** read Redis, fall back to SQLite, and store the result with a TTL.
- **Invalidate on write:** delete the cached key after a database update.
- **Stampede lock:** coordinate concurrent cache misses for the same key.
- **TTL jitter:** add a small random amount to expiry times so keys loaded together are less likely to expire together.
- **Circuit breaker:** skip a failed Redis client for a short cooldown instead of repeatedly waiting for connection timeouts.

`app/db.py` creates the SQLite table and seeds products 1–100. Its default database file is `/tmp/shop.db` inside the app container.

## What “in sync” does and does not mean

Redis replication is asynchronous. The primary can answer before replicas confirm a write, so:

- A replica can return an old value briefly.
- A write made just before a primary crash can be lost.
- If a price changes while there is no primary, the old cached price can remain until its TTL expires (60–72 seconds with the current defaults). The update response reports this as `"cache_invalidate": false` if Redis deletion fails.

That is acceptable for a cache because the database holds the source data. Don’t keep the only copy of important data in Redis.

## Before real use

- Set a Redis password and use TLS. This lab has neither; Redis ports are only exposed inside the Docker network.
- Put Redis nodes on different machines. Here, one laptop failure takes out everything.
- Replace SQLite in `app/db.py` with your real database. Its data is inside the app container and resets when that container is removed.

## Ideas to extend it

1. Run two app containers behind Nginx and confirm they share the cache.
2. Graph the hit rate with Prometheus and Grafana.
3. Add Redis Cluster as stage 4. It splits data across several primaries when the cache outgrows one machine. For availability alone, Sentinel is enough.
