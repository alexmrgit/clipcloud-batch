import csv
import threading
import time

import pytest

from clipcloud_batch import journal as J
from clipcloud_batch.http import MaybeSent, NotSent
from clipcloud_batch.journal import Journal
from clipcloud_batch.routes import DirectRoute
from clipcloud_batch.runner import Runner, Settings
from clipcloud_batch.table import Job

from fakes import FakeClipCloud, FakeHttp, jr

BASE = "https://clipcloud.test"


def jobs(*prompts, style="lowquality", count=1):
    return [Job(i + 2, p, style, count) for i, p in enumerate(prompts)]


def make(tmp_path, ready_after=1, **kw):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE, ready_after=ready_after)
    route = DirectRoute("clip-test", BASE, soft_id=None, http=http)
    j = Journal(tmp_path)
    settings = Settings(out_dir=tmp_path, poll_interval=0, **kw)
    return http, api, route, j, settings


def test_full_run_saves_files_and_results(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync(jobs("a red fox", "a castle", "blood on snow") + [Job(5, "two cats", "lowquality", 2, name="cats/pair")])
    summary = Runner(j, route, s).run()
    assert summary.counts == {J.DONE: 3, J.CENSORED: 1}
    assert http.count("POST", "/api/creation$") == 4
    assert (tmp_path / "0002-a-red-fox.webp").is_file()
    assert (tmp_path / "cats" / "pair-1.webp").is_file()
    assert (tmp_path / "cats" / "pair-2.webp").is_file()
    rows = list(csv.DictReader(open(tmp_path / "results.csv", encoding="utf-8-sig")))
    by_row = {r["row"]: r for r in rows}
    assert by_row["4"]["status"] == "censored"
    assert "blood" in by_row["4"]["hint"]
    assert by_row["5"]["files"] == "cats/pair-1.webp; cats/pair-2.webp"
    assert float(by_row["2"]["cost_usd"]) == pytest.approx(0.2 * 0.0025)


def test_crash_during_post_is_never_resent(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync(jobs("a", "b"))
    assert j.claim_for_send(2, "direct")          # the program died right after this, during the POST
    j.close()
    j2 = Journal(tmp_path)
    summary = Runner(j2, route, s).run()
    assert j2.get(2).state == J.UNCERTAIN
    assert j2.get(3).state == J.DONE
    assert http.count("POST", "/api/creation$") == 1   # only row 3


def test_resume_after_stop_only_polls(tmp_path):
    http, api, route, j, s = make(tmp_path, ready_after=10 ** 9)   # never ready in the first run
    j.sync(jobs("a", "b", "c"))
    r = Runner(j, route, s)
    t = threading.Thread(target=r.run)
    t.start()
    deadline = time.time() + 5
    while time.time() < deadline and j.counts().get(J.RUNNING, 0) < 3:
        time.sleep(0.01)
    r.stop()
    t.join(5)
    assert j.counts() == {J.RUNNING: 3}
    posts_before = http.count("POST", "/api/creation$")
    assert posts_before == 3
    # second start: the jobs are ready now
    api.ready_after = 0
    j.close()
    j2 = Journal(tmp_path)
    summary = Runner(j2, route, s).run()
    assert summary.counts == {J.DONE: 3}
    assert http.count("POST", "/api/creation$") == posts_before


def test_not_sent_is_retried_maybe_sent_is_not(tmp_path):
    http, api, route, j, s = make(tmp_path, busy_retries=3)
    state = {"n": 0}
    orig = api.post

    def flaky(method, url, headers, body):
        if body.get("check_cost"):
            return orig(method, url, headers, body)
        state["n"] += 1
        if body["prompt"] == "refused once" and state.setdefault("refused", 0) == 0:
            state["refused"] = 1
            raise NotSent("connection refused")
        if body["prompt"] == "timeout":
            raise MaybeSent("read timed out")
        return orig(method, url, headers, body)

    http.handlers.insert(0, ("POST", __import__("re").compile(r"/api/creation$"), flaky))
    j.sync(jobs("refused once", "timeout"))
    Runner(j, route, s, sleep=lambda x: None).run()
    assert j.get(2).state == J.DONE
    assert j.get(3).state == J.UNCERTAIN
    assert "may have started" in j.get(3).error
    assert state["n"] == 3          # refused + resent, timeout sent once


def test_out_of_balance_stops_sending_and_keeps_rows_pending(tmp_path):
    http, api, route, j, s = make(tmp_path, post_concurrency=1, max_running=1)
    sent = {"n": 0}
    orig = api.post

    def limited(method, url, headers, body):
        if body.get("check_cost"):
            return orig(method, url, headers, body)
        sent["n"] += 1
        if sent["n"] > 2:
            return jr(400, {"success": False, "message": "Not enough free generations left"})
        return orig(method, url, headers, body)

    http.handlers.insert(0, ("POST", __import__("re").compile(r"/api/creation$"), limited))
    j.sync(jobs("a", "b", "c", "d", "e"))
    summary = Runner(j, route, s).run()
    assert summary.counts[J.DONE] == 2
    assert summary.counts[J.PENDING] == 3
    assert sent["n"] == 3
    assert "balance" in summary.stop_reason.lower()


def test_rejected_row_is_not_retried(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync([Job(2, "x", "no-such-style")])
    Runner(j, route, s).run()
    r = j.get(2)
    assert r.state == J.REJECTED and "invalid" in r.error
    assert http.count("POST", "/api/creation$") == 1


def test_post_concurrency_limit(tmp_path):
    http, api, route, j, s = make(tmp_path, post_concurrency=2, max_running=20)
    api.post_delay = 0.05
    j.sync(jobs(*[f"p{i}" for i in range(12)]))
    Runner(j, route, s).run()
    assert api.max_in_flight <= 2
    assert j.counts() == {J.DONE: 12}


def test_lost_after_three_500s(tmp_path):
    http, api, route, j, s = make(tmp_path)
    j.sync(jobs("a"))
    j.update(2, state=J.RUNNING, remote_id="00000000-0000-0000-0000-000000000000", route="direct")
    Runner(j, route, s).run()
    assert j.get(2).state == J.LOST
    assert http.count("POST", "/api/creation$") == 0


def test_stalled_row_is_checked_again_next_run(tmp_path):
    http, api, route, j, s = make(tmp_path, ready_after=10 ** 9)
    s.max_wait = 0
    j.sync(jobs("a"))
    Runner(j, route, s).run()
    assert j.get(2).state == J.STALLED
    api.ready_after = 0
    s.max_wait = 60
    Runner(j, route, s).run()
    assert j.get(2).state == J.DONE
    assert http.count("POST", "/api/creation$") == 1


def test_sync_keeps_sent_rows(tmp_path):
    j = Journal(tmp_path)
    j.sync(jobs("a", "b"))
    j.update(2, state=J.RUNNING, remote_id="x")
    warnings = j.sync(jobs("changed a", "changed b"))
    assert j.get(2).prompt == "a"
    assert j.get(3).prompt == "changed b"
    assert len(warnings) == 1


def test_reopen_keeps_history_and_spend(tmp_path):
    j = Journal(tmp_path)
    j.sync(jobs("a"))
    j.update(2, state=J.CENSORED, remote_id="id1", cost_usd=0.0)
    j.update(2, cost_usd=0.001)
    j.reopen(2, "a nicer prompt")
    r = j.get(2)
    assert r.state == J.PENDING and r.prompt == "a nicer prompt" and r.remote_id is None
    assert r.history[0]["remote_id"] == "id1"
    assert j.spent_usd() == pytest.approx(0.001)
    j.update(2, free_images=2)
    assert j.free_used() == 2 and j.spent_text() == "$0.001 and 2 free images"


def test_png_and_jpg_conversion(tmp_path):
    for fmt in ("png", "jpg"):
        out = tmp_path / fmt
        http, api, route, j, s = make(out)
        s.fmt = fmt
        j.sync(jobs("a"))
        Runner(j, route, s).run()
        data = (out / f"0002-a.{fmt}").read_bytes()
        assert data[:4] == (b"\x89PNG" if fmt == "png" else b"\xff\xd8\xff\xe0"[:3] + data[3:4])


def test_two_programs_cannot_run_one_folder(tmp_path):
    a = Journal(tmp_path)
    a.sync(jobs("x"))
    a.recover()                               # A starts: takes the lock
    assert a.claim_for_send(2, "direct")      # A is sending row 2
    b = Journal(tmp_path)
    with pytest.raises(J.BatchBusy):
        b.recover()
    assert b.get(2).state == J.SENDING        # B did not mark A's row uncertain
    a.close()
    assert b.recover() == [2]                 # A is gone: now the row is uncertain
