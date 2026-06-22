<div align="center">

# 🔍 &nbsp; Search Typeahead

### *A low-latency, recency-aware query autocomplete engine*

**Sub-millisecond suggestions · consistent-hash distributed cache · trending ranking · batched writes**

`FastAPI` &nbsp;·&nbsp; `PostgreSQL` &nbsp;·&nbsp; `Redis ×3` &nbsp;·&nbsp; `Vanilla JS`

</div>

---

A full typeahead system that suggests popular queries while you type, accepts
search submissions, updates popularity, and uses a cache for low-latency reads.
The focus is the **backend data-system design**: an in-memory **prefix→top-K
index** for fast suggestions, a **consistent-hash-distributed cache** in front of
it, **PostgreSQL** as the durable store, and a **write-batching** layer to cut
write pressure.

In practice it behaves like the suggestion box on a search engine or shopping
site. As you type a prefix, it instantly returns the most popular matching
queries, ranked so that what people search *right now* can rise above what was
merely popular long ago. Submitting a search records it, nudges its popularity,
and feeds a live trending board. Under the hood the hard problems are the
interesting ones — serving suggestions in well under a millisecond, spreading the
cache across nodes without reshuffling it every time membership changes, and
soaking up a flood of writes without hammering the database. This project is a
working, measured answer to each of those.

---

## Demo

<img width="1269" height="709" alt="Screenshot 2026-06-22 at 8 43 47 AM" src="https://github.com/user-attachments/assets/4c0684e4-d3da-4198-844b-e9c0e9fca617" /><img width="1276" height="716" alt="Screenshot 2026-06-22 at 8 49 17 AM" src="https://github.com/user-attachments/assets/22529cbc-0b1a-4050-b7ec-02e7ebea79d0" />



https://github.com/user-attachments/assets/43b0a329-11c2-4cbb-b64b-34fe1717d73c




---

## Architecture

```mermaid
flowchart TD
    subgraph CLIENT["🖥️ Browser — vanilla JS"]
        UI["Search box + dropdown<br/>debounce · keyboard nav<br/>trending · live metrics"]
    end

    subgraph API["⚡ FastAPI · backend/app.py"]
        SUGGEST["GET /suggest"]
        SEARCH["POST /search"]
        DEBUG["GET /cache/debug"]
        METRICS["GET /metrics · /cache/stats · /batch/stats"]
    end

    subgraph CACHE["🔀 Distributed Cache · cache.py"]
        RING(("Consistent-hash ring<br/>150 vnodes/node"))
        R0["Redis node 0"]
        R1["Redis node 1"]
        R2["Redis node 2"]
        RING --> R0 & R1 & R2
    end

    IDX["🗂️ Suggestion Index · index.py<br/>prefix → top-K hashmap<br/>(in-memory)"]
    TREND["📈 Trending · trending.py<br/>time-decayed recency blend"]
    BATCH["📥 Write Batcher · batcher.py<br/>buffer → aggregate → flush"]
    DB[("🐘 PostgreSQL · db.py<br/>queries(query, count)<br/>source of truth")]

    UI -->|"prefix, 150ms debounce"| SUGGEST
    UI -->|"submit query"| SEARCH
    UI --> METRICS

    SUGGEST -->|"1 lookup"| RING
    RING -. "miss" .-> IDX
    IDX --> TREND
    TREND -. "blended top-K cached (TTL)" .-> RING

    SEARCH --> BATCH
    BATCH -->|"1 txn / flush"| DB
    BATCH -->|"update counts"| IDX
    BATCH -->|"feed recency"| TREND
    BATCH -->|"invalidate prefixes"| RING

    DEBUG --> RING
    DB -.->|"seed on first boot · rebuild index on startup"| IDX

    classDef client fill:#6366f1,stroke:#4338ca,color:#fff,stroke-width:2px;
    classDef api fill:#0ea5e9,stroke:#0369a1,color:#fff,stroke-width:2px;
    classDef cache fill:#f59e0b,stroke:#b45309,color:#1f2937,stroke-width:2px;
    classDef redis fill:#ef4444,stroke:#991b1b,color:#fff,stroke-width:2px;
    classDef mem fill:#10b981,stroke:#047857,color:#fff,stroke-width:2px;
    classDef store fill:#8b5cf6,stroke:#6d28d9,color:#fff,stroke-width:2px;

    class UI client;
    class SUGGEST,SEARCH,DEBUG,METRICS api;
    class RING cache;
    class R0,R1,R2 redis;
    class IDX,TREND,BATCH mem;
    class DB store;
```

**Read path (`/suggest`):** ring → Redis (a hit returns immediately) → on a miss,
look up the in-memory index, blend in recency, then cache the result with a TTL.
**Write path (`/search`):** buffer in the batcher → one batched transaction to
PostgreSQL per flush → update the index, feed trending, and invalidate the
affected cache prefixes.

