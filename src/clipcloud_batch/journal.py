"""Job journal in SQLite, next to the images.

Rule: the state of a row is written to disk before every network call that can cost money.
A row is marked "sending" before its POST. If the program dies during the POST, the row stays
"sending", and the next start turns it into "uncertain": it is never sent again on its own.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

JOURNAL_NAME = ".clipcloud-batch.sqlite"
LOCK_NAME = ".clipcloud-batch.lock"


class BatchBusy(Exception):
    """Another program is already working on this folder."""

# states
PENDING = "pending"          # not sent yet
SENDING = "sending"          # POST in progress (or the program died during it)
RUNNING = "running"          # started, we have its id, waiting for images
DONE = "done"                # images saved
CENSORED = "censored"        # the content filter blocked every image (not charged)
FAILED = "failed"            # the job finished without images
REJECTED = "rejected"        # the server refused the POST (not started, not charged)
UNCERTAIN = "uncertain"      # POST may have started a job; needs a person to decide
LOST = "lost"                # the server no longer knows the job
STALLED = "stalled"          # not ready after the time limit; the next run checks it again
SKIPPED = "skipped"          # bad row in the table (no prompt, bad count, unknown style)

FINAL = {DONE, CENSORED, FAILED, REJECTED, UNCERTAIN, LOST, SKIPPED}
WATCH = {RUNNING, STALLED}   # have an id: keep checking, never POST again
RESENDABLE = {CENSORED, FAILED, REJECTED, UNCERTAIN, LOST, SKIPPED}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS rows (
    row           INTEGER PRIMARY KEY,
    prompt        TEXT NOT NULL,
    style         TEXT NOT NULL,
    count         INTEGER NOT NULL DEFAULT 1,
    negative      TEXT NOT NULL DEFAULT '',
    name          TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL DEFAULT 'pending',
    route         TEXT,
    remote_id     TEXT,
    extra         TEXT,
    submitted_at  REAL,
    finished_at   REAL,
    cost_usd      REAL,
    free_images   INTEGER,
    censored      INTEGER NOT NULL DEFAULT 0,
    files         TEXT,
    error         TEXT,
    history       TEXT,
    updated_at    REAL
);
CREATE INDEX IF NOT EXISTS rows_updated ON rows(updated_at);
CREATE INDEX IF NOT EXISTS rows_state ON rows(state);
"""


@dataclass
class Row:
    row: int
    prompt: str
    style: str
    count: int = 1
    negative: str = ""
    name: str = ""
    state: str = PENDING
    route: str | None = None
    remote_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    submitted_at: float | None = None
    finished_at: float | None = None
    cost_usd: float | None = None
    free_images: int | None = None
    censored: int = 0
    files: list[str] = field(default_factory=list)
    error: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0


_COLS = ["row", "prompt", "style", "count", "negative", "name", "state", "route", "remote_id", "extra",
         "submitted_at", "finished_at", "cost_usd", "free_images", "censored", "files", "error", "history"]


def _to_row(r: sqlite3.Row) -> Row:
    d = dict(r)
    return Row(row=d["row"], prompt=d["prompt"], style=d["style"], count=d["count"], negative=d["negative"],
               name=d["name"], state=d["state"], route=d["route"], remote_id=d["remote_id"],
               extra=json.loads(d["extra"]) if d["extra"] else {}, submitted_at=d["submitted_at"],
               finished_at=d["finished_at"], cost_usd=d["cost_usd"], free_images=d["free_images"],
               censored=d["censored"] or 0, files=json.loads(d["files"]) if d["files"] else [],
               error=d["error"], history=json.loads(d["history"]) if d["history"] else [],
               updated_at=d["updated_at"] or 0.0)


