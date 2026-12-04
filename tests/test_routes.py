import pytest

from clipcloud_batch.http import MaybeSent, NotSent, Response
from clipcloud_batch.routes import (ApifyRoute, ApiMarketRoute, Busy, DirectRoute, Rejected, RouteError,
                                    Uncertain, make_route)

from fakes import FakeHttp, jr


# --- direct ------------------------------------------------------------------------------

def test_direct_submit_sends_soft_id_and_negative():
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda m, u, h, b: jr(200, {"success": True, "creation_id": "c1"}))
    r = DirectRoute("clip-k", "https://x", soft_id=1234, http=http)
    assert r.submit("a cat", "HD-HQ", 2, "text").remote_id == "c1"
    m, url, headers, body = http.calls[0]
    assert headers["Authorization"] == "Bearer clip-k"
    assert body == {"prompt": "a cat", "styleName": "HD-HQ", "count": 2, "negative_prompt": "text",
                    "soft_id": 1234}


def test_direct_submit_without_soft_id():
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda m, u, h, b: jr(200, {"success": True, "creation_id": "c1"}))
    DirectRoute("clip-k", "https://x", soft_id=None, http=http).submit("a", "HD-HQ")
    assert "soft_id" not in http.calls[0][3]


@pytest.mark.parametrize("exc,expected", [(NotSent("refused"), Busy), (MaybeSent("timeout"), Uncertain)])
def test_direct_submit_network_errors(exc, expected):
    http = FakeHttp()

    def boom(*a):
        raise exc

    http.on("POST", r"/api/creation$", boom)
    with pytest.raises(expected):
        DirectRoute("clip-k", "https://x", http=http).submit("a", "HD-HQ")


@pytest.mark.parametrize("status,body,expected,balance", [
    (400, {"success": False, "message": "Not enough free generations left"}, Rejected, True),
    (400, {"success": False, "message": "Style name 'x' is invalid"}, Rejected, False),
    (401, {"success": False, "message": "Invalid API Key"}, Rejected, False),
    (500, {"success": False, "message": "boom"}, Uncertain, False),
    (502, {}, Uncertain, False),
])
def test_direct_submit_http_errors(status, body, expected, balance):
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda *a: jr(status, body))
    with pytest.raises(expected) as e:
        DirectRoute("clip-k", "https://x", http=http).submit("a", "HD-HQ")
    if expected is Rejected:
        assert e.value.out_of_balance is balance


def test_direct_poll_states():
    http = FakeHttp()
    answers = iter([
        jr(200, {"success": True, "status": "in_progress"}),
        jr(503, {}),
        jr(200, {"success": True, "results": ["https://i/1.webp"], "cost": 1.9, "censored": 1}),
        jr(200, {"success": False, "message": "Error! All images was censored.", "censored": 2}),
        jr(200, {"success": True, "results": ["u"], "free_cost": 1}),
    ])
    http.on("GET", r"/api/creation/", lambda *a: next(answers))
    r = DirectRoute("clip-k", "https://x", http=http)
    assert r.poll("id", {}).state == "running"
    assert r.poll("id", {}).state == "running"
    p = r.poll("id", {})
    assert (p.state, p.urls, p.censored) == ("done", ["https://i/1.webp"], 1)
    assert p.cost_usd == pytest.approx(1.9 * 0.0025)
    p = r.poll("id", {})
    assert (p.state, p.censored) == ("censored", 2)
    p = r.poll("id", {})
    assert p.free_images == 1 and p.cost_usd is None


def test_direct_price_and_balance():
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda m, u, h, b: jr(200, {"success": True, "cost": 1.9}))
    http.on("GET", r"/mybalance$", lambda *a: jr(200, {"success": True, "balance": 400, "free_balance": 7}))
    r = DirectRoute("clip-k", "https://x", http=http)
    assert r.price_usd("HD-HQ") == pytest.approx(0.00475)
    r.price_usd("HD-HQ")
    assert len([c for c in http.calls if c[0] == "POST"]) == 1     # cached
    assert http.calls[0][3]["check_cost"] is True
    assert r.balance() == {"usd": 1.0, "free_left": 7}


# --- api.market --------------------------------------------------------------------------

def test_apimarket_flow():
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda *a: jr(200, {"success": True, "creation_id": "m1", "usd": 0.008}))
    states = iter([
        jr(200, {"success": True, "creation_id": "m1", "status": "in_progress"}),
        jr(200, {"success": True, "status": "succeeded", "results": ["https://i/a.webp"], "censored": 0,
                 "usd": 0.008}),
    ])
    http.on("GET", r"/api/creation/m1\?wait=110$", lambda *a: next(states))
    r = ApiMarketRoute("mk", "https://prod.api.market/api/v1/cliplabs/clipcloud", http=http)
    sub = r.submit("a", "HD-HQ", 1, "blurry")
    assert sub.remote_id == "m1"
    m, url, headers, body = http.calls[0]
    assert headers == {"x-api-market-key": "mk"}
    assert body == {"prompt": "a", "styleName": "HD-HQ", "count": 1, "negative_prompt": "blurry"}
    assert "soft_id" not in body and "check_cost" not in body
    assert r.poll("m1", {}).state == "running"
    p = r.poll("m1", {})
    assert p.state == "done" and p.cost_usd == 0.008
    assert r.poll_interval == 0


