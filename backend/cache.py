"""
cache.py
========
A distributed suggestion cache: several LOGICAL cache nodes that a
consistent-hashing ring maps prefix keys onto. Each node's STORAGE is pluggable:
- "redis"  -> a real, independent Redis instance per node (ports 6379/6380/6381).
              OUR ring (in app code) hashes the prefix and picks which Redis port
              owns it — exactly the concept the assignment tests. We deliberately
              do NOT use Redis Cluster, which would hide that routing behind its
              own hash slots.
- "memory" -> an in-process dict per node (zero-setup fallback for grading).
The RING is identical either way; only the per-node backend differs. That's the
point: consistent hashing is ours; Redis is just the fast store behind it.

WHY A CACHE AT ALL?
Even though index.suggest is O(len(prefix)+K), under load the hottest prefixes
("a", "be", "how") are requested constantly. Caching their result list turns a
repeated index walk into a single dict lookup and, more importantly, lets us
demonstrate a real hit-rate number. TRADE-OFF: cached data can go stale, so we
bound staleness with a TTL and invalidate on writes.

WHY CONSISTENT HASHING INSTEAD OF hash(key) % N?
With modulo, the node for a key is `hash(key) % N`. The moment N changes (a node
is added or removed) almost EVERY key's `% N` result changes, so the whole cache
effectively reshuffles — a cold-cache stampede against the backend.
With a hash RING, each node owns the arc of the hash space up to the next node.
Adding/removing a node only re-homes the keys in ONE arc (~1/N of keys); every
other key keeps its owner. VIRTUAL NODES (many ring points per physical node)
keep those arcs evenly sized, so load stays balanced and removing a node spreads
its keys across the others instead of dumping them all on a single neighbour.
TRADE-OFF: a sorted ring + binary search is more code/memory than one modulo,
bought back as stability under membership changes — the scalability win.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field


def _hash(key: str) -> int:
    """Map a string to a point on the ring (a 128-bit int from MD5).

    MD5 is used purely as a fast, well-distributed hash here — NOT for security.
    Uniform spread is all we need so keys scatter evenly around the ring."""
    return int(hashlib.md5(key.encode("utf-8")).hexdigest(), 16)


@dataclass
class CacheNode:
    """One logical cache server: a TTL dict plus hit/miss counters."""
    node_id: str
    # key -> (value, expiry_epoch). value is the cached suggestion list.
    store: dict[str, tuple[object, float]] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0

    def get(self, key: str) -> object | None:
        """Return cached value if present AND unexpired, else None.

        Lazy expiry: we check the timestamp on read and drop stale entries then,
        instead of running a background sweeper. Simpler, and a key nobody reads
        doesn't need cleaning up. TRADE-OFF: expired-but-unread entries linger in
        RAM until touched — negligible here."""
        entry = self.store.get(key)
        if entry is None:
            self.misses += 1
            return None
        value, expiry = entry
        if time.time() >= expiry:
            del self.store[key]            # lazily evict the stale entry
            self.misses += 1
            return None
        self.hits += 1
        return value

    def set(self, key: str, value: object, ttl: float) -> None:
        self.store[key] = (value, time.time() + ttl)

    def delete(self, key: str) -> bool:
        return self.store.pop(key, None) is not None

    def exists(self, key: str) -> bool:
        """Peek without touching hit/miss counters (for /cache/debug)."""
        entry = self.store.get(key)
        if entry is None:
            return False
        _, expiry = entry
        if time.time() >= expiry:
            del self.store[key]
            return False
        return True

    def key_count(self) -> int:
        return len(self.store)


class RedisCacheNode:
    """One logical cache node backed by a real, independent Redis instance.

    Same interface as CacheNode (get/set/delete/exists/key_count + hits/misses),
    so the ring and the DistributedCache façade treat both identically. Values
    are JSON-encoded (Redis stores strings). TTL is NATIVE — `SET ... EX ttl`
    lets Redis expire keys server-side, replacing the in-memory backend's lazy
    expiry. hit/miss are tracked app-side because Redis doesn't model our notion
    of a cache hit for these keys."""

    def __init__(self, host: str, port: int) -> None:
        import redis  # lazy: memory mode shouldn't require the package

        self.node_id = f"redis-{port}"
        self.host = host
        self.port = port
        # decode_responses -> get() returns str (not bytes); built-in pool is
        # thread-safe, so one client per node serves all request threads.
        self._r = redis.Redis(host=host, port=port, decode_responses=True)
        self.hits = 0
        self.misses = 0

    def ping(self) -> bool:
        return self._r.ping()

    def get(self, key: str) -> object | None:
        raw = self._r.get(key)
        if raw is None:
            self.misses += 1
            return None
        self.hits += 1
        return json.loads(raw)

    def set(self, key: str, value: object, ttl: float) -> None:
        self._r.set(key, json.dumps(value), ex=max(1, int(ttl)))

    def delete(self, key: str) -> bool:
        return self._r.delete(key) > 0

    def exists(self, key: str) -> bool:
        return self._r.exists(key) == 1

    def key_count(self) -> int:
        return self._r.dbsize()


class ConsistentHashRing:
    """Maps keys -> CacheNode using a virtual-node hash ring."""

    def __init__(self, nodes: list[CacheNode], vnodes: int) -> None:
        self.vnodes = vnodes
        # Parallel sorted arrays: _ring_points[i] owns by _ring_nodes[i].
        self._ring_points: list[int] = []
        self._ring_nodes: list[CacheNode] = []
        self._nodes: dict[str, CacheNode] = {}
        for node in nodes:
            self._add(node)
        self._reindex()

    def _add(self, node: CacheNode) -> None:
        self._nodes[node.node_id] = node
        for i in range(self.vnodes):
            # Each physical node gets `vnodes` points scattered around the ring.
            point = _hash(f"{node.node_id}#{i}")
            self._ring_points.append(point)
            self._ring_nodes.append(node)

    def _reindex(self) -> None:
        """Sort ring points so we can binary-search them."""
        order = sorted(range(len(self._ring_points)), key=lambda i: self._ring_points[i])
        self._ring_points = [self._ring_points[i] for i in order]
        self._ring_nodes = [self._ring_nodes[i] for i in order]

    def get_node(self, key: str) -> CacheNode:
        """The node that owns `key`: first ring point clockwise from hash(key),
        wrapping around at the end. O(log V·N) via binary search."""
        h = _hash(key)
        idx = bisect.bisect_right(self._ring_points, h)
        if idx == len(self._ring_points):
            idx = 0                          # wrap around the ring
        return self._ring_nodes[idx]

    @property
    def nodes(self) -> list[CacheNode]:
        return list(self._nodes.values())


class DistributedCache:
    """Public façade the app talks to: get/set by key, plus debug + invalidation."""

    def __init__(self, backend: str, ttl: float, *, n_nodes: int = 4,
                 vnodes: int = 150, redis_nodes: list[tuple[str, int]] | None = None) -> None:
        self.ttl = ttl
        self.backend = backend
        if backend == "redis":
            nodes = [RedisCacheNode(h, p) for h, p in (redis_nodes or [])]
            if not nodes:
                raise ValueError("CACHE_BACKEND=redis but REDIS_NODES is empty")
            # Fail fast with an actionable message if a node isn't reachable.
            for n in nodes:
                try:
                    n.ping()
                except Exception as e:  # noqa: BLE001 — surface any conn/ auth error
                    raise RuntimeError(
                        f"Cannot reach {n.node_id} at {n.host}:{n.port}. "
                        f"Start the cache nodes with `bash scripts/redis_nodes.sh start`, "
                        f"or run with CACHE_BACKEND=memory. ({e})"
                    ) from e
        else:
            nodes = [CacheNode(node_id=f"cache-{i}") for i in range(n_nodes)]
        self.ring = ConsistentHashRing(nodes, vnodes)
        self._lock = threading.Lock()        # cache is touched by request threads

    @property
    def node_ids(self) -> list[str]:
        return [n.node_id for n in self.ring.nodes]

    def get(self, key: str) -> object | None:
        with self._lock:
            return self.ring.get_node(key).get(key)

    def set(self, key: str, value: object) -> None:
        with self._lock:
            self.ring.get_node(key).set(key, value, self.ttl)

    def delete(self, key: str) -> bool:
        """Evict a single key (routed through the ring). Used to invalidate the
        cached trending list the moment a search may have moved the ranks."""
        with self._lock:
            return self.ring.get_node(key).delete(key)

    def node_id_for(self, key: str) -> str:
        return self.ring.get_node(key).node_id

    def is_cached(self, key: str) -> bool:
        """Peek WITHOUT touching hit/miss counters — used by /cache/debug so the
        debug call itself doesn't skew the stats it reports."""
        with self._lock:
            return self.ring.get_node(key).exists(key)

    def invalidate_prefixes(self, query: str) -> int:
        """Drop every cached prefix of `query` (the only keys whose suggestion
        list could have changed when this query's count moved). Each prefix may
        live on a different node, so we route each one through the ring.
        Returns how many entries were actually removed."""
        removed = 0
        with self._lock:
            for i in range(1, len(query) + 1):
                pref = query[:i]
                if self.ring.get_node(pref).delete(pref):
                    removed += 1
        return removed

    def stats(self) -> dict:
        """Aggregate + per-node hit/miss for the performance report."""
        with self._lock:
            per_node = []
            total_hits = total_misses = 0
            for n in self.ring.nodes:
                per_node.append(
                    {"node": n.node_id, "hits": n.hits, "misses": n.misses,
                     "keys": n.key_count()}
                )
                total_hits += n.hits
                total_misses += n.misses
            total = total_hits + total_misses
            return {
                "hits": total_hits,
                "misses": total_misses,
                "hit_rate": round(total_hits / total, 4) if total else 0.0,
                "nodes": per_node,
            }
