"""Edge cases: odd tables, odd answers, odd folders."""
import io
import re
import threading
import time

import pytest

from clipcloud_batch import journal as J
from clipcloud_batch.http import MaybeSent, NotSent, Response
from clipcloud_batch.journal import Journal, Row
from clipcloud_batch.output import convert, file_paths
from clipcloud_batch.routes import ApifyRoute, DirectRoute, RouteError
from clipcloud_batch.runner import Runner, Settings
from clipcloud_batch.table import Job, build_jobs, guess_mapping, read_table, read_text, resolve_style

from fakes import FakeClipCloud, FakeHttp, jr, webp_bytes

BASE = "https://clipcloud.test"
STYLES = ["HD-HQ", "lowquality", "anime", "pixel-art", "aquarelle", "photorealistic-1", "FullHD-HQ-v"]


# --- tables ------------------------------------------------------------------------------

def test_one_column_csv_keeps_commas(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("prompt\nA red fox, snow, morning light\nA castle on a hill\n", "utf-8")
    t = read_table(f)
    assert t.rows == [["A red fox, snow, morning light"], ["A castle on a hill"]]
    assert [t.line(i) for i in range(2)] == [2, 3]


def test_headerless_prompts_with_commas(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text('A red fox, snow\nA castle\n"A boat, lake, mist"\n', "utf-8")
    t = read_table(f)
    assert [r[0] for r in t.rows] == ["A red fox, snow", "A castle", "A boat, lake, mist"]


def test_row_numbers_match_the_file_with_blank_lines(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("prompt,style\n\na fox,anime\n,\nb cat,anime\n", "utf-8")
    jobs = build_jobs(read_table(f), {"prompt": "prompt", "style": "style"}, "HD-HQ", STYLES)
    assert [j.row for j in jobs] == [3, 5]


def test_multiline_cell_keeps_row_number(tmp_path):
    f = tmp_path / "p.csv"
    text = 'prompt,style\n"a fox\nin snow",anime\nb cat,anime\n'
    f.write_bytes(text.replace("\n", "\r\n").encode())             # saved on Windows
    assert read_table(f).rows[0][0] == "a fox\nin snow"
    f.write_bytes(text.encode())
    t = read_table(f)
    assert t.rows[0][0] == "a fox\nin snow"
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES)
    assert jobs[0].prompt == "a fox in snow"
    assert [x.row for x in jobs] == [2, 3]   # rows as Excel numbers them, not text lines


def test_pasted_rows_from_a_spreadsheet():
    t = read_text("Prompt\tStyle\tFile\nA fox\tanime\tfox\nA cat\t\tcat\n")
    m = guess_mapping(t.headers)
    assert m["prompt"] == "Prompt" and m["style"] == "Style" and m["name"] == "File"
    jobs = build_jobs(t, m, "HD-HQ", STYLES)
    assert [(j.prompt, j.style, j.name) for j in jobs] == [("A fox", "anime", "fox"), ("A cat", "HD-HQ", "cat")]


def test_pasted_lines_skip_title_and_comments():
    t = read_text("Prompts\n# draft\nA fox\n\nA cat\n")
    assert t.rows == [["A fox"], ["A cat"]]
    assert t.lines == [3, 5]


def test_style_names_written_differently():
    assert resolve_style("Pixel Art", STYLES) == "pixel-art"
    assert resolve_style("anime style", STYLES) == "anime"
    assert resolve_style("Watercolor", STYLES) == "aquarelle"
    assert resolve_style("photo", STYLES) == "photorealistic-1"
    assert resolve_style("vertical", STYLES) == "FullHD-HQ-v"
    assert resolve_style("hd-hq", STYLES) == "HD-HQ"
    assert resolve_style("banana", STYLES) is None
    t = read_text("prompt\tstyle\na\tWatercolor\nb\tbanana\n")
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES)
    assert jobs[0].style == "aquarelle" and "read as" in jobs[0].note
    assert jobs[1].error == "unknown style 'banana'"
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES, unknown_style="default")
    assert jobs[1].style == "HD-HQ" and jobs[1].error is None and "banana" in jobs[1].note


def test_default_count_and_mapping_does_not_reuse_a_column():
    t = read_text("title\tfile\na fox\t7\n")
    m = guess_mapping(t.headers)
    assert m["prompt"] == "title" and m["name"] == "file"
    jobs = build_jobs(t, m, "HD-HQ", STYLES, default_count=3)
    assert jobs[0].count == 3 and jobs[0].name == "7"


def test_xlsx_sheets(tmp_path):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.title = "Notes"
    wb.active.append(["nothing here"])
    ws = wb.create_sheet("Prompts")
    ws.append(["Prompt"])
    ws.append(["a fox"])
    f = tmp_path / "p.xlsx"
    wb.save(f)
    t = read_table(f)
    assert t.sheets == ["Notes", "Prompts"] and t.sheet == "Notes"
    t2 = read_table(f, sheet="Prompts")
    assert t2.rows == [["a fox"]] and t2.line(0) == 2
    with pytest.raises(ValueError, match="No sheet"):
        read_table(f, sheet="Nope")


