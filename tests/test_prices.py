"""Prices under load and the spending limit: a price that cannot be read must never count as $0."""
import re
import threading
import time

import pytest

from clipcloud_batch import cli, gui, routes, settings
from clipcloud_batch import journal as J
from clipcloud_batch.http import MaybeSent
from clipcloud_batch.journal import Journal
from clipcloud_batch.planner import UnknownPrice, make_plan, take_budget
from clipcloud_batch.routes import ApifyRoute, ApiMarketRoute, AuthError, DirectRoute
from clipcloud_batch.settings import prices_for

from fakes import FakeHttp, jr
from test_cli import fake, run  # noqa: F401  (fixture)
from test_gui import app, form, upload, wait_idle  # noqa: F401  (fixture)

BASE = "https://clipcloud.test"
UNKNOWN = {"success": False, "message": "Unknown error, try contacting administrator if it persists."}
STYLES = {f"s{i}" for i in range(35)}


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr(settings, "PRICE_PAUSES", (0.001, 0.001))


class PriceServer:
    """Answers price checks. Refuses with HTTP 400 when more than `limit` come at the same time."""

    def __init__(self, http, limit=99, refuse=None, delay=0.003):
        self.limit, self.refuse, self.delay = limit, refuse or (lambda style, n: False), delay
        self.now = self.most = 0
        self.asked = {}
        self.lock = threading.Lock()
        http.handlers.insert(0, ("POST", re.compile(r"/api/creation$"), self.post))
        self.next = [h for h in http.handlers[1:] if h[0] == "POST"]

    def post(self, method, url, headers, body):
        if not body.get("check_cost"):
            return self.next[0][2](method, url, headers, body)
        style = body["styleName"]
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
            busy = self.now > self.limit
            n = self.asked[style] = self.asked.get(style, 0) + 1
        time.sleep(self.delay)
        with self.lock:
            self.now -= 1
        return jr(400, UNKNOWN) if busy or self.refuse(style, n) else jr(200, {"success": True, "cost": 2})


def direct(**kw):
    http = FakeHttp()
    server = PriceServer(http, **kw)
    return DirectRoute("clip-x", BASE, http=http), server


def test_a_full_list_stays_under_the_limit_of_the_server():
    route, server = direct(limit=5)
    assert prices_for(route, STYLES) == {s: 0.005 for s in STYLES}
    assert server.most <= routes.PRICE_CHECKS and set(server.asked.values()) == {1}


