"""Keys and the batch setup shared by the command line and the window."""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import journal as J
from .journal import Journal
from .planner import Plan, make_plan
from .routes import PRICE_CHECKS, ROUTES, AuthError, Busy, Route, RouteError
from .table import Job

CONFIG_DIR = Path(os.environ.get("CLIPCLOUD_BATCH_CONFIG") or Path.home() / ".config" / "clipcloud-batch")
KEYS_FILE = CONFIG_DIR / "keys.json"


def saved_keys() -> dict[str, str]:
    try:
        data = json.loads(KEYS_FILE.read_text("utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, str)}
    except (OSError, ValueError):
        return {}


def save_key(route: str, key: str) -> None:
    keys = saved_keys()
    keys[route] = key.strip()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = KEYS_FILE.with_suffix(".part")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(keys, f)
    os.replace(tmp, KEYS_FILE)


def find_key(route: str, key_file: str | None = None) -> str:
    if key_file:
        return Path(key_file).expanduser().read_text("utf-8").strip()
    env = ROUTES.get(route, ("", ""))[1]
    return (os.environ.get(env) or saved_keys().get(route) or "").strip()


@dataclass
class BatchConfig:
    """What the journal remembers, so a resume needs only the output folder."""
    route: str = "direct"
    style: str = "HD-HQ"
    fmt: str = "webp"
    name_template: str = "{row:04d}-{prompt}"
    negative: str = ""
    source: str = ""
    mapping: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, j: Journal) -> "BatchConfig":
        data = j.get_meta("config") or {}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, j: Journal) -> None:
        j.set_meta("config", self.__dict__)


PRICE_PAUSES = (1.0, 3.0)    # seconds before a refused price check is asked again


def prices_for(route: Route, styles: set[str]) -> dict[str, float | None]:
    """Price per image of each style, None where it cannot be read. A few are asked at the same time
    (a price check can take seconds), and the ones the server refused are asked again."""
    prices: dict[str, float | None] = {}

    def one(s: str) -> bool:
        """False: worth asking again."""
        prices[s] = None
        try:
            prices[s] = route.price_usd(s)
        except AuthError:
            raise
        except Busy:
            return False
        except (RouteError, OSError):
            pass
        return True

    names = sorted(styles)
    for pause in (*PRICE_PAUSES, None):
        if not names:
            break
        with ThreadPoolExecutor(max_workers=min(PRICE_CHECKS, len(names))) as pool:
            names = [s for s, ok in zip(names, pool.map(one, names)) if not ok]
        if names and pause:
            time.sleep(pause)
    return prices


def plan_rows(route: Route, rows: list[Any]) -> tuple[Plan, dict[str, float | None]]:
    """Plan for the rows that will be sent. rows: journal rows or jobs with style and count."""
    prices = prices_for(route, {r.style for r in rows})
    bal = None
    try:
        bal = route.balance()
    except AuthError:
        raise                       # a wrong key must stop the plan, not show unknown prices
    except RouteError:
        bal = None
    plan = make_plan([(r.style, r.count) for r in rows], prices,
                     balance_usd=bal["usd"] if bal else None, free_left=bal["free_left"] if bal else None,
                     route=route.name, per_job=route.per_job_usd())
    return plan, prices


def to_send(j: Journal) -> list[J.Row]:
    return j.in_state(J.PENDING)


def valid_jobs(jobs: list[Job]) -> list[Job]:
    return [x for x in jobs if not x.error]


RECENT_FILE = CONFIG_DIR / "recent.json"
RECENT_MAX = 20


def _write_json(path: Path, data: Any) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(data, indent=1), "utf-8")
    os.replace(tmp, path)


PREFS_FILE = CONFIG_DIR / "window.json"
PREFS = ("style", "format", "names", "view", "post")


def load_prefs() -> dict[str, Any]:
    """What the window remembers between starts: the last style, format, file names and view."""
    try:
        data = json.loads(PREFS_FILE.read_text("utf-8"))
        return {k: v for k, v in data.items() if k in PREFS and isinstance(v, (str, int))}
    except (OSError, ValueError, AttributeError):
        return {}


def save_prefs(new: dict[str, Any]) -> None:
    try:
        _write_json(PREFS_FILE, {**load_prefs(), **{k: v for k, v in new.items()
                                                    if k in PREFS and isinstance(v, (str, int))}})
    except OSError:
        pass


def add_recent(folder: Path, label: str = "", source: str = "") -> None:
    """Remember a batch folder so the window can list it. Never fails the caller."""
    try:
        folder = Path(folder).expanduser().resolve()
        items = [x for x in recent_raw() if x.get("path") != str(folder)]
        items.insert(0, {"path": str(folder), "label": label or str(folder), "source": Path(source).name,
                         "at": int(time.time())})
        _write_json(RECENT_FILE, items[:RECENT_MAX])
    except (OSError, ValueError):
        pass


def recent_raw() -> list[dict[str, Any]]:
    try:
        data = json.loads(RECENT_FILE.read_text("utf-8"))
        return [x for x in data if isinstance(x, dict) and isinstance(x.get("path"), str)]
    except (OSError, ValueError):
        return []


def forget_recent(path: str) -> None:
    try:
        _write_json(RECENT_FILE, [x for x in recent_raw() if x.get("path") != path])
    except OSError:
        pass


def is_recent(path: str) -> bool:
    return any(x["path"] == path for x in recent_raw())


def list_recent() -> list[dict[str, Any]]:
    """Recent batches that still exist, with their counts. Read-only: does not lock or change them."""
    import sqlite3
    out = []
    for x in recent_raw():
        db = Path(x["path"]) / J.JOURNAL_NAME
        if not db.is_file():
            continue
        try:
            con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            counts = dict(con.execute("SELECT state, COUNT(*) FROM rows GROUP BY state").fetchall())
            last = con.execute("SELECT MAX(updated_at) FROM rows").fetchone()[0]
            covers = [f[0] for f in (json.loads(x[0] or "[]") for x in con.execute(
                "SELECT files FROM rows WHERE state=? AND files IS NOT NULL ORDER BY row LIMIT 8",
                (J.DONE,)).fetchall()) if f][:4]
            con.close()
        except (sqlite3.Error, ValueError):
            continue
        total = sum(counts.values()) - counts.get(J.SKIPPED, 0)
        open_rows = sum(counts.get(s, 0) for s in (J.PENDING, J.RUNNING, J.STALLED, J.SENDING))
        problems = sum(counts.get(s, 0) for s in (J.CENSORED, J.FAILED, J.REJECTED, J.UNCERTAIN, J.LOST))
        out.append({**x, "counts": counts, "total": total, "done": counts.get(J.DONE, 0), "open": open_rows,
                    "problems": problems, "updated": last or x.get("at"), "covers": covers})
    return out