def test_broken_files_give_clear_errors(tmp_path):
    bad = tmp_path / "p.xlsx"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="Excel"):
        read_table(bad)
    zipped = tmp_path / "p.csv"
    zipped.write_bytes(b"PK\x03\x04rest")
    with pytest.raises(ValueError, match="xlsx"):
        read_table(zipped)
    with pytest.raises(ValueError, match="not supported"):
        read_table(tmp_path / "x.numbers", data=b"x")


def test_utf16_text(tmp_path):
    f = tmp_path / "p.txt"
    f.write_bytes("кот на крыше\nA fox\n".encode("utf-16"))
    assert read_table(f).rows == [["кот на крыше"], ["A fox"]]


# --- files -------------------------------------------------------------------------------

def test_existing_files_are_never_overwritten(tmp_path):
    (tmp_path / "fox.png").write_bytes(b"my own picture")
    r = Row(2, "a fox", "HD-HQ", name="fox")
    p = file_paths(tmp_path, r, 1, "png", "{row}")
    assert p[0].name == "fox-r2.png"
    (tmp_path / "fox-r2.png").write_bytes(b"x")
    assert file_paths(tmp_path, r, 1, "png", "{row}")[0].name == "fox-r2-2.png"


def test_convert_checks_the_bytes():
    with pytest.raises(ValueError, match="not an image"):
        convert(b"<html>sign in</html>", "webp")
    w = webp_bytes()
    assert convert(w, "webp") == w                       # as made
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(png, "PNG")
    assert convert(png.getvalue(), "webp")[8:12] == b"WEBP"
    assert convert(png.getvalue(), "jpg")[:3] == b"\xff\xd8\xff"


# --- routes ------------------------------------------------------------------------------

def test_info_requests_turn_network_errors_into_messages():
    http = FakeHttp()

    def down(*a):
        raise NotSent("refused")

    http.on("GET", r"/api/styles$", down)
    http.on("GET", r"/mybalance$", lambda *a: jr(401, {"message": "Invalid API Key"}))
    r = DirectRoute("clip-k", "https://x", http=http)
    with pytest.raises(RouteError, match="Cannot reach"):
        r.styles()
    with pytest.raises(RouteError, match="not accepted"):
        r.balance()


def test_direct_key_must_look_like_a_clipcloud_key():
    with pytest.raises(RouteError, match="clip-"):
        DirectRoute("apify_api_abc")
    with pytest.raises(RouteError, match="free"):
        DirectRoute("  ")


def test_apify_dataset_network_error_keeps_checking():
    http = FakeHttp()
    http.on("GET", r"/v2/actor-runs/r1", lambda *a: jr(200, {"data": {"status": "SUCCEEDED"}}))

    def down(*a):
        raise MaybeSent("reset")

    http.on("GET", r"/v2/datasets/", down)
    assert ApifyRoute("t", http=http).poll("r1", {"dataset": "d"}).state == "running"


# --- runner ------------------------------------------------------------------------------

def make(tmp_path, **kw):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    route = DirectRoute("clip-test", BASE, soft_id=None, http=http)
    j = Journal(tmp_path)
    return http, api, route, j, Settings(out_dir=tmp_path, poll_interval=0, **kw)


def jobs(*prompts):
    return [Job(i + 2, p, "lowquality") for i, p in enumerate(prompts)]