def test_apimarket_busy_and_failures():
    http = FakeHttp()
    http.on("POST", r"/api/creation$", lambda *a: jr(503, {"success": False, "message": "busy"},
                                                     {"Retry-After": "60"}))
    r = ApiMarketRoute("mk", "https://m", http=http)
    with pytest.raises(Busy) as e:
        r.submit("a", "HD-HQ")
    assert e.value.retry_after == 60
    http2 = FakeHttp()
    http2.on("POST", r"/api/creation$", lambda *a: jr(503, {"success": False}))   # no Retry-After: still busy
    with pytest.raises(Busy):
        ApiMarketRoute("mk", "https://m", http=http2).submit("a", "HD-HQ")
    http4 = FakeHttp()
    http4.on("POST", r"/api/creation$", lambda *a: jr(504, {}))                    # gateway timeout: unknown
    with pytest.raises(Uncertain):
        ApiMarketRoute("mk", "https://m", http=http4).submit("a", "HD-HQ")
    http3 = FakeHttp()
    http3.on("POST", r"/api/creation$", lambda *a: jr(400, {"message": "Missing x-api-market-key header"}))
    with pytest.raises(Rejected) as e:
        ApiMarketRoute("mk", "https://m", http=http3).submit("a", "HD-HQ")
    assert e.value.bad_key and "api.market key" in str(e.value)


def test_apimarket_censored_and_prices():
    http = FakeHttp()
    http.on("GET", r"/api/creation/", lambda *a: jr(200, {"success": False, "status": "failed", "censored": 1,
                                                          "message": "All images were blocked", "usd": 0}))
    http.on("GET", r"/api/styles$", lambda *a: jr(200, {"success": True, "styles": [
        {"name": "HD-HQ", "usd_per_image": 0.008}, {"name": "lowquality", "usd_per_image": 0.001}]}))
    r = ApiMarketRoute("mk", "https://m", http=http)
    assert r.poll("x", {}).state == "censored"
    assert r.price_usd("lowquality") == 0.001
    assert r.balance() is None


# --- Apify -------------------------------------------------------------------------------

def test_apify_flow_and_token_only_to_apify():
    http = FakeHttp()
    http.on("POST", r"/v2/acts/cliplabs~clipcloud-image-generator/runs$",
            lambda *a: jr(201, {"data": {"id": "run1", "defaultDatasetId": "ds1"}}))
    runs = iter([
        jr(200, {"data": {"id": "run1", "status": "RUNNING"}}),
        jr(200, {"data": {"id": "run1", "status": "SUCCEEDED", "chargedEventCounts": {"image": 2},
                          "pricingInfo": {"pricingPerEvent": {"actorChargeEvents": {
                              "image": {"eventPriceUsd": 0.003}}}}}}),
    ])
    http.on("GET", r"/v2/actor-runs/run1\?waitForFinish=60$", lambda *a: next(runs))
    http.on("GET", r"/v2/datasets/ds1/items", lambda *a: jr(200, [
        {"status": "succeeded", "image": {"url": "https://api.apify.com/v2/key-value-stores/k/records/a"}},
        {"status": "succeeded", "image": {"url": "https://cdn.example.com/b.webp"}},
    ]))
    http.on("GET", r"records/a$", lambda *a: Response(200, b"A"))
    http.on("GET", r"cdn.example.com", lambda *a: Response(200, b"B"))
    r = ApifyRoute("apify_api_T", http=http)
    sub = r.submit("a cat", "HD-HQ", 2, "text")
    assert sub.remote_id == "run1" and sub.extra == {"dataset": "ds1"}
    assert http.calls[0][3] == {"prompt": "a cat", "styleName": "HD-HQ", "count": 2, "negativePrompt": "text"}
    assert http.calls[0][2]["Authorization"] == "Bearer apify_api_T"
    assert r.poll("run1", sub.extra).state == "running"
    p = r.poll("run1", sub.extra)
    assert p.state == "done" and len(p.urls) == 2 and p.cost_usd == pytest.approx(0.006)
    assert r.download(p.urls[0]) == b"A"
    assert r.download(p.urls[1]) == b"B"
    apify_dl = [c for c in http.calls if "records/a" in c[1]][0]
    other_dl = [c for c in http.calls if "cdn.example.com" in c[1]][0]
    assert apify_dl[2].get("Authorization") == "Bearer apify_api_T"
    assert "Authorization" not in other_dl[2]


def test_apify_failed_and_censored_items():
    http = FakeHttp()
    http.on("GET", r"/v2/actor-runs/r1", lambda *a: jr(200, {"data": {"status": "SUCCEEDED"}}))
    http.on("GET", r"/v2/datasets/d1/items", lambda *a: jr(200, [
        {"status": "failed", "error": {"type": "censored", "message": "Blocked by the content filter"}}]))
    http.on("GET", r"/v2/actor-runs/r2", lambda *a: jr(200, {"data": {"status": "TIMED-OUT"}}))
    r = ApifyRoute("t", http=http)
    assert r.poll("r1", {"dataset": "d1"}).state == "censored"
    assert r.poll("r2", {}).state == "failed"


def test_apify_submit_errors():
    http = FakeHttp()
    http.on("POST", r"/runs$", lambda *a: jr(402, {"error": {"type": "not-enough-usage", "message":
                                                             "Not enough credit"}}))
    with pytest.raises(Rejected) as e:
        ApifyRoute("t", http=http).submit("a", "HD-HQ")
    assert e.value.out_of_balance
    http2 = FakeHttp()

    def boom(*a):
        raise MaybeSent("reset")

    http2.on("POST", r"/runs$", boom)
    with pytest.raises(Uncertain):
        ApifyRoute("t", http=http2).submit("a", "HD-HQ")


def test_route_factory():
    assert make_route("direct", "clip-x").name == "direct"
    assert make_route("apimarket", "k").name == "apimarket"
    assert make_route("apify", "t").name == "apify"
    with pytest.raises(RouteError):
        make_route("rapidapi", "k")
    with pytest.raises(RouteError):
        make_route("direct", "")
