"""The window: a small web page served on 127.0.0.1 only, opened in your browser.

Every API call needs the random token that is written into the page, and the Host header must
be the local address, so other web pages cannot drive it.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from . import __version__
from . import journal as J
from .journal import Journal
from .output import FORMATS, rephrase_hint, write_results
from .planner import take_budget, take_free, usd
from .routes import ROUTES, Route, RouteError, make_route, soft_id_from_env
from .runner import Runner, Settings
from .settings import (BatchConfig, add_recent, find_key, forget_recent, list_recent, plan_rows, prices_for,
                       save_key, saved_keys, valid_jobs, KEYS_FILE)
from .table import FIELDS, Table, build_jobs, guess_mapping, read_table, read_text

MIME = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg"}
MAX_UPLOAD = 50 * 1024 * 1024
PREVIEW_ROWS = 300
OPEN_STATES = (J.PENDING, J.RUNNING, J.STALLED, J.SENDING)
PROBLEM_STATES = (J.CENSORED, J.FAILED, J.REJECTED, J.UNCERTAIN, J.LOST)


def default_out(stem: str) -> str:
    """A folder under Pictures, written with ~ so it reads well and works on every system."""
    sub = "Pictures/" if (Path.home() / "Pictures").is_dir() else ""
    return f"~/{sub}ClipCloud Batch/{stem or 'images'}"


def folder_path(text: str) -> Path:
    """~ is the home folder; a bare name like "cats" goes under the home folder, not where the
    program happened to start."""
    text = (text or "").strip().strip('"').strip("'")
    if not text:
        raise ValueError("Choose the output folder.")
    p = Path(text).expanduser()
    return p if p.is_absolute() else Path.home() / p


def pretty(p: str | Path) -> str:
    """A path for people: the home folder written as ~."""
    s, home = str(p), str(Path.home())
    if s == home or s.startswith(home + os.sep):
        return "~" + s[len(home):].replace(os.sep, "/")
    return s


def can_write(p: Path) -> bool:
    q = p
    while not q.exists():
        if q.parent == q:
            return False
        q = q.parent
    return q.is_dir() and os.access(q, os.W_OK)


class App:
    def __init__(self, soft_id: int | None = None):
        self.lock = threading.RLock()
        self.keys: dict[str, str] = {}
        self.soft_id = soft_id
        self.table: Table | None = None
        self.table_name = ""
        self.table_src: dict[str, Any] = {}       # what was uploaded, to read it again with other options
        self.journal: Journal | None = None
        self.runner: Runner | None = None
        self.thread: threading.Thread | None = None
        self.log: list[str] = []
        self.out_dir: Path | None = None
        self.out_label = ""
        self.styles_cache: dict[str, list[dict[str, Any]]] = {}
        self.poll_interval: float | None = None     # None: the route's default (tests use 0)
        self.run_started = 0.0
        self.run_done0 = 0
        self.last_stop: dict[str, str] = {}
        self.held = ""          # why pending rows were left out of the last run: free | cap

    # --- helpers ------------------------------------------------------------------------
    def key_for(self, route: str) -> str:
        return self.keys.get(route) or find_key(route)

    def route(self, name: str | None) -> Route:
        name = name or "direct"
        if name not in ROUTES:
            raise ValueError(f"Unknown route {name!r}")
        return make_route(name, self.key_for(name), soft_id=self.soft_id)

    def styles(self, route: Route) -> list[dict[str, Any]]:
        if route.name not in self.styles_cache:
            self.styles_cache[route.name] = route.styles()
        return self.styles_cache[route.name]

    def add_log(self, text: str) -> None:
        with self.lock:
            self.log.append(time.strftime("%H:%M:%S ") + text)
            del self.log[:-300]

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def open_journal(self, out_dir: str) -> Journal:
        p = folder_path(out_dir)
        if p.exists() and not p.is_dir():
            raise ValueError(f"{p} is a file, not a folder.")
        if self.journal is None or self.out_dir != p:
            if self.running():
                raise ValueError("A batch is running. Stop it before opening another folder.")
            if self.journal is not None:
                self.journal.close()
            self.journal = Journal(p)
            self.out_dir = p
            self.last_stop = {}
        self.out_label = pretty(p)                 # for example ~/Pictures/ClipCloud Batch/cats
        return self.journal

    def _mapping(self, body: dict) -> dict[str, str | None]:
        mapping = {f: (body.get("mapping") or {}).get(f) or None for f in FIELDS}
        if self.table is not None:
            for f, h in mapping.items():
                if h and h not in self.table.headers:
                    mapping[f] = None
        if not mapping["prompt"]:
            raise ValueError("Choose the column with prompts.")
        return mapping

    def _jobs(self, body: dict, route: Route):
        if self.table is None:
            raise ValueError("Choose a table first.")
        mapping = self._mapping(body)
        names = [s["name"] for s in self.styles(route)]
        count = int(body.get("count") or 1)
        if not 1 <= count <= 10:
            raise ValueError("Images per prompt must be 1 to 10.")
        jobs = build_jobs(self.table, mapping, body.get("style") or "HD-HQ", names, body.get("negative") or "",
                          count, "default" if body.get("unknown_style") == "default" else "skip")
        return jobs, mapping

    def _batch_info(self, p: Path) -> dict[str, Any] | None:
        if not Journal.exists(p):
            return None
        j = self.journal if (self.journal is not None and self.out_dir == p) else Journal(p)
        try:
            cfg = BatchConfig.load(j)
            counts = j.counts()
            return {"counts": counts, "total": sum(counts.values()), "source": Path(cfg.source).name,
                    "route": cfg.route, "format": cfg.fmt, "spent": j.spent_text(),
                    "open": sum(counts.get(s, 0) for s in OPEN_STATES),
                    "problems": sum(counts.get(s, 0) for s in PROBLEM_STATES)}
        finally:
            if j is not self.journal:
                j.close()

    def _select(self, route: Route, pending: list[Any], free_only: bool, max_usd: Any) -> tuple[set[int] | None, list[str]]:
        """Which pending rows to send now, for "only free images" and the spending cap."""
        notes: list[str] = []
        only: set[int] | None = None
        self._held_next = ""
        if free_only:
            if route.name != "direct":
                raise ValueError("Only free images works with a ClipCloud key.")
            bal = route.balance() or {}
            if bal.get("usd", 0) > 0:
                raise ValueError("This key has a paid balance. ClipCloud spends it before free images, so "
                                 "\"only free images\" cannot keep the batch free. Untick it to use the balance.")
            free = int(bal.get("free_left") or 0)
            only = set(take_free([(r.row, r.count) for r in pending], free))
            if not only:
                raise ValueError("No free images left today. Come back tomorrow, or untick \"only free images\" "
                                 "and top up.")
            later = len(pending) - len(only)
            if later:
                self._held_next = "free"
            notes.append(f"Free today: sending {len(only)} of {len(pending)} rows."
                         + (f" Continue tomorrow for the other {later}." if later else ""))
        if max_usd not in (None, ""):
            cap = float(max_usd)
            if cap < 0:
                raise ValueError("The spending cap must be 0 or more.")
            prices = prices_for(route, {r.style for r in pending})
            only = set(take_budget([(r.row, r.style, r.count) for r in pending if only is None or r.row in only],
                                   prices, cap, route.per_job_usd()))
            notes.append(f"Spending cap {usd(cap)}: sending {len(only)} rows.")
            if len(only) < len(pending) and not self._held_next:
                self._held_next = "cap"
            if not only:
                raise ValueError("The spending cap is lower than the price of the first row.")
        return only, notes

    # --- key and account ----------------------------------------------------------------
    def api_state(self, _: dict) -> dict:
        saved = saved_keys()
        batch = None
        if self.journal is not None and self.out_dir is not None:
            batch = {"out_dir": self.out_label or str(self.out_dir), **(self._batch_info(self.out_dir) or {})}
        return {"version": __version__,
                "routes": [{"name": k, "label": v[0].split(" (")[0], "has_key": bool(self.key_for(k)),
                            "saved": k in saved, "disabled": k == "rapidapi"} for k, v in ROUTES.items()],
                "formats": list(FORMATS), "running": self.running(), "batch": batch,
                "recent": [{**x, "label": pretty(x["path"])} for x in list_recent()[:8]], "keys_file": str(KEYS_FILE)}

    def api_account(self, body: dict) -> dict:
        name = body.get("route") or "direct"
        if not self.key_for(name):
            return {"ok": False, "missing": True}
        try:
            route = self.route(name)
            route.check()
            self.styles_cache.pop(name, None)
            n = len(self.styles(route))
            bal = route.balance()
        except RouteError as e:
            return {"ok": False, "error": str(e)}
        out: dict[str, Any] = {"ok": True, "styles": n}
        if bal:
            out.update(usd=bal["usd"], free_left=bal["free_left"],
                       balance=f"{usd(bal['usd'])} paid, {bal['free_left']} free images left today")
        return out

    def api_key(self, body: dict) -> dict:
        name, key = body.get("route") or "direct", (body.get("key") or "").strip()
        if not key:
            raise ValueError("Paste the key first.")
        old = self.keys.get(name)
        self.keys[name] = key
        info = self.api_account({"route": name})
        if not info.get("ok"):
            if old:
                self.keys[name] = old
            else:
                self.keys.pop(name, None)
            raise ValueError(info.get("error") or "The key did not work.")
        if body.get("remember"):
            save_key(name, key)
            info["saved"] = True
        return info

    def api_forget_key(self, body: dict) -> dict:
        name = body.get("route") or "direct"
        self.keys.pop(name, None)
        keys = saved_keys()
        if name in keys:
            keys.pop(name)
            KEYS_FILE.write_text(json.dumps(keys), "utf-8")
        return {"ok": True, "still_found": bool(self.key_for(name))}

    def api_styles(self, body: dict) -> dict:
        route = self.route(body.get("route"))
        return {"styles": [{"name": s["name"], "size": f"{s.get('width', '?')}x{s.get('height', '?')}"}
                           for s in self.styles(route)]}

    # --- table --------------------------------------------------------------------------
    def api_table(self, body: dict) -> dict:
        header = body.get("header") or "auto"
        if header not in ("auto", "yes", "no"):
            raise ValueError("Bad header choice.")
        if body.get("again"):            # the same upload, read with another sheet or header choice
            if not self.table_src:
                raise ValueError("Choose a table first.")
            body = {**self.table_src, "sheet": body.get("sheet", self.table_src.get("sheet")), "header": header}
        if body.get("text") is not None:
            text = str(body["text"])
            if not text.strip():
                raise ValueError("Paste some prompts first.")
            table, name = read_text(text, header=header), "pasted prompts"
        else:
            name = os.path.basename(str(body.get("filename") or "prompts.csv"))
            try:
                data = base64.b64decode(body.get("data") or "", validate=False)
            except (binascii.Error, ValueError) as e:
                raise ValueError("Could not read the file.") from e
            if len(data) > MAX_UPLOAD:
                raise ValueError("The file is larger than 50 MB. Split it into smaller tables.")
            if not data:
                raise ValueError("The file is empty.")
            table = read_table(name, data=data, sheet=body.get("sheet") or None, header=header)
        if not table.rows:
            raise ValueError("No rows with text were found in this table.")
        self.table, self.table_name = table, name
        self.table_src = {k: body.get(k) for k in ("text", "filename", "data", "sheet")}
        stem = Path(name).stem if name != "pasted prompts" else time.strftime("batch %Y-%m-%d %H-%M")
        return {"name": name, "headers": table.headers, "rows": len(table.rows), "preview": table.rows[:5],
                "mapping": guess_mapping(table.headers, table.rows), "sheets": table.sheets, "sheet": table.sheet,
                "out_dir": default_out(stem), "has_header": table.has_header, "note": table.note}

    def api_preview(self, body: dict) -> dict:
        route = self.route(body.get("route"))
        jobs, _ = self._jobs(body, route)
        good = [x for x in jobs if not x.error]
        unknown = sorted({x.error.split("'")[1] for x in jobs if x.error and x.error.startswith("unknown style")
                          and "'" in x.error})
        return {"total": len(jobs), "valid": len(good), "skipped": len(jobs) - len(good),
                "images": sum(x.count for x in good), "notes": sum(1 for x in jobs if x.note),
                "unknown_styles": unknown[:20],
                "rows": [{"row": x.row, "prompt": x.prompt, "style": x.style, "count": x.count, "name": x.name,
                          "negative": x.negative, "error": x.error or "", "note": x.note}
                         for x in jobs[:PREVIEW_ROWS]]}

    def api_plan(self, body: dict) -> dict:
        route = self.route(body.get("route"))
        jobs, _ = self._jobs(body, route)
        good = valid_jobs(jobs)
        if not good:
            raise ValueError("No row can be sent: every row was skipped. See the reasons in the table.")
        folder = self._folder(body.get("out_dir") or "")
        # rows the batch folder already finished are not sent again
        sent_before = 0
        if folder.get("batch"):
            p = folder_path(body["out_dir"])
            j = self.journal if (self.journal is not None and self.out_dir == p) else Journal(p)
            try:
                done = {r.row for r in j.all() if r.state not in (J.PENDING, J.SKIPPED)}
            finally:
                if j is not self.journal:
                    j.close()
            sent_before = sum(1 for x in good if x.row in done)
            good = [x for x in good if x.row not in done]
        plan, prices = plan_rows(route, good)
        send = good
        notes: list[str] = []
        if good and (body.get("free_only") or body.get("max_usd") not in (None, "")):
            only, notes = self._select(route, good, bool(body.get("free_only")), body.get("max_usd"))
            send = [x for x in good if only is None or x.row in only]
        send_usd = None
        if all(prices.get(x.style) is not None for x in send):
            per_job = route.per_job_usd()
            send_usd = round(sum((prices.get(x.style) or 0) * x.count + per_job for x in send), 6)
        return {"lines": plan.lines(), "notes": notes, "rows": len(good), "sent_before": sent_before,
                "skipped": len(jobs) - len(valid_jobs(jobs)),
                "send_rows": len(send), "send_images": sum(x.count for x in send), "send_usd": send_usd,
                "send_usd_text": usd(send_usd) if send_usd is not None else "",
                "summary": {"images": plan.images, "total_usd": plan.total_usd, "balance_usd": plan.balance_usd,
                            "balance_usd_text": usd(plan.balance_usd) if plan.balance_usd is not None else "",
                            "free_left": plan.free_left, "paid_images": plan.paid_images,
                            "free_today": plan.free_today, "left_images": plan.left_images,
                            "left_usd": plan.left_usd, "left_usd_text": usd(plan.left_usd), "free_days": plan.free_days},
                "folder": folder, "route": route.name}

    def _folder(self, text: str) -> dict[str, Any]:
        p = folder_path(text)
        info: dict[str, Any] = {"path": str(p), "exists": p.exists(), "writable": can_write(p), "batch": None,
                                "warning": ""}
        if p.exists() and not p.is_dir():
            info["writable"] = False
            info["warning"] = "This is a file, not a folder."
            return info
        if not info["writable"]:
            info["warning"] = "Cannot write to this folder. Choose another one."
        b = self._batch_info(p)
        if b:
            info["batch"] = b
            same = b["source"] and b["source"] == Path(self.table_name).name
            info["same_source"] = bool(same)
            if not same:
                info["warning"] = (f"This folder already has a batch ({b['total']} rows"
                                   + (f" from {b['source']}" if b["source"] else "") + "). Rows are matched by "
                                   "row number, so a different table mixes up the results. Choose a new folder "
                                   "unless you are adding to that batch.")
        elif p.is_dir() and any(x for x in p.iterdir() if not x.name.startswith(".")):
            info["note"] = "The folder has other files. They are kept: new images never overwrite them."
        return info

    # --- run ----------------------------------------------------------------------------
    def api_start(self, body: dict) -> dict:
        if self.running():
            raise ValueError("A batch is already running. Wait for it or stop it first.")
        route = self.route(body.get("route"))
        out_dir = (body.get("out_dir") or "").strip()
        p = folder_path(out_dir)
        if not can_write(p):
            raise ValueError("Cannot write to this folder. Choose another one.")
        folder = self._folder(out_dir)
        if folder.get("batch") and not folder.get("same_source") and not body.get("confirm_other_batch"):
            raise ValueError("CONFIRM_OTHER_BATCH")
        if self.table is None:
            raise ValueError("Choose a table first.")
        jobs, mapping = self._jobs(body, route)
        j = self.open_journal(out_dir)
        j.lock_for_run()
        for n in j.recover():
            self.add_log(f"Row {n} was being sent when the program stopped: marked uncertain, not sent again.")
        cfg = BatchConfig.load(j)
        for w in j.sync(jobs):
            self.add_log(w)
        cfg.route, cfg.style, cfg.mapping, cfg.source = route.name, body.get("style") or "HD-HQ", mapping, \
            self.table_name
        cfg.negative = body.get("negative") or ""
        if body.get("format") in FORMATS:
            cfg.fmt = body["format"]
        cfg.save(j)
        add_recent(j.folder, out_dir, self.table_name)
        pending = j.in_state(J.PENDING)
        only, notes = self._select(route, pending, bool(body.get("free_only")), body.get("max_usd"))
        with self.lock:
            self.log.clear()
        for n in notes:
            self.add_log(n)
        self._launch(j, route, cfg, only, int(body.get("post_concurrency") or 5))
        return {"ok": True}

    def _launch(self, j: Journal, route: Route, cfg: BatchConfig, only: set[int] | None, post: int) -> None:
        settings = Settings(out_dir=j.folder, fmt=cfg.fmt, name_template=cfg.name_template,
                            post_concurrency=max(1, min(post, 20)), only_rows=only,
                            poll_interval=self.poll_interval)

        def on_event(kind, row, msg):
            if kind == "state" and row is not None and row.state not in (J.RUNNING, J.SENDING):
                self.add_log(f"row {row.row}: {row.state}" + (f" ({row.error})" if row.error else ""))
            elif msg:
                self.add_log(msg)

        runner = Runner(j, route, settings, on_event)
        self.runner = runner
        self.held = getattr(self, "_held_next", "") if only else ""
        self.last_stop = {}
        self.run_started = time.time()
        self.run_done0 = sum(1 for r in j.all() if r.state in J.FINAL)

        def work():
            try:
                s = runner.run()
                if s.stop_reason:
                    self.last_stop = {"reason": s.stop_reason, "kind": s.stop_kind}
                self.add_log(f"Finished this run. Spent on the batch: {j.spent_text()}.")
                try:
                    write_results(j.folder, j.all())
                except OSError as e:
                    self.add_log(f"Could not write results.csv ({e}). Is it open in Excel?")
            except J.BatchBusy as e:
                self.last_stop = {"reason": str(e), "kind": "busy"}
                self.add_log(str(e))
            except Exception as e:  # noqa: BLE001
                self.last_stop = {"reason": f"Error: {e}", "kind": "error"}
                self.add_log(f"Error: {e}")

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    def api_open_batch(self, body: dict) -> dict:
        out_dir = (body.get("out_dir") or "").strip()
        p = folder_path(out_dir)
        if not Journal.exists(p):
            raise ValueError("No batch in this folder.")
        j = self.open_journal(out_dir)
        cfg = BatchConfig.load(j)
        add_recent(j.folder, out_dir, cfg.source)
        return {"ok": True, "route": cfg.route, "format": cfg.fmt, "label": self.out_label,
                **(self._batch_info(p) or {})}

    def api_close_batch(self, _: dict) -> dict:
        if self.running():
            raise ValueError("Stop the batch first.")
        if self.journal is not None:
            self.journal.close()
        self.journal, self.out_dir, self.out_label, self.runner = None, None, "", None
        return {"ok": True}

    def api_resume(self, body: dict) -> dict:
        if self.running():
            raise ValueError("The batch is already running.")
        if self.journal is None:
            raise ValueError("Open a batch first.")
        cfg = BatchConfig.load(self.journal)
        route = self.route(body.get("route") or cfg.route)
        self.journal.lock_for_run()
        with self.lock:
            self.log.clear()
        for n in self.journal.recover():
            self.add_log(f"Row {n} was being sent when the program stopped: marked uncertain, not sent again.")
        pending = self.journal.in_state(J.PENDING)
        only, notes = self._select(route, pending, bool(body.get("free_only")), body.get("max_usd"))
        for n in notes:
            self.add_log(n)
        self._launch(self.journal, route, cfg, only, int(body.get("post_concurrency") or 5))
        return {"ok": True}

    def api_stop(self, _: dict) -> dict:
        if self.runner and self.running():
            self.runner.stop()
            self.add_log("Stopping. Requests on the way are allowed to finish so their job ids are saved.")
        return {"ok": True}

    def api_retry(self, body: dict) -> dict:
        """Send rows again, or check their jobs again (free). Works while the batch runs too."""
        j = self.journal
        if j is None:
            raise ValueError("No batch open.")
        mode = body.get("mode") or "resend"
        prompts = {int(k): " ".join(str(v).split()) for k, v in (body.get("prompts") or {}).items()}
        rows = sorted({int(x) for x in (body.get("rows") or [])} | set(prompts))
        if not rows:
            raise ValueError("Choose rows first.")
        done, refused = [], []
        for n in rows:
            r = j.get(n)
            if r is None:
                refused.append(f"row {n}: not in this batch")
                continue
            if mode == "recheck":
                if not r.remote_id or r.state not in (J.FAILED, J.LOST, J.STALLED):
                    refused.append(f"row {n}: nothing to check again")
                    continue
                j.recheck(n)
                done.append(n)
                continue
            new = prompts.get(n) or None
            if r.state not in J.RESENDABLE or r.state == J.SKIPPED:
                refused.append(f"row {n}: is {r.state}")
                continue
            if r.state == J.CENSORED and (not new or new == r.prompt):
                refused.append(f"row {n}: blocked by the content filter, rewrite the prompt first")
                continue
            if r.state in (J.UNCERTAIN, J.LOST) and not body.get("confirm_pay_again"):
                refused.append(f"row {n}: may already be paid or still finish, confirm to send again")
                continue
            j.reopen(n, new)
            done.append(n)
        if not done:
            raise ValueError("; ".join(refused) or "Nothing to do.")
        watch = mode == "recheck"
        if self.running() and self.runner is not None and self.runner.add_rows(done, watch=watch):
            pass
        else:
            if self.running():          # the queue is ending: wait a moment for it, then start again
                self.thread.join(5)     # type: ignore[union-attr]
            if self.running():
                raise ValueError("The batch is finishing. Try again in a few seconds.")
            cfg = BatchConfig.load(j)
            j.lock_for_run()
            self._held_next = ""
            self._launch(j, self.route(cfg.route), cfg, set() if watch else set(done), 5)
        verb = "Checking again" if watch else "Sending again"
        self.add_log(f"{verb}: rows {', '.join(map(str, done))}.")
        return {"ok": True, "rows": done, "refused": refused}

    def api_progress(self, body: dict) -> dict:
        j = self.journal
        with self.lock:
            log = list(self.log[-80:])
        if j is None:
            return {"running": False, "rows": [], "counts": {}, "log": log, "version": 0}
        since = float(body.get("since") or 0)
        version = max(since, j.last_change())
        # a second of overlap: rows changed at the same moment are not lost
        changed = j.all() if since == 0 else j.changed_since(since - 1.0)
        rows = []
        for r in changed:
            rows.append({"row": r.row, "state": r.state, "prompt": r.prompt, "style": r.style, "count": r.count,
                         "files": r.files, "error": r.error or "", "cost": r.cost_usd, "job": r.remote_id or "",
                         "tries": len(r.history) + (1 if r.remote_id or r.state not in (J.PENDING, J.SKIPPED)
                                                    else 0),
                         "hint": rephrase_hint(r.prompt) if r.state == J.CENSORED else ""})
        counts = j.counts()
        running = self.running()
        finished = sum(counts.get(s, 0) for s in J.FINAL)
        eta = None
        if running and self.run_started and self.runner is not None:
            got = finished - self.run_done0
            only = self.runner.s.only_rows
            pending = counts.get(J.PENDING, 0) if only is None else \
                sum(1 for r in j.in_state(J.PENDING) if r.row in only)
            left = counts.get(J.RUNNING, 0) + counts.get(J.SENDING, 0) + pending
            if got >= 3 and left:
                eta = int((time.time() - self.run_started) / got * left)
        stop = dict(self.last_stop)
        if running and self.runner is not None and self.runner.stop_reason:
            stop = {"reason": self.runner.stop_reason, "kind": self.runner.stop_kind}
        return {"running": running, "rows": rows, "counts": counts, "total": sum(counts.values()),
                "spent": j.spent_text(), "out_dir": self.out_label or str(j.folder), "log": log,
                "version": version, "eta": eta, "stop": stop, "full": since == 0, "held": self.held}

    def api_open(self, body: dict) -> dict:
        if not self.out_dir:
            raise ValueError("No folder yet.")
        what = body.get("what") or "folder"
        target = self.out_dir
        if what == "results":
            if self.journal is not None:
                try:
                    write_results(self.out_dir, self.journal.all())
                except OSError:
                    pass
            target = self.out_dir / "results.csv"
        elif what == "file":
            target = (self.out_dir / str(body.get("path") or "")).resolve()
            if self.out_dir.resolve() not in target.parents:
                raise ValueError("Not a file of this batch.")
        if not target.exists():
            raise ValueError(f"{target.name} does not exist yet.")
        _open_path(target)
        return {"ok": True}

    def api_forget_recent(self, body: dict) -> dict:
        forget_recent(str(body.get("path") or ""))
        return {"ok": True}


def _open_path(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


ROUTES_POST = {
    "/api/state": "api_state", "/api/account": "api_account", "/api/key": "api_key",
    "/api/forget-key": "api_forget_key", "/api/styles": "api_styles", "/api/table": "api_table",
    "/api/preview": "api_preview", "/api/plan": "api_plan", "/api/start": "api_start", "/api/stop": "api_stop",
    "/api/retry": "api_retry", "/api/progress": "api_progress", "/api/open-batch": "api_open_batch",
    "/api/close-batch": "api_close_batch", "/api/resume": "api_resume", "/api/open": "api_open",
    "/api/forget-recent": "api_forget_recent",
}


def make_handler(app: App, token: str, port_ref: dict | None = None):
    page = resources.files("clipcloud_batch").joinpath("gui.html").read_text("utf-8")
    from .cli import EXAMPLE

    class Handler(BaseHTTPRequestHandler):
        server_version = "clipcloud-batch"

        def log_message(self, *a):  # quiet
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            return host in ("127.0.0.1", "localhost", "::1")

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            u = urlparse(self.path)
            q = dict(x.split("=", 1) for x in u.query.split("&") if "=" in x)
            if u.path == "/":
                html = page.replace("__TOKEN__", token).replace("__VERSION__", __version__)
                return self._send(200, html.encode(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                   "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
                                   "Referrer-Policy": "no-referrer"})
            if u.path == "/example.csv":
                return self._send(200, EXAMPLE.encode("utf-8-sig"), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="prompts-example.csv"'})
            if u.path.startswith("/files/"):
                if q.get("t") != token or app.out_dir is None:
                    return self._send(403, b"forbidden", "text/plain")
                base = app.out_dir.resolve()
                target = (base / unquote(u.path[len("/files/"):])).resolve()
                if base not in target.parents or target.suffix.lower() not in MIME or not target.is_file():
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, target.read_bytes(), MIME[target.suffix.lower()],
                                  {"Cache-Control": "private, max-age=3600"})
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Token") != token:
                return self._json(403, {"error": "forbidden"})
            fn = ROUTES_POST.get(urlparse(self.path).path)
            if not fn:
                return self._json(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_UPLOAD * 2:
                    return self._json(413, {"error": "The file is too large."})
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                if not isinstance(body, dict):
                    raise ValueError("Bad request.")
                return self._json(200, getattr(app, fn)(body))
            except (RouteError, J.BatchBusy, ValueError, KeyError, OSError) as e:
                return self._json(400, {"error": str(e)})
            except sqlite3.DatabaseError as e:
                return self._json(400, {"error": f"The batch journal in this folder is damaged ({e}). The images "
                                                 "and results.csv are kept; start the batch in a new folder."})
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})

    return Handler


def serve(port: int = 0, open_browser: bool = True, soft_id: int | None = None) -> int:
    app = App(soft_id if soft_id is not None else soft_id_from_env())
    token = secrets.token_urlsafe(18)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, token))
    except OSError as e:
        print(f"Cannot open port {port} ({e}). Try another one: clipcloud-batch gui --port 0", flush=True)
        return 2
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"ClipCloud Batch is open at {url}\nKeep this terminal open while images are made. Ctrl+C quits.",
          flush=True)
    headless = sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or
                                                         os.environ.get("WAYLAND_DISPLAY"))
    if headless and open_browser:
        print("No screen found. On your computer run: ssh -L PORT:127.0.0.1:PORT this-server, then open the "
              "address above (start with --port to choose PORT).", flush=True)
    if open_browser and not headless:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        if app.runner and app.running():
            app.runner.stop()
            print("Saving job ids of requests on the way...", flush=True)
            if app.thread:
                app.thread.join(130)      # an api.market check can hold for two minutes
        print("Bye. Open the same output folder again to continue.", flush=True)
    finally:
        httpd.server_close()
    return 0
