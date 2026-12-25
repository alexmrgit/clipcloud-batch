"""Fixes from the review of 2026-12-04 (reports/review/clipcloud-batch.md)."""
import csv
import http.client
import os
import re
import urllib.request

import pytest

from clipcloud_batch import cli
from clipcloud_batch import journal as J
from clipcloud_batch.http import Http, MaybeSent
from clipcloud_batch.journal import Journal
from clipcloud_batch.output import safe_name, slug
from clipcloud_batch.routes import ApifyRoute, AuthError, Busy, DirectRoute, KNOWN_STYLES
from clipcloud_batch.runner import Runner, Settings
from clipcloud_batch.table import Job

from fakes import FakeClipCloud, FakeHttp, jr

BASE = "https://clipcloud.test"

# the live pricing of the Apify actor (GET /v2/acts/cliplabs~clipcloud-image-generator), trimmed
APIFY_ACT = {"data": {"pricingInfos": [{"pricingModel": "PAY_PER_EVENT", "pricingPerEvent": {"actorChargeEvents": {
    "apify-actor-start": {"eventPriceUsd": 0.00005}, "image-draft": {"eventPriceUsd": 0.002},
    "image-basic": {"eventPriceUsd": 0.005}, "image-hd": {"eventPriceUsd": 0.01},
    "image-fullhd": {"eventPriceUsd": 0.016}, "image-4k": {"eventPriceUsd": 0.025}}}}]}}


# B1 -------------------------------------------------------------------------------------
def test_apify_styles_need_no_clipcloud_key():
    http = FakeHttp()
    http.on("GET", r"clipcloud", lambda *a: jr(401, {"message": "Missing Authorization Header"}))
    http.on("GET", r"/v2/users/me$", lambda *a: jr(200, {"data": {"username": "x"}}))
    r = ApifyRoute("apify_api_x", http=http)
    names = [s["name"] for s in r.styles()]
    assert "HD-HQ" in names and len(names) == len(KNOWN_STYLES)
    r.check()
    assert not any("clipcloud" in c[1] for c in http.calls)
    bad = FakeHttp()
    bad.on("GET", r"/v2/users/me$", lambda *a: jr(401, {"error": {"message": "User was not found"}}))
    with pytest.raises(AuthError, match="Apify token"):
        ApifyRoute("apify_api_bad", http=bad).check()


# I1 -------------------------------------------------------------------------------------
def test_apify_price_per_style_tier():
    http = FakeHttp()
    http.on("GET", r"/v2/acts/", lambda *a: jr(200, APIFY_ACT))
    r = ApifyRoute("t", http=http)
    assert r.price_usd("lowquality") == 0.002
    assert r.price_usd("illustration") == 0.005
    assert r.price_usd("HD-HQ") == 0.01
    assert r.price_usd("FullHD-HQ-v") == 0.016
    assert r.price_usd("HQ-4K-h") == 0.025
    assert r.per_job_usd() == 0.00005
    assert len([c for c in http.calls if "/v2/acts/" in c[1]]) == 1      # read once


# I2 -------------------------------------------------------------------------------------
@pytest.fixture
def fake(monkeypatch):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    monkeypatch.setattr(cli, "make_route", lambda name, key, soft_id=None: DirectRoute(key, BASE, soft_id, http))
    monkeypatch.setenv("CLIPCLOUD_API_KEY", "clip-test")
    return http, api


def test_retry_sends_only_the_chosen_rows(tmp_path, fake, capsys):
    http, api = fake
    src = tmp_path / "p.txt"
    src.write_text("a\nblood moon\nc\nd\ne\n", "utf-8")
    api.balance, api.free = 0, 3
    assert cli.main(["run", str(src), "-o", str(tmp_path / "o"), "--free-only", "--yes", "--style", "lowquality",
                     "--poll-interval", "0"]) == 0
    j = Journal(tmp_path / "o")
    assert j.counts() == {J.DONE: 2, J.CENSORED: 1, J.PENDING: 2}
    j.close()
    posts = http.count("POST", "/api/creation$")
    api.balance = 100
    assert cli.main(["retry", str(tmp_path / "o"), "--rows", "2", "--prompt", "a red moon", "--yes",
                     "--poll-interval", "0"]) == 0
    assert http.count("POST", "/api/creation$") == posts + 1          # one row, not three
    assert "2 other rows are still waiting" in capsys.readouterr().out
    j = Journal(tmp_path / "o")
    assert j.counts() == {J.DONE: 3, J.PENDING: 2}