def test_several_lists_at_once_share_the_limit():
    route, server = direct(limit=5)
    got = []
    threads = [threading.Thread(target=lambda: got.append(prices_for(route, STYLES))) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert len(got) == 4 and all(None not in p.values() and len(p) == 35 for p in got)
    assert server.most <= routes.PRICE_CHECKS


def test_refused_checks_are_asked_again():
    route, server = direct(refuse=lambda style, n: style in ("s1", "s2") and n < 3)
    assert None not in prices_for(route, STYLES).values()
    assert server.asked["s1"] == server.asked["s2"] == 3 and server.asked["s3"] == 1


def test_gives_up_after_three_tries():
    route, server = direct(refuse=lambda style, n: style == "s1")
    prices = prices_for(route, {"s1", "s2"})
    assert prices == {"s1": None, "s2": 0.005} and server.asked["s1"] == 3


def test_no_second_try_where_it_cannot_help():
    http = FakeHttp()
    route = DirectRoute("clip-x", BASE, http=http)
    http.on("POST", "/api/creation$", lambda *a: jr(400, {"message": "Style name 's1' is invalid"}))
    assert prices_for(route, {"s1"}) == {"s1": None} and len(http.calls) == 1

    def down(*a):
        raise MaybeSent("timed out")
    http.handlers = [("POST", re.compile("/api/creation$"), down)]
    assert prices_for(route, {"s1"}) == {"s1": None} and len(http.calls) == 2
    http.handlers = [("POST", re.compile("/api/creation$"), lambda *a: jr(401, {"message": "bad key"}))]
    with pytest.raises(AuthError):
        prices_for(route, {"s1", "s2"})
    assert prices_for(route, set()) == {}


def test_apimarket_list_is_read_once():
    http = FakeHttp()

    def slow(*a):
        time.sleep(0.02)
        return jr(200, {"styles": [{"name": s, "usd_per_image": 0.01} for s in STYLES]})
    http.on("GET", "/api/styles$", slow)
    assert prices_for(ApiMarketRoute("k", http=http), STYLES) == {s: 0.01 for s in STYLES}
    assert len(http.calls) == 1


def test_apify_prices_are_asked_again_after_a_failed_read(monkeypatch):
    http = FakeHttp()
    act = {"data": {"pricingInfos": [{"pricingPerEvent": {"actorChargeEvents": {
        "image-hd": {"eventPriceUsd": 0.01}}}}]}}
    answers = [jr(502, {}), jr(200, act)]
    http.on("GET", "/v2/acts/", lambda *a: answers.pop(0))
    route = ApifyRoute("t", http=http)
    assert prices_for(route, {"HD-HQ", "anime", "lowquality"})["HD-HQ"] is None and len(http.calls) == 1
    monkeypatch.setattr(routes, "EVENTS_RETRY", -1)     # the Windows clock may not move between two calls
    assert prices_for(route, {"HD-HQ"}) == {"HD-HQ": 0.01}
    route.per_job_usd()
    assert len(http.calls) == 2


def test_budget_never_counts_an_unknown_price_as_free():
    prices = {"a": 0.01, "odd": None}
    with pytest.raises(UnknownPrice, match="odd"):
        take_budget([(2, "a", 1), (3, "odd", 1)], prices, 1)
    with pytest.raises(UnknownPrice):
        take_budget([(2, "missing", 1)], prices, 1)
    # the limit is reached before the unknown row: its price does not matter
    assert take_budget([(2, "a", 1), (3, "a", 1), (4, "odd", 1)], prices, 0.01) == [2]
    assert take_budget([(2, "a", 1), (3, "odd", 1)], prices, 0.01) == [2]
    assert take_budget([(2, "odd", 1)], prices, 0) == []
    assert take_budget([(2, "free", 1)], {"free": 0.0}, 0) == [2]


def test_plan_with_unknown_prices_says_nothing_false_about_the_balance():
    jobs = [("a", 1)] + [("odd", 1)] * 30
    p = make_plan(jobs, {"a": 0.01, "odd": None}, balance_usd=100.0, free_left=25)
    assert (p.left_images, p.free_today, p.paid_images) == (0, 0, 0)
    text = "\n".join(p.lines())
    assert "not known if the balance covers" in text and "covers everything ($" not in text and "free " in text
    # without a paid balance the free images do not depend on the prices
    p = make_plan(jobs, {"a": 0.01, "odd": None}, balance_usd=0, free_left=25)
    assert p.free_today == 25 and p.left_images == 6 and p.left_usd is None
    assert "top up, or send" in p.lines()[-1]


def test_cli_limit_with_an_unknown_price_sends_nothing(tmp_path, fake, capsys):  # noqa: F811
    http, api = fake
    PriceServer(http, refuse=lambda style, n: style == "lowquality")
    src, out = tmp_path / "p.csv", tmp_path / "out"
    src.write_text("prompt,style\na fox,HD-HQ\na cat,lowquality\n", "utf-8")
    args = ["run", str(src), "-o", str(out), "--yes", "--poll-interval", "0"]
    assert run(*args, "--max-usd", "1") == 2
    assert "price of lowquality could not be read" in capsys.readouterr().out
    assert http.count("POST", "/api/creation$") == 0
    j = Journal(out)
    assert j.counts() == {J.PENDING: 2}
    j.close()
    # a limit that ends before the unknown row still works, and so does a run without a limit
    assert run(*args, "--max-usd", "0.005") == 0
    assert http.count("POST", "/api/creation$") == 1
    assert run(*args) == 0
    assert http.count("POST", "/api/creation$") == 2


def test_window_limit_with_an_unknown_price(app, tmp_path):  # noqa: F811
    a, http, api = app
    bad = {"on": True}
    PriceServer(http, refuse=lambda style, n: bad["on"] and style == "lowquality")
    t = upload(a, "prompt,style\na fox,HD-HQ\na cat,lowquality\n")
    f = form(t, tmp_path / "o")
    d = a.api_prices({})
    assert d["all"] is False and set(d["prices"]) == {"HD-HQ"}
    plan = a.api_plan(f)
    assert plan["send_usd"] is None and plan["send_usd_text"] == "" and plan["summary"]["left_usd_text"] == ""
    for call in (a.api_plan, a.api_start):
        with pytest.raises(UnknownPrice):
            call({**f, "max_usd": 1})
    assert http.count("POST", "/api/creation$") == 0 and not a.running()
    bad["on"] = False
    assert a.api_prices({})["all"] is True
    assert a.api_plan({**f, "max_usd": 1})["send_rows"] == 2
    a.api_start({**f, "max_usd": 1})
    wait_idle(a)
    assert a.journal.counts() == {J.DONE: 2}


def test_window_marks_the_error_that_can_be_tried_again(app, tmp_path):  # noqa: F811
    import json
    import urllib.error
    import urllib.request
    a, http, api = app
    PriceServer(http, refuse=lambda style, n: True)
    t = upload(a, "prompt\na fox\n")
    httpd = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.make_handler(a, "tok"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        def post(body):
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/api/plan", json.dumps(body).encode(),
                                         {"X-Token": "tok", "Content-Type": "application/json"})
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            return e.value.code, json.loads(e.value.read())
        code, data = post({**form(t, tmp_path / "o"), "max_usd": 1})
        assert code == 400 and data["again"] is True and "HD-HQ" in data["error"]
        code, data = post({**form(t, tmp_path / "o"), "max_usd": -1})
        assert code == 400 and "again" not in data
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_styles_command_shows_every_price(fake, capsys):  # noqa: F811
    http, api = fake
    PriceServer(http, refuse=lambda style, n: n == 1)
    assert cli.main(["styles"]) == 0
    assert "unknown" not in capsys.readouterr().out
