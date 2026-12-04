"""clipcloud-batch: a table of prompts in, a folder of images out."""
from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from . import __version__
from . import journal as J
from .journal import Journal
from .output import FORMATS, rephrase_hint, write_results
from .planner import take_budget, take_free, usd
from .routes import AuthError, Route, RouteError, make_route, soft_id_from_env
from .runner import Runner, Settings
from .settings import BatchConfig, add_recent, find_key, plan_rows, prices_for, valid_jobs
from .table import FIELDS, build_jobs, guess_mapping, read_table

STATE_WORDS = {
    J.DONE: "done", J.CENSORED: "blocked by the content filter", J.FAILED: "failed",
    J.REJECTED: "refused", J.UNCERTAIN: "uncertain", J.LOST: "lost", J.STALLED: "still not ready",
    J.RUNNING: "sent", J.PENDING: "waiting", J.SKIPPED: "skipped", J.SENDING: "sending",
}

EXAMPLE = """prompt,style,count,negative,filename
"A red fox sleeping in fresh snow, soft morning light",HD-HQ,,,fox
"A field of sunflowers under a blue summer sky",watercolor,,,
"A cup of coffee on a wooden table, steam, cozy cafe",photo,2,"text, watermark",coffee
"A friendly dragon reading a book under a tree",illustration,,,
"A neon city street in the rain at night",lowquality,,,
"""


def out(*a: object) -> None:
    print(*a, flush=True)


def _route(args: argparse.Namespace, name: str | None = None) -> Route:
    name = name or getattr(args, "route", None) or "direct"
    key = find_key(name, getattr(args, "key_file", None))
    soft_id = getattr(args, "soft_id", None)
    return make_route(name, key, soft_id=soft_id if soft_id is not None else soft_id_from_env())


def _mapping(args: argparse.Namespace, headers: list[str], rows=None) -> dict[str, str | None]:
    mapping = guess_mapping(headers, rows)
    for item in args.col or []:
        if "=" not in item:
            raise ValueError(f"--col needs field=column, for example --col prompt=Description (got {item!r})")
        field, col = item.split("=", 1)
        field = field.strip().lower()
        if field == "filename":
            field = "name"
        if field not in FIELDS:
            raise ValueError(f"Unknown field {field!r}. Fields: {', '.join(FIELDS)}")
        if col and col not in headers:
            raise ValueError(f"No column {col!r}. Columns: {', '.join(headers)}")
        mapping[field] = col or None
    return mapping


def _load_jobs(args: argparse.Namespace, route: Route):
    table = read_table(args.file, sheet=args.sheet, header=args.header)
    if not table.rows:
        raise ValueError(f"{args.file} has no rows with prompts.")
    mapping = _mapping(args, table.headers, table.rows)
    try:
        style_names = [s["name"] for s in route.styles()]
    except AuthError:
        raise                   # a wrong key: stop before anything is planned or sent
    except RouteError as e:
        if str(e).startswith("Cannot reach"):
            raise               # no connection: do not ask to send rows that would all end "uncertain"
        out(f"Could not check style names ({e}). Rows are sent as written.")
        style_names = []
    jobs = build_jobs(table, mapping, args.style, style_names, args.negative or "", args.count,
                      args.unknown_style)
    return table, mapping, jobs


def _print_mapping(table, mapping) -> None:
    shown = ", ".join(f"{f} <- {mapping[f]!r}" for f in FIELDS if mapping.get(f))
    out(f"Columns: {shown}" + (f" (sheet {table.sheet!r})" if table.sheet else ""))
    if len(table.headers) > 1:
        out(f"  (all columns: {', '.join(table.headers)}; change with --col field=column)")
    if table.note:
        out(f"  Note: {table.note.replace(chr(34) + 'first row is a header' + chr(34), '--header yes')}")


def _print_skipped(jobs) -> None:
    notes = [x for x in jobs if x.note]
    for x in notes[:5]:
        out(f"  row {x.row}: {x.note}")
    if len(notes) > 5:
        out(f"  ... and {len(notes) - 5} more style names read the same way")
    bad = [x for x in jobs if x.error]
    for x in bad[:10]:
        out(f"  skip row {x.row}: {x.error}")
    if len(bad) > 10:
        out(f"  ... and {len(bad) - 10} more rows skipped")
    if any("unknown style" in (x.error or "") for x in bad):
        out("  (clipcloud-batch styles lists the styles; --unknown-style default uses --style for them)")


