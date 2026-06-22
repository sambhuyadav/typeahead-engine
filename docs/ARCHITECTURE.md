# Architecture

## Diagram (Mermaid)

```mermaid
flowchart TB
    subgraph Browser["Browser (frontend/)"]
        UI["Search box + dropdown<br/>debounce · keyboard nav · trending"]
    end

    subgraph Server["FastAPI app (backend/app.py)"]
        direction TB
        SUG["GET /suggest"]
        SEARCH["POST /search"]
        TREND["GET /trending"]
        DBG["GET /cache/debug"]

        subgraph Mem["In-memory (built at startup)"]
            TRIE["Suggestion index<br/>flat prefix → top-K hashmap"]
            RING["Consistent-hash ring<br/>routes prefix → Redis node (6379/80/81)"]
            TR["TrendingTracker<br/>time-decayed recent scores"]
            BUF["WriteBatcher<br/>buffer → aggregate → flush"]
        end
    end

    PG[("PostgreSQL<br/>queries(query PK, count)")]
    CSV["data/search_queries_export.csv<br/>(100k seed)"]

    UI -->|"q= prefix"| SUG
    UI -->|"submit"| SEARCH
    UI --> TREND

    SUG -->|"1. check"| RING
    SUG -.->|"2. miss → lookup"| TRIE
    SUG -.->|"+ recency blend"| TR

    SEARCH -->|"buffer +1"| BUF
    BUF -->|"flush: 1 txn"| PG
    BUF -->|"update top-K"| TRIE
    BUF -->|"invalidate prefixes"| RING
    BUF -->|"record events"| TR

    DBG --> RING
    TREND --> TR

    CSV -.->|"auto-seed if empty"| PG
    PG -->|"load_all() at startup"| TRIE
```

## ASCII fallback

```
 Browser (vanilla JS)
   |  GET /suggest?q=          POST /search             GET /trending, /cache/debug
   v                              |                          |
+----------------------- FastAPI (backend/app.py) -----------------------+
|                              |                          |              |
|  /suggest                    |  /search                 |  /trending   |
|    1) cache.get(prefix) ---> [Distributed Cache] (ring → Redis, TTL)   |
|    2) miss -> index.suggest -> [Hashmap index: prefix → top-K]         |
|    3) blend recency  ------> [TrendingTracker: decayed scores]         |
|                              |                                          |
|  /search -> [WriteBatcher buffer] --flush(every Ns or N keys)-->       |
|                 aggregate repeats -> 1 transaction -> [PostgreSQL]     |
|                 then: index.set_count + cache.invalidate + trending    |
+------------------------------------------------------------------------+
        |  load_all() at startup            ^ auto-seed if empty
        v                                    |
   [PostgreSQL: queries(query PK, count)] <- data/search_queries_export.csv
```

## Components & key decisions

| Component | File | What / Why | Core trade-off |
|---|---|---|---|
| **Suggestion index (hashmap)** | `index.py` | One startup pass builds a flat `prefix → top-10` dict (bounded min-heap per prefix). Lookup is one `dict.get` — O(len(prefix)). No trie / TrieNode. | More memory than a trie (each prefix stored explicitly; capped by `MAX_PREFIX_LEN`) ↔ simpler code + O(1) lookups. |
| **Distributed cache** | `cache.py` | OUR consistent-hash ring (virtual nodes) maps prefix → logical node; each node is a real **Redis** instance (ports 6379–6381, native TTL), or an in-process dict in `memory` mode. Checked before the index. | Stable under node add/remove (~1/N keys move vs ~all for `hash%N`); Redis adds a network hop but gives a real shared cache ↔ more setup than in-process. |
| **Trending** | `trending.py` | Exponentially time-decayed recent counter, blended into `/suggest` ranking and a `/trending` board. | Freshness vs stability via one `HALF_LIFE` knob; eventual consistency (TTL) on the cached list. |
| **Write batching** | `batcher.py` | `POST /search` buffers; background loop flushes (every Ns or at batch size), aggregating repeats into one transaction. | Huge write reduction + eventual consistency ↔ in-RAM buffer lost on crash (WAL would fix). |
| **Primary store** | `db.py` | PostgreSQL, one `queries(query PK, count)` table, pooled connections, atomic UPSERT. | Real client/server concurrency + durability ↔ needs a running server (no zero-setup). |

## Request flows

**Typeahead (`GET /suggest?q=...`)**
1. Normalise prefix; check the distributed cache → hit returns immediately.
2. Miss → one `dict.get(prefix)` on the hashmap index → its precomputed top-K.
3. Blend recency: merge in any currently-trending queries matching the prefix,
   re-rank by `count + W·decayed_recent`, take top-10, cache the result.

**Search (`POST /search`)**
1. Normalise; append to the in-memory buffer (aggregates repeats). Return `{"message":"Searched"}`.
2. A background task flushes the buffer (every N seconds or at batch size):
   one transaction to PostgreSQL → update the index's top-K → invalidate affected
   cache prefixes → feed the trending tracker.

**Startup**
1. Ensure the table exists; if empty, auto-seed from the CSV.
2. `load_all()` from PostgreSQL → one pass builds the prefix → top-K hashmap.
3. Create the cache ring (Redis nodes), trending tracker, start the batch-flush task.
