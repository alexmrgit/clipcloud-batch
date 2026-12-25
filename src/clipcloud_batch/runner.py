"""The queue: send each row once, keep checking it, save the images.

Order of work for a row:
  1. journal: pending -> sending (on disk)
  2. one POST
  3. journal: sending -> running with the job id (on disk), before any waiting
  4. checks until the job ends, then the images are downloaded and saved
A POST is sent again only when the route proves nothing was started (connection refused,
"busy, try later"). Anything else is left for a person to decide.
"""
from __future__ import annotations

import random
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import journal as J
from .journal import Journal, Row
from .output import convert, file_paths, write_file, write_results
from .routes import Busy, Rejected, Route, RouteError, Uncertain

Event = Callable[[str, "Row | None", str], None]


@dataclass
class Settings:
    out_dir: Path
    fmt: str = "webp"
    name_template: str = "{row:04d}-{prompt}"
    post_concurrency: int = 5          # POST requests at the same time
    max_running: int = 50              # rows sent and not finished yet
    max_wait: float = 30 * 60          # give up waiting for one job (it is checked again next run)
    poll_interval: float | None = None  # None: the route's default
    busy_retries: int = 8
    only_rows: set[int] | None = None  # send only these pending rows (free-only, budget cap)
    results_every: float = 5.0         # seconds between rewrites of results.csv
    backoff_start: float = 5.0         # first pause after a quick error answer while checking a job
    backoff_max: float = 60.0
    quick_answer: float = 5.0          # a check that ends sooner than this did not wait on the server


@dataclass
class Summary:
    counts: dict[str, int] = field(default_factory=dict)
    sent: int = 0
    spent_usd: float = 0.0
    stopped: bool = False
    stop_reason: str = ""
    stop_kind: str = ""                # user | balance | key | network