def cmd_plan(args: argparse.Namespace) -> int:
    route = _route(args)
    table, mapping, jobs = _load_jobs(args, route)
    _print_mapping(table, mapping)
    _print_skipped(jobs)
    plan, _ = plan_rows(route, valid_jobs(jobs))
    for line in plan.lines():
        out(line)
    return 0


def _confirm(args: argparse.Namespace, question: str) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        out("Add --yes to start without a question.")
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def default_out_dir(table: str) -> Path:
    p = Path(table).expanduser()
    return p.parent / f"{p.stem} images"


def cmd_run(args: argparse.Namespace) -> int:
    if not args.out:
        if not args.file:
            out("Give a table of prompts (clipcloud-batch run prompts.csv), or the folder of a batch to continue "
                "(clipcloud-batch run -o images).")
            return 2
        args.out = str(default_out_dir(args.file))
    out_dir = Path(args.out).expanduser()
    if out_dir.exists() and not out_dir.is_dir():
        out(f"{out_dir} is a file, not a folder.")
        return 2
    if args.file and not Path(args.file).expanduser().is_file():
        out(f"No file {args.file}")
        return 2
    resuming = Journal.exists(out_dir)
    j = Journal(out_dir)
    try:
        return _run_batch(args, out_dir, resuming, j)
    finally:
        j.close()          # also frees the folder lock


def _run_batch(args: argparse.Namespace, out_dir: Path, resuming: bool, j: Journal) -> int:
    cfg = BatchConfig.load(j)
    if args.route:
        cfg.route = args.route
    route = _route(args, cfg.route)
    j.lock_for_run()       # before anything changes, so a second program cannot interfere
    if args.file:
        if resuming and cfg.source and Path(cfg.source).name != Path(args.file).name:
            out(f"Note: this folder was started from {Path(cfg.source).name}. Rows are matched by row number.")
        cfg.style = args.style
        cfg.fmt = args.format or cfg.fmt
        cfg.name_template = args.name or cfg.name_template
        cfg.negative = args.negative or ""
        cfg.source = str(Path(args.file).resolve())
        table, mapping, jobs = _load_jobs(args, route)
        cfg.mapping = mapping
        _print_mapping(table, mapping)
        _print_skipped(jobs)
        for w in j.sync(jobs):
            out("  " + w)
        cfg.save(j)
    else:
        if args.format:
            cfg.fmt = args.format
        cfg.save(j)
        out(f"Continuing the batch in {out_dir}")
    add_recent(out_dir, str(out_dir), cfg.source)

    stuck = j.recover()
    if stuck:
        out(f"Rows {', '.join(map(str, stuck))} were being sent when the program stopped. They are marked "
            "uncertain and will not be sent again. See: clipcloud-batch status")
    pending = j.in_state(J.PENDING)
    only = None
    chosen = getattr(args, "only_rows", None)        # retry: only the rows the person named
    if chosen is not None:
        only = set(chosen)
        others = sum(1 for r in pending if r.row not in only)
        if others:
            out(f"{others} other rows are still waiting. They are not sent now; "
                f"clipcloud-batch run -o {_q(out_dir)} sends them.")
    if args.free_only:
        if route.name != "direct":
            out("--free-only works with a ClipCloud key (route direct).")
            return 2
        bal = route.balance() or {}
        if bal.get("usd", 0) > 0:
            out(f"Your key has a paid balance ({usd(bal['usd'])}). ClipCloud spends it before free images, "
                "so --free-only cannot keep this batch free. Run without --free-only, or use another key.")
            return 2
        only = set(take_free([(r.row, r.count) for r in pending if only is None or r.row in only],
                             int(bal.get("free_left") or 0)))
        later = len(pending) - len(only)
        out(f"Free images left today: {bal.get('free_left', 0)}. Sending {len(only)} rows now"
            + (f", {later} rows wait for the next days (run the same command again)." if later else "."))
    if args.max_usd is not None:
        if args.max_usd < 0:
            out("--max-usd must be 0 or more.")
            return 2
        prices = prices_for(route, {r.style for r in pending})
        if any(prices.get(r.style) is None for r in pending):
            out("Some prices are unknown on this route, so the spending cap counts them as $0.")
        picked = take_budget([(r.row, r.style, r.count) for r in pending if only is None or r.row in only],
                             prices, args.max_usd, route.per_job_usd())
        only = set(picked)
        out(f"Spending cap {usd(args.max_usd)}: sending {len(only)} of {len(pending)} rows.")
    send = [r for r in pending if only is None or r.row in only]
    watch = j.in_state(*J.WATCH)
    if send:
        plan, _ = plan_rows(route, send)
        for line in plan.lines():
            out(line)
    if watch:
        out(f"{len(watch)} rows were sent before and are still being made. They are only checked, not sent again.")
    if not send and not watch:
        _print_counts(j)
        out("Nothing to send." + (" All rows are done." if j.counts().get(J.DONE) == len(j.all()) else ""))
        _results(out_dir, j)
        return 0
    if send and not _confirm(args, f"Send {len(send)} rows?"):
        return 1
    if args.max_running < 1 or args.post_concurrency < 1:
        out("--max-running and --post-concurrency must be at least 1.")
        return 2
    settings = Settings(out_dir=out_dir, fmt=cfg.fmt, name_template=cfg.name_template,
                        post_concurrency=args.post_concurrency, max_running=args.max_running,
                        max_wait=args.max_wait * 60, poll_interval=args.poll_interval, only_rows=only)
    return _run(j, route, settings)


