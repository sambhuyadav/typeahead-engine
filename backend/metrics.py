"""
metrics.py
==========
Lightweight, dependency-free runtime metrics for the live dashboard and the viva.

Tracks per-request counters + a rolling window of recent /suggest latencies (for
p50/p95/p99 and QPS), and samples process CPU/memory from the stdlib `resource`
module — so there's nothing extra to install. The /metrics endpoint stitches
these together with the cache/batcher/trending stats the other modules already
expose.

TRADE-OFF: this is in-process and approximate (a rolling deque, not a real TSDB
like Prometheus). It's perfect for a single-process demo and for *seeing* the
system breathe; a production setup would export to Prometheus/StatsD instead.
"""

from __future__ import annotations

import os
import resource
import sys
import threading
import time
from collections import deque


def _percentile(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, int(round((p / 100) * (len(xs) - 1)))))
    return xs[k]


def _process_memory_mb() -> float:
    """Resident memory of this process. ru_maxrss units differ by OS: bytes on
    macOS, kilobytes on Linux — normalise to MB."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024


def _process_cpu_seconds() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime          # user + system CPU time


class Metrics:
    def __init__(self) -> None:
        self.start = time.time()
        self._lock = threading.Lock()
        self.suggest_count = 0
        self.search_count = 0
        # Rolling windows: recent suggest latencies (ms) and request timestamps.
        self._lat = deque(maxlen=2000)        # took_ms of recent /suggest calls
        self._events = deque(maxlen=10000)    # timestamps of recent requests (QPS)
        # State for computing CPU% as a delta between snapshots.
        self._last_cpu = _process_cpu_seconds()
        self._last_cpu_wall = time.time()

    def record_suggest(self, took_ms: float) -> None:
        with self._lock:
            self.suggest_count += 1
            self._lat.append(took_ms)
            self._events.append(time.time())

    def record_search(self) -> None:
        with self._lock:
            self.search_count += 1
            self._events.append(time.time())

    def snapshot(self, window_s: float = 5.0) -> dict:
        """A consistent point-in-time view. QPS is measured over the last
        `window_s` seconds so it reflects *current* load, not lifetime average."""
        now = time.time()
        with self._lock:
            lat = list(self._lat)
            recent = [t for t in self._events if now - t <= window_s]
            qps = round(len(recent) / window_s, 2)
            suggest_count = self.suggest_count
            search_count = self.search_count

        # CPU% over the interval since the previous snapshot (delta CPU / delta wall).
        cpu_now = _process_cpu_seconds()
        dt = now - self._last_cpu_wall
        cpu_pct = round((cpu_now - self._last_cpu) / dt * 100, 1) if dt > 0 else 0.0
        self._last_cpu = cpu_now
        self._last_cpu_wall = now

        return {
            "uptime_s": round(now - self.start, 1),
            "qps": qps,                                   # requests/sec, last window
            "requests": {"suggest": suggest_count, "search": search_count},
            "suggest_latency_ms": {
                "p50": round(_percentile(lat, 50), 3),
                "p95": round(_percentile(lat, 95), 3),
                "p99": round(_percentile(lat, 99), 3),
                "samples": len(lat),
            },
            "process": {
                "cpu_pct": cpu_pct,
                "memory_mb": round(_process_memory_mb(), 1),
                "pid": os.getpid(),
                "load_avg_1m": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None,
            },
        }
