"""
app.py
======
FastAPI application. MILESTONE 1 scope: load the dataset into the index at
startup and serve GET /suggest. Later milestones bolt on /search, the
consistent-hashing cache, trending, and batched writes — the structure here
leaves clean seams for them (a module-level `state` object).

WHY load into memory at startup (vs. querying the DB per keystroke)?
- Typeahead fires on nearly every keystroke; a disk/SQL round-trip per request
  would dominate latency. The suggestion index (a flat prefix->top-K hashmap) is
  rebuilt in RAM from the source of truth. TRADE-OFF: memory + a few seconds of
  startup cost, bought back as low, predictable per-request latency. PostgreSQL
  remains the durable store.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, db
from .batcher import WriteBatcher
from .cache import DistributedCache
from .metrics import Metrics
from .trending import TrendingTracker
from .index import SuggestionIndex

# Cache key under which the computed trending list is memoised (see /trending).
TRENDING_CACHE_KEY = "__trending__"


class AppState:
    """Holds long-lived singletons. One object so later milestones (cache ring,
    batcher) attach here instead of sprinkling globals."""
    def __init__(self) -> None:
        self.index: SuggestionIndex | None = None
        self.cache: DistributedCache | None = None
        self.trending: TrendingTracker | None = None
        self.batcher: WriteBatcher | None = None
        self.metrics: Metrics = Metrics()


state = AppState()


def apply_search_update(query: str, new_count: int, events: int = 1) -> None:
    """Apply ONE query's post-write effects to the in-memory layers: mirror the
    new count into the index, invalidate its cached prefixes, and feed trending.
    Shared by both the synchronous path and the batch flush so the two modes
    behave identically apart from WHEN the DB write happens."""
    assert state.index is not None and state.cache is not None
    assert state.trending is not None
    state.index.set_count(query, new_count)
    state.cache.invalidate_prefixes(query)
    state.trending.record(query, all_time_count=new_count, events=events)


def apply_batch(batch: dict[str, int]) -> None:
    """Flush callback: write the aggregated batch in one transaction, then apply
    each query's in-memory effects. Runs in a worker thread (see batcher.run)."""
    new_counts = db.record_batch(batch)
    for query, delta in batch.items():
        c = new_counts.get(query)
        if c is not None:
            apply_search_update(query, c, events=delta)
    assert state.cache is not None
    state.cache.delete(TRENDING_CACHE_KEY)       # ranks moved -> drop memoised list


def load_index() -> SuggestionIndex:
    """Build the in-memory prefix->top-K hashmap from PostgreSQL (the source of
    truth). Loading from the DB (not the CSV) means the index always matches what
    searches have written."""
    index = SuggestionIndex(k=config.TOP_K, max_prefix_len=config.MAX_PREFIX_LEN)
    t0 = time.perf_counter()
    for query, count in db.load_all():
        index.insert(query, int(count))
    insert_done = time.perf_counter()
    index.build_topk()                          # one pass: prefix -> top-K map
    build_done = time.perf_counter()
    print(
        f"[startup] loaded {len(index):,} queries "
        f"(insert {insert_done - t0:.2f}s, top-K build {build_done - insert_done:.2f}s)"
    )
    return index


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once before serving: seed/open PostgreSQL, then build the in-memory index.
    db.init_db()
    state.index = load_index()
    state.cache = DistributedCache(
        backend=config.CACHE_BACKEND,
        ttl=config.CACHE_TTL_SECONDS,
        n_nodes=config.CACHE_NODES,
        vnodes=config.VNODES_PER_NODE,
        redis_nodes=config.REDIS_NODES,
    )
    print(f"[cache] backend={config.CACHE_BACKEND} nodes={state.cache.node_ids}")
    state.trending = TrendingTracker(
        half_life=config.TRENDING_HALF_LIFE_SECONDS,
        pop_weight=config.TRENDING_POP_WEIGHT,
        min_score=config.TRENDING_MIN_SCORE,
        top_n=config.TRENDING_TOP_N,
    )
    batch_task = None
    if config.BATCHING_ENABLED:
        state.batcher = WriteBatcher(
            batch_size=config.BATCH_SIZE,
            flush_interval=config.FLUSH_INTERVAL_SECONDS,
            apply_fn=apply_batch,
            check_interval=config.FLUSH_CHECK_INTERVAL,
        )
        batch_task = asyncio.create_task(state.batcher.run())
    yield
    # Graceful shutdown: stop the loop and flush whatever is still buffered so we
    # don't lose the last window's searches on a clean stop (a crash still would
    # — that's the durability trade-off documented in batcher.py).
    if state.batcher is not None:
        state.batcher.stop()
        if batch_task is not None:
            batch_task.cancel()
        state.batcher.flush()


