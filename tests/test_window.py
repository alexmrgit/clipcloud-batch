"""What the window can do: edit rows, try a few first, make a picture again, work without a key."""
import threading
import urllib.error
import urllib.request
from urllib.parse import quote

import pytest

from clipcloud_batch import gui
from clipcloud_batch import journal as J
from clipcloud_batch.journal import Journal
from clipcloud_batch.routes import KNOWN_STYLES
from clipcloud_batch.styles import INFO, ordered

from test_gui import app, form, upload, wait_idle  # noqa: F401  (app is a fixture)


def test_edit_remove_and_add_rows(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt,style,count\na fox,lowquality,\na cat,,3\na dog,Banana,\n")
    f = form(t, tmp_path / "o", edits={"3": {"prompt": "a grey cat", "count": "2"}, "4": {"style": "lowquality"},
                                       "9": {"prompt": "a new bird"}}, removed=[2])
    pv = a.api_preview(f)
    assert [(r["row"], r["prompt"], r["style"], r["count"], r["error"]) for r in pv["rows"]] == [
        (3, "a grey cat", "HD-HQ", 2, ""), (4, "a dog", "lowquality", 1, ""), (9, "a new bird", "HD-HQ", 1, "")]
    assert pv["own_style"] == 1 and [r["own"] for r in pv["rows"]] == [False, True, False]
    a.api_start(f)
    wait_idle(a)
    assert {r.row: (r.prompt, r.state) for r in a.journal.all()} == {
        3: ("a grey cat", J.DONE), 4: ("a dog", J.DONE), 9: ("a new bird", J.DONE)}


def test_one_style_for_all(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt,style\na fox,lowquality\na cat,Banana\n")
    pv = a.api_preview(form(t, tmp_path / "o", one_style=True))
    assert [r["style"] for r in pv["rows"]] == ["HD-HQ", "HD-HQ"] and pv["skipped"] == 0


def test_only_bad_rows_and_limit(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt,style\n" + "a fox,\n" * 30 + "x,Banana\n")
    pv = a.api_preview(form(t, tmp_path / "o", only_bad=True))
    assert pv["total"] == 31 and [r["row"] for r in pv["rows"]] == [32]
    pv = a.api_preview(form(t, tmp_path / "o", limit=10))
    assert len(pv["rows"]) == 10 and pv["shown_of"] == 31


def test_try_first_rows_then_change_the_rest(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt\none\ntwo\nthree\nfour\nfive\n")
    out = tmp_path / "o"
    a.api_start(form(t, out, first=2))
    wait_idle(a)
    prog = a.api_progress({})
    assert prog["held"] == "test" and prog["can_edit"] and prog["counts"] == {J.DONE: 2, J.PENDING: 3}
    assert a.api_rest({})["rows"] == 3
    # the waiting rows take the changes, a removed one is dropped, made rows are not sent again
    pv = a.api_preview(form(t, out))
    assert [r["sent"] for r in pv["rows"]] == [True, True, False, False, False]
    posts = http.count("POST", "/api/creation$")
    a.api_start(form(t, out, edits={"4": {"prompt": "three changed"}}, removed=[6], style="lowquality"))
    wait_idle(a)
    assert http.count("POST", "/api/creation$") == posts + 2
    rows = {r.row: (r.prompt, r.style, r.state) for r in a.journal.all()}
    assert rows == {2: ("one", "HD-HQ", J.DONE), 3: ("two", "HD-HQ", J.DONE),
                    4: ("three changed", "lowquality", J.DONE), 5: ("four", "lowquality", J.DONE)}


def test_rows_are_dropped_only_by_the_window_that_started_them(app, tmp_path):  # noqa: F811
    a, http, api = app
    out = tmp_path / "o"
    t = upload(a, "prompt\none\ntwo\nthree\n")
    a.api_start(form(t, out, first=1))
    wait_idle(a)
    t = upload(a, "prompt\none\ntwo\n")                  # loaded again, shorter: the waiting row stays
    a.api_start(form(t, out, first=1))
    wait_idle(a)
    assert [r.row for r in a.journal.all()] == [2, 3, 4]


def test_make_a_picture_again(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt\na fox\n")
    a.api_start(form(t, tmp_path / "o"))
    wait_idle(a)
    old = a.journal.get(2).files
    with pytest.raises(ValueError):
        a.api_retry({"rows": [2]})                        # a finished row is never sent by "send again"
    with pytest.raises(ValueError, match="Unknown style"):
        a.api_retry({"rows": [2], "mode": "again", "styles": {"2": "Banana"}})
    a.api_retry({"rows": [2], "mode": "again", "prompts": {"2": "a red fox"}, "styles": {"2": "lowquality"}})
    wait_idle(a)
    r = a.journal.get(2)
    assert r.state == J.DONE and r.prompt == "a red fox" and r.style == "lowquality"
    assert len(r.files) == 2 and r.files[1:] == old and all((tmp_path / "o" / f).exists() for f in r.files)
    a.api_retry({"rows": [2], "mode": "again", "prompts": {"2": "blood"}})     # a bad new version
    wait_idle(a)
    r = a.journal.get(2)
    assert r.state == J.CENSORED and len(r.files) == 2    # the pictures it had are kept
    # loading the table again does not bring the old text back
    j = a.journal
    j.reopen(2)
    from clipcloud_batch.table import Job
    j.sync([Job(2, "a fox", "HD-HQ")], prune=True)
    assert j.get(2).prompt == "blood"


def test_rows_can_be_checked_without_a_key(app, tmp_path, monkeypatch):  # noqa: F811
    a, http, api = app
    a.keys.clear()
    assert a.api_account({"route": "direct"}) == {"ok": False, "missing": True}
    t = a.api_table({"example": True})
    pv = a.api_preview(form(t, tmp_path / "o"))
    assert pv["valid"] == 5 and [r["style"] for r in pv["rows"]][:3] == ["HD-HQ", "aquarelle", "photorealistic-1"]
    assert len(a.api_styles({})["styles"]) == len(KNOWN_STYLES) and not http.calls


def test_same_table_again(app, tmp_path):  # noqa: F811
    a, http, api = app
    out = tmp_path / "o"
    a.api_start(form(upload(a, "prompt\na fox\na cat\n"), out))
    wait_idle(a)
    plan = a.api_plan(form(upload(a, "prompt\na fox\na white cat\n"), out))
    assert plan["send_rows"] == 0 and plan["sent_before"] == 2 and plan["changed"] == 1
    assert plan["folder"]["fresh"].endswith("o 2")


def test_prices_are_asked_once(app, tmp_path):  # noqa: F811
    a, http, api = app
    t = upload(a, "prompt\na fox\n")

    def checks():
        return sum(1 for m, u, h, b in http.calls if isinstance(b, dict) and b.get("check_cost"))
    a.api_plan(form(t, tmp_path / "o"))
    n = checks()
    a.api_plan(form(t, tmp_path / "o"))
    assert checks() == n == 1
    assert set(a.api_prices({})["prices"]) == {"HD-HQ", "lowquality"} and checks() == 2


def test_file_name_choice(app, tmp_path):  # noqa: F811
    a, http, api = app
    a.api_start(form(upload(a, "prompt\na fox\n"), tmp_path / "o", names="style-row"))
    wait_idle(a)
    assert a.journal.get(2).files == ["HD-HQ/0002-a-fox.png"]


def test_browse_and_free_folder(app, tmp_path):  # noqa: F811
    a, http, api = app
    (tmp_path / "b").mkdir()
    (tmp_path / ".hidden").mkdir()
    Journal(tmp_path / "A batch").close()
    d = a.api_browse({"path": str(tmp_path)})
    assert [(f["name"], f["batch"]) for f in d["folders"]] == [("A batch", True), ("b", False)] and d["writable"]
    assert a.api_browse({"path": str(tmp_path / "b" / "not yet")})["path"] == str(tmp_path / "b")
    assert gui.free_folder(tmp_path / "b") == tmp_path / "b"                 # empty: can be used
    assert gui.free_folder(tmp_path / "A batch") == tmp_path / "A batch 2"
    assert a.api_pick_folder({"path": ""}) == {"native": False}
    a.pick_folder = lambda start: str(tmp_path)
    assert a.api_pick_folder({"path": str(tmp_path / "zzz")})["path"] == gui.pretty(tmp_path)


def test_prefs(app, tmp_path, monkeypatch):  # noqa: F811
    from clipcloud_batch import settings
    monkeypatch.setattr(settings, "PREFS_FILE", tmp_path / "window.json")
    a, http, api = app
    a.api_prefs({"format": "jpg", "evil": "x", "post": 3})
    a.api_prefs({"view": "list"})
    assert a.api_state({})["prefs"] == {"format": "jpg", "post": 3, "view": "list"}


def test_quit_saves_ids_first(app, tmp_path):  # noqa: F811
    a, http, api = app
    api.ready_after = 10 ** 9
    a.api_start(form(upload(a, "prompt\na fox\n"), tmp_path / "o"))
    called = threading.Event()
    a.on_quit = called.set
    assert a.api_quit({})["ok"]
    assert called.wait(5) and not a.running()
    assert a.journal.get(2).state in (J.RUNNING, J.PENDING)


def test_every_style_has_a_name_and_a_picture():
    web = gui.resources.files("clipcloud_batch").joinpath("web", "styles")
    assert set(INFO) == set(KNOWN_STYLES)
    assert all(web.joinpath(n + ".webp").is_file() for n in INFO)
    new = ordered([{"name": "brand-new", "width": 10, "height": 20}, {"name": "HD-HQ", "width": 1, "height": 1}])
    assert [(s["name"], s["shape"], s["sample"]) for s in new] == [("HD-HQ", "square", True),
                                                                  ("brand-new", "tall", False)]


def test_pages_and_pictures_over_http(app, tmp_path):  # noqa: F811
    a, http, api = app
    out = tmp_path / "o"
    a.api_start(form(upload(a, "prompt\na fox\n"), out))
    wait_idle(a)
    name = a.journal.get(2).files[0]
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), gui.make_handler(a, "tok"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path):
        try:
            with urllib.request.urlopen(base + path) as r:
                return r.status, r.headers.get("Content-Type"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, "", b""
    try:
        for path, kind in (("/", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css"),
                           ("/icon.png", "image/png"), ("/styles/HD-HQ.webp", "image/webp")):
            status, ctype, body = get(path)
            assert status == 200 and ctype.startswith(kind) and body
        with urllib.request.urlopen(base + "/") as r:
            assert "unsafe-inline" not in r.headers["Content-Security-Policy"]
            page = r.read().decode()
            assert "style=" not in page and "onclick=" not in page
        assert get("/styles/../app.js")[0] == 404 and get("/styles/none.webp")[0] == 404
        assert get(f"/thumb/{name}?t=tok")[1] == "image/webp"
        assert get(f"/files/{name}?t=tok")[1] == "image/png"
        assert get(f"/thumb/{name}")[0] == 403
        real = quote(str(out.resolve()))
        assert get(f"/thumb/{name}?t=tok&b={real}")[0] == 200            # a batch of the recent list
        (tmp_path / "secret.png").write_bytes((out / name).read_bytes())
        assert get(f"/files/secret.png?t=tok&b={quote(str(tmp_path))}")[0] == 403    # any other folder is closed
        assert get("/files/../secret.png?t=tok")[0] == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_https_has_certificates():
    from clipcloud_batch.http import ssl_context
    assert ssl_context().cert_store_stats()["x509_ca"] > 50


def test_app_falls_back_to_the_browser(monkeypatch):
    from clipcloud_batch import cli, desktop
    calls = []
    monkeypatch.setattr(desktop, "serve", lambda: calls.append("browser") or 0)
    monkeypatch.setattr(desktop, "_webview", lambda: None)
    assert desktop.main([]) == 0
    monkeypatch.setattr(desktop, "_webview", lambda: object())
    monkeypatch.setattr(desktop, "run_window", lambda w: (_ for _ in ()).throw(RuntimeError("no WebView2")))
    assert desktop.main(["-psn_0_123"]) == 0 and calls == ["browser", "browser"]
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    assert desktop.main(["styles"]) == 0 and calls[-1] == ["styles"]


def test_close_during_a_batch_is_asked_once(app, tmp_path):  # noqa: F811
    a, http, api = app
    a.api_start(form(upload(a, "prompt\na fox\n"), tmp_path / "o"))
    wait_idle(a)
    assert a.api_progress({})["close"] is False
    a.close_asked = 1.0
    assert a.api_progress({})["close"] is True and a.api_progress({})["close"] is False


def test_folder_names_windows_forbids():
    assert not gui.forbidden_name(r"C:\Users\me\50% #1 draft", windows=True)
    assert gui.forbidden_name(r"C:\Users\me\what?", windows=True)
    assert gui.forbidden_name(r"C:\Users\me\a:b", windows=True)
    assert not gui.forbidden_name("/home/me/what?", windows=False)
