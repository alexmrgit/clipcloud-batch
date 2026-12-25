"""Read a table of prompts (CSV, TSV, XLSX, TXT or pasted text) and turn rows into jobs.

Row numbers are the line numbers people see in their spreadsheet, also when the file has
empty lines, so "row 9" in the results is row 9 in Excel.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FIELDS = ("prompt", "style", "count", "negative", "name")

# Column names, most likely first. English plus common Russian, German, Spanish and French words.
SYNONYMS = {
    "prompt": ["prompt", "prompts", "image prompt", "positive prompt", "positive", "text", "description",
               "caption", "query", "idea", "topic", "subject", "title",
               "промпт", "промт", "запрос", "описание", "текст", "тема", "идея",
               "beschreibung", "descripción", "descripcion", "texto", "texte", "sujet"],
    "style": ["style", "stylename", "style name", "style_name", "preset", "look", "стиль", "stil", "estilo"],
    "count": ["count", "images", "images per prompt", "num", "qty", "quantity", "variants", "copies", "how many",
              "количество", "кол во", "число картинок", "картинок", "anzahl", "cantidad", "nombre d'images"],
    "negative": ["negative", "negative prompt", "negative_prompt", "negativeprompt", "neg", "avoid", "exclude",
                 "негатив", "негативный промпт", "исключить", "избегать", "negativo"],
    "name": ["filename", "file name", "file_name", "file", "name", "output", "slug", "sku",
             "файл", "имя файла", "название файла", "имя", "название", "dateiname", "archivo",
             "nombre de archivo", "fichier"],
}
HEADER_MODES = ("auto", "yes", "no")

MAX_COUNT = 10
MAX_PROMPT = 2000
MAX_ROWS = 100_000

# Words people write instead of the exact ClipCloud style name. Used only if that style exists.
STYLE_ALIASES = {
    "watercolor": "aquarelle", "watercolour": "aquarelle",
    "photo": "photorealistic-1", "realistic": "photorealistic-1", "photorealistic": "photorealistic-1",
    "photography": "photorealistic-1", "realisticphoto": "photorealistic-1",
    "portrait": "photo-portrait", "pixel": "pixel-art", "pixelart": "pixel-art", "8bit": "pixel-art",
    "popart": "pop-art", "comic": "pop-art", "vintage": "oldphoto", "sepia": "oldphoto", "retrophoto": "oldphoto",
    "streetart": "graffiti", "draft": "lowquality", "cheap": "lowquality", "low": "lowquality",
    "hd": "HD-HQ", "default": "HD-HQ", "square": "HD-HQ", "4k": "HQ-4K-h", "fullhd": "FullHD-HQ-h",
    "wide": "FullHD-HQ-h", "landscape": "FullHD-HQ-h", "horizontal": "FullHD-HQ-h",
    "vertical": "FullHD-HQ-v", "tall": "FullHD-HQ-v", "story": "FullHD-HQ-v",
    "book": "illustration", "childrensbook": "illustration", "cartoon": "illustration",
    "oilpainting": "baroque", "classicpainting": "baroque", "miniature": "tilt-shift",
}


@dataclass
class Table:
    headers: list[str]
    rows: list[list[str]]                  # data rows only
    first_line: int = 2                    # line number of rows[0] when `lines` is empty
    lines: list[int] = field(default_factory=list)   # line number of each data row
    sheets: list[str] = field(default_factory=list)  # sheet names of an Excel file
    sheet: str = ""                                  # the sheet that was read
    has_header: bool = True                          # the first row held column names
    note: str = ""                                   # how the file was read, when it may surprise

    def line(self, i: int) -> int:
        return self.lines[i] if i < len(self.lines) else self.first_line + i


@dataclass
class Job:
    row: int
    prompt: str
    style: str
    count: int = 1
    negative: str = ""
    name: str = ""
    error: str | None = None
    note: str = ""                         # for example: style "Watercolor" read as aquarelle


def _norm(h: str) -> str:
    return re.sub(r"[\s_\-]+", " ", (h or "").strip().lower())


def _known_headers() -> set[str]:
    return {_norm(s) for syn in SYNONYMS.values() for s in syn}


def _is_header(cells: list[str]) -> bool:
    names = {_norm(c) for c in cells if c}
    return bool(names & _known_headers())


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):          # "Unicode text" saved by Excel
        return data.decode("utf-16")
    # Excel on Windows saves CSV in the local code page. Mostly letters from 0xC0 up: Cyrillic.
    high = [b for b in data[:20000] if b >= 0x80]
    cyr = sum(1 for b in high if b >= 0xC0)
    for enc in (("cp1251", "cp1252") if high and cyr / len(high) > 0.6 else ("cp1252", "cp1251")):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def read_table(path: str | Path, data: bytes | None = None, sheet: str | None = None,
               header: str = "auto") -> Table:
    """Read a file. `data` lets the window pass the bytes of an uploaded file.
    header: "auto" (guess from the column names), "yes" (the first row holds names) or "no"."""
    if header not in HEADER_MODES:
        raise ValueError(f"header must be one of {', '.join(HEADER_MODES)}")
    path = Path(path)
    ext = path.suffix.lower()
    if data is None:
        data = path.read_bytes()
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx(data, sheet, header)
    if ext in (".xls", ".numbers", ".ods"):
        raise ValueError(f"{ext} files are not supported. Save the table as .xlsx or .csv.")
    if data[:4] == b"PK\x03\x04":
        raise ValueError("This looks like an Excel file with a wrong name. Save it as .xlsx.")
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n")       # also inside cells
    if ext in (".txt", ".md", ""):
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if lines and sum(1 for ln in lines if "\t" in ln) >= max(1, len(lines) // 2):
            return _read_csv(text, ".tsv", header)        # "Unicode text" saved by Excel: tab separated
        return read_text(text, lines_only=True, header=header)
    return _read_csv(text, ext, header)


def read_text(text: str, lines_only: bool = False, header: str = "auto") -> Table:
    """Pasted text: rows copied from Excel or Google Sheets (tabs), or one prompt per line."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not lines_only and "\t" in text:
        return _read_csv(text, ".tsv", header)
    rows, lines = [], []
    for i, ln in enumerate(text.split("\n"), start=1):
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            rows.append([ln])
            lines.append(i)
    title = bool(rows) and (header == "yes" or (header == "auto" and _norm(rows[0][0]) in _known_headers()))
    if title:                                            # a "prompt" title line
        rows, lines = rows[1:], lines[1:]
    return Table(["prompt"], rows, 1, lines, has_header=title)


