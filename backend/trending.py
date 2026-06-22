"""
trending.py
===========
Recency-aware trending. "Popular" (all-time count) and "trending" (popular
*right now*) are different questions. A query searched a million times last year
is popular but not trending; a query that just spiked 50 times in a minute is
trending even if its all-time count is small. This module captures the second.

THE MODEL — an exponentially time-decayed counter per query:

  recent(q) after a search at time t:
      recent(q) <- recent(q) * exp(-lambda * (t - last_t))   # decay the old value
      recent(q) <- recent(q) + 1                              # add this search
  where lambda = ln(2) / HALF_LIFE.

  So every HALF_LIFE seconds an old burst is worth half as much. We store only
  (recent, last_t) and apply the decay lazily on the next touch — no background
  job ticking every second.

THE BLEND (what /trending ranks by):

  trending_score(q) = recent(q) * (1 + POP_WEIGHT * log10(1 + all_time(q)))

  - recent(q) is the DRIVER: no recent activity => score ~ 0 => not trending.
  - the all-time term is a mild MULTIPLIER (log-compressed so a 10M-count query
    doesn't swamp everything): a popular query that spikes trends a bit harder
    than an obscure one with the same burst. log10 keeps it from dominating.

WHY DECAY PREVENTS PERMANENT OVER-RANKING:
  Without decay, a one-time spike would add a fixed amount that stays forever, so
  yesterday's viral query would outrank today's. With exponential decay the spike
  bleeds off continuously; once searches stop, recent(q) -> 0 and the query
  leaves the board on its own. Nothing has to explicitly "expire" it.

TRADE-OFF (responsiveness vs. stability): a short half-life reacts fast but is
jumpy; a long one is smooth but slow to promote/demote. HALF_LIFE is the single
knob controlling that, in config.py.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass


@dataclass
class _Entry:
    recent: float       # decayed recent-activity score, as of `last_t`
    last_t: float       # epoch seconds of the last update
    all_time: int       # latest known all-time count (for the blend / display)


class TrendingTracker:
    def __init__(self, half_life: float, pop_weight: float,
                 min_score: float, top_n: int) -> None:
        self.lmbda = math.log(2) / half_life     # decay constant
        self.pop_weight = pop_weight
        self.min_score = min_score
        self.top_n = top_n
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()            # request threads call record()

    def _decay(self, e: _Entry, now: float) -> float:
        """Recent score brought forward to `now` (pure function of elapsed time)."""
        return e.recent * math.exp(-self.lmbda * (now - e.last_t))

    def record(self, query: str, all_time_count: int, now: float | None = None,
               events: int = 1) -> None:
        """Register `events` searches: decay the old recent value to now, then
        add `events`. `events` > 1 lets a flushed batch (e.g. youtube searched 50
        times in the window) bump recency in one shot instead of 50 calls."""
        now = now if now is not None else time.time()
        with self._lock:
            e = self._entries.get(query)
            if e is None:
                self._entries[query] = _Entry(recent=float(events), last_t=now,
                                              all_time=all_time_count)
            else:
                e.recent = self._decay(e, now) + float(events)
                e.last_t = now
                e.all_time = all_time_count

    def _score(self, e: _Entry, now: float) -> float:
        recent = self._decay(e, now)
        return recent * (1.0 + self.pop_weight * math.log10(1 + e.all_time))

    def top(self, now: float | None = None) -> list[dict]:
        """Return the current trending rows (highest trending_score first).

        Also prunes entries that have decayed below min_score, so memory stays
        proportional to how many queries are *currently* active, not all-time."""
        now = now if now is not None else time.time()
        with self._lock:
            ranked: list[tuple[float, float, str, int]] = []
            dead: list[str] = []
            for q, e in self._entries.items():
                recent = self._decay(e, now)
                if recent < self.min_score:
                    dead.append(q)                 # faded out -> drop it
                    continue
                score = recent * (1.0 + self.pop_weight * math.log10(1 + e.all_time))
                ranked.append((score, recent, q, e.all_time))
            for q in dead:
                del self._entries[q]
            ranked.sort(reverse=True)
            return [
                {"query": q, "count": all_time,
                 "trending_score": round(score, 3), "recent": round(recent, 3)}
                for score, recent, q, all_time in ranked[: self.top_n]
            ]

    def recent_of(self, query: str, now: float | None = None) -> float:
        """Decayed recent score for one query (0.0 if it has no recent activity).
        Used by /suggest to add a recency boost to a candidate's all-time count."""
        now = now if now is not None else time.time()
        with self._lock:
            e = self._entries.get(query)
            return self._decay(e, now) if e is not None else 0.0

    def matches(self, prefix: str, now: float | None = None) -> list[tuple[str, float, int]]:
        """Active trending queries that start with `prefix`, as
        (query, decayed_recent, all_time_count).

        These are the ONLY queries (besides the all-time top-K) that a recency
        boost could lift into a prefix's suggestions, so /suggest merges them
        with the index's precomputed top-K and re-ranks that small union. Faded
        entries are pruned during the scan."""
        now = now if now is not None else time.time()
        out: list[tuple[str, float, int]] = []
        with self._lock:
            dead: list[str] = []
            for q, e in self._entries.items():
                recent = self._decay(e, now)
                if recent < self.min_score:
                    dead.append(q)
                    continue
                if q.startswith(prefix):
                    out.append((q, recent, e.all_time))
            for q in dead:
                del self._entries[q]
        return out

    def active_count(self) -> int:
        with self._lock:
            return len(self._entries)
