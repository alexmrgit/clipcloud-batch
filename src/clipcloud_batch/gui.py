"""The window: a small web page served on 127.0.0.1 only, shown in the browser or in the app.

Every API call needs the random token that is written into the page, and the Host header must
be the local address, so other web pages cannot drive it.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from . import journal as J
from .journal import Journal
from .output import FORMATS, rephrase_hint, write_results
from .planner import UnknownPrice, take_budget, take_free, usd
from .routes import KNOWN_STYLES, ROUTES, Route, RouteError, make_route, soft_id_from_env
from .runner import Runner, Settings
from .settings import (BatchConfig, add_recent, find_key, forget_recent, is_recent, list_recent, plan_rows,
                       prices_for, load_prefs, save_key, save_prefs, saved_keys, valid_jobs, KEYS_FILE)
from .styles import INFO as STYLE_INFO
from .styles import ordered
from .table import FIELDS, Table, build_jobs, guess_mapping, read_table, read_text, resolve_style

MIME = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg"}
MAX_UPLOAD = 50 * 1024 * 1024
PREVIEW_ROWS = 300
ROUTE_TTL = 3600.0          # prices are asked again after an hour
NAME_TEMPLATES = {"row-prompt": "{row:04d}-{prompt}", "prompt": "{prompt}", "row": "{row:04d}",
                  "style-row": "{style}/{row:04d}-{prompt}"}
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


def forbidden_name(path: str, windows: bool = os.name == "nt") -> bool:
    """Windows does not allow these characters in folder names. The colon after the drive letter is fine."""
    return windows and bool(re.search(r'[<>"|?*]|(?<!^[A-Za-z]):', path))


def can_write(p: Path) -> bool:
    q = p
    while not q.exists():
        if q.parent == q:
            return False
        q = q.parent
    return q.is_dir() and os.access(q, os.W_OK)


def free_folder(p: Path) -> Path:
    """The folder itself if it is new or empty, else "name 2", "name 3" ..."""
    def used(q: Path) -> bool:
        try:
            return q.exists() and (not q.is_dir() or any(q.iterdir()))
        except OSError:
            return True
    if not used(p):
        return p
    for k in range(2, 1000):
        q = p.with_name(f"{p.name} {k}")
        if not used(q):
            return q
    return p


@lru_cache(maxsize=1500)
def _thumb(path: str, mtime: float, size: int) -> bytes:
    from PIL import Image
    with Image.open(path) as im:
        im.draft("RGB", (size, size))
        im = im.convert("RGB")
        im.thumbnail((size, size))
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=80)
        return buf.getvalue()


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
        self.held = ""          # why pending rows were left out of the last run: free | cap | test
        self.table_for: Path | None = None        # the batch folder the loaded table was started in
        self.is_app = False                       # shown in the app's own window, not in a browser
        self.pick_folder: Any = None              # the app's native folder dialog
        self.on_quit: Any = None
        self.close_asked = 0.0                    # the app window was asked to close during a batch
        self._routes: dict[tuple[str, str], tuple[float, Route]] = {}

    # --- helpers ------------------------------------------------------------------------
    def key_for(self, route: str) -> str:
        return self.keys.get(route) or find_key(route)

    def route(self, name: str | None) -> Route:
        name = name or "direct"
        if name not in ROUTES:
            raise ValueError(f"Unknown route {name!r}")
        key = self.key_for(name)
        with self.lock:                           # kept, so prices are not asked again for every change
            made, route = self._routes.get((name, key), (0.0, None))
            if route is None or time.time() - made > ROUTE_TTL:
                route = make_route(name, key, soft_id=self.soft_id)
                self._routes[(name, key)] = (time.time(), route)
        return route

    def style_list(self, name: str | None) -> list[dict[str, Any]]:
        """The styles of the route. Without a key or a connection: the list that comes with the program,
        so the rows can be checked before a key is added."""
        name = name or "direct"
        if self.key_for(name):
            try:
                return self.styles(self.route(name))
            except RouteError:
                pass
        return [{"name": k, "width": w, "height": h} for k, (_, w, h) in KNOWN_STYLES.items()]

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

    def _jobs(self, body: dict, styles: list[dict[str, Any]]):
        if self.table is None:
            raise ValueError("Add prompts first.")
        mapping = self._mapping(body)
        names = [s["name"] for s in styles]
        edits = {int(k): {f: str(x or "") for f, x in v.items() if f in FIELDS}
                 for k, v in (body.get("edits") or {}).items() if isinstance(v, dict)}
        removed = {int(x) for x in body.get("removed") or []}
        count = int(body.get("count") or 1)
        if not 1 <= count <= 10:
            raise ValueError("Images per prompt must be 1 to 10.")
        jobs = build_jobs(self.table, mapping, body.get("style") or "HD-HQ", names, body.get("negative") or "",
                          count, "default" if body.get("unknown_style") == "default" else "skip",
                          edits=edits, removed=removed, one_style=bool(body.get("one_style")))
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

    def _select(self, route: Route, pending: list[Any], free_only: bool, max_usd: Any,
                first: Any = None) -> tuple[set[int] | None, list[str]]:
        """Which pending rows to send now, for "only free images", the spending limit and a test run."""
        notes: list[str] = []
        only: set[int] | None = None
        self._held_next = ""
        everything = len(pending)
        if first:
            n = max(1, int(first))
            if n < everything:
                pending = pending[:n]
                only = {r.row for r in pending}
                self._held_next = "test"
        if free_only:
            if route.name != "direct":
                raise ValueError("Only free images works with a ClipCloud key.")
            bal = route.balance() or {}
            if bal.get("usd", 0) > 0:
                raise ValueError("This key has a paid balance, and ClipCloud spends it before free images. "
                                 "Untick \"Only free images\".")
            free = int(bal.get("free_left") or 0)
            only = set(take_free([(r.row, r.count) for r in pending], free))
            if not only:
                raise ValueError("No free images left today. Come back tomorrow or top up.")
            later = len(pending) - len(only)
            if later:
                self._held_next = "free"
            notes.append(f"Free today: sending {len(only)} of {len(pending)} rows."
                         + (f" The other {later} wait." if later else ""))
        if max_usd not in (None, ""):
            cap = float(max_usd)
            if cap < 0:
                raise ValueError("The spending limit must be 0 or more.")
            rows = [r for r in pending if only is None or r.row in only]
            prices = prices_for(route, {r.style for r in rows})
            only = set(take_budget([(r.row, r.style, r.count) for r in rows], prices, cap, route.per_job_usd()))
            notes.append(f"Spending limit {usd(cap)}: sending {len(only)} of {everything} rows.")
            if len(only) < len(pending) and not self._held_next:
                self._held_next = "cap"
            if not only:
                raise ValueError("The spending limit is lower than the price of the first row.")
        return only, notes

    # --- key and account ----------------------------------------------------------------
    def api_state(self, _: dict) -> dict:
        saved = saved_keys()
        batch = None
        if self.journal is not None and self.out_dir is not None:
            batch = {"out_dir": self.out_label or str(self.out_dir), **(self._batch_info(self.out_dir) or {})}
        return {"version": __version__, "app": self.is_app, "can_quit": self.on_quit is not None,
                "routes": [{"name": k, "label": v[0].split(" (")[0], "has_key": bool(self.key_for(k)),
                            "saved": k in saved, "disabled": k == "rapidapi"} for k, v in ROUTES.items()],
                "formats": list(FORMATS), "running": self.running(), "batch": batch,
                "recent": [{**x, "label": pretty(x["path"])} for x in list_recent()[:12]],
                "keys_file": pretty(KEYS_FILE), "prefs": load_prefs()}

    def api_prefs(self, body: dict) -> dict:
        save_prefs(body)
        return {"ok": True}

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
                       usd_text=usd(bal["usd"]))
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
        return {"styles": ordered(self.style_list(body.get("route")))}

    def api_prices(self, body: dict) -> dict:
        """The price of one image in every style. all: no price is missing."""
        route = self.route(body.get("route"))
        prices = prices_for(route, {s["name"] for s in self.styles(route)})
        return {"prices": {k: usd(v) for k, v in prices.items() if v is not None},
                "all": all(v is not None for v in prices.values())}

    # --- table --------------------------------------------------------------------------
    def api_table(self, body: dict) -> dict:
        header = body.get("header") or "auto"
        if header not in ("auto", "yes", "no"):
            raise ValueError("Bad header choice.")
        if body.get("again"):            # the same upload, read with another sheet or header choice
            if not self.table_src:
                raise ValueError("Add prompts first.")
            body = {**self.table_src, "sheet": body.get("sheet", self.table_src.get("sheet")), "header": header}
        if body.get("example"):
            from .cli import EXAMPLE
            table, name = read_table("example.csv", data=EXAMPLE.encode(), header=header), "example.csv"
        elif body.get("text") is not None:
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
        if not body.get("again"):
            self.table_for = None
        self.table, self.table_name = table, name
        self.table_src = {k: body.get(k) for k in ("text", "filename", "data", "sheet", "example")}
        stem = Path(name).stem if name != "pasted prompts" else time.strftime("batch %Y-%m-%d %H-%M")
        return {"name": name, "headers": table.headers, "rows": len(table.rows), "preview": table.rows[:5],
                "last_line": max([table.line(i) for i in range(len(table.rows))], default=1),
                "mapping": guess_mapping(table.headers, table.rows), "sheets": table.sheets, "sheet": table.sheet,
                "out_dir": default_out(stem), "has_header": table.has_header, "note": table.note}

    def api_preview(self, body: dict) -> dict:
        jobs, mapping = self._jobs(body, self.style_list(body.get("route")))
        good = [x for x in jobs if not x.error]
        sent = self._sent_rows(body.get("out_dir") or "")
        shown = [x for x in jobs if x.error] if body.get("only_bad") else jobs
        limit = max(1, min(int(body.get("limit") or PREVIEW_ROWS), 5000))
        own = set()
        if mapping.get("style") and self.table is not None:
            i = self.table.headers.index(mapping["style"])
            own = {self.table.line(n) for n, r in enumerate(self.table.rows) if i < len(r) and r[i].strip()}
        for k, v in (body.get("edits") or {}).items():
            if isinstance(v, dict) and "style" in v:
                (own.add if v["style"] else own.discard)(int(k))
        unknown = sorted({x.error.split("'")[1] for x in jobs if x.error and x.error.startswith("unknown style")
                          and "'" in x.error})
        return {"total": len(jobs), "valid": len(good), "skipped": len(jobs) - len(good),
                "images": sum(x.count for x in good), "notes": sum(1 for x in jobs if x.note),
                "unknown_styles": unknown[:20], "shown_of": len(shown),
                "own_style": sum(1 for x in jobs if x.row in own),
                "rows": [{"row": x.row, "prompt": x.prompt, "style": x.style, "count": x.count, "name": x.name,
                          "negative": x.negative, "error": x.error or "", "note": x.note, "own": x.row in own,
                          "sent": x.row in sent}
                         for x in shown[:limit]]}

    def _sent_rows(self, out_dir: str) -> dict[int, Any]:
        """Rows of this table that the batch folder has already sent (only if it is the same table)."""
        try:
            p = folder_path(out_dir)
        except ValueError:
            return {}
        if not Journal.exists(p):
            return {}
        j = self.journal if (self.journal is not None and self.out_dir == p) else Journal(p)
        try:
            source = Path(BatchConfig.load(j).source).name
            if source and source != Path(self.table_name).name:
                return {}
            return {r.row: r for r in j.all() if r.state not in (J.PENDING, J.SKIPPED)}
        finally:
            if j is not self.journal:
                j.close()

    def api_plan(self, body: dict) -> dict:
        route = self.route(body.get("route"))
        jobs, _ = self._jobs(body, self.styles(route))
        good = valid_jobs(jobs)
        if not good:
            raise ValueError("No row can be sent yet. The reasons are next to the rows.")
        folder = self._folder(body.get("out_dir") or "")
        # rows the batch folder already finished are not sent again
        sent_before = changed = 0
        if folder.get("batch"):
            p = folder_path(body["out_dir"])
            j = self.journal if (self.journal is not None and self.out_dir == p) else Journal(p)
            try:
                done = {r.row: (r.history[0].get("prompt", r.prompt) if r.history else r.prompt)
                        for r in j.all() if r.state not in (J.PENDING, J.SKIPPED)}
            finally:
                if j is not self.journal:
                    j.close()
            sent_before = sum(1 for x in good if x.row in done)
            changed = sum(1 for x in good if x.row in done and done[x.row] != x.prompt)
            good = [x for x in good if x.row not in done]
        plan, prices = plan_rows(route, good)
        send = good
        notes: list[str] = []
        if good and (body.get("free_only") or body.get("first") or body.get("max_usd") not in (None, "")):
            only, notes = self._select(route, good, bool(body.get("free_only")), body.get("max_usd"),
                                       body.get("first"))
            send = [x for x in good if only is None or x.row in only]
        send_usd = None
        if all(prices.get(x.style) is not None for x in send):
            per_job = route.per_job_usd()
            send_usd = round(sum((prices.get(x.style) or 0) * x.count + per_job for x in send), 6)
        return {"lines": plan.lines(), "notes": notes, "rows": len(good), "sent_before": sent_before, "changed": changed,
                "skipped": len(jobs) - len(valid_jobs(jobs)),
                "send_rows": len(send), "send_images": sum(x.count for x in send), "send_usd": send_usd,
                "send_usd_text": usd(send_usd) if send_usd is not None else "",
                "summary": {"images": plan.images, "total_usd": plan.total_usd, "balance_usd": plan.balance_usd,
                            "balance_usd_text": usd(plan.balance_usd) if plan.balance_usd is not None else "",
                            "free_left": plan.free_left, "paid_images": plan.paid_images,
                            "free_today": plan.free_today, "left_images": plan.left_images,
                            "left_usd": plan.left_usd,
                            "left_usd_text": usd(plan.left_usd) if plan.left_usd is not None else "", "free_days": plan.free_days},
                "folder": folder, "route": route.name,
                "styles": [{"style": s.style, "images": s.images, "price": usd(s.price), "cost": usd(s.cost)}
                           for s in plan.styles],
                "per_job": usd(plan.per_job) if plan.per_job else ""}

    def api_rest(self, body: dict) -> dict:
        """The price of the rows of the open batch that are still waiting."""
        if self.journal is None:
            raise ValueError("Open a batch first.")
        pending = self.journal.in_state(J.PENDING)
        route = self.route(body.get("route") or BatchConfig.load(self.journal).route)
        plan, _ = plan_rows(route, pending)
        return {"rows": len(pending), "images": plan.images, "total_usd": plan.total_usd,
                "total_text": usd(plan.total_usd) if plan.total_usd is not None else "",
                "balance_usd": plan.balance_usd, "free_left": plan.free_left, "left_images": plan.left_images}

    def _folder(self, text: str) -> dict[str, Any]:
        p = folder_path(text)
        info: dict[str, Any] = {"path": str(p), "exists": p.exists(), "writable": can_write(p), "batch": None,
                                "warning": ""}
        if p.exists() and not p.is_dir():
            info["writable"] = False
            info["warning"] = "This is a file, not a folder."
            return info
        if forbidden_name(str(p)):
            info["writable"] = False
            info["warning"] = 'A folder name cannot contain < > " : | ? *'
            return info
        if not info["writable"]:
            info["warning"] = "This folder cannot be written to. Choose another one."
        b = self._batch_info(p)
        if b:
            info["batch"] = b
            same = b["source"] and b["source"] == Path(self.table_name).name
            info["same_source"] = bool(same)
            info["fresh"] = pretty(free_folder(p))
            if not same:
                info["warning"] = (f"This folder already has a batch ({b['total']} rows"
                                   + (f" from {b['source']}" if b["source"] else "") + "). A different table "
                                   "would mix up the results.")
        elif p.is_dir() and any(x for x in p.iterdir() if not x.name.startswith(".")):
            info["note"] = "The folder has other files. They will not be changed."
        return info

    # --- run ----------------------------------------------------------------------------
    def api_start(self, body: dict) -> dict:
        if self.running():
            raise ValueError("A batch is already running. Wait for it or stop it first.")
        route = self.route(body.get("route"))
        out_dir = (body.get("out_dir") or "").strip()
        p = folder_path(out_dir)
        if not can_write(p):
            raise ValueError("This folder cannot be written to. Choose another one.")
        folder = self._folder(out_dir)
        if folder.get("batch") and not folder.get("same_source") and not body.get("confirm_other_batch"):
            raise ValueError("CONFIRM_OTHER_BATCH")
        if self.table is None:
            raise ValueError("Add prompts first.")
        jobs, mapping = self._jobs(body, self.styles(route))
        j = self.open_journal(out_dir)
        j.lock_for_run()
        for n in j.recover():
            self.add_log(f"Row {n} was being sent when the program stopped: marked uncertain, not sent again.")
        cfg = BatchConfig.load(j)
        for w in j.sync(jobs, prune=self.table_for == p):
            self.add_log(w)
        cfg.route, cfg.style, cfg.mapping, cfg.source = route.name, body.get("style") or "HD-HQ", mapping, \
            self.table_name
        cfg.negative = body.get("negative") or ""
        if body.get("format") in FORMATS:
            cfg.fmt = body["format"]
        cfg.name_template = NAME_TEMPLATES.get(body.get("names") or "", cfg.name_template)
        cfg.save(j)
        self.table_for = p
        add_recent(j.folder, out_dir, self.table_name)
        pending = j.in_state(J.PENDING)
        only, notes = self._select(route, pending, bool(body.get("free_only")), body.get("max_usd"),
                                   body.get("first"))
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
        only, notes = self._select(route, pending, bool(body.get("free_only")), body.get("max_usd"),
                                   body.get("first"))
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
        """Send rows again, check their jobs again (free) or make finished rows once more ("again").
        Works while the batch runs too."""
        j = self.journal
        if j is None:
            raise ValueError("No batch open.")
        mode = body.get("mode") or "resend"
        prompts = {int(k): " ".join(str(v).split()) for k, v in (body.get("prompts") or {}).items()}
        rows = sorted({int(x) for x in (body.get("rows") or [])} | set(prompts))
        if not rows:
            raise ValueError("Choose rows first.")
        styles: dict[int, str] = {}
        if body.get("styles"):
            names = [s["name"] for s in self.style_list(BatchConfig.load(j).route)]
            for k, v in body["styles"].items():
                found = resolve_style(str(v), names) if v else None
                if v and not found:
                    raise ValueError(f"Unknown style {v!r}")
                if found:
                    styles[int(k)] = found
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
            style = styles.get(n)
            if mode == "again" and r.state == J.DONE:
                j.reopen(n, new, style)
                done.append(n)
                continue
            if r.state not in J.RESENDABLE or r.state == J.SKIPPED:
                refused.append(f"row {n}: is {r.state}")
                continue
            if r.state == J.CENSORED and (not new or new == r.prompt):
                refused.append(f"row {n}: rewrite the prompt first, the same text is blocked again")
                continue
            if r.state in (J.UNCERTAIN, J.LOST) and not body.get("confirm_pay_again"):
                refused.append(f"row {n}: may already be paid or still finish, confirm to send again")
                continue
            j.reopen(n, new, style)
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
            close, self.close_asked = bool(self.close_asked), 0.0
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
        part = None                         # a run of some of the rows (a test, free images, a limit)
        if running and self.runner is not None and self.runner.s.only_rows:
            only = self.runner.s.only_rows
            part = {"total": len(only), "done": sum(1 for r in j.in_state(*J.FINAL) if r.row in only)}
        stop = dict(self.last_stop)
        if running and self.runner is not None and self.runner.stop_reason:
            stop = {"reason": self.runner.stop_reason, "kind": self.runner.stop_kind}
        return {"running": running, "rows": rows, "counts": counts, "total": sum(counts.values()),
                "spent": j.spent_text(), "out_dir": self.out_label or str(j.folder), "log": log,
                "version": version, "eta": eta, "stop": stop, "full": since == 0, "held": self.held, "part": part, "close": close,
                "can_edit": self.table is not None and self.table_for == self.out_dir}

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
        if what == "file" and body.get("reveal"):
            _reveal_path(target)
        else:
            _open_path(target)
        return {"ok": True}

    def api_browse(self, body: dict) -> dict:
        """The folders inside a folder, for the folder dialog of the browser window."""
        text = (body.get("path") or "").strip()
        p = folder_path(text) if text else Path.home()
        while not p.is_dir() and p.parent != p:
            p = p.parent
        folders = []
        error = ""
        try:
            for x in sorted(p.iterdir(), key=lambda q: q.name.lower()):
                try:
                    if x.is_dir() and not x.name.startswith((".", "$")) and x.suffix not in (".app", ".photoslibrary"):
                        folders.append({"name": x.name, "path": str(x), "batch": Journal.exists(x)})
                except OSError:
                    continue
        except OSError:
            error = "This folder cannot be opened."
        home = Path.home()
        places = [{"name": n or "Home", "path": str(home / n)} for n in ("", "Pictures", "Desktop", "Documents",
                                                                         "Downloads") if (home / n).is_dir()]
        return {"path": str(p), "label": pretty(p), "parent": "" if p.parent == p else str(p.parent),
                "folders": folders[:500], "places": places, "batch": Journal.exists(p), "writable": can_write(p),
                "error": error}

    def api_pick_folder(self, body: dict) -> dict:
        """The system folder dialog. Only the app has one; the browser window uses api_browse."""
        if self.pick_folder is None:
            return {"native": False}
        start = None
        try:
            start = folder_path(body.get("path") or "")
            while not start.is_dir() and start.parent != start:
                start = start.parent
        except ValueError:
            pass
        path = self.pick_folder(str(start) if start else "")
        return {"native": True, "path": pretty(path) if path else ""}

    def finish(self, seconds: float = 130) -> None:
        """Stop the batch and wait until the job ids of requests on the way are saved."""
        if self.runner and self.running():
            self.runner.stop()
            if self.thread:
                self.thread.join(seconds)

    def api_quit(self, _: dict) -> dict:
        if self.on_quit is None:
            raise ValueError("Close it in the terminal with Ctrl+C.")

        def work():
            self.finish()
            time.sleep(0.3)             # let the answer reach the page
            self.on_quit()

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "running": self.running()}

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


def _reveal_path(path: Path) -> None:
    """Show the file in its folder, selected where the system can do that."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    elif os.name == "nt":
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        _open_path(path.parent)


