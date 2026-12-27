"""Send steady traffic and print what the cache does. Standard library only.

Leave this running, then stop a Redis container in another terminal.
"""
import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"


def get(path):
    start = time.perf_counter()
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        body = json.load(r)
        return body, r.headers.get("X-Cache"), (time.perf_counter() - start) * 1000


n = 0
while True:
    n += 1
    try:
        _, source, ms = get(f"/products/{n % 5 + 1}")
        topo, _, _ = get("/topology")
        lag = [r["bytes_behind"] for r in topo.get("replicas", [])]
        print(f"{time.strftime('%H:%M:%S')}  {source:<6} {ms:6.0f} ms  "
              f"primary={topo['primary']}  replicas={len(lag)}  bytes_behind={lag}", flush=True)
    except OSError as exc:
        print(f"{time.strftime('%H:%M:%S')}  REQUEST FAILED: {exc}", flush=True)
    time.sleep(0.5)