---

## Quick start

### Option A — Docker (one command, nothing else to install)

```bash
docker compose up --build          # app + PostgreSQL + 3 Redis cache nodes
open http://localhost:8000         # the UI
docker compose down                # stop  (add -v to also wipe the DB volume)
```

The app waits for PostgreSQL and all three Redis nodes to report healthy, then
auto-seeds the database from the CSV. First boot logs
`[db] seeded 100,030 queries` then `[startup] loaded 100,030 queries`.

### Option B — Run locally (Python)

**Prerequisites:** Python 3.11+, a running PostgreSQL server, and Redis
(`redis-server`) — or skip Redis with the in-memory cache fallback.

```bash
# 1. Create the database (one time)
createdb typeahead
# optional: non-default server/credentials
# export DATABASE_URL="host=localhost port=5432 dbname=typeahead user=app password=secret"

# 2. Start the 3 Redis cache nodes (ports 6379/6380/6381)
bash scripts/redis_nodes.sh start          # status: bash scripts/redis_nodes.sh status
# (or skip Redis entirely — see CACHE_BACKEND=memory below)

# 3. Install deps  (add --break-system-packages on externally-managed Pythons)
pip install -r requirements.txt

# 4. Run — auto-seeds the table from the CSV on first run
uvicorn backend.app:app --port 8000

# 5. Open the UI
open http://localhost:8000
```

> **No Redis?** `CACHE_BACKEND=memory uvicorn backend.app:app --port 8000` runs
> the *identical* consistent-hash ring over in-process dict nodes — zero setup,
> same routing behaviour.

**Verify quickly**
```bash
curl "http://localhost:8000/suggest?q=you"            # suggestions, sorted by score
curl "http://localhost:8000/suggest?q=you&mode=basic" # count-only (basic) ranking
curl -X POST http://localhost:8000/search \
     -H 'Content-Type: application/json' -d '{"query":"best pg in pune"}'
curl "http://localhost:8000/cache/debug?prefix=you"   # owning node + hit/miss
```

### Running remotely (any cloud VM / server)

The Docker setup is the deployment unit — it runs the same on a laptop or a remote
host:

```bash
# On a fresh Ubuntu VM with Docker installed:
git clone <your-repo-url> && cd search-typeahead
docker compose up --build -d                 # detached
# Open the firewall / security group for TCP 8000, then browse to
#   http://<server-public-ip>:8000
```

**Notes for a real deployment**
- **Put it behind a reverse proxy** (nginx/Caddy/Traefik) for TLS and to serve on
  80/443 instead of exposing 8000 directly.
- **Managed backing services:** point `DATABASE_URL` at a managed Postgres (RDS,
  Cloud SQL, Neon) and `REDIS_NODES` at managed Redis endpoints, then run only the
  `app` service. Both are plain environment variables — no code change.
- **Quick share without a server:** tunnels like `cloudflared tunnel` or
  `ngrok http 8000` expose a local run on a public URL.

---

## How it works

A quick tour of each part of the system and the thinking behind it.

### Suggestions — an in-memory prefix→top-K index
Typeahead fires on nearly every keystroke, so a SQL round-trip per character would
dominate latency. Instead, at startup the durable counts are loaded into a flat
**`prefix → top-K` hashmap** (`index.py`): for every prefix, its ten most popular
queries are precomputed once. Answering `/suggest` is then a single map lookup —
no tree traversal, no per-request sorting. It returns at most ten matches, all
starting with the prefix and ordered by count, and it handles the awkward inputs
cleanly: empty/missing input, whitespace-only, mixed case (normalised), and
no-match prefixes all return gracefully rather than erroring. Live searches update
the affected prefixes in place, so the index never drifts from the store.

### Caching — distributed via consistent hashing
A cache sits in front of the index so the hottest prefixes (`"a"`, `"how"`, `"be"`)
become a single key lookup. It is spread across **three independent Redis
instances**, and an **MD5 hash ring with 150 virtual nodes per physical node**
(`cache.py`) decides which node owns each prefix key. The ring is chosen over a
plain `hash(key) % N` for a concrete reason: with modulo, adding or removing a node
reshuffles almost every key and cold-starts the whole cache; with a ring, only
~1/N of keys move and everything else keeps its owner. Cached entries expire on a
TTL, and any write **invalidates exactly the affected prefixes**, so stale lists
never linger. The same ring runs over in-process dictionaries in `memory` mode, so
the routing behaviour is identical with or without Redis. `/cache/debug` shows
which node owns a given prefix and whether it's a hit or miss.

### Ranking — popularity, then recency
Suggestions support two ranking modes on the **same** endpoint:
- **Basic** (`/suggest?q=…&mode=basic`) — pure all-time popularity, straight from
  the precomputed top-K.
