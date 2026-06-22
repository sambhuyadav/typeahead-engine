"""
index.py
========
Prefix -> top-K suggestion index, implemented as a flat HASHMAP (no trie / no
TrieNode).

WHY a hashmap instead of a Trie (the lecture's "Approach 2")?
From an HLD view we don't need the trie *data structure* at runtime — we only
need to answer "the top-K queries for this prefix", which is a single key-value
lookup. So we precompute, for every prefix, its top-K, and store
`prefix -> [suggestions]` in a dict. `/suggest` is then one `dict.get(prefix)` —
no tree traversal and no node objects to maintain.

TRADE-OFF vs a Trie:
- A Trie shares prefix characters across queries (compact); this flat map stores
  every prefix string explicitly, so it uses MORE memory. We bound that with
  MAX_PREFIX_LEN (you don't autocomplete after ~30 typed characters anyway).
- In return: simpler code, O(len(prefix)) lookups, and an implementation that
  matches what the cache already is (prefix -> top-K), so the Redis cache is just
  a hot subset of this same map.

BUILD: one pass over all queries; each query is pushed into a bounded min-heap
per prefix that keeps only the top-K (so memory per prefix is capped at K). Then
each heap is sorted once into the final descending list.

LIVE UPDATES: counts only ever grow (searches add deltas), so a changed query can
only move UP. Re-inserting it into each of its prefixes' lists and truncating to K
is sufficient — the same monotonic-count argument the cache invalidation relies on.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass


@dataclass(slots=True)
class Suggestion:
    query: str
    count: int


class SuggestionIndex:
    def __init__(self, k: int = 10, max_prefix_len: int = 30) -> None:
        self.k = k
        self.max_prefix_len = max_prefix_len
        self._counts: dict[str, int] = {}              # query -> count (rebuild source)
        self._map: dict[str, list[Suggestion]] = {}    # prefix -> top-K (desc)
        self._global: list[Suggestion] = []            # global top-K (trending fallback)

    # ---- build phase -------------------------------------------------------

    def insert(self, query: str, count: int) -> None:
        """Record a query/count. The heavy top-K work happens once in build_topk."""
        self._counts[query] = count

    def _prefixes(self, query: str):
        for i in range(1, min(len(query), self.max_prefix_len) + 1):
            yield query[:i]

    def build_topk(self) -> None:
        """One pass over all queries -> a bounded min-heap per prefix -> sorted map."""
        heaps: dict[str, list[tuple[int, str]]] = {}
        for q, c in self._counts.items():
            for p in self._prefixes(q):
                h = heaps.get(p)
                if h is None:
                    heaps[p] = [(c, q)]
                elif len(h) < self.k:
                    heapq.heappush(h, (c, q))
                elif c > h[0][0]:                      # only if it beats the weakest
                    heapq.heapreplace(h, (c, q))
        # Freeze each heap into a descending top-K list.
        self._map = {
            p: [Suggestion(q, c) for c, q in sorted(h, reverse=True)]
            for p, h in heaps.items()
        }
        self._rebuild_global()

    def _rebuild_global(self) -> None:
        top = heapq.nlargest(self.k, self._counts.items(), key=lambda kv: kv[1])
        self._global = [Suggestion(q, c) for q, c in top]

    # ---- query phase -------------------------------------------------------

    def suggest(self, prefix: str) -> list[Suggestion]:
        """Up to K precomputed suggestions for `prefix` — a single map lookup.

        Empty/whitespace -> []; no match -> []; mixed case normalised. Prefixes
        longer than MAX_PREFIX_LEN aren't indexed (return []), which is fine: by
        then the user has essentially typed the whole query."""
        prefix = (prefix or "").strip().lower()
        if not prefix:
            return []
        return self._map.get(prefix, [])

    def global_top_k(self) -> list[Suggestion]:
        """Top-K over ALL queries by count — used as the trending cold-start
        fallback (the flat-map equivalent of the trie root's top_k)."""
        return self._global

    # ---- live update phase -------------------------------------------------

    def set_count(self, query: str, new_count: int) -> None:
        """Set a query's ABSOLUTE count and refresh the top-K of each of its
        prefixes (and the global list). O(len(query) * K log K) — only the
        prefixes of THIS query can change, nothing else."""
        self._counts[query] = new_count
        item = Suggestion(query, new_count)
        for p in self._prefixes(query):
            lst = [s for s in self._map.get(p, []) if s.query != query]
            lst.append(item)
            lst.sort(key=lambda s: s.count, reverse=True)
            self._map[p] = lst[: self.k]
        # refresh global top-K (counts only grow, so upsert+truncate is exact)
        g = [s for s in self._global if s.query != query]
        g.append(item)
        g.sort(key=lambda s: s.count, reverse=True)
        self._global = g[: self.k]

    def __len__(self) -> int:
        return len(self._counts)