def test_html_instead_of_image_fails_the_row(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync(jobs("htmlpage please"))
    Runner(j, route, s).run()
    r = j.get(2)
    assert r.state == J.FAILED and "not an image" in r.error and "was paid" in r.error
    assert not list(tmp_path.glob("*.webp"))


def test_failed_job_and_recheck_without_new_post(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync(jobs("a fox"))
    j.update(2, state=J.RUNNING, remote_id="gone-1", route="direct")
    api.jobs["gone-1"] = {"body": {"prompt": "a fox", "count": 1}, "checks": 0}
    api.gone.add("gone-1")
    Runner(j, route, s).run()
    assert j.get(2).state == J.LOST
    api.gone.clear()                     # the server knows the job again
    j.recheck(2)
    Runner(j, route, s).run()
    assert j.get(2).state == J.DONE
    assert http.count("POST", "/api/creation$") == 0


def test_network_down_halts_sending(tmp_path):
    http, api, route, j, s = make(tmp_path, busy_retries=1, post_concurrency=1, max_running=1)

    def down(method, url, headers, body):
        if body.get("check_cost"):
            return jr(200, {"success": True, "cost": 0.2})
        raise NotSent("connection refused")

    http.handlers.insert(0, ("POST", re.compile(r"/api/creation$"), down))
    j.sync(jobs("a", "b", "c"))
    summary = Runner(j, route, s, sleep=lambda x: None).run()
    assert summary.stop_kind == "network"
    assert j.counts() == {J.PENDING: 3}


def test_rows_added_while_running(tmp_path):
    http, api, route, j, s = make(tmp_path)
    api.ready_after = 10 ** 9
    j.sync(jobs("a", "b"))
    j.update(3, state=J.FAILED, error="x", remote_id=None)
    r = Runner(j, route, s)
    t = threading.Thread(target=r.run)
    t.start()
    end = time.time() + 5
    while time.time() < end and j.counts().get(J.RUNNING, 0) < 1:
        time.sleep(0.01)
    j.reopen(3)
    assert r.add_rows([3])
    api.ready_after = 0
    t.join(5)
    assert not t.is_alive()
    assert j.get(2).state == J.DONE and j.get(3).state == J.DONE
    assert r.add_rows([3]) is False       # the run is over: a new run is needed


def test_out_of_balance_stop_kind(tmp_path):
    http, api, route, j, s = make(tmp_path)
    http.handlers.insert(0, ("POST", re.compile(r"/api/creation$"),
                             lambda m, u, h, b: jr(200, {"success": True, "cost": 0.2}) if b.get("check_cost")
                             else jr(400, {"success": False, "message": "Not enough balance"})))
    j.sync(jobs("a"))
    summary = Runner(j, route, s).run()
    assert summary.stop_kind == "balance" and j.get(2).state == J.PENDING


def test_results_csv_is_written_rarely_but_always_at_the_end(tmp_path, monkeypatch):
    http, api, route, j, s = make(tmp_path, results_every=3600)
    from clipcloud_batch import runner as R
    calls = []
    real = R.write_results
    monkeypatch.setattr(R, "write_results", lambda d, rows: (calls.append(1), real(d, rows)))
    j.sync(jobs(*[f"p{i}" for i in range(20)]))
    Runner(j, route, s).run()
    assert len(calls) <= 2                      # not once per row
    assert (tmp_path / "results.csv").read_text("utf-8-sig").count("\n") == 21


def test_extra_cells_hint_and_blocked_text():
    t = read_text("prompt\tstyle\na fox\tsnow\tanime\n")
    jobs_ = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES)
    assert "comma in the prompt" in jobs_[0].error
    http = FakeHttp()
    http.on("GET", r"/api/creation/", lambda *a: jr(200, {"success": False, "censored": 1,
                                                          "message": "Error! All images was censored."}))
    p = DirectRoute("clip-k", "https://x", http=http).poll("id", {})
    assert p.state == "censored" and p.message == "All images were blocked by the content filter."


def test_pretty_paths():
    from pathlib import Path
    from clipcloud_batch.gui import can_write, pretty
    assert pretty(Path.home() / "Pictures" / "x") == "~/Pictures/x"
    assert pretty("/opt/x") == "/opt/x"
    assert can_write(Path(__import__("tempfile").mkdtemp()) / "new" / "deeper")



def test_non_english_headers_and_header_option(tmp_path):
    f = tmp_path / "p.csv"
    f.write_bytes("Промпт;Стиль;Количество;Имя файла\nкот на крыше;anime;2;кот\n".encode("cp1251"))
    t = read_table(f)
    m = guess_mapping(t.headers, t.rows)
    assert m == {"prompt": "Промпт", "style": "Стиль", "count": "Количество", "negative": None,
                 "name": "Имя файла"}
    jobs_ = build_jobs(t, m, "HD-HQ", STYLES)
    assert (jobs_[0].row, jobs_[0].prompt, jobs_[0].count) == (2, "кот на крыше", 2)
    g = tmp_path / "q.csv"
    g.write_text("Motiv;Art\nein Fuchs;anime\n", "utf-8")
    assert read_table(g).has_header is False                  # unknown names: not taken as a header
    t = read_table(g, header="yes")
    assert t.headers == ["Motiv", "Art"] and t.rows == [["ein Fuchs", "anime"]]


def test_tabbed_txt_is_a_table(tmp_path):
    f = tmp_path / "p.txt"
    f.write_bytes("prompt\tstyle\na fox\tanime\na cat\tHD-HQ\n".encode("utf-16"))
    t = read_table(f)
    assert t.headers == ["prompt", "style"] and t.rows[0] == ["a fox", "anime"]


def test_count_column_is_checked():
    t = read_text("Product\tQuantity\nmug\t12\ncup\t500\n")
    assert guess_mapping(t.headers, t.rows)["count"] is None    # 12 and 500 are not image counts
    t = read_text("Prompt\tQuantity\na fox\t2\n")
    assert guess_mapping(t.headers, t.rows)["count"] == "Quantity"