def _read_csv(text: str, ext: str, header: str = "auto") -> Table:
    sample = text[:20000]
    lines_ = [ln for ln in text.splitlines() if ln.strip()][:500]
    semis = {ln.count(";") for ln in lines_}
    if ext == ".tsv":
        dialect: Any = csv.excel_tab
    elif lines_ and len(semis) == 1 and min(semis) >= 1:
        # every line has the same number of ";": that is the separator, commas belong to the prompts
        class _Semi(csv.excel):
            delimiter = ";"
        dialect = _Semi
    else:
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    rows, lines = [], []
    for i, r in enumerate(reader, start=1):      # record number = the row number Excel shows
        cells = [c.strip() for c in r]
        if any(cells):
            rows.append(cells)
            lines.append(i)
    comma = ext != ".tsv" and getattr(dialect, "delimiter", ",") == ","
    return _make_table(rows, lines, header, comma_text=text if comma else None)


def _make_table(rows: list[list[str]], lines: list[int], header: str, comma_text: str | None = None,
                sheets: list[str] | None = None, sheet: str = "") -> Table:
    sheets = sheets or []
    if not rows:
        return Table(["prompt"], [], 1, sheets=sheets, sheet=sheet)
    if header == "yes" or (header == "auto" and _is_header(rows[0])):
        headers = _unique_headers(rows[0])
        if len(headers) == 1 and comma_text is not None:
            # One column: prompts may contain commas. Read the lines as they are.
            return _single_column(comma_text, skip_header=True)
        return Table(headers, rows[1:], 2, lines[1:], sheets, sheet)
    width = max(len(r) for r in rows)
    if header == "auto" and comma_text is not None:
        # A comma file without column names: commas are far more often part of a prompt
        # ("a cat on a sofa, watercolor") than a column break. Keep each line whole and say so.
        t = _single_column(comma_text, skip_header=False)
        if width > 1:
            t.note = ("No header row was found, so each line is one whole prompt, commas included. If the "
                      "file has columns, add a header row such as prompt,style,count or choose "
                      "\"first row is a header\".")
        t.has_header = False
        return t
    headers = [f"column {i + 1}" for i in range(width)]
    note = "" if width == 1 else ("No header row was found: column 1 is used as the prompt. Pick other "
                                  "columns below if needed.")
    return Table(headers, rows, 1, lines, sheets, sheet, has_header=False, note=note)


