# Performance Report

All numbers below are **real, measured** on this machine (Apple Silicon, macOS,
PostgreSQL 14, Python 3.14) using `scripts/benchmark.py` against a running server.
Dataset: **100,030 queries** seeded into PostgreSQL. Reproduce with the commands
in each section.

---

## 1. Suggest latency (`GET /suggest`)

Workload: 3,000 requests over realistic growing prefixes of 20 head queries
(`y`, `yo`, `you`, `yout`, …), sampled with repetition to mimic real typing.

```
python3 scripts/benchmark.py latency --url http://localhost:8000 --n 3000
```

**Redis backend** (default — each cache hit is a real Redis `GET` over the network):

| Metric | p50 | **p95** | p99 | mean |
|---|---|---|---|---|
| **Client round-trip** (HTTP incl. localhost overhead) | 0.620 ms | **0.851 ms** | 1.502 ms | 0.669 ms |
| **Server compute** (`took_ms` in the response) | 0.104 ms | **0.205 ms** | 0.359 ms | — |

**In-memory backend** (`CACHE_BACKEND=memory`, no network hop) for comparison:

| Metric | p50 | **p95** | p99 |
|---|---|---|---|
| Client round-trip | 0.442 ms | **0.540 ms** | 0.665 ms |
| Server compute | 0.003 ms | **0.004 ms** | 0.012 ms |

**Reading it:** with Redis, server compute is ~**0.2 ms** at p95 — the cost of the
Redis round-trip on a cache hit. The in-memory backend is ~50× faster in *compute*
(microseconds, a dict lookup) but isn't a real distributed cache. Either way p95
client latency stays well under 1 ms, and neither path depends on how many queries
match the prefix — a miss is one `dict.get(prefix)` on the hashmap index plus a tiny
recency blend. **Trade-off in one line:** Redis buys a genuine shared, restart-surviving,
horizontally-shardable cache for ~0.2 ms per hit.

---

## 2. Cache hit rate

Measured during the same 3,000-request run (cache counters snapshotted before/after):

| Hits | Misses | **Hit rate** |
|---|---|---|
| 2,870 | 130 | **95.67 %** |

**Reading it:** first touch of each distinct prefix is a miss that populates the
cache from the hashmap index; every repeat is a hit until the 30 s TTL expires or a
write invalidates that prefix. Real typeahead traffic is dominated by a small set of
hot prefixes, so a high hit rate is exactly what we expect — and what lets the cache
absorb read load off the index. Per-node hit/miss is available at `GET /cache/stats`.

---

## 3. Write reduction through batching

Identical workload — **2,000 searches across 50 distinct queries** (40× repeats each)
— run twice: once with batching on, once with the synchronous baseline
(`BATCHING_ENABLED=0`).

```
# baseline:   BATCHING_ENABLED=0 uvicorn backend.app:app
# batched:    uvicorn backend.app:app   (default)
python3 scripts/benchmark.py writes --url http://localhost:8000 --searches 2000 --distinct 50
```

| Mode | DB row-writes | Submit time | Flushes |
|---|---|---|---|
| **Synchronous (baseline)** | **2,000** | 2.192 s | — (1 write/search) |
| **Batched** | **99** | 0.348 s | 2 |
| **Improvement** | **20.2× fewer writes** | **~6× faster** | — |

**Reading it:** batching collapses repeated queries — 2,000 searches became **99**
row-writes (≈ the 50 distinct queries, split across 2 flushes). It's also ~6× faster
to submit because `POST /search` no longer blocks on a DB round-trip per request; it
just appends to an in-memory buffer.

### How the reduction scales
The win scales with how repetitive the traffic is: `writes_saved_ratio = searches /
rows_written = 2000/99 = 20.2`. The more a window's searches collapse onto the same
queries, the bigger the cut — at the extreme, a million searches over a small set of
hot queries flush as just a handful of row-writes per window instead of a million.

### The durability trade-off
The buffer is in **RAM**. On a hard crash between flushes, that window's searches are
**lost** — counts under-report by at most one flush interval. We accept this because
counts are approximate popularity signals, not money. The durable fix is a
**write-ahead log**: append each search to an on-disk log *before* buffering and
replay on restart. Note PostgreSQL's own WAL gives real durability for writes that
have **already been flushed** — it does nothing for data still sitting in our buffer.
On a *clean* shutdown we flush the buffer, so only a crash loses data.

---

## 4. Consistent-hashing key distribution

Measures the ring directly (`backend/cache.py`), spreading **100,000 distinct keys**
across the cache nodes — offline, no server needed:

```
python3 scripts/benchmark.py distribution --nodes 3 --vnodes 150 --keys 100000
```

**Load balance** (3 nodes, 150 virtual nodes each; ideal = 33.33 %):

| node-0 | node-1 | node-2 | Max deviation from ideal |
|---|---|---|---|
| 33.53 % | 34.48 % | 31.99 % | **1.34 %** |

**Stability** — fraction of keys that change owner when **one node is removed**:

| Scheme | Keys re-homed |
|---|---|
| **Our consistent-hash ring** | **31.99 %** (≈ 1/N) |
| Naive `hash(key) % N` | **66.51 %** |

**Reading it:** virtual nodes keep the three nodes within ~1.3 % of an even split,
so no node is a hot spot. When a node leaves, our ring moves only the keys that node
owned (~1/N ≈ 32 %) and every other key keeps its home — whereas `hash % N` remaps
**two-thirds** of all keys, cold-starting most of the cache. That stability under
membership change is the whole reason for consistent hashing. Per-node *live* key
counts under real traffic are also visible at `GET /cache/stats`.

---

## Summary

| Requirement | Result |
|---|---|
| p95 suggest latency | **0.85 ms** round-trip / **0.21 ms** server (Redis) · 0.54 / 0.004 ms (memory) |
| Cache hit rate | **95.7 %** |
| Write reduction (batching) | **20.2×** (2,000 → 99), ~6× faster submit |
| Dataset size | **100,030** queries (≥ 100k requirement met) |
| Consistent hashing balance | 3 nodes within **1.34 %** of an even split; node removal re-homes **32 %** of keys vs **66.5 %** for `hash%N` |