- **Recency-aware** (the default) — a query that is spiking *right now* can climb
  above one that was only popular in the past:

```text
score(q) = count(q) + w · recent(q)

  count(q)  = all-time search count
  recent(q) = recent-activity score that decays over time  (halves every t½ seconds)
  w         = how much recency matters   (SUGGEST_RECENCY_WEIGHT)
```

> With `w = 0` the score is just `count(q)` — the basic, count-only ranking that
> `?mode=basic` returns.

Recency is tracked (`trending.py`) as an **exponentially time-decayed counter** per
query: each search decays the old score and adds the new activity, with a tunable
half-life (a burst is worth half as much every two minutes). This is what powers
the trending board, and it self-corrects — a one-time spike continuously bleeds off
and the query is pruned once it fades, so nothing stays over-ranked forever. Try it
live: spike a query with repeated searches and watch it rise in the dropdown, then
settle back.

### Search submission & batch writes
`POST /search` returns a dummy `{"message": "Searched"}` and records the query: an
atomic **UPSERT** increments an existing count or inserts a new one. To avoid a
database write on every single search, submissions are first **buffered in memory**
(`batcher.py`), where repeated queries aggregate (fifty searches of one term become
one row, `+50`). A background task **flushes** on an interval or once enough
distinct queries pile up — whichever comes first — writing the whole batch in **one
transaction**. The payoff is large: benchmarks show roughly **20× fewer database
writes**. The trade-off is honest too — the buffer is in RAM, so a crash between
flushes loses at most one window of searches, which is acceptable for approximate
popularity counts.

### Storage
**PostgreSQL** is the source of truth — one table, `queries(query PRIMARY KEY,
count BIGINT)`, with a connection pool and atomic upserts (`db.py`). It is seeded
from the dataset CSV on first boot and never re-seeded if data already exists, so
live counts survive restarts. The in-memory index and cache are derived, fast
views of this durable state.

### Frontend
A dependency-free vanilla-JS UI (`frontend/`): a search box with a live suggestion
dropdown, **debounced** typing (150 ms) plus cancellation of superseded requests so
fast typing doesn't flood the backend, full **keyboard navigation** (↑/↓/Enter/Esc),
submit on Enter or click, the dummy response display, a **trending** section, and
clear loading/error states — with a bonus live metrics panel.

### Observability
Everything is measurable. `/metrics` exposes request rates and **p50/p95/p99**
latency; `/cache/stats` reports the hit rate and per-node key distribution (the
consistent hashing made visible); `/batch/stats` shows how many searches collapsed
into how many writes. The bundled `scripts/benchmark.py` reproduces the headline
numbers below.

---

## API at a glance

| Endpoint | Purpose |
|---|---|
| `GET /suggest?q=<prefix>` | ≤10 prefix matches sorted by score (`&mode=basic` = count-only) |
| `POST /search` | Returns `{"message":"Searched"}` and records the query |
| `GET /cache/debug?prefix=<prefix>` | Owning cache node for the prefix + hit/miss |
| `GET /cache/stats` | Aggregate + per-node hit/miss & key counts |
| `GET /batch/stats` | Searches buffered vs. rows written (write-reduction evidence) |
| `GET /trending` | Current recency-aware trending board |
| `GET /metrics` · `/health` | Live system metrics · liveness |

Full reference: [`docs/API.md`](docs/API.md).

---

## Dataset collection

The corpus is ~100,000 `query,count` rows, assembled from three sources to be both
realistic and large enough to stress the suggestion and caching layers. The final,
ready-to-use file is committed at **`data/search_queries_export.csv` (100,030
rows)** and auto-seeded on first boot.

> ### ⭐ Real data first — Personal search history (Google Takeout)
> The dataset is grounded in **genuine usage**: my own exported Google
> *My Activity → Search* history was parsed, normalised, and aggregated into real
> frequency counts, then merged into the corpus. This not only makes the
> popularity numbers authentic — it also preserves the original **timestamps**,
> which directly feed the recency-aware ranking. Everything else below exists to
> scale this real seed up to 100k.

The two synthetic layers add realistic breadth and a long tail around that real core:

- **Curated head (~500 queries).** Hand-picked, high-traffic real searches weighted
  toward Indian usage — cricket/IPL, rail & travel (IRCTC, PNR), government &
  finance (PAN, Aadhaar, SBI), exams (JEE, NEET, UPSC), entertainment, recipes,
  local search — with counts tiered into a realistic popularity curve and prefix
  clusters chosen so typeahead behaviour is visible.
- **Templated long tail (~95,000 queries).** Generated by combining real vocabulary
  lists with realistic search templates — `<city> to <city> train`, `best
  <service> in <city>`, `<brand> phone under <budget>`, exam/scheme/bank facets,
  recipes, `how to <task>`. Counts follow a Zipf-like curve weighted by popularity
  (`count = max(15, 60000 / rank^0.55)`).