ROUTES_POST = {
    "/api/state": "api_state", "/api/account": "api_account", "/api/key": "api_key",
    "/api/forget-key": "api_forget_key", "/api/styles": "api_styles", "/api/table": "api_table",
    "/api/preview": "api_preview", "/api/plan": "api_plan", "/api/start": "api_start", "/api/stop": "api_stop",
    "/api/retry": "api_retry", "/api/progress": "api_progress", "/api/open-batch": "api_open_batch",
    "/api/close-batch": "api_close_batch", "/api/resume": "api_resume", "/api/open": "api_open",
    "/api/forget-recent": "api_forget_recent", "/api/prices": "api_prices", "/api/rest": "api_rest",
    "/api/browse": "api_browse", "/api/pick-folder": "api_pick_folder", "/api/quit": "api_quit",
    "/api/prefs": "api_prefs",
}


def make_handler(app: App, token: str, port_ref: dict | None = None):
    web = resources.files("clipcloud_batch").joinpath("web")
    page = web.joinpath("index.html").read_text("utf-8").replace("__TOKEN__", token).replace("__VERSION__",
                                                                                             __version__)
    static = {"/app.js": ("app.js", "text/javascript; charset=utf-8"), "/style.css": ("style.css", "text/css; "
              "charset=utf-8"), "/icon.png": ("icon.png", "image/png"), "/favicon.ico": ("icon.png", "image/png")}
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
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                return self._send(200, page.encode(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                                   "Referrer-Policy": "no-referrer"})
            if u.path in static:
                name, ctype = static[u.path]
                return self._send(200, web.joinpath(name).read_bytes(), ctype)
            if u.path.startswith("/styles/"):
                name = u.path[len("/styles/"):-len(".webp")]
                if name not in STYLE_INFO:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, web.joinpath("styles", name + ".webp").read_bytes(), "image/webp",
                                  {"Cache-Control": "private, max-age=3600"})
            if u.path == "/example.csv":
                return self._send(200, EXAMPLE.encode("utf-8-sig"), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="prompts-example.csv"'})
            if u.path.startswith(("/files/", "/thumb/")):
                # b: the folder of a batch in the recent list (its cover pictures), else the open batch
                other = q.get("b")
                folder = Path(other) if other and is_recent(other) else (None if other else app.out_dir)
                if q.get("t") != token or folder is None:
                    return self._send(403, b"forbidden", "text/plain")
                base = folder.resolve()
                target = (base / unquote(u.path[len("/files/"):])).resolve()
                if base not in target.parents or target.suffix.lower() not in MIME or not target.is_file():
                    return self._send(404, b"not found", "text/plain")
                if u.path.startswith("/thumb/"):
                    try:
                        data = _thumb(str(target), target.stat().st_mtime, 480)
                    except Exception:  # noqa: BLE001  (a broken picture must not break the page)
                        return self._send(404, b"not found", "text/plain")
                    return self._send(200, data, "image/webp", {"Cache-Control": "private, max-age=3600"})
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
            except UnknownPrice as e:
                return self._json(400, {"error": str(e), "again": True})
            except (RouteError, J.BatchBusy, ValueError, KeyError, OSError) as e:
                return self._json(400, {"error": str(e)})
            except sqlite3.DatabaseError as e:
                return self._json(400, {"error": f"The batch journal in this folder is damaged ({e}). The images "
                                                 "and results.csv are kept; start the batch in a new folder."})
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})

    return Handler


def start_server(app: App, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start answering on 127.0.0.1. Returns the server and the address of the window."""
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, secrets.token_urlsafe(18)))
    httpd.daemon_threads = True
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/"


def serve(port: int = 0, open_browser: bool = True, soft_id: int | None = None) -> int:
    app = App(soft_id if soft_id is not None else soft_id_from_env())
    try:
        httpd, url = start_server(app, port)
    except OSError as e:
        print(f"Cannot open port {port} ({e}). Try another one: clipcloud-batch gui --port 0", flush=True)
        return 2
    app.on_quit = httpd.shutdown
    print(f"ClipCloud Batch is open at {url}\nKeep this running while images are made. Ctrl+C quits.", flush=True)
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
        if app.running():
            print("Saving job ids of requests on the way...", flush=True)
            app.finish()                  # an api.market check can hold for two minutes
        print("Bye. Open the same folder again to continue.", flush=True)
    finally:
        httpd.server_close()
    return 0