def _results(out_dir: Path, j: Journal) -> bool:
    try:
        write_results(out_dir, j.all())
        return True
    except OSError as e:
        out(f"Could not write results.csv ({e}). Is it open in Excel? Close it and run status again.")
        return False


def _print_counts(j: Journal) -> None:
    c = j.counts()
    order = [J.DONE, J.RUNNING, J.STALLED, J.PENDING, J.CENSORED, J.FAILED, J.REJECTED, J.UNCERTAIN, J.LOST,
             J.SKIPPED]
    out("Rows: " + ", ".join(f"{STATE_WORDS[s]} {c[s]}" for s in order if c.get(s)))


def _run(j: Journal, route: Route, settings: Settings) -> int:
    total = len(j.all())

    def on_event(kind, row, msg):
        if kind == "state" and row is not None:
            word = STATE_WORDS.get(row.state, row.state)
            extra = ""
            if row.state == J.DONE:
                extra = " -> " + ", ".join(row.files)
                if row.error:
                    extra += f" ({row.error})"
            elif row.state == J.CENSORED:
                extra = ": " + rephrase_hint(row.prompt)
            elif row.state != J.RUNNING and row.error:
                extra = f": {row.error}"
            out(f"[{time.strftime('%H:%M:%S')}] row {row.row} {word}{extra}")
        elif msg:
            out(f"[{time.strftime('%H:%M:%S')}] {msg}")

    runner = Runner(j, route, settings, on_event)
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("s", runner.run()), daemon=True)
    t.start()
    last = time.monotonic()
    interrupted = False
    try:
        while t.is_alive():
            t.join(1.0)
            if time.monotonic() - last > 60 and t.is_alive():
                last = time.monotonic()
                c = j.counts()
                out(f"  ... {c.get(J.DONE, 0)} of {total} done, {c.get(J.RUNNING, 0)} being made, "
                    f"{c.get(J.PENDING, 0)} waiting, spent {j.spent_text()}")
    except KeyboardInterrupt:
        interrupted = True
        out("\nStopping. Requests already on the way are allowed to finish (up to two minutes), so their "
            "job ids are saved. Press Ctrl+C again to quit at once.")
        runner.stop()
        try:
            while t.is_alive():
                t.join(1.0)
        except KeyboardInterrupt:
            out("Quit. Rows that were being sent will be marked uncertain on the next start.")
            os._exit(130)
    s = result.get("s")
    _results(settings.out_dir, j)
    _print_counts(j)
    spent = f"Spent on this batch: {j.spent_text()}"
    if route.name == "apify":
        spent = "Apify bills the runs in your Apify account"
    out(f"{spent}. Results: {settings.out_dir / 'results.csv'}")
    if s and s.stop_reason and not interrupted:
        out(s.stop_reason)
        if s.stop_kind == "balance":
            out("Top up at https://clipcloud.cliplabs.top/panel/ or wait for tomorrow's free images, then run the "
                "same command again.")
    c = j.counts()
    q = _q(settings.out_dir)
    if interrupted or c.get(J.RUNNING) or c.get(J.STALLED) or c.get(J.PENDING):
        out(f"Run again to continue: clipcloud-batch run -o {q}. Nothing is sent twice.")
    if c.get(J.CENSORED):
        out(f"Blocked rows: clipcloud-batch censored {q} writes a file to rewrite them.")
    if c.get(J.UNCERTAIN):
        out(f"Uncertain rows may have been charged. See clipcloud-batch status {q}")
    if c.get(J.FAILED):
        out(f"Failed rows: clipcloud-batch retry {q} --all-failed sends them again.")
    if c.get(J.LOST):
        out(f"ClipCloud answered with errors for {c[J.LOST]} row(s). The jobs may still finish: "
            f"clipcloud-batch retry {q} --all-lost --recheck checks them again for free.")
    return 130 if interrupted else 0


