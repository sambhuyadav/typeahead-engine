"""
benchmark.py
============
Measures the numbers in the performance report.

Against a RUNNING server (--url):
  1. p50/p95/p99 latency of GET /suggest  (client round-trip AND server compute)
  2. cache hit rate over a realistic typing workload
  3. DB write count under a search workload (compare two runs: batching on vs off)

Offline (no server needed — imports the ring from backend/cache.py directly):
  4. consistent-hashing key distribution: per-node load balance AND the fraction of
     keys re-homed when a node is removed, compared head-to-head with `hash(key) % N`.

USAGE:
  python3 scripts/benchmark.py latency      --url http://localhost:8000 --n 3000
  python3 scripts/benchmark.py writes       --url http://localhost:8000 --searches 2000 --distinct 50
  python3 scripts/benchmark.py distribution --nodes 3 --vnodes 150 --keys 100000
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# Import the ACTUAL ring the app uses, so the distribution numbers measure our real
# implementation (cache.py only depends on the stdlib, so this is import-safe).
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from backend.cache import CacheNode, ConsistentHashRing, _hash  # noqa: E402

random.seed(7)

# A handful of realistic head queries; we type their growing prefixes to mimic a
# user and to create cache hits (repeated prefixes).
SEED_QUERIES = [
    "youtube", "google", "whatsapp web", "weather today", "cricket score",
    "ipl 2025", "amazon", "flipkart", "chatgpt", "java tutorial",
    "python for beginners", "mumbai to pune train", "best pg in bangalore",
    "virat kohli", "sbi net banking", "how to link aadhaar with pan",
    "instagram", "gmail", "netflix", "chicken biryani recipe",
]


def _get(url: str) -> dict:
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


def _post(url: str, body: dict) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req).read()


def _percentile(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round((p / 100) * (len(xs) - 1)))))
    return xs[k]


def build_prefix_pool() -> list[str]:
    """Growing prefixes of each seed query, length 1..min(len,8)."""
    pool = []
    for q in SEED_QUERIES:
        for i in range(1, min(len(q), 8) + 1):
            pool.append(q[:i])
    return pool


def latency(url: str, n: int) -> dict:
    pool = build_prefix_pool()
    before = _get(f"{url}/cache/stats")               # snapshot cache counters

    client_ms, server_ms = [], []
    for _ in range(n):
        q = random.choice(pool)                       # repeats -> cache hits
        t0 = time.perf_counter()
        resp = _get(f"{url}/suggest?q={urllib.parse.quote(q)}")
        client_ms.append((time.perf_counter() - t0) * 1000)
        server_ms.append(resp.get("took_ms", 0.0))

    after = _get(f"{url}/cache/stats")
    d_hits = after["hits"] - before["hits"]
    d_miss = after["misses"] - before["misses"]
    total = d_hits + d_miss
    return {
        "requests": n,
        "client_round_trip_ms": {
            "p50": round(_percentile(client_ms, 50), 3),
            "p95": round(_percentile(client_ms, 95), 3),
            "p99": round(_percentile(client_ms, 99), 3),
            "mean": round(statistics.mean(client_ms), 3),
        },
        "server_compute_ms": {
            "p50": round(_percentile(server_ms, 50), 3),
            "p95": round(_percentile(server_ms, 95), 3),
            "p99": round(_percentile(server_ms, 99), 3),
        },
        "cache": {
            "hits": d_hits, "misses": d_miss,
            "hit_rate": round(d_hits / total, 4) if total else 0.0,
        },
    }


def writes(url: str, searches: int, distinct: int) -> dict:
    """Fire `searches` POST /search across `distinct` queries (heavy repeats),
    then report how many DB row-writes that produced."""
    before = _get(f"{url}/batch/stats")["db_writes_total"]
    queries = [f"benchmark write query {i}" for i in range(distinct)]
    jobs = [queries[i % distinct] for i in range(searches)]
    random.shuffle(jobs)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=20) as ex:
        list(ex.map(lambda q: _post(f"{url}/search", {"query": q}), jobs))
    submit_s = time.perf_counter() - t0

    # Let any pending batch flush (poll until the buffer drains, max ~5s).
    for _ in range(20):
        st = _get(f"{url}/batch/stats")
        if not st.get("batching_enabled") or st.get("pending_in_buffer", 0) == 0:
            if st["db_writes_total"] > before:
                break
        time.sleep(0.25)

    st = _get(f"{url}/batch/stats")
    writes_done = st["db_writes_total"] - before
    return {
        "searches_sent": searches,
        "distinct_queries": distinct,
        "submit_seconds": round(submit_s, 3),
        "db_row_writes": writes_done,
        "batching_enabled": st.get("batching_enabled", False),
        "write_reduction_x": round(searches / writes_done, 2) if writes_done else None,
        "batch_stats": st,
    }


def _gen_keys(m: int) -> list[str]:
    """A pool of `m` distinct prefix-like keys (real seed prefixes + synthetic
    fillers). MD5 uniformises any string, so the exact content doesn't bias the
    result — we just need statistical mass."""
    keys = set(build_prefix_pool())
    while len(keys) < m:
        ln = random.randint(1, 8)
        keys.add("".join(random.choice("abcdefghijklmnopqrstuvwxyz ") for _ in range(ln)))
    return list(keys)


def distribution(nodes: int, vnodes: int, n_keys: int) -> dict:
    """Measure OUR consistent-hash ring (backend/cache.py), offline:
      - load balance: what share of keys each node owns (ideal = 1/N),
      - stability: fraction of keys that change owner when ONE node is removed,
    then contrast that stability with naive `hash(key) % N`. No server required."""
    keys = _gen_keys(n_keys)

    def make_nodes(k: int) -> list[CacheNode]:
        return [CacheNode(node_id=f"node-{i}") for i in range(k)]

    # --- consistent hashing: full ring, then ring with the last node removed ---
    ring_full = ConsistentHashRing(make_nodes(nodes), vnodes)
    owners_full = {k: ring_full.get_node(k).node_id for k in keys}

    counts: dict[str, int] = {f"node-{i}": 0 for i in range(nodes)}
    for owner in owners_full.values():
        counts[owner] += 1

    ring_minus = ConsistentHashRing(make_nodes(nodes - 1), vnodes)
    ch_moved = sum(1 for k in keys if ring_full.get_node(k).node_id != ring_minus.get_node(k).node_id)

    # --- naive modulo for comparison: N slots, then N-1 slots ---
    mod_moved = sum(1 for k in keys if (_hash(k) % nodes) != (_hash(k) % (nodes - 1)))

    ideal = 100.0 / nodes
    balance_pct = {nid: round(100.0 * c / len(keys), 2) for nid, c in counts.items()}
    return {
        "nodes": nodes,
        "vnodes_per_node": vnodes,
        "keys": len(keys),
        "consistent_hashing": {
            "balance_pct": balance_pct,
            "ideal_pct": round(ideal, 2),
            "max_deviation_from_ideal_pct": round(max(abs(p - ideal) for p in balance_pct.values()), 2),
            "keys_rehomed_on_node_removal_pct": round(100.0 * ch_moved / len(keys), 2),
        },
        "modulo_hash_for_comparison": {
            "keys_rehomed_on_node_removal_pct": round(100.0 * mod_moved / len(keys), 2),
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["latency", "writes", "distribution"])
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--n", type=int, default=3000)
    ap.add_argument("--searches", type=int, default=2000)
    ap.add_argument("--distinct", type=int, default=50)
    ap.add_argument("--nodes", type=int, default=3, help="cache nodes (distribution mode)")
    ap.add_argument("--vnodes", type=int, default=150, help="virtual nodes per node")
    ap.add_argument("--keys", type=int, default=100000, help="keys to spread (distribution mode)")
    args = ap.parse_args()

    if args.mode == "latency":
        out = latency(args.url, args.n)
    elif args.mode == "writes":
        out = writes(args.url, args.searches, args.distinct)
    else:
        out = distribution(args.nodes, args.vnodes, args.keys)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