# I6 -------------------------------------------------------------------------------------
def test_429_on_post_waits_and_pauses_everyone(tmp_path):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    state = {"n": 0}
    orig = api.post

    def throttled(m, u, h, b):
        if b.get("check_cost"):
            return orig(m, u, h, b)
        state["n"] += 1
        if state["n"] == 1:
            return jr(429, {"message": "Too many requests"}, {"Retry-After": "5"})
        return orig(m, u, h, b)

    http.handlers.insert(0, ("POST", re.compile(r"/api/creation$"), throttled))
    route = DirectRoute("clip-k", BASE, http=http)
    with pytest.raises(Busy):
        route.submit("a", "lowquality")                                 # the first answer is 429
    state["n"] = 0
    j = Journal(tmp_path)
    j.sync([Job(2, "a", "lowquality"), Job(3, "b", "lowquality")])
    slept = []
    Runner(j, route, Settings(out_dir=tmp_path, poll_interval=0), sleep=slept.append).run()
    assert j.counts() == {J.DONE: 2} and state["n"] == 3
    assert any(x >= 5 for x in slept)                                  # waited, never "uncertain"


# I7 -------------------------------------------------------------------------------------
def test_errors_on_get_are_not_called_gone_too_soon_and_are_rechecked(tmp_path):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    route = DirectRoute("clip-k", BASE, http=http)
    j = Journal(tmp_path)
    j.sync([Job(2, "a fox", "lowquality")])
    j.update(2, state=J.RUNNING, remote_id="x1", route="direct")
    api.jobs["x1"] = {"body": {"prompt": "a fox", "count": 1}, "checks": 0}
    api.gone.add("x1")
    answers = []
    for _ in range(4):
        answers.append(route.poll("x1", {}).state)
    assert answers == ["running"] * 4                                  # 4 errors: still waiting
    Runner(j, route, Settings(out_dir=tmp_path, poll_interval=0)).run()
    r = j.get(2)
    assert r.state == J.LOST and "may still finish" in r.error
    api.gone.clear()
    Runner(j, route, Settings(out_dir=tmp_path, poll_interval=0)).run()  # next run checks it once, free
    assert j.get(2).state == J.DONE
    assert http.count("POST", "/api/creation$") == 0


# Minor 1 --------------------------------------------------------------------------------
def test_key_revoked_while_waiting_stops_the_batch(tmp_path):
    http = FakeHttp()
    FakeClipCloud(http, BASE)
    http.handlers.insert(0, ("GET", re.compile(r"/api/creation/"), lambda *a: jr(401, {"message": "Invalid API Key"})))
    route = DirectRoute("clip-k", BASE, http=http)
    j = Journal(tmp_path)
    j.sync([Job(2, "a", "lowquality"), Job(3, "b", "lowquality")])
    s = Runner(j, route, Settings(out_dir=tmp_path, poll_interval=0, post_concurrency=1, max_running=1)).run()
    assert s.stop_kind == "key"
    assert J.RUNNING in j.counts()            # the job ids are kept


# Minor 2 --------------------------------------------------------------------------------
def test_broken_http_answer_is_maybe_sent(monkeypatch):
    def boom(*a, **k):
        raise http.client.IncompleteRead(b"x")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(MaybeSent):
        Http().request("GET", "https://example.invalid/")


# Minor 3 --------------------------------------------------------------------------------
def test_apify_timing_out_is_still_running():
    http = FakeHttp()
    http.on("GET", r"/v2/actor-runs/r1", lambda *a: jr(200, {"data": {"status": "TIMING-OUT"}}))
    assert ApifyRoute("t", http=http).poll("r1", {}).state == "running"


# Minor 4 --------------------------------------------------------------------------------
def test_wrong_key_stops_before_the_plan(tmp_path, fake, capsys):
    http, api = fake
    http.handlers.insert(0, ("GET", re.compile(r"/api/styles$"), lambda *a: jr(401, {"message": "Invalid API Key"})))
    (tmp_path / "p.txt").write_text("a\n")
    assert cli.main(["run", str(tmp_path / "p.txt"), "--yes"]) == 2
    out = capsys.readouterr().out
    assert "not accepted" in out and "Send" not in out
    assert http.count("POST", "/api/creation$") == 0


# Minor 5 --------------------------------------------------------------------------------
def test_damaged_journal_message(tmp_path, capsys):
    (tmp_path / J.JOURNAL_NAME).write_bytes(b"this is not a database" * 100)
    assert cli.main(["status", str(tmp_path)]) == 2
    assert "damaged" in capsys.readouterr().out


