"""
config.py
=========
Central knobs so milestones don't hard-code paths/sizes in five places.
"""
import os

# Repo-root-relative paths resolved to absolute so `uvicorn` works from anywhere.
_HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(_HERE, ".."))

# Canonical dataset (~100k rows) the app auto-seeds PostgreSQL from on first run.
DATA_CSV = os.path.join(REPO_ROOT, "data", "search_queries_export.csv")

# --- PostgreSQL primary store ---
# libpq connection string. Override via the DATABASE_URL env var for other
# hosts/credentials, e.g. "host=localhost port=5432 dbname=typeahead user=app
# password=secret". The default targets a local server with the OS user.
DATABASE_URL = os.environ.get("DATABASE_URL", "dbname=typeahead")
DB_POOL_MAX = 20    # max pooled connections (>= expected concurrent DB threads)

TOP_K = 10          # max suggestions returned by /suggest (assignment: up to 10)
# Longest prefix the suggestion hashmap indexes. Bounds memory (the flat
# prefix->top-K map stores each prefix explicitly); ~30 covers realistic typing —
# nobody needs autocomplete after typing 30 characters.
MAX_PREFIX_LEN = 30

# --- distributed cache (Milestone 4) ---
# Backend for the logical cache nodes the consistent-hash ring routes to:
#   "redis"  -> each node is a real, independent Redis instance (the assignment's
#               intended design: our ring decides which Redis port owns a key).
#   "memory" -> each node is an in-process dict (zero-setup fallback for grading).
# The RING is identical either way — only the per-node storage differs.
CACHE_BACKEND = os.environ.get("CACHE_BACKEND", "redis")

# Redis logical nodes as host:port, comma-separated. Start them with
# `bash scripts/redis_nodes.sh start`. Node count is len(this list).
_redis_env = os.environ.get("REDIS_NODES", "localhost:6379,localhost:6380,localhost:6381")
REDIS_NODES = [
    (h.strip(), int(p)) for h, p in (pair.split(":") for pair in _redis_env.split(","))
]

CACHE_NODES = 4            # logical nodes for the in-memory backend only
VNODES_PER_NODE = 150      # virtual nodes per physical node — smooths key spread
CACHE_TTL_SECONDS = 30     # how long a cached suggestion list stays fresh

# --- trending (Milestone 5) ---
# Half-life of the decayed "recent activity" score: after this many seconds an
# old burst of searches counts for half as much. Short here so a spike is
# visibly transient in a demo/viva; production might use hours.
TRENDING_HALF_LIFE_SECONDS = 120
# How much all-time popularity multiplies a query's recent score. >0 means a
# popular query that spikes trends harder than an obscure one with the same
# burst, but recency is still the driver (see trending.py for the formula).
TRENDING_POP_WEIGHT = 0.30
# Decayed recent scores below this are treated as ~0 and pruned (bounds memory).
TRENDING_MIN_SCORE = 0.01
TRENDING_TOP_N = 10        # how many trending rows to surface

# How many all-time searches one *recent* (fresh, undecayed) search is worth when
# ranking /suggest. effective_score = all_time_count + WEIGHT * decayed_recent.
# This is what lets a freshly-trending query climb the dropdown (the notes' idea
# of folding recency into the suggestion ranking). Bigger = recency matters more;
# the half-life still controls how fast that boost fades.
SUGGEST_RECENCY_WEIGHT = 100.0

# --- batch writes (Milestone 6) ---
# When True, POST /search appends to an in-memory buffer instead of writing to
# PostgreSQL synchronously; a background task flushes the aggregated buffer. Set
# False to use the synchronous write-through path (the BASELINE we compare
# against in the performance report).
# Env-overridable so the benchmark can run the with/without-batching A/B:
#   BATCHING_ENABLED=0 uvicorn backend.app:app   -> synchronous baseline
BATCHING_ENABLED = os.environ.get("BATCHING_ENABLED", "1") not in ("0", "false", "False")
BATCH_SIZE = 500            # flush early once this many DISTINCT queries are buffered
FLUSH_INTERVAL_SECONDS = 2.0   # ...otherwise flush at least this often
FLUSH_CHECK_INTERVAL = 0.25    # how often the background loop wakes to check