class Journal:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / JOURNAL_NAME
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")    # a written state survives a power cut
        self._db.executescript(SCHEMA)

    def lock_for_run(self) -> None:
        """Only one program may send and check the rows of a folder at a time. The lock is an
        open SQLite transaction on a separate file: the system drops it if the program dies."""
        if getattr(self, "_run_lock", None) is not None:
            return
        con = sqlite3.connect(str(self.folder / LOCK_NAME), timeout=0, isolation_level=None,
                              check_same_thread=False)
        try:
            con.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            con.close()
            raise BatchBusy(f"Another clipcloud-batch is working on {self.folder}. Wait for it or stop it first.")
        self._run_lock = con

    def unlock(self) -> None:
        with self._lock:
            lock = getattr(self, "_run_lock", None)
            if lock is not None:
                lock.close()
                self._run_lock = None

    @staticmethod
    def exists(folder: str | Path) -> bool:
        return (Path(folder) / JOURNAL_NAME).is_file()

    def close(self) -> None:
        with self._lock:
            self._db.close()
            lock = getattr(self, "_run_lock", None)
            if lock is not None:
                lock.close()
                self._run_lock = None

    # --- meta ---------------------------------------------------------------------------
    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            r = self._db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (key, json.dumps(value)))

    # --- rows ---------------------------------------------------------------------------
    def sync(self, jobs: Iterable[Any], prune: bool = False) -> list[str]:
        """Add rows from the table. Rows that were never sent take the new text; rows already sent
        keep what was sent. prune: never-sent rows that are not in `jobs` any more are dropped
        (the person removed them in the window). Returns warnings."""
        jobs = list(jobs)
        warnings: list[str] = []
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for j in jobs:
                    old = self._db.execute("SELECT * FROM rows WHERE row=?", (j.row,)).fetchone()
                    state = SKIPPED if getattr(j, "error", None) else PENDING
                    if old is None:
                        self._db.execute(
                            "INSERT INTO rows(row, prompt, style, count, negative, name, state, error, updated_at)"
                            " VALUES(?,?,?,?,?,?,?,?,?)",
                            (j.row, j.prompt, j.style, j.count, j.negative, j.name, state, j.error, now))
                        continue
                    same = (old["prompt"], old["style"], old["count"], old["negative"], old["name"]) == \
                           (j.prompt, j.style, j.count, j.negative, j.name)
                    if old["state"] in (PENDING, SKIPPED) and old["history"] in (None, "", "[]"):
                        if not same or old["state"] != state:
                            self._db.execute(
                                "UPDATE rows SET prompt=?, style=?, count=?, negative=?, name=?, state=?, error=?,"
                                " updated_at=? WHERE row=?",
                                (j.prompt, j.style, j.count, j.negative, j.name, state, j.error, now, j.row))
                    elif not same:
                        warnings.append(f"Row {j.row} changed in the table but was already sent; "
                                        "the journal keeps the sent version.")
                if prune:
                    keep = {j.row for j in jobs}
                    gone = [r[0] for r in self._db.execute(
                        "SELECT row FROM rows WHERE state IN (?, ?) AND COALESCE(history, '[]') = '[]'", (PENDING, SKIPPED))
                        if r[0] not in keep]
                    self._db.executemany("DELETE FROM rows WHERE row=?", [(n,) for n in gone])
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return warnings

    def recover(self) -> list[int]:
        """Rows left in "sending" by a crash become "uncertain". Returns their numbers.
        Takes the folder lock first, so rows another running program is sending are not touched."""
        self.lock_for_run()
        with self._lock:
            rows = [r[0] for r in self._db.execute("SELECT row FROM rows WHERE state=?", (SENDING,))]
            if rows:
                self._db.execute(
                    "UPDATE rows SET state=?, error=?, updated_at=? WHERE state=?",
                    (UNCERTAIN, "The program stopped while sending this row. The job may have started "
                                "and been charged. Check before sending it again.", time.time(), SENDING))
        return rows

    def get(self, row: int) -> Row | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM rows WHERE row=?", (row,)).fetchone()
        return _to_row(r) if r else None

    def all(self) -> list[Row]:
        with self._lock:
            return [_to_row(r) for r in self._db.execute("SELECT * FROM rows ORDER BY row")]

    def in_state(self, *states: str) -> list[Row]:
        q = "SELECT * FROM rows WHERE state IN (%s) ORDER BY row" % ",".join("?" * len(states))
        with self._lock:
            return [_to_row(r) for r in self._db.execute(q, states)]

    def changed_since(self, ts: float) -> list[Row]:
        with self._lock:
            return [_to_row(r) for r in self._db.execute(
                "SELECT * FROM rows WHERE updated_at > ? ORDER BY row", (ts,))]

    def last_change(self) -> float:
        with self._lock:
            r = self._db.execute("SELECT MAX(updated_at) FROM rows").fetchone()
        return float(r[0] or 0)

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {r[0]: r[1] for r in self._db.execute("SELECT state, COUNT(*) FROM rows GROUP BY state")}

    def update(self, row: int, **fields: Any) -> None:
        if not fields:
            return
        for k in ("extra", "files", "history"):
            if k in fields and not isinstance(fields[k], str) and fields[k] is not None:
                fields[k] = json.dumps(fields[k])
        bad = set(fields) - set(_COLS)
        if bad:
            raise KeyError(bad)
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE rows SET {sets} WHERE row=?", (*fields.values(), row))

    def claim_for_send(self, row: int, route: str) -> bool:
        """pending -> sending, committed before the POST. False if the row is not pending any more."""
        with self._lock:
            cur = self._db.execute("UPDATE rows SET state=?, route=?, error=NULL, updated_at=? "
                                   "WHERE row=? AND state=?", (SENDING, route, time.time(), row, PENDING))
            return cur.rowcount == 1

    def reopen(self, row: int, prompt: str | None = None, style: str | None = None) -> None:
        """A person decided to send this row again. The old job id is kept in history. Images the row
        already has stay with it: the new ones are added in front of them."""
        r = self.get(row)
        if r is None:
            raise KeyError(row)
        hist = list(r.history)
        if r.remote_id or r.state != PENDING:
            hist.append({"remote_id": r.remote_id, "route": r.route, "state": r.state, "prompt": r.prompt,
                         "error": r.error, "cost_usd": r.cost_usd, "free_images": r.free_images,
                         "at": time.time()})
        self.update(row, state=PENDING, remote_id=None, extra=None, submitted_at=None, finished_at=None,
                    cost_usd=None, free_images=None, censored=0, error=None, history=hist,
                    prompt=prompt if prompt is not None else r.prompt, style=style or r.style)

    def free_used(self) -> int:
        """Free images used by this batch, including earlier tries of resent rows."""
        total = 0
        for row in self.all():
            total += row.free_images or 0
            total += sum(h.get("free_images") or 0 for h in row.history)
        return total

    def spent_text(self) -> str:
        from .planner import usd
        free = self.free_used()
        paid = self.spent_usd()
        images = f"{free} free image{'s' if free != 1 else ''}"
        return images if free and not paid else usd(paid) + (f" and {images}" if free else "")

    def recheck(self, row: int) -> None:
        """Check a started job again without sending anything (lost, failed or slow rows)."""
        r = self.get(row)
        if r is None or not r.remote_id:
            raise ValueError(f"Row {row} has no job to check.")
        self.update(row, state=RUNNING, error=None, finished_at=None)

    def spent_usd(self) -> float:
        with self._lock:
            r = self._db.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM rows").fetchone()
        total = float(r[0] or 0)
        for row in self.all():
            total += sum(h.get("cost_usd") or 0 for h in row.history)
        return round(total, 6)
