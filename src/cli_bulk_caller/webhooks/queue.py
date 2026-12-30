"""Serialize each call's events while keeping long uploads off the control workers."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Job:
    keys: set[bytes]
    work: Callable[[], None]
    recording: bool


class EventQueue:
    def __init__(self, output: Path, workers: int) -> None:
        self.path = Path(f"{output}.receipts.sqlite3")
        self._actions = ThreadPoolExecutor(max_workers=workers)
        self._recordings = ThreadPoolExecutor(max_workers=workers)
        self._limit = workers * 8
        self._idle = threading.Condition()
        self._calls: dict[str, deque[Job]] = {}
        self._pending: set[bytes] = set()
        self._closed = False
        self._size = 0
        self.storage_error = False

    def prepare(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS completed (id BLOB PRIMARY KEY)")

    def _completed(self, keys: set[bytes]) -> bool:
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
            return any(
                db.execute("SELECT 1 FROM completed WHERE id=?", (k,)).fetchone() for k in keys
            )

    def submit(
        self,
        control: str,
        keys: set[bytes],
        recording: bool,
        make_work: Callable[[], Callable[[], None]],
    ) -> str:
        with self._idle:
            if self._closed or self.storage_error:
                return "busy"
            if keys & self._pending or self._completed(keys):
                return "duplicate"
            if self._size >= self._limit:
                return "busy"
            # Register only after admission. A duplicate must never recreate a completed call.
            job = Job(keys, make_work(), recording)
            queue = self._calls.setdefault(control, deque())
            queue.append(job)
            self._pending.update(keys)
            self._size += 1
            if len(queue) == 1:
                self._start(control, job)
            return "queued"

    def _start(self, control: str, job: Job) -> None:
        pool = self._recordings if job.recording else self._actions
        pool.submit(self._run, control, job)

    def _run(self, control: str, job: Job) -> None:
        try:
            job.work()
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executemany(
                    "INSERT OR IGNORE INTO completed VALUES (?)", [(k,) for k in job.keys]
                )
        except (sqlite3.Error, OSError, ValueError):
            logging.getLogger(__name__).error("Webhook storage unavailable. Stopping intake.")
            # A row might have reached disk before its receipt failed. Stop admissions.
            with self._idle:
                self.storage_error = True
        finally:
            with self._idle:
                self._pending.difference_update(job.keys)
                self._size -= 1
                queue = self._calls[control]
                queue.popleft()
                if queue:
                    self._start(control, queue[0])
                else:
                    del self._calls[control]
                if not self._size:
                    self._idle.notify_all()

    def close(self) -> None:
        with self._idle:
            self._closed = True
            self._idle.wait_for(lambda: self._size == 0)
        self._actions.shutdown()
        self._recordings.shutdown()
