"""File names, WebP to PNG/JPEG, the results CSV and hints for blocked prompts."""
from __future__ import annotations

import csv
import io
import os
import re
import threading
import unicodedata
from pathlib import Path
from typing import Iterable

from .journal import CENSORED, Row

FORMATS = ("webp", "png", "jpg")
RESULTS_NAME = "results.csv"


def slug(text: str, limit: int = 48) -> str:
    # Accents come off Latin letters only (café -> cafe); й and ё stay as they are.
    out: list[str] = []
    for ch in unicodedata.normalize("NFKD", text):
        if unicodedata.combining(ch) and out and out[-1].isascii():
            continue
        out.append(ch)
    t = unicodedata.normalize("NFC", "".join(out))
    t = re.sub(r"[^\w\s-]", "", t, flags=re.UNICODE).strip().lower()
    t = re.sub(r"[\s_-]+", "-", t)
    return t[:limit].strip("-") or "image"


_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)
MAX_NAME = 150          # the whole relative name, so paths stay under the old Windows limit of 260


def safe_name(name: str) -> str:
    """A name from the table: keep sub-folders, drop anything that could leave the output folder or
    that Windows cannot store (CON, NUL, AUX ..., very long paths)."""
    name = re.sub(r"\.(webp|png|jpe?g)$", "", name.strip(), flags=re.I)
    parts = []
    for p in re.split(r"[\\/]+", name):
        p = re.sub(r'[<>:"|?*\x00-\x1f]', "", p).strip().strip(".").strip()
        if p and p not in (".", ".."):
            if _RESERVED.match(p):
                p += "_"
            parts.append(p[:80])
    parts = parts[-4:]                    # at most a few folders deep
    out = "/".join(parts)
    while len(out) > MAX_NAME and "/" in out:
        out = out.split("/", 1)[1]
    return out[:MAX_NAME].rstrip(" .")


def base_name(row: Row, template: str) -> str:
    if row.name:
        n = safe_name(row.name)
        if n:
            return n
    try:
        n = template.format(row=row.row, prompt=slug(row.prompt), style=row.style)
    except (KeyError, IndexError, ValueError):
        n = f"{row.row:04d}-{slug(row.prompt)}"
    return safe_name(n) or f"{row.row:04d}"


def file_paths(out_dir: Path, row: Row, n: int, fmt: str, template: str,
               taken: set[str] | None = None) -> list[Path]:
    """Paths for n images of a row. Several images get -1, -2 ... A name used by another row
    (`taken`, relative paths) or by a file that is already in the folder gets the row number
    added, then a counter: files that are already there are never overwritten."""
    first = base_name(row, template)
    taken = taken or set()

    def names_for(base: str) -> list[str]:
        return [f"{base}.{fmt}"] if n == 1 else [f"{base}-{i + 1}.{fmt}" for i in range(n)]

    candidates = [first, f"{first}-r{row.row}"] + [f"{first}-r{row.row}-{k}" for k in range(2, 1000)]
    for base in candidates:
        names = names_for(base)
        if not any(x in taken or (out_dir / x).exists() for x in names):
            return [out_dir / x for x in names]
    raise OSError(f"No free file name for row {row.row}")


def convert(data: bytes, fmt: str) -> bytes:
    """Check that the bytes are an image (not an error page), then keep them or convert them."""
    try:
        from PIL import Image
    except ImportError as e:  # pragma: no cover
        raise RuntimeError("PNG and JPEG need Pillow: pip install pillow") from e
    try:
        Image.open(io.BytesIO(data)).verify()
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"The download is not an image ({len(data)} bytes)") from e
    if fmt == "webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return data
    if fmt == "webp":
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=95)
        return buf.getvalue()
    buf = io.BytesIO()
    if fmt == "png":
        im.save(buf, "PNG", optimize=True)
    else:
        if im.mode not in ("RGB", "L"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        im.save(buf, "JPEG", quality=92, optimize=True)
    return buf.getvalue()


def write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# Words that often trip the content filter. Only a hint for the person who rewrites the prompt.
RISKY = ["nude", "naked", "nsfw", "topless", "sexy", "sex", "erotic", "lingerie", "bikini", "underwear",
         "blood", "bloody", "gore", "gory", "corpse", "dead body", "kill", "killing", "murder", "suicide",
         "wound", "violence", "violent", "gun", "rifle", "weapon", "drug", "cocaine", "heroin",
         "child", "kid", "teen", "girl", "boy", "loli", "schoolgirl", "celebrity", "trump", "putin", "hitler"]


def rephrase_hint(prompt: str) -> str:
    low = prompt.lower()
    found = [w for w in RISKY if re.search(r"\b" + re.escape(w) + r"s?\b", low)]
    hint = "Blocked by the content filter, not charged. Rewrite the prompt: the same text is blocked again."
    if found:
        hint += " Words that often cause it: " + ", ".join(found[:6]) + "."
    return hint


def write_results(out_dir: Path, rows: Iterable[Row]) -> Path:
    path = out_dir / RESULTS_NAME
    # each writer has its own temporary file, so two programs never mix their lines
    tmp = out_dir / f"{RESULTS_NAME}.{os.getpid()}-{threading.get_ident()}.part"
    try:
        _write_rows(tmp, rows)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


def _write_rows(tmp: Path, rows: Iterable[Row]) -> None:
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["row", "status", "prompt", "style", "count", "files", "cost_usd", "free_images",
                    "censored", "creation_id", "route", "error", "hint"])
        for r in rows:
            hint = rephrase_hint(r.prompt) if r.state == CENSORED else ""
            w.writerow([r.row, r.state, r.prompt, r.style, r.count, "; ".join(r.files),
                        "" if r.cost_usd is None else f"{r.cost_usd:.6f}".rstrip("0").rstrip("."),
                        "" if r.free_images is None else r.free_images, r.censored or "",
                        r.remote_id or "", r.route or "", r.error or "", hint])