class Runner:
    def __init__(self, journal: Journal, route: Route, settings: Settings, on_event: Event | None = None,
                 sleep: Callable[[float], None] | None = None):
        self.j = journal
        self.route = route
        self.s = settings
        self.on_event = on_event or (lambda kind, row, msg: None)
        self.stop_new = threading.Event()      # no more POSTs
        self.stop_all = threading.Event()      # stop checking too
        self._post_slots = threading.Semaphore(max(1, settings.post_concurrency))
        self._lock = threading.Lock()
        self._taken: set[str] = set()
        self._sent = 0
        self._stop_reason = ""
        self.stop_kind = ""
        self._sleep_override = sleep
        self._pause_until = 0.0              # all POSTs wait until then after "slow down"
        self._results_at = 0.0
        self._results_dirty = False
        self._flock = threading.Lock()         # guards the task list below
        self._pool: ThreadPoolExecutor | None = None
        self._futures: list[Any] = []
        self._accepting = False

    # --- control ------------------------------------------------------------------------
    def stop(self, reason: str = "Stopped by you.") -> None:
        if not self._stop_reason:
            self._stop_reason = reason
            self.stop_kind = "user"
        self.stop_new.set()
        self.stop_all.set()

    @property
    def stop_reason(self) -> str:
        return self._stop_reason

    def _halt_sending(self, reason: str, kind: str) -> None:
        if not self.stop_new.is_set():
            self._stop_reason = reason
            self.stop_kind = kind
            self.stop_new.set()
            self._emit("warn", None, reason)

    def add_rows(self, rows: list[int], watch: bool = False) -> bool:
        """Add rows while the queue runs (a person sent rows again). False if the queue is ending
        or stopped sending; then start a new run instead."""
        with self._flock:
            if not self._accepting or self._pool is None or (not watch and self.stop_new.is_set()):
                return False
            if self.s.only_rows is not None:
                self.s.only_rows.update(rows)
            fn = self._watch if watch else self._send_and_watch
            for n in rows:
                self._futures.append(self._pool.submit(self._guard, fn, n))
        self._emit("info", None, f"Added {len(rows)} row(s) to the running batch.")
        return True

    def _wait(self, seconds: float) -> bool:
        """Sleep unless stopped. True if stopped."""
        if self._sleep_override is not None:
            self._sleep_override(seconds)
            return self.stop_all.is_set()
        return self.stop_all.wait(max(0.0, seconds))

    def _emit(self, kind: str, row: Row | None, msg: str = "") -> None:
        try:
            self.on_event(kind, row, msg)
        except Exception:   # a display problem must never break the queue
            pass

    def _changed(self, row_no: int, msg: str = "") -> None:
        row = self.j.get(row_no)
        self._emit("state", row, msg)
        if row and row.state in J.FINAL:
            self._write_results()

    def _write_results(self, force: bool = False) -> None:
        """results.csv is rewritten at most every few seconds (a big table would make every row slow),
        and always at the end of the run."""
        now = time.monotonic()
        with self._lock:
            if not force and now - self._results_at < self.s.results_every:
                self._results_dirty = True
                return
            self._results_at, self._results_dirty = now, False
            try:
                write_results(self.s.out_dir, self.j.all())
            except OSError as e:
                self._emit("warn", None, f"Could not write results.csv ({e}). Is it open in Excel?")

    # --- main ---------------------------------------------------------------------------
    def run(self) -> Summary:
        self.s.out_dir.mkdir(parents=True, exist_ok=True)
        for n in self.j.recover():
            self._emit("warn", self.j.get(n), f"Row {n}: the program stopped while sending it. Marked uncertain, "
                                              "not sent again.")
        # Rows reported "lost" in the last hour are checked again once, for free: a short server
        # problem should not make anyone pay twice.
        for r in self.j.in_state(J.LOST):
            if r.remote_id and r.finished_at and time.time() - r.finished_at < 3600 and not r.extra.get("rechecked"):
                self.j.update(r.row, state=J.RUNNING, error=None, extra={**r.extra, "rechecked": True})
        rows = self.j.all()
        with self._lock:
            for r in rows:
                self._taken.update(r.files)
                self._taken.update(r.extra.get("planned") or [])
        watch, other_route = [], []
        for r in rows:
            if r.state in J.WATCH:
                (watch if (r.route or self.route.name) == self.route.name else other_route).append(r)
        for r in other_route:
            self._emit("warn", r, f"Row {r.row} was started through {r.route}. Run with --route {r.route} "
                                  "to finish it.")
        pending = [r for r in rows if r.state == J.PENDING
                   and (self.s.only_rows is None or r.row in self.s.only_rows)]
        self._emit("info", None, f"{len(watch)} row{'' if len(watch) == 1 else 's'} to check, "
                                 f"{len(pending)} row{'' if len(pending) == 1 else 's'} to send.")
        self._pool = ThreadPoolExecutor(max_workers=max(1, self.s.max_running), thread_name_prefix="row")
        with self._flock:
            self._accepting = True
            self._futures = [self._pool.submit(self._guard, self._watch, r.row) for r in watch]
            self._futures += [self._pool.submit(self._guard, self._send_and_watch, r.row) for r in pending]
        try:
            while True:
                with self._flock:
                    left = [f for f in self._futures if not f.done()]
                    if not left:
                        self._accepting = False       # nothing can be added after this point
                        break
                wait(left, timeout=1.0, return_when=FIRST_COMPLETED)
        finally:
            with self._flock:
                self._accepting = False
            self._pool.shutdown(wait=True)
        self._write_results(force=True)
        self.j.unlock()            # other programs (or the window's next run) may use the folder now
        return Summary(counts=self.j.counts(), sent=self._sent, spent_usd=self.j.spent_usd(),
                       stopped=self.stop_new.is_set(), stop_reason=self._stop_reason, stop_kind=self.stop_kind)

    def _guard(self, fn: Callable[[int], None], row_no: int) -> None:
        try:
            fn(row_no)
        except Exception as e:  # keep other rows going; the row keeps its state and id
            self._emit("warn", self.j.get(row_no), f"Row {row_no}: unexpected error: {e!r}")

    # --- one row ------------------------------------------------------------------------
    def _send_and_watch(self, row_no: int) -> None:
        if self._send(row_no):
            self._watch(row_no)

    def _send(self, row_no: int) -> bool:
        tries = 0
        while True:
            if self.stop_new.is_set():
                return False
            with self._post_slots:
                pause = self._pause_until - time.monotonic()
                if pause > 0 and self._wait(pause):
                    return False
                if self.stop_new.is_set():
                    return False
                if not self.j.claim_for_send(row_no, self.route.name):     # on disk before the POST
                    return False
                row = self.j.get(row_no)
                assert row is not None
                try:
                    sub = self.route.submit(row.prompt, row.style, row.count, row.negative)
                except Busy as e:
                    # proven not started: back to pending, maybe try again
                    self.j.update(row_no, state=J.PENDING, route=None, error=f"busy: {e}")
                    tries += 1
                    if tries > self.s.busy_retries:
                        self._changed(row_no, f"Row {row_no}: the server stays busy. It stays pending.")
                        self._halt_sending("Cannot reach the server for several minutes (" + str(e) + "). "
                                           "Rows not sent yet stay pending: check the connection and continue.",
                                           "network")
                        return False
                    wait = e.retry_after
                    # the server asked to slow down: every request waits, not only this row
                    self._pause_until = max(self._pause_until, time.monotonic() + wait)
                except Rejected as e:
                    if e.out_of_balance or e.bad_key:
                        self.j.update(row_no, state=J.PENDING, route=None, error=str(e))
                        self._changed(row_no)
                        self._halt_sending(("Out of balance: " if e.out_of_balance else "Key problem: ")
                                           + f"{e}. Rows not sent yet stay pending.",
                                           "balance" if e.out_of_balance else "key")
                        return False
                    self.j.update(row_no, state=J.REJECTED, error=str(e), finished_at=time.time())
                    self._changed(row_no, f"Row {row_no}: refused: {e}")
                    return False
                except Uncertain as e:
                    self.j.update(row_no, state=J.UNCERTAIN, error=str(e), finished_at=time.time())
                    self._changed(row_no, f"Row {row_no}: {e}")
                    return False
                except Exception as e:     # unknown failure after the POST may have gone out
                    self.j.update(row_no, state=J.UNCERTAIN, error=f"Unexpected error while sending: {e!r}",
                                  finished_at=time.time())
                    self._changed(row_no)
                    return False
                else:
                    self.j.update(row_no, state=J.RUNNING, remote_id=sub.remote_id, extra=sub.extra,
                                  submitted_at=time.time(), error=None)
                    with self._lock:
                        self._sent += 1
                    self._changed(row_no)
                    return True
            if self._wait(wait * random.uniform(1.0, 1.3)):
                return False

    def _watch(self, row_no: int) -> None:
        row = self.j.get(row_no)
        if row is None or not row.remote_id:
            return
        if row.state == J.STALLED:
            self.j.update(row_no, state=J.RUNNING, error=None)
        interval = self.route.poll_interval if self.s.poll_interval is None else self.s.poll_interval
        # Routes that wait on the server (api.market, Apify) have no pause of their own. A quick
        # "still running" from them is an error answer or no connection: wait 5 s, then longer.
        backoff_start = self.s.backoff_start if self.s.poll_interval is None else 0.0
        backoff = 0.0
        started = time.time()
        first = True
        while True:
            # The first check comes sooner: small styles are often ready in a minute.
            if interval and self._wait((min(interval, 20) if first else interval) * random.uniform(0.85, 1.15)):
                return
            first = False
            if self.stop_all.is_set():
                return
            t0 = time.monotonic()
            p = self.route.poll(row.remote_id, row.extra)
            quick = time.monotonic() - t0 < self.s.quick_answer
            if p.state == "running":
                if time.time() - started > self.s.max_wait:
                    self.j.update(row_no, state=J.STALLED,
                                  error=f"Not ready after {int(self.s.max_wait // 60)} minutes. "
                                        "Run again to keep checking (it will not be sent again).")
                    self._changed(row_no)
                    return
                if p.retry_after or (quick and backoff_start):
                    backoff = min(self.s.backoff_max, backoff * 2 if backoff else backoff_start)
                    if self._wait(max(p.retry_after, backoff if quick else 0.0)):
                        return
                else:
                    backoff = 0.0
                continue
            if p.state == "done":
                self._save(row, p)
                return
            if p.state == "auth":            # the key stopped working: stop everything, keep the job ids
                self._halt_sending(p.message + " Rows keep their job ids: fix the key and continue.", "key")
                self.stop_all.set()
                return
            fields: dict[str, Any] = {"finished_at": time.time(), "cost_usd": p.cost_usd,
                                      "free_images": p.free_images, "censored": p.censored}
            if p.state == "censored":
                self.j.update(row_no, state=J.CENSORED, error=p.message or "All images were blocked", **fields)
            elif p.state == "lost":
                self.j.update(row_no, state=J.LOST, error=p.message, **fields)
            else:
                self.j.update(row_no, state=J.FAILED, error=p.message or "The job failed", **fields)
            self._changed(row_no)
            return

    def _save(self, row: Row, p: Any) -> None:
        planned = row.extra.get("planned") or []
        with self._lock:
            if len(planned) == len(p.urls) and all(x.endswith("." + self.s.fmt) for x in planned):
                rel = list(planned)          # chosen before a crash: write the same files again
            else:
                paths = file_paths(self.s.out_dir, row, len(p.urls), self.s.fmt, self.s.name_template,
                                   self._taken)
                rel = [x.relative_to(self.s.out_dir).as_posix() for x in paths]
            self._taken.update(rel)
        paths = [self.s.out_dir / x for x in rel]
        self.j.update(row.row, extra={**row.extra, "planned": rel})    # on disk before downloading
        saved: list[str] = []
        error = None
        for url, path, name in zip(p.urls, paths, rel):
            try:
                write_file(path, convert(self.route.download(url), self.s.fmt))
                saved.append(name)
            except (RouteError, OSError, RuntimeError, ValueError) as e:
                error = str(e)
        fields: dict[str, Any] = {"finished_at": time.time(), "cost_usd": p.cost_usd,
                                  "free_images": p.free_images, "censored": p.censored,
                                  "files": saved + [x for x in row.files if x not in saved]}
        if not p.urls:
            self.j.update(row.row, state=J.FAILED, error="Finished without images", **fields)
        elif error and not saved:
            self.j.update(row.row, state=J.FAILED, error=f"{error} (job {row.remote_id} was paid; "
                                                         "the images could not be saved)", **fields)
        else:
            note = []
            if error:
                note.append(f"{len(p.urls) - len(saved)} of {len(p.urls)} images not saved: {error}")
            if p.censored:
                note.append(f"{p.censored} image(s) blocked by the content filter")
            self.j.update(row.row, state=J.DONE, error="; ".join(note) or None, **fields)
        self._changed(row.row)
