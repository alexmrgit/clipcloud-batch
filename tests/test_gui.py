import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request

import pytest

from clipcloud_batch import gui
from clipcloud_batch import journal as J
from clipcloud_batch.routes import DirectRoute

from fakes import FakeClipCloud, FakeHttp

BASE = "https://clipcloud.test"


@pytest.fixture
def app(monkeypatch, tmp_path):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    monkeypatch.setattr(gui, "make_route", lambda name, key, soft_id=None: DirectRoute(key or "clip-x", BASE,
                                                                                        soft_id, http))
    monkeypatch.setattr(gui, "_open_path", lambda p: None)
    from clipcloud_batch import settings
    monkeypatch.setattr(settings, "RECENT_FILE", tmp_path / "recent.json")
    a = gui.App()
    a.keys["direct"] = "clip-x"
    a.poll_interval = 0
    yield a, http, api
    if a.runner:
        a.runner.stop()
    if a.thread:
        a.thread.join(5)
    if a.journal:
        a.journal.close()


def wait_idle(a, timeout=5):
    end = time.time() + timeout
    while a.running() and time.time() < end:
        time.sleep(0.02)


def upload(a, text, name="p.csv"):
    return a.api_table({"filename": name, "data": base64.b64encode(text.encode()).decode()})


def form(t, out, **kw):
    return {"route": "direct", "mapping": t["mapping"], "style": "HD-HQ", "out_dir": str(out), "format": "png", **kw}


def test_full_flow(app, tmp_path):
    a, http, api = app
    t = upload(a, "prompt,style\na fox,lowquality\nblood moon,lowquality\n,anime\nx,Banana\n")
    assert t["headers"] == ["prompt", "style"] and t["rows"] == 4
    pv = a.api_preview(form(t, tmp_path / "o"))
    assert pv["valid"] == 2 and pv["skipped"] == 2 and pv["unknown_styles"] == ["Banana"]
    assert {r["row"]: r["error"] for r in pv["rows"]}[4] == "no prompt"
    pv2 = a.api_preview(form(t, tmp_path / "o", unknown_style="default"))
    assert pv2["valid"] == 3
    plan = a.api_plan(form(t, tmp_path / "o"))
    assert plan["send_rows"] == 2 and plan["skipped"] == 2 and plan["folder"]["writable"]
    assert plan["send_usd_text"].startswith("$")
    a.api_start(form(t, tmp_path / "o"))
    wait_idle(a)
    prog = a.api_progress({})
    states = {r["row"]: r["state"] for r in prog["rows"]}
    assert states == {2: J.DONE, 3: J.CENSORED, 4: J.SKIPPED, 5: J.SKIPPED}
    assert prog["full"] and prog["version"] > 0
    assert a.api_progress({"since": prog["version"] + 5})["rows"] == []      # nothing changed since
    with pytest.raises(ValueError, match="rewrite"):
        a.api_retry({"rows": [3], "prompts": {"3": "blood moon"}})
    a.api_retry({"prompts": {"3": "a red moon"}})
    wait_idle(a)
    assert a.journal.get(3).state == J.DONE
    assert [x["path"] for x in a.api_state({})["recent"]] == [str((tmp_path / "o").resolve())]


def test_paste_and_free_only(app, tmp_path):
    a, http, api = app
    t = a.api_table({"text": "A fox\nA cat\nA dog\n"})
    assert t["rows"] == 3 and t["out_dir"].startswith("~/")
    with pytest.raises(ValueError, match="paid balance"):
        a.api_plan(form(t, tmp_path / "o", free_only=True))
    api.balance, api.free = 0, 2
    plan = a.api_plan(form(t, tmp_path / "o", free_only=True, style="lowquality"))
    assert plan["send_rows"] == 2 and plan["summary"]["free_today"] == 2 and plan["summary"]["left_images"] == 1
    api.free = 0
    with pytest.raises(ValueError, match="No free images left"):
        a.api_plan(form(t, tmp_path / "o", free_only=True, style="lowquality"))


def test_folder_checks(app, tmp_path):
    a, http, api = app
    t = upload(a, "prompt\na fox\n", "first.csv")
    a.api_start(form(t, tmp_path / "o", style="lowquality"))
    wait_idle(a)
    a.api_close_batch({})
    t2 = upload(a, "prompt\na totally different table\n", "second.csv")
    plan = a.api_plan(form(t2, tmp_path / "o"))
    assert "already has a batch" in plan["folder"]["warning"]
    with pytest.raises(ValueError, match="CONFIRM_OTHER_BATCH"):
        a.api_start(form(t2, tmp_path / "o"))
    t3 = upload(a, "prompt\na fox\n", "first.csv")              # the same table again: nothing to send
    plan = a.api_plan(form(t3, tmp_path / "o", style="lowquality"))
    assert plan["send_rows"] == 0 and plan["sent_before"] == 1
    f = tmp_path / "a-file"
    f.write_text("x")
    assert not a.api_plan(form(t3, f))["folder"]["writable"]
    with pytest.raises(ValueError, match="cannot be written|file"):
        a.api_start(form(t3, f))
    assert gui.folder_path("cats") == gui.Path.home() / "cats"
    with pytest.raises(ValueError):
        gui.folder_path("  ")


