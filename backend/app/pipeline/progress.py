"""Live progress of a collection or scoring run.

Each run has one document in `runs`. While it executes, the code that does the
work calls `progress.event(...)` at the moment each step really starts or ends;
events are appended to the run document (`events`, numbered by `seq`) and the
current position is kept in `progress` ({stage, current, total, source}).
The dashboard polls GET /api/runs/{id}?after=<seq> and shows only new events,
so nothing shown is invented on the client, and events from one run can never
appear in another (they live in that run's document).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger("leadgen.progress")

MAX_EVENTS = 500


class Progress:
    """Writes progress for one run. All methods are safe to call often."""

    def __init__(self, db, run_id):
        self.db = db
        self.run_id = run_id
        self._seq = 0
        self._lock = threading.Lock()
        self._last_position_write = 0.0

    def event(self, stage: str, message: str, *, current: Optional[int] = None, total: Optional[int] = None,
              source: Optional[str] = None, level: str = "info") -> None:
        with self._lock:
            self._seq += 1
            ev = {"seq": self._seq, "at": datetime.now(timezone.utc), "stage": stage, "message": message,
                  "level": level}
            if current is not None:
                ev["current"] = current
            if total is not None:
                ev["total"] = total
            if source:
                ev["source"] = source
            update: dict = {"$push": {"events": {"$each": [ev], "$slice": -MAX_EVENTS}},
                            "$set": {"stage": stage, "progress": _position(stage, current, total, source)}}
            try:
                self.db.runs.update_one({"_id": self.run_id}, update)
            except Exception:  # progress must never break the work itself
                log.exception("could not record progress")
            self._last_position_write = time.monotonic()
        getattr(log, "error" if level == "error" else "warning" if level == "warning" else "info")(
            "run %s [%s] %s", self.run_id, stage, message)

    def position(self, stage: str, current: int, total: Optional[int], source: Optional[str] = None,
                 force: bool = False, **extra) -> None:
        """Move the progress bar without adding a message (throttled to ~2 writes/s)."""
        now = time.monotonic()
        if not force and now - self._last_position_write < 0.5:
            return
        self._last_position_write = now
        try:
            self.db.runs.update_one({"_id": self.run_id},
                                    {"$set": {"progress": {**_position(stage, current, total, source), **extra}}})
        except Exception:
            log.exception("could not record progress position")


class NullProgress(Progress):
    """Used when no run document exists (scheduler, CLI, tests)."""

    def __init__(self):
        super().__init__(None, None)

    def event(self, stage, message, **kw) -> None:
        level = kw.get("level", "info")
        getattr(log, "error" if level == "error" else "debug")("[%s] %s", stage, message)

    def position(self, *a, **kw) -> None:
        return None


def _position(stage: str, current: Optional[int], total: Optional[int], source: Optional[str]) -> dict:
    p: dict = {"stage": stage}
    if current is not None:
        p["current"] = current
    if total is not None:
        p["total"] = total
    if source:
        p["source"] = source
    return p


def progress_for(db, run_id) -> Progress:
    return Progress(db, run_id) if run_id is not None else NullProgress()


def mark_interrupted(db) -> int:
    """At startup: runs still 'running' were cut off by a restart - say so instead of spinning forever."""
    now = datetime.now(timezone.utc)
    ev = {"seq": 10**6, "at": now, "stage": "done", "level": "error",
          "message": "Interrupted: the backend stopped while this run was in progress. Start it again."}
    res = db.runs.update_many({"status": "running"},
                              {"$set": {"status": "interrupted", "stage": "done", "finished_at": now},
                               "$push": {"events": ev}})
    return res.modified_count