def _single_column(text: str, skip_header: bool) -> Table:
    rows, lines = [], []
    for i, ln in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1):
        s = ln.strip()
        if len(s) >= 2 and s[0] == s[-1] == '"':
            s = s[1:-1].replace('""', '"')
        s = s.strip().rstrip(",;").strip()
        if s:
            rows.append([s])
            lines.append(i)
    if skip_header and rows:
        rows, lines = rows[1:], lines[1:]
    return Table(["prompt"], rows, 1, lines, has_header=skip_header)


def _read_xlsx(data: bytes, sheet: str | None, header: str = "auto") -> Table:
    try:
        import openpyxl
    except ImportError as e:  # pragma: no cover
        raise ValueError("Reading .xlsx needs openpyxl: pip install openpyxl") from e
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001  (zip, xml and password errors all mean the same here)
        raise ValueError(f"Could not read this Excel file ({type(e).__name__}). Is it protected with a password? "
                         "Save it again as .xlsx or .csv.") from e
    names = list(wb.sheetnames)
    if sheet and sheet not in names:
        wb.close()
        raise ValueError(f"No sheet {sheet!r}. Sheets: {', '.join(names)}")
    ws = wb[sheet] if sheet else wb.worksheets[0]
    rows, lines = [], []
    for i, r in enumerate(ws.iter_rows(values_only=True), start=1):
        cells = ["" if v is None else (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)).strip()
                 for v in r]
        if any(cells):
            rows.append(cells)
            lines.append(i)
        if len(rows) > MAX_ROWS:
            break
    title = ws.title
    wb.close()
    return _make_table(rows, lines, header, sheets=names, sheet=title)


def _unique_headers(cells: list[str]) -> list[str]:
    out: list[str] = []
    for i, c in enumerate(cells):
        h = c or f"column {i + 1}"
        while h in out:
            h += " (2)"
        out.append(h)
    return out


def _counts_ok(rows: list[list[str]], i: int) -> bool:
    """A count column holds whole numbers 1 to 10 (or nothing). A product "number" column does not."""
    for r in rows[:500]:
        v = r[i].strip() if i < len(r) else ""
        if v and not (v.replace(".0", "").isdigit() and 1 <= int(float(v)) <= MAX_COUNT):
            return False
    return True


def guess_mapping(headers: list[str], rows: list[list[str]] | None = None) -> dict[str, str | None]:
    """Which column holds the prompt, the style, the count, the negative prompt and the file name.
    With the rows, a "count" column is taken only if it holds numbers 1 to 10."""
    norm = {_norm(h): h for h in headers}
    mapping: dict[str, str | None] = {}
    used: set[str] = set()
    for f in FIELDS:
        hit = None
        for syn in SYNONYMS[f]:
            h = norm.get(_norm(syn))
            if not h or h in used:
                continue
            if f == "count" and rows is not None and not _counts_ok(rows, headers.index(h)):
                continue
            hit = h
            break
        mapping[f] = hit
        if hit:
            used.add(hit)
    if mapping["prompt"] is None and headers:
        mapping["prompt"] = next((h for h in headers if h not in used), headers[0])
    return mapping