def test_retry_while_running_and_recheck(app, tmp_path):
    a, http, api = app
    api.ready_after = 10 ** 9
    t = upload(a, "prompt\na fox\nexplode now\n")
    a.api_start(form(t, tmp_path / "o", style="lowquality"))
    end = time.time() + 5
    while time.time() < end and a.journal.counts().get(J.RUNNING, 0) < 2:
        time.sleep(0.01)
    api.ready_after = 0
    wait_idle(a)
    assert a.journal.get(3).state == J.FAILED
    posts = http.count("POST", "/api/creation$")
    a.api_retry({"rows": [3], "mode": "recheck"})        # free: same job asked again
    wait_idle(a)
    assert a.journal.get(3).state == J.FAILED and http.count("POST", "/api/creation$") == posts
    # send again while another row is running
    api.ready_after = 10 ** 9
    a.journal.reopen(2)
    a.api_resume({})
    end = time.time() + 5
    while time.time() < end and a.journal.get(2).state != J.RUNNING:
        time.sleep(0.01)
    res = a.api_retry({"rows": [3]})
    assert res["rows"] == [3]
    api.ready_after = 0
    wait_idle(a)
    assert a.journal.get(2).state == J.DONE
    assert len(a.journal.get(3).history) == 1


def test_uncertain_needs_confirmation(app, tmp_path):
    a, http, api = app
    t = upload(a, "prompt\na fox\n")
    a.api_start(form(t, tmp_path / "o", style="lowquality"))
    wait_idle(a)
    a.journal.update(2, state=J.UNCERTAIN)
    with pytest.raises(ValueError, match="confirm"):
        a.api_retry({"rows": [2]})
    a.api_retry({"rows": [2], "confirm_pay_again": True})
    wait_idle(a)
    assert a.journal.get(2).state == J.DONE


def test_key_check_and_forget(app, tmp_path, monkeypatch):
    a, http, api = app
    from clipcloud_batch import settings
    with pytest.raises(ValueError):
        a.api_key({"route": "direct", "key": ""})
    assert a.api_account({"route": "direct"})["ok"]
    http.handlers.insert(0, ("GET", __import__("re").compile(r"/mybalance$"),
                             lambda *x: __import__("fakes").jr(401, {"message": "Invalid API Key"})))
    with pytest.raises(ValueError, match="not accepted"):
        a.api_key({"route": "direct", "key": "clip-bad"})
    assert a.keys["direct"] == "clip-x"                  # the old key is kept
    http.handlers.pop(0)
    a.api_key({"route": "direct", "key": "clip-new", "remember": True})
    assert settings.saved_keys()["direct"] == "clip-new"
    if os.name != "nt":
        assert oct(os.stat(settings.KEYS_FILE).st_mode & 0o777) == "0o600"
    a.api_forget_key({"route": "direct"})
    assert "direct" not in settings.saved_keys()


def test_open_refuses_paths_outside_the_batch(app, tmp_path):
    a, http, api = app
    t = upload(a, "prompt\na fox\n")
    a.api_start(form(t, tmp_path / "o", style="lowquality"))
    wait_idle(a)
    with pytest.raises(ValueError, match="Not a file"):
        a.api_open({"what": "file", "path": "../../etc/passwd"})
    a.api_open({"what": "results"})
    a.api_open({"what": "file", "path": a.journal.get(2).files[0]})


def test_bad_uploads(app):
    a, http, api = app
    with pytest.raises(ValueError, match="empty"):
        a.api_table({"filename": "p.csv", "data": ""})
    with pytest.raises(ValueError, match="No rows"):
        upload(a, "\n\n,,\n")
    with pytest.raises(ValueError, match="Paste"):
        a.api_table({"text": "   "})


def test_http_server_needs_token(app, tmp_path):
    a, http, api = app
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), gui.make_handler(a, "tok"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert '<meta name="token" content="tok">' in page
        assert urllib.request.urlopen(base + "/example.csv").read().decode("utf-8-sig").startswith("prompt,")

        def post(path, body=b"{}", **h):
            req = urllib.request.Request(base + path, data=body, method="POST",
                                         headers={"Content-Type": "application/json", **h})
            return urllib.request.urlopen(req)

        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/state")
        assert e.value.code == 403
        assert json.loads(post("/api/state", **{"X-Token": "tok"}).read())["routes"][0]["name"] == "direct"
        with pytest.raises(urllib.error.HTTPError):
            post("/api/state", **{"X-Token": "tok", "Host": "evil.example"})
        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/table", b"[1, 2]", **{"X-Token": "tok"})
        assert e.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/files/../x.png?t=tok")
        assert e.value.code in (403, 404)
    finally:
        srv.shutdown()


def test_header_choice_and_note(app, tmp_path):
    a, http, api = app
    t = upload(a, "a cat on a sofa, watercolor\na dog in a park, oil painting\n")
    assert t["rows"] == 2 and not t["has_header"] and "No header row" in t["note"]
    assert t["preview"][0] == ["a cat on a sofa, watercolor"]          # whole lines, nothing cut
    t2 = a.api_table({"again": True, "header": "no"})
    assert t2["headers"] == ["column 1", "column 2"]
    t3 = a.api_table({"again": True, "header": "yes"})
    assert t3["headers"] == ["a cat on a sofa", "watercolor"] and t3["rows"] == 1


def test_apify_token_works_in_the_window(monkeypatch, tmp_path):
    from clipcloud_batch.routes import ApifyRoute
    http = FakeHttp()
    http.on("GET", r"clipcloud", lambda *a: __import__("fakes").jr(401, {"message": "Missing Authorization Header"}))
    http.on("GET", r"/v2/users/me$", lambda *a: __import__("fakes").jr(200, {"data": {}}))
    monkeypatch.setattr(gui, "make_route", lambda name, key, soft_id=None: ApifyRoute(key, http=http))
    a = gui.App()
    info = a.api_key({"route": "apify", "key": "apify_api_test"})
    assert info["ok"] and info["styles"] >= 35
    t = a.api_table({"text": "a fox\n"})
    pv = a.api_preview({"route": "apify", "mapping": t["mapping"], "style": "watercolor"})
    assert pv["rows"][0]["style"] == "aquarelle"
