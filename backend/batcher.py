"""
batcher.py
==========
Write batching for search-count updates (assignment Section 8).

THE PROBLEM: a synchronous DB write on every /search makes the system both read-
heavy (typeahead) AND write-heavy (logging every search). No single store is
optimised for both. Since exact, immediate counts aren't required (eventual
consistency is fine for suggestions), we REDUCE the writes.

THE MECHANISM:
- POST /search just appends to an in-memory buffer, a dict {query -> pending +N}.
  Repeated queries AGGREGATE in place: 50 searches of "youtube" become a single
  entry youtube->50, not 50 rows.
- A background task flushes the buffer either every FLUSH_INTERVAL seconds OR as
  soon as BATCH_SIZE distinct queries have piled up (whichever comes first).
- One flush writes all aggregated deltas in ONE PostgreSQL transaction, then updates
  the index top-K, invalidates affected cache prefixes, and feeds trending.

WRITE REDUCTION: without batching, N searches => N row writes. With batching,
N searches over a window collapse to (distinct queries in that window) row
writes. The more repeats, the bigger the cut — exactly the notes' arithmetic,
just measured on our single store.

CRASH TRADE-OFF (discussed in the report): the buffer is in RAM. If the process
crashes between flushes, the buffered searches are LOST — counts under-report by
at most one window. We accept this because counts are approximate popularity
signals, not money. A durable system would first append each search to a
write-ahead log (WAL) on disk and replay it on restart; we deliberately trade
that durability for simplicity and throughput. (PostgreSQL's own WAL protects data
already committed — not the in-RAM buffer.)
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable


class WriteBatcher:
    def __init__(self, batch_size: int, flush_interval: float,
                 apply_fn: Callable[[dict[str, int]], None],
                 check_interval: float = 0.25) -> None:
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.check_interval = check_interval
        self.apply_fn = apply_fn                 # does the DB + index + cache work

        self._buffer: dict[str, int] = {}
        self._lock = threading.Lock()            # request threads call add()
        self._last_flush = time.time()
        self._stop = False

        # Metrics for the performance report.
        self.total_buffered = 0                  # searches accepted into the buffer
        self.flush_count = 0                     # number of flushes performed
        self.rows_written = 0                    # DISTINCT-query rows actually written

    # ---- producer side (called from POST /search) -------------------------
    def add(self, query: str, n: int = 1) -> int:
        """Buffer one search (or `n`). Returns the current distinct-query count
        so the caller/loop can decide whether a size-triggered flush is due."""
        with self._lock:
            self._buffer[query] = self._buffer.get(query, 0) + n
            self.total_buffered += n
            return len(self._buffer)

    # ---- consumer side (the background loop) ------------------------------
    def _take(self) -> dict[str, int] | None:
        """Atomically swap the buffer out so producers can keep filling a fresh
        one while we write the old batch."""
        with self._lock:
            if not self._buffer:
                return None
            batch, self._buffer = self._buffer, {}
            return batch

    def flush(self) -> int:
        """Write one batch. Returns how many distinct rows were written."""
        batch = self._take()
        self._last_flush = time.time()
        if not batch:
            return 0
        self.apply_fn(batch)
        self.flush_count += 1
        self.rows_written += len(batch)
        return len(batch)

    async def run(self) -> None:
        """Background loop: flush when the interval elapses OR the buffer is big.

        We poll (instead of cross-thread events) because /search runs on worker
        threads while this loop runs on the event loop — polling every
        check_interval keeps it simple and thread-safe. The actual flush runs in
        a worker thread (to_thread) so the synchronous DB write never blocks
        the event loop."""
        while not self._stop:
            await asyncio.sleep(self.check_interval)
            with self._lock:
                size = len(self._buffer)
            due = (time.time() - self._last_flush) >= self.flush_interval
            if size >= self.batch_size or (due and size > 0):
                await asyncio.to_thread(self.flush)

    def stop(self) -> None:
        self._stop = True

    def stats(self) -> dict:
        with self._lock:
            pending = len(self._buffer)
        avg = (self.total_buffered / self.rows_written) if self.rows_written else 0.0
        return {
            "batching_enabled": True,
            "searches_buffered": self.total_buffered,
            "flushes": self.flush_count,
            "rows_written": self.rows_written,
            "pending_in_buffer": pending,
            # How many searches each actual write absorbed on average (>1 = win).
            "writes_saved_ratio": round(avg, 2),
        }