def _style_key(s: str) -> str:
    k = re.sub(r"[\s_\-.]+", "", s.lower())
    for tail in ("style", "styled", "look"):
        if k.endswith(tail) and len(k) > len(tail):
            k = k[: -len(tail)]
    return k


def resolve_style(raw: str, styles: list[str]) -> str | None:
    """Exact name, the same name written differently ("Pixel Art", "anime style"), or a common word
    ("watercolor"). None if nothing fits."""
    if raw in styles:
        return raw
    by_key = {_style_key(s): s for s in styles}
    k = _style_key(raw)
    if k in by_key:
        return by_key[k]
    alias = STYLE_ALIASES.get(k)
    if alias and alias in styles:
        return alias
    return None


def build_jobs(table: Table, mapping: dict[str, str | None], default_style: str,
               styles: list[str] | None = None, default_negative: str = "", default_count: int = 1,
               unknown_style: str = "skip", edits: dict[int, dict[str, str]] | None = None,
               removed: set[int] | None = None, one_style: bool = False) -> list[Job]:
    """One job per data row. Bad rows get an error and are skipped (not sent).
    unknown_style: "skip" marks rows with an unknown style; "default" uses the default style.
    edits: changes made in the window, row number -> {field: new text}. A number that is not in the
    table is a new row. removed: rows to leave out. one_style: ignore the styles of the table."""
    idx = {f: (table.headers.index(h) if h in table.headers else None) for f, h in mapping.items() if h}
    styles = list(styles or [])
    jobs: list[Job] = []

    edits, removed = edits or {}, removed or set()
    lines = [table.line(n) for n in range(len(table.rows))]
    known = set(lines)
    source = list(zip(lines, table.rows)) + [(n, []) for n in sorted(edits) if n not in known]

    for line, r in source:
        if line in removed:
            continue
        changed = edits.get(line) or {}

        def cell(r: list[str], f: str, changed: dict[str, str] = changed) -> str:
            if f in changed:
                return str(changed[f] if changed[f] is not None else "").strip()
            i = idx.get(f)
            return r[i].strip() if i is not None and i < len(r) and r[i] is not None else ""

        prompt = " ".join(cell(r, "prompt").split())
        raw_style = "" if one_style and "style" not in changed else cell(r, "style")
        style = raw_style or default_style
        neg = " ".join((cell(r, "negative") or default_negative).split())
        name = cell(r, "name")
        raw_count = cell(r, "count")
        err = None
        note = ""
        count = default_count
        if raw_count:
            try:
                f = float(raw_count.replace(",", "."))
                if not f.is_integer():
                    raise ValueError
                count = int(f)
            except ValueError:
                err = f"count {raw_count!r} is not a whole number"
        if err is None and not 1 <= count <= MAX_COUNT:
            err = f"count must be 1 to {MAX_COUNT}"
        if not prompt:
            err = "no prompt"
        elif len(prompt) > MAX_PROMPT:
            err = f"prompt is longer than {MAX_PROMPT} characters"
        if styles:
            found = resolve_style(style, styles)
            if found:
                if raw_style and found != raw_style:
                    note = f"style {raw_style!r} read as {found}"
                style = found
            elif raw_style and unknown_style == "default" and resolve_style(default_style, styles):
                note = f"unknown style {raw_style!r}, used {resolve_style(default_style, styles)}"
                style = resolve_style(default_style, styles) or default_style
            elif err is None:
                err = f"unknown style {style!r}"
        if err and not changed and len(r) > len(table.headers) > 1 and any(c.strip() for c in r[len(table.headers):]):
            err += " (the row has more cells than the header: a comma in the prompt? Put the prompt in quotes)"
        jobs.append(Job(line, prompt, style, count, neg, name, err, note))
    return jobs