def _q(p: Path) -> str:
    """A path ready to paste into a shell."""
    s = str(p)
    if re.fullmatch(r"[\w./:\\~+-]+", s):
        return s
    return '"' + s.replace('"', '\\"') + '"'



def _open_existing(folder: str) -> Journal | None:
    p = Path(folder).expanduser()
    if not Journal.exists(p):
        out(f"No batch in {p}")
        return None
    return Journal(p)


def cmd_status(args: argparse.Namespace) -> int:
    j = _open_existing(args.out)
    if j is None:
        return 2
    try:
        _print_counts(j)
        out(f"Spent: {j.spent_text()}")
        for r in j.all():
            if r.state in (J.DONE, J.PENDING) and not args.all:
                continue
            line = f"  row {r.row}: {STATE_WORDS.get(r.state, r.state)}"
            if r.remote_id:
                line += f" (job {r.remote_id})"
            if r.error:
                line += f": {r.error}"
            out(line)
        if j.in_state(J.UNCERTAIN):
            out("Uncertain rows: the request may have started a paid job. Check the balance or the history in the "
                "ClipCloud panel. To send such a row again: clipcloud-batch retry OUT --rows N --resend-uncertain")
        _results(Path(args.out).expanduser(), j)
    finally:
        j.close()
    return 0


def cmd_censored(args: argparse.Namespace) -> int:
    j = _open_existing(args.out)
    if j is None:
        return 2
    out_dir = Path(args.out).expanduser()
    try:
        rows = j.in_state(J.CENSORED)
    finally:
        j.close()
    if not rows:
        out("No blocked rows.")
        return 0
    path = out_dir / "censored.csv"
    typed: dict[str, str] = {}
    if path.exists():                     # keep the new prompts the person already wrote
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                typed = {(x.get("row") or "").strip(): x.get("new_prompt") or "" for x in csv.DictReader(f)}
        except (OSError, csv.Error, UnicodeDecodeError):
            typed = {}
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["row", "prompt", "new_prompt", "hint"])
        for r in rows:
            w.writerow([r.row, r.prompt, typed.get(str(r.row), ""), rephrase_hint(r.prompt)])
    out(f"Wrote {path}. Fill new_prompt, then: clipcloud-batch retry {_q(out_dir)} --from {_q(path)}")
    return 0