# Minor 6 --------------------------------------------------------------------------------
def test_folder_lock_is_released_after_a_run(tmp_path):
    http = FakeHttp()
    FakeClipCloud(http, BASE)
    j = Journal(tmp_path)
    j.sync([Job(2, "a", "lowquality")])
    Runner(j, DirectRoute("clip-k", BASE, http=http), Settings(out_dir=tmp_path, poll_interval=0)).run()
    other = Journal(tmp_path)
    other.lock_for_run()                       # no "another clipcloud-batch is working"
    other.close()


# Minor 8 --------------------------------------------------------------------------------
def test_censored_csv_keeps_typed_prompts(tmp_path, fake):
    src = tmp_path / "p.txt"
    src.write_text("blood one\nblood two\n", "utf-8")
    out = tmp_path / "o"
    cli.main(["run", str(src), "-o", str(out), "--yes", "--style", "lowquality", "--poll-interval", "0"])
    assert cli.main(["censored", str(out)]) == 0
    rows = list(csv.DictReader(open(out / "censored.csv", encoding="utf-8-sig")))
    rows[0]["new_prompt"] = "one, rewritten"
    with open(out / "censored.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    assert cli.main(["censored", str(out)]) == 0
    again = list(csv.DictReader(open(out / "censored.csv", encoding="utf-8-sig")))
    assert again[0]["new_prompt"] == "one, rewritten"


# Minor 9 --------------------------------------------------------------------------------
def test_planned_names_are_reused_after_a_crash(tmp_path):
    http = FakeHttp()
    FakeClipCloud(http, BASE)
    route = DirectRoute("clip-k", BASE, http=http)
    j = Journal(tmp_path)
    j.sync([Job(2, "a fox", "lowquality")])
    sub = route.submit("a fox", "lowquality")
    # the program saved the file, then died before writing "done"
    (tmp_path / "0002-a-fox.webp").write_bytes(b"partial")
    j.update(2, state=J.RUNNING, remote_id=sub.remote_id, route="direct", extra={"planned": ["0002-a-fox.webp"]})
    Runner(j, route, Settings(out_dir=tmp_path, poll_interval=0)).run()
    assert j.get(2).files == ["0002-a-fox.webp"]
    assert not list(tmp_path.glob("*-r2*"))


# Minor 11, 12 ---------------------------------------------------------------------------
def test_windows_names_and_russian_slugs():
    assert safe_name("CON") == "CON_" and safe_name("nul.png") == "nul_"
    assert len(safe_name("/".join(["x" * 70] * 6))) <= 150
    assert slug("Йод и ёлка") == "йод-и-ёлка"
    assert slug("Café crème") == "cafe-creme"


# Minor 15 -------------------------------------------------------------------------------
def test_recent_batches_with_odd_folder_names(tmp_path, monkeypatch):
    from clipcloud_batch import settings
    monkeypatch.setattr(settings, "RECENT_FILE", tmp_path / "recent.json")
    folder = tmp_path / ("50% #1 draft" if os.name == "nt" else "50% #1 ?draft")     # Windows forbids "?"
    j = Journal(folder)
    j.sync([Job(2, "a", "lowquality")])
    j.close()
    settings.add_recent(folder)
    assert [x["total"] for x in settings.list_recent()] == [1]


def test_apify_prices_asked_in_parallel():
    import threading as th
    from clipcloud_batch.settings import prices_for
    http = FakeHttp()
    gate = th.Event()

    def slow(*a):
        gate.wait(0.2)
        return jr(200, APIFY_ACT)

    http.on("GET", r"/v2/acts/", slow)
    prices = prices_for(ApifyRoute("t", http=http), {"lowquality", "HD-HQ", "HQ-4K-h"})
    assert prices == {"lowquality": 0.002, "HD-HQ": 0.01, "HQ-4K-h": 0.025}


# Review 2, N1 ---------------------------------------------------------------------------
def test_quick_error_answers_are_not_hammered(tmp_path):
    from clipcloud_batch.routes import ApiMarketRoute
    http = FakeHttp()
    http.on("GET", r"/api/creation/", lambda *a: jr(503, {"message": "busy"}))
    route = ApiMarketRoute("mk", "https://m", http=http)
    j = Journal(tmp_path)
    j.sync([Job(2, "a", "lowquality")])
    j.update(2, state=J.RUNNING, remote_id="m1", route="apimarket")
    waits = []
    holder = {}

    def sleep(sec):
        waits.append(sec)
        if len(waits) >= 7:
            holder["r"].stop()

    r = Runner(j, route, Settings(out_dir=tmp_path), sleep=sleep)   # the route's own (zero) interval
    holder["r"] = r
    r.run()
    gets = len([c for c in http.calls if c[0] == "GET"])
    assert gets <= 8                                   # one check per pause, not thousands
    assert waits[:6] == [5, 10, 20, 40, 60, 60]
    http2 = FakeHttp()
    http2.on("GET", r"/api/creation/", lambda *a: jr(429, {}, {"Retry-After": "30"}))
    p = ApiMarketRoute("mk", "https://m", http=http2).poll("m1", {})
    assert p.state == "running" and p.retry_after == 30


# Review 2, N2 ---------------------------------------------------------------------------
def _act(events, started="2026-12-01T00:00:00Z", future=None):
    infos = [{"startedAt": started, "pricingPerEvent": {"actorChargeEvents":
                                                        {k: {"eventPriceUsd": v} for k, v in events.items()}}}]
    if future:
        infos.append({"startedAt": "2999-01-01T00:00:00Z", "pricingPerEvent": {"actorChargeEvents":
                     {k: {"eventPriceUsd": v} for k, v in future.items()}}})
    return {"data": {"pricingInfos": infos}}


def _route(act):
    http = FakeHttp()
    http.on("GET", r"/v2/acts/", lambda *a: jr(200, act))
    return ApifyRoute("t", http=http)


def test_apify_new_pricing_shape():
    new = {"image-draft-start": 0.0005, "image-draft": 0.0015, "image-hd-start": 0.002, "image-hd": 0.008,
           "image-hd-plus-start": 0.003, "image-hd-plus": 0.009, "image-4k-start": 0.01, "image-4k": 0.015}
    r = _route(_act(new))
    assert r.price_usd("lowquality") == 0.002
    assert r.price_usd("HQ-4K-h") == 0.025                  # start + finish
    assert r.price_usd("pixel-art") == 0.012                # hd-plus
    assert r.per_job_usd() == 0.0                           # no start fee, never a tier's "-start"


def test_apify_old_pricing_and_future_entries():
    old = {"apify-actor-start": 0.00005, "image-draft": 0.002, "image-hd": 0.01, "image-4k": 0.025}
    r = _route(_act(old, future={"image-hd": 99.0}))       # a planned change is ignored until it starts
    assert r.price_usd("HD-HQ") == 0.01
    assert r.price_usd("photorealistic-1") == 0.01          # hd-plus falls back to hd
    assert r.per_job_usd() == 0.00005


# Review 2, minors -----------------------------------------------------------------------
def test_semicolon_file_without_header_keeps_commas(tmp_path):
    from clipcloud_batch.table import guess_mapping, read_table
    f = tmp_path / "p.csv"
    f.write_text("a cat on a sofa, watercolor;anime\na dog in a park, oil painting;HD-HQ\n", "utf-8")
    t = read_table(f)
    assert t.rows[0] == ["a cat on a sofa, watercolor", "anime"] and "column 1" in t.note


def test_refused_proxy_tunnel_is_not_sent(monkeypatch):
    import urllib.error
    from clipcloud_batch.http import NotSent

    def boom(*a, **k):
        raise urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden"))

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(NotSent):
        Http().request("POST", "https://example.invalid/", json_body={})


def test_offline_stops_before_asking_to_send(tmp_path, fake, capsys):
    http, api = fake
    from clipcloud_batch.http import NotSent

    def down(*a):
        raise NotSent("no route to host")

    http.handlers.insert(0, ("GET", re.compile(r"/api/styles$"), down))
    (tmp_path / "p.txt").write_text("a\n")
    assert cli.main(["run", str(tmp_path / "p.txt"), "--yes"]) == 2
    out = capsys.readouterr().out
    assert "Cannot reach" in out and http.count("POST", "/api/creation$") == 0


def test_apify_tiered_prices_fall_back_to_the_free_tier():
    act = {"data": {"pricingInfos": [{"startedAt": "2026-12-01T00:00:00Z", "pricingPerEvent": {"actorChargeEvents": {
        "image-hd": {"eventTieredPricingUsd": {"FREE": {"tieredEventPriceUsd": 0.01},
                                               "GOLD": {"tieredEventPriceUsd": 0.008}}},
        "apify-actor-start": {"eventTieredPricingUsd": {"FREE": {"tieredEventPriceUsd": 0.00005}}}}}}]}}
    r = _route(act)
    assert r.price_usd("HD-HQ") == 0.01 and r.per_job_usd() == 0.00005
