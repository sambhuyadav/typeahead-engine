# API Documentation

Base URL (local): `http://localhost:8000`
All responses are JSON. The frontend is served from `/`.

---

## `GET /suggest`

Return up to 10 suggestions whose query starts with the given prefix, ranked by a
recency-aware score (all-time count blended with recent activity).

**Query params**

| Param | Type | Default | Notes |
|---|---|---|---|
| `q` | string | `""` | the prefix being typed |
| `mode` | string | `recency` | `recency` (default, recency-aware) or `basic` (all-time count only) |

**Behaviour / edge cases**
- Empty, missing, or whitespace-only `q` → `200` with `suggestions: []` (never an error).
- Mixed case is normalised (`BEST` == `best`); the dataset is lowercased.
- No match → `200` with `suggestions: []`.
- Ranking (default `mode=recency`): `score = all_time_count + W × decayed_recent`.
  The **displayed `count` is the real all-time count**; the score only decides
  order. For the basic, count-only ranking use **`?mode=basic`** (served straight
  from the precomputed top-K), or set `SUGGEST_RECENCY_WEIGHT=0` globally.

**Response**
```json
{
  "query": "you",
  "count": 1,
  "took_ms": 0.004,
  "source": "blend",          // "cache" | "blend" | "basic" | "empty"
  "suggestions": [
    { "query": "youtube", "count": 22000000 }
  ]
}
```

**Example**
```bash
curl "http://localhost:8000/suggest?q=you"
```

---

## `POST /search`

Record a search and return the dummy response. Increment if the query exists,
insert if new. With batching enabled (default) the write is buffered and applied
on the next flush (eventually consistent); otherwise it is written synchronously.

**Body**
```json
{ "query": "best pg in pune" }
```

**Behaviour**
- Query is normalised (`strip().lower()`).
- Empty/whitespace query → `400 {"detail": "empty query"}`.
- Always returns the contract below on success.

**Response**
```json
{ "message": "Searched" }
```

**Example**
```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"best pg in pune"}'
```

---

## `GET /cache/debug`

Show which cache node owns a prefix key (consistent hashing) and whether it is
currently cached. Peeks **without** disturbing hit/miss counters. `owner_node` is
`redis-<port>` in the default Redis backend (or `cache-<n>` in memory mode).

**Query params:** `prefix` (string)

**Response**
```json
{
  "prefix": "iphone",
  "normalized_key": "iphone",
  "owner_node": "redis-6381",
  "status": "hit"             // "hit" | "miss"
}
```

```bash
curl "http://localhost:8000/cache/debug?prefix=iphone"
# prove our ring decided placement — key lives only on the owner instance:
redis-cli -p 6381 EXISTS iphone   # -> 1   (owner)
redis-cli -p 6379 EXISTS iphone   # -> 0
```

---

## `GET /trending`

Recency-aware trending board: queries being searched a lot *right now*, fading
over time. Memoised in the cache and invalidated when a search may move ranks.
Falls back to all-time popular before any searches (`source: "all_time"`).

**Response**
```json
{
  "source": "recent",         // "recent" | "all_time" | "cache"
  "trending": [
    { "query": "leh to munnar bus", "count": 170,
      "trending_score": 49.93, "recent": 29.97 }
  ]
}
```

---

## Supporting / debug endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | liveness + `queries_loaded` |
| `GET /cache/stats` | aggregate + per-node hits/misses/keys/hit_rate |
| `GET /batch/stats` | `searches_buffered`, `rows_written`, `flushes`, `db_writes_total`, `writes_saved_ratio` |
| `GET /metrics` | consolidated real-time metrics (powers the live dashboard) |

```bash
curl http://localhost:8000/cache/stats
curl http://localhost:8000/batch/stats
curl http://localhost:8000/metrics
```

### `GET /metrics`
Real-time snapshot for the UI dashboard (polled every ~1.5 s). Combines
process, request, cache, batch, and trending stats in one response.
```json
{
  "uptime_s": 18.8,
  "qps": 2.0,                                  // requests/sec over last 5s
  "requests": { "suggest": 7, "search": 3 },
  "suggest_latency_ms": { "p50": 0.004, "p95": 0.045, "p99": 0.06, "samples": 7 },
  "process": { "cpu_pct": 0.5, "memory_mb": 309.4, "pid": 75172, "load_avg_1m": 2.25 },
  "queries_loaded": 100082,
  "cache": { "hit_rate": 0.95, "hits": 120, "misses": 6, "keys": 12, "nodes": [ ... ] },
  "db_writes_total": 1,
  "batch": { "searches_buffered": 3, "rows_written": 1, "flushes": 1,
             "pending_in_buffer": 0, "writes_saved_ratio": 3.0 },
  "trending_active": 0
}
```