app = FastAPI(title="Search Typeahead", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def revalidate_static(request, call_next):
    """Make the browser REVALIDATE the frontend assets instead of silently reusing
    a stale cached copy. Without this, an edited style.css/app.js can keep serving
    the old version until a hard refresh — which makes the page look broken when
    new HTML references classes the old CSS doesn't have. `no-cache` keeps caching
    (via ETag) but forces a freshness check on every load."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".html", ".css", ".js")):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/suggest")
def suggest(
    q: str = Query(default="", description="prefix to autocomplete"),
    mode: str = Query(
        default="recency",
        description="ranking mode: 'recency' (default, recency-aware) or "
                    "'basic' (all-time count only)",
    ),
):
    """Up to TOP_K popular queries starting with prefix `q`, sorted by count.

    Graceful inputs (assignment requirement):
    - missing/empty `q`     -> 200 with empty suggestions (no error).
    - mixed case            -> normalised inside index.suggest (dataset is lower).
    - whitespace-only       -> treated as empty.
    - no match              -> 200 with empty suggestions.

    TWO RANKING MODES on the SAME endpoint (assignment Section 7 — demonstrate the
    difference between the two approaches):
    - mode=basic    -> the 60% baseline: pure all-time count order, served straight
                       from the precomputed top-K. No recency, no blend.
    - mode=recency  -> the +20% version (default): folds time-decayed recent
                       activity into the ranking (see the blend below).
    Exposing both via a query param lets the viva show them side by side without a
    restart, e.g. /suggest?q=you vs /suggest?q=you&mode=basic.
    """
    assert state.index is not None and state.cache is not None
    assert state.trending is not None
    t0 = time.perf_counter()

    # Normalise ONCE to the same key the cache and index both use.
    key = (q or "").strip().lower()
    if not key:
        state.metrics.record_suggest(0.0)
        return JSONResponse(
            {"query": q, "count": 0, "took_ms": 0.0, "source": "empty",
             "suggestions": []}
        )

    # BASIC MODE: the all-time-count baseline. Read the precomputed top-K directly
    # (already sorted by count desc) — no recency blend and no cache, so it is a
    # clean, unambiguous comparison point against the default recency ranking.
    if mode == "basic":
        results = [{"query": s.query, "count": s.count}
                   for s in state.index.suggest(key)[: config.TOP_K]]
        took_ms = (time.perf_counter() - t0) * 1000
        state.metrics.record_suggest(took_ms)
        return JSONResponse({"query": q, "count": len(results),
                             "took_ms": round(took_ms, 3), "source": "basic",
                             "suggestions": results})

    # CACHE-BEFORE-EVERYTHING: a hit avoids the index walk AND the blend.
    cached = state.cache.get(key)
    if cached is not None:
        took_ms = (time.perf_counter() - t0) * 1000
        state.metrics.record_suggest(took_ms)
        return JSONResponse({"query": q, "count": len(cached),
                             "took_ms": round(took_ms, 3), "source": "cache",
                             "suggestions": cached})

    # RECENCY-AWARE RANKING (the notes' idea: fold recency into suggestions).
    #   effective_score(x) = all_time_count(x) + WEIGHT * decayed_recent(x)
    # The index's precomputed top-K (by all-time count) stays untouched. Because a
    # boost is always >= 0, the only queries that can outrank a top-K member are
    # (a) those top-K members and (b) currently-active trending queries with this
    # prefix. We merge just those two small sets and re-rank — provably the same
    # result as scoring every descendant, but O(K + active-matches).
    now = time.time()
    w = config.SUGGEST_RECENCY_WEIGHT

    candidates: dict[str, int] = {s.query: s.count for s in state.index.suggest(key)}
    recents: dict[str, float] = {}
    for mq, recent, all_time in state.trending.matches(key, now):
        candidates.setdefault(mq, all_time)     # may be a query NOT in all-time top-K
        recents[mq] = recent

    scored = []
    for cq, count in candidates.items():
        recent = recents.get(cq, 0.0)
        effective = count + w * recent
        scored.append((effective, count, cq))
    # Sort by effective score desc; tie-break on raw count so it's deterministic.
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)

    # Display the REAL all-time count (not the inflated score) — the score is only
    # a ranking device, exactly like the notes' decayed counts drive order.
    results = [{"query": cq, "count": count}
               for _eff, count, cq in scored[: config.TOP_K]]

    state.cache.set(key, results)               # cache the blended list (TTL-bounded)
    took_ms = (time.perf_counter() - t0) * 1000
    state.metrics.record_suggest(took_ms)
    return JSONResponse({"query": q, "count": len(results),
                         "took_ms": round(took_ms, 3), "source": "blend",
                         "suggestions": results})


class SearchBody(BaseModel):
    query: str


@app.post("/search")
def search(body: SearchBody):
    """Record a search (increment if exists, insert if new) and return the dummy
    response {"message": "Searched"}.

    MILESTONE 3 — write-through: each call does exactly ONE PostgreSQL write
    (db.record_search) and then mirrors the authoritative new count into the
    index (state.index.set_count) so /suggest reflects it instantly. This is our
    BASELINE write count; Milestone 6 inserts a batch buffer in front of the DB
    to cut these writes, and we'll compare against this baseline.

    Normalisation: trim + lowercase so free-typed 'Best Laptop' maps to the same
    key as the lowercased dataset. Empty input is rejected (the UI never submits
    it) rather than recording a blank query."""
    query = body.query.strip().lower()
    if not query:
        return JSONResponse(status_code=400, content={"detail": "empty query"})

    if config.BATCHING_ENABLED:
        # BATCHED PATH: just append to the in-memory buffer and return. The DB
        # write + index/cache/trending updates happen later, in one flush per
        # window. Repeated queries aggregate in the buffer. Trade-off: counts and
        # suggestions are eventually consistent (stale up to one flush interval).
        assert state.batcher is not None
        state.batcher.add(query)
    else:
        # SYNCHRONOUS BASELINE: one DB write per search, applied immediately.
        new_count = db.record_search(query, delta=1)
        apply_search_update(query, new_count)
        assert state.cache is not None
        state.cache.delete(TRENDING_CACHE_KEY)
    state.metrics.record_search()
    return {"message": "Searched"}


@app.get("/trending")
def trending():
    """Recency-aware trending list.

    Ranking comes from TrendingTracker: a time-decayed recent score blended with
    log-compressed all-time popularity (see trending.py). The result is memoised
    in the distributed cache and invalidated whenever a /search may move the
    ranks, so repeated polls from the UI are cheap but never stale.

    COLD-START FALLBACK: before anything has been searched there's no recent
    activity, so we show the all-time popular top-K (the index root's precomputed
    top_k) — the UI section is useful immediately instead of empty."""
    assert state.index is not None and state.cache is not None
    assert state.trending is not None

    cached = state.cache.get(TRENDING_CACHE_KEY)
    if cached is not None:
        return {"trending": cached, "source": "cache"}

    rows = state.trending.top()
    source = "recent"
    if not rows:
        # No recent searches yet -> fall back to all-time popular.
        rows = [{"query": s.query, "count": s.count}
                for s in state.index.global_top_k()]
        source = "all_time"

    state.cache.set(TRENDING_CACHE_KEY, rows)
    return {"trending": rows, "source": source}


@app.get("/cache/debug")
def cache_debug(prefix: str = Query(default="", description="prefix key to inspect")):
    """Show which cache node OWNS a prefix and whether it's currently a hit/miss.

    'Owns' is decided purely by the consistent-hash ring (deterministic for a
    given key), independent of whether the key is cached right now. is_cached
    peeks without disturbing the hit/miss counters."""
    assert state.cache is not None
    key = (prefix or "").strip().lower()
    cached = state.cache.is_cached(key) if key else False
    return {
        "prefix": prefix,
        "normalized_key": key,
        "owner_node": state.cache.node_id_for(key) if key else None,
        "status": "hit" if cached else "miss",
    }


@app.get("/cache/stats")
def cache_stats():
    """Aggregate + per-node hit/miss/keys — feeds the performance report."""
    assert state.cache is not None
    return state.cache.stats()


@app.get("/batch/stats")
def batch_stats():
    """Batching evidence for the report: searches accepted vs. rows actually
    written, plus the total DB write counter. With batching OFF, db_writes
    tracks 1-per-search (the baseline)."""
    out = {"db_writes_total": db.db_write_count()}
    if state.batcher is not None:
        out.update(state.batcher.stats())
    else:
        out["batching_enabled"] = False
    return out


@app.get("/metrics")
def metrics():
    """Consolidated real-time system metrics for the live dashboard.

    Stitches the process/request metrics (metrics.py) together with the cache,
    batcher, and trending stats the other modules already expose — one poll gives
    the UI everything it needs to show the system breathing."""
    snap = state.metrics.snapshot()
    snap["queries_loaded"] = len(state.index) if state.index else 0
    if state.cache is not None:
        cs = state.cache.stats()
        snap["cache"] = {
            "hit_rate": cs["hit_rate"], "hits": cs["hits"], "misses": cs["misses"],
            "keys": sum(n["keys"] for n in cs["nodes"]),
            "nodes": cs["nodes"],
        }
    snap["db_writes_total"] = db.db_write_count()
    if state.batcher is not None:
        bs = state.batcher.stats()
        snap["batch"] = {
            "searches_buffered": bs["searches_buffered"],
            "rows_written": bs["rows_written"],
            "flushes": bs["flushes"],
            "pending_in_buffer": bs["pending_in_buffer"],
            "writes_saved_ratio": bs["writes_saved_ratio"],
        }
    else:
        snap["batch"] = {"batching_enabled": False}
    snap["trending_active"] = state.trending.active_count() if state.trending else 0
    return snap


@app.get("/health")
def health():
    """Tiny liveness probe; also confirms the index loaded."""
    return {"status": "ok", "queries_loaded": len(state.index) if state.index else 0}


# Serve the vanilla-JS frontend from the SAME origin as the API (no CORS needed,
# one `uvicorn` command runs everything). Mounted LAST so the API routes above
# are matched first; "/" then falls through to index.html (html=True).
app.mount(
    "/",
    StaticFiles(directory=os.path.join(config.REPO_ROOT, "frontend"), html=True),
    name="frontend",
)