def _parse_rows(text: str) -> list[int]:
    rows: list[int] = []
    for part in (text or "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                if int(b) - int(a) > 100_000:
                    raise ValueError
                rows.extend(range(int(a), int(b) + 1))
            else:
                rows.append(int(part))
        except ValueError:
            raise ValueError(f"Rows look like 3,7-9 (got {part!r})") from None
    return rows


def cmd_retry(args: argparse.Namespace) -> int:
    j = _open_existing(args.out)
    if j is None:
        return 2
    changes: dict[int, str | None] = {}
    try:
        j.lock_for_run()       # do not change rows while another program works on this folder
        if args.from_file:
            with open(args.from_file, newline="", encoding="utf-8-sig") as f:
                for rec in csv.DictReader(f):
                    new = " ".join((rec.get("new_prompt") or "").split())
                    if (rec.get("row") or "").strip().isdigit() and new:
                        changes[int(rec["row"])] = new
        for n in _parse_rows(args.rows):
            changes.setdefault(n, None)
        if args.all_failed:
            for r in j.in_state(J.FAILED, J.REJECTED):
                changes.setdefault(r.row, None)
        if args.all_lost:
            for r in j.in_state(J.LOST):
                changes.setdefault(r.row, None)
        if args.prompt:
            if len(changes) != 1:
                out("--prompt works with exactly one row.")
                return 2
            changes[next(iter(changes))] = " ".join(args.prompt.split())
        if not changes:
            out("Name the rows: --rows 3,7-9, --all-failed, --all-lost, or --from censored.csv")
            return 2
        reopened = []
        for n, new in sorted(changes.items()):
            r = j.get(n)
            if r is None:
                out(f"row {n}: not in this batch")
                continue
            if args.recheck:
                if not r.remote_id or r.state not in (J.FAILED, J.LOST, J.STALLED):
                    out(f"row {n}: is {STATE_WORDS.get(r.state, r.state)}, nothing to check again")
                    continue
                j.recheck(n)
                reopened.append(n)
                continue
            if r.state not in J.RESENDABLE:
                out(f"row {n}: is {STATE_WORDS.get(r.state, r.state)}, nothing to retry")
                continue
            if r.state == J.SKIPPED:
                out(f"row {n}: skipped because of the table ({r.error}). Fix the table and run again.")
                continue
            if r.state == J.CENSORED and (new is None or new == r.prompt):
                out(f"row {n}: blocked by the content filter. Give a rewritten prompt (the same text is blocked "
                    "again).")
                continue
            if r.state in (J.UNCERTAIN, J.LOST) and not args.resend_uncertain:
                why = "uncertain. The first request may have started a paid job" if r.state == J.UNCERTAIN \
                    else "lost, but the job may still finish (try --recheck, it is free)"
                out(f"row {n}: {why}. Add --resend-uncertain if you checked and want to pay again.")
                continue
            j.reopen(n, new)
            reopened.append(n)
    finally:
        j.close()
    if not reopened:
        return 1
    verb = "checked again (free)" if args.recheck else "sent again"
    out(f"Rows {', '.join(map(str, reopened))} will be {verb}.")
    args.only_rows = [] if args.recheck else reopened
    args.file = None
    args.free_only = False
    args.max_usd = None
    args.style = None
    args.format = None
    args.name = None
    args.route = None
    return cmd_run(args)


def cmd_styles(args: argparse.Namespace) -> int:
    route = _route(args)
    styles = route.styles()
    prices = prices_for(route, {s["name"] for s in styles})
    out(f"{'style':<20} {'size':>10}  price per image")
    for s in styles:
        size = f"{s.get('width', '?')}x{s.get('height', '?')}"
        out(f"{s['name']:<20} {size:>10}  {usd(prices.get(s['name']))}")
    return 0


def cmd_example(args: argparse.Namespace) -> int:
    p = Path(args.path).expanduser()
    if p.exists() and not args.force:
        out(f"{p} already exists. Use another name or --force.")
        return 2
    p.write_text(EXAMPLE, "utf-8")
    out(f"Wrote {p}. Edit it in Excel or a text editor, then: clipcloud-batch plan {_q(p)}")
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    from .gui import serve
    return serve(port=args.port, open_browser=not args.no_browser)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clipcloud-batch", description=__doc__,
                                epilog="Start with: clipcloud-batch gui   (a window in your browser)")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--route", choices=["direct", "apimarket", "apify"],
                        help="how you pay: direct (ClipCloud key, default), apimarket or apify")
        sp.add_argument("--key-file", help="read the key or token from this file instead of the environment")
        sp.add_argument("--soft-id", type=int,
                        help="optional ClipCloud developer id to send (or CLIPCLOUD_SOFT_ID); off by default")

    def table_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--style", default="HD-HQ", help="style for rows without one (default HD-HQ)")
        sp.add_argument("--count", type=int, default=1, help="images per row when the table has no count (1-10)")
        sp.add_argument("--negative", help="negative prompt for rows without one")
        sp.add_argument("--unknown-style", choices=["skip", "default"], default="skip",
                        help="rows with a style name that does not exist: skip them (default) or use --style")
        sp.add_argument("--col", action="append", metavar="FIELD=COLUMN",
                        help="pick a column: prompt, style, count, negative or name")
        sp.add_argument("--sheet", help="sheet name in an .xlsx file")
        sp.add_argument("--header", choices=["auto", "yes", "no"], default="auto",
                        help="is the first row column names? auto guesses from the names (default)")

    sp = sub.add_parser("run", help="generate images (or continue a stopped batch)")
    sp.add_argument("file", nargs="?", help="CSV, TSV, XLSX or TXT with prompts")
    sp.add_argument("-o", "--out", help='output folder (default: "<table name> images" next to the table)')
    table_opts(sp)
    common(sp)
    sp.add_argument("--format", choices=FORMATS, help="webp (as made), png or jpg")
    sp.add_argument("--name", help="file name pattern, default {row:04d}-{prompt}; also {style}")
    sp.add_argument("--free-only", action="store_true", help="send only what today's free images cover")
    sp.add_argument("--max-usd", type=float, help="send rows only up to this price")
    sp.add_argument("--post-concurrency", type=int, default=5, help="POST requests at once (default 5)")
    sp.add_argument("--max-running", type=int, default=50, help="jobs being made at once (default 50)")
    sp.add_argument("--max-wait", type=float, default=30, help="minutes to wait for one job (default 30)")
    sp.add_argument("--poll-interval", type=float, help=argparse.SUPPRESS)
    sp.add_argument("-y", "--yes", action="store_true", help="start without asking")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("plan", help="show the price and the free-image plan, send nothing")
    sp.add_argument("file")
    table_opts(sp)
    common(sp)
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("status", help="show the rows of a batch")
    sp.add_argument("out")
    sp.add_argument("--all", action="store_true", help="also list done and waiting rows")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("censored", help="write censored.csv to rewrite blocked prompts")
    sp.add_argument("out")
    sp.set_defaults(fn=cmd_censored)

    sp = sub.add_parser("retry", help="send chosen rows again or check them again (you decide, never automatic)")
    sp.add_argument("out")
    sp.add_argument("--rows", help="row numbers, for example 3,7-9")
    sp.add_argument("--all-failed", action="store_true", help="all failed and refused rows")
    sp.add_argument("--all-lost", action="store_true", help="all rows ClipCloud answered with errors for")
    sp.add_argument("--prompt", help="new prompt for one row")
    sp.add_argument("--from", dest="from_file", help="censored.csv with new_prompt filled in")
    sp.add_argument("--recheck", action="store_true",
                    help="check the jobs of failed, lost or slow rows again instead of sending (free)")
    sp.add_argument("--resend-uncertain", action="store_true",
                    help="also resend uncertain and lost rows (may pay twice)")
    common(sp)
    sp.add_argument("--post-concurrency", type=int, default=5)
    sp.add_argument("--max-running", type=int, default=50)
    sp.add_argument("--max-wait", type=float, default=30)
    sp.add_argument("--poll-interval", type=float, help=argparse.SUPPRESS)
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(fn=cmd_retry)

    sp = sub.add_parser("styles", help="list styles, sizes and prices")
    common(sp)
    sp.set_defaults(fn=cmd_styles)

    sp = sub.add_parser("example", help="write an example table to start from")
    sp.add_argument("path", nargs="?", default="prompts.csv")
    sp.add_argument("--force", action="store_true", help="overwrite the file")
    sp.set_defaults(fn=cmd_example)

    sp = sub.add_parser("gui", help="open the window in your browser (local only)")
    sp.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free one)")
    sp.add_argument("--no-browser", action="store_true", help="do not open the browser")
    sp.set_defaults(fn=cmd_gui)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:   # a Windows console that cannot show a character prints "?" instead of crashing
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return 0
    if getattr(args, "count", 1) is not None and not 1 <= getattr(args, "count", 1) <= 10:
        out("--count must be 1 to 10.")
        return 2
    try:
        return args.fn(args)
    except (RouteError, J.BatchBusy) as e:
        out(f"Error: {e}")
        return 2
    except (OSError, ValueError) as e:
        out(f"Error: {e}")
        return 2
    except KeyboardInterrupt:
        out("\nStopped.")
        return 130
    except sqlite3.DatabaseError as e:
        out(f"The batch journal (.clipcloud-batch.sqlite) is damaged ({e}). The images and results.csv are "
            "kept; start the batch in a new folder.")
        return 2