All queries are lowercased and whitespace-normalised, and deduplicated with a hash
set, leaving 100,000+ unique rows with zero duplicates.

```bash
# Reset / reseed (local Postgres):
psql -d typeahead -c "TRUNCATE queries;"     # then restart the app to reseed
# Docker: docker compose down -v && docker compose up   (wipes the DB volume)
```

---

## Documentation

- 📐 **Architecture & trade-offs:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- 🔌 **API reference:** [`docs/API.md`](docs/API.md)
- 📊 **Performance report (measured):** [`docs/PERFORMANCE.md`](docs/PERFORMANCE.md)

### Headline measured numbers
| Metric | Value |
|---|---|
| p95 suggest latency | **0.85 ms** round-trip · **0.21 ms** server compute (Redis cache) |
| Cache hit rate (typing workload) | **95.7 %** |
| Write reduction via batching | **20.2×** (2,000 searches → 99 writes) |
| Consistent-hash balance (3 nodes) | within **1.34 %** of even; node removal re-homes **32 %** of keys vs **66.5 %** for `hash%N` |

---

## Project layout

```
search-typeahead/
│
├── backend/                       # FastAPI application
│   ├── app.py                     # routes, startup wiring, request flows
│   ├── index.py                   # prefix→top-K hashmap index + live updates
│   ├── cache.py                   # consistent-hash ring → Redis / in-memory (TTL)
│   ├── trending.py                # time-decayed recency tracker (blend + board)
│   ├── batcher.py                 # in-memory write buffer + background flush
│   ├── db.py                      # PostgreSQL store (pooled, atomic UPSERT)
│   ├── metrics.py                 # request/process metrics for the dashboard
│   └── config.py                  # all tunable knobs (cache, trending, batching)
│
├── frontend/                      # vanilla-JS UI, served at /
│   ├── index.html
│   ├── style.css
│   └── app.js
│
├── scripts/
│   ├── benchmark.py               # latency / hit-rate / write-reduction
│   └── redis_nodes.sh             # start/stop/status the 3 Redis cache nodes
│
├── data/
│   └── search_queries_export.csv  # the 100k dataset (auto-seeded)
│
├── docs/                          # ARCHITECTURE · API · PERFORMANCE
│
├── Dockerfile                     # full-stack container setup
├── docker-compose.yml
└── requirements.txt
```

---

## Configuration knobs (`backend/config.py`)

All env-overridable (e.g. in `docker-compose.yml` or the shell).

| Knob | Default | Effect |
|---|---|---|
| `TOP_K` | 10 | suggestions returned |
| `MAX_PREFIX_LEN` | 30 | longest prefix the index stores (bounds memory) |
| `CACHE_BACKEND` | `redis` | `redis` (3 instances) or `memory` (in-process) |
| `REDIS_NODES` | `localhost:6379,6380,6381` | logical cache node endpoints |
| `VNODES_PER_NODE` | 150 | ring load smoothing |
| `CACHE_TTL_SECONDS` | 30 | suggestion freshness bound |
| `TRENDING_HALF_LIFE_SECONDS` | 120 | how fast a spike fades |
| `SUGGEST_RECENCY_WEIGHT` | 100 | recency influence on `/suggest` (`0` = count-only / "basic") |
| `BATCHING_ENABLED` | `1` | `0` = synchronous baseline (for the A/B) |
| `BATCH_SIZE` / `FLUSH_INTERVAL_SECONDS` | 500 / 2.0 | flush triggers |
| `DATABASE_URL` | `dbname=typeahead` | Postgres connection string |

---

## Reproducing the performance report

```bash
# latency + cache hit rate (server running on :8000)
python3 scripts/benchmark.py latency --url http://localhost:8000 --n 3000

# write-reduction A/B (batching on vs off)
python3 scripts/benchmark.py writes  --url http://localhost:8000 --searches 2000 --distinct 50
BATCHING_ENABLED=0 uvicorn backend.app:app --port 8001    # baseline in another shell
python3 scripts/benchmark.py writes  --url http://localhost:8001 --searches 2000 --distinct 50

# consistent-hashing distribution (offline — no server needed)
python3 scripts/benchmark.py distribution --nodes 3 --vnodes 150 --keys 100000
```


## References & Acknowledgements

* **Google Search Typeahead Case Study** by **[Pragy Agarwal](https://github.com/AgarwalPragy)** – Provided the architectural foundation for prefix indexing, multi-tier caching, and write-reduction strategies.
* **High-Level Design (HLD-101) Course** taught by **[Kshitij Mishra](https://github.com/kshitijmishra23)** – Provided the core architectural patterns and distributed systems concepts applied throughout this project.
