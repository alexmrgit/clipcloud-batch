import pytest

from clipcloud_batch.planner import make_plan, take_budget, take_free, usd

PRICES = {"HD-HQ": 0.00475, "lowquality": 0.0005}


def test_balance_covers_everything():
    p = make_plan([("HD-HQ", 1)] * 10, PRICES, balance_usd=1.0, free_left=25)
    assert p.images == 10 and p.total_usd == pytest.approx(0.0475)
    assert p.paid_images == 10 and p.free_today == 0 and p.left_images == 0
    assert any("covers everything" in line for line in p.lines())


def test_zero_balance_free_today_then_days():
    p = make_plan([("lowquality", 1)] * 120, PRICES, balance_usd=0, free_left=25)
    assert p.free_today == 25
    assert p.left_images == 95
    assert p.left_usd == pytest.approx(95 * 0.0005)
    assert p.free_days == 4           # 95 / 25 -> 4 more days
    text = "\n".join(p.lines())
    assert "Today: 25 images free." in text and "next 4 days" in text
    one = make_plan([("lowquality", 1)] * 30, PRICES, balance_usd=0, free_left=25)
    assert "free tomorrow" in "\n".join(one.lines())


def test_free_partly_used_today():
    p = make_plan([("HD-HQ", 2)] * 5, PRICES, balance_usd=0, free_left=5)
    assert p.free_today == 4          # rows are not split: 2 + 2, the third row (2) does not fit in 1
    assert p.left_images == 6 and p.free_days == 1


def test_balance_then_free():
    p = make_plan([("HD-HQ", 1)] * 30, PRICES, balance_usd=0.0475, free_left=25)
    assert p.paid_images == 10 and p.free_today == 20 and p.left_images == 0


def test_unknown_price():
    p = make_plan([("HD-HQ", 1), ("odd", 1)], {"HD-HQ": 0.00475, "odd": None})
    assert p.total_usd is None
    assert "unknown" in p.lines()[0]


def test_other_routes_have_no_free_plan():
    p = make_plan([("HD-HQ", 1)], {"HD-HQ": 0.008}, route="apimarket")
    assert any("api.market" in line for line in p.lines())


def test_take_free_and_budget():
    assert take_free([(2, 1), (3, 10), (4, 2), (5, 20)], 13) == [2, 3, 4]
    assert take_free([(2, 3)], 0) == []
    rows = [(2, "HD-HQ", 1), (3, "HD-HQ", 1), (4, "HD-HQ", 1)]
    assert take_budget(rows, PRICES, 0.0095) == [2, 3]
    assert take_budget(rows, PRICES, 0) == []


def test_usd_format():
    assert usd(0.0005) == "$0.0005"
    assert usd(0.00475) == "$0.00475"          # HD-HQ: not $0.0047
    assert usd(0.00175) == "$0.00175"          # illustration
    assert usd(0.0475) == "$0.0475"
    assert usd(0.02525) == "$0.0253"           # half up
    assert usd(0.5) == "$0.50"
    assert usd(12.5) == "$12.50"
    assert usd(1.005) == "$1.01"
    assert usd(0) == "$0"
    assert usd(None) == "unknown"


def test_per_job_price():
    from clipcloud_batch.planner import take_budget
    p = make_plan([("HD-HQ", 2), ("HD-HQ", 1)], {"HD-HQ": 0.01}, route="apify", per_job=0.001)
    assert p.total_usd == pytest.approx(0.032)
    assert any("start of each run: 2 x $0.001" in line for line in p.lines())
    assert take_budget([(2, "HD-HQ", 1), (3, "HD-HQ", 1)], {"HD-HQ": 0.01}, 0.015, per_job=0.001) == [2]
