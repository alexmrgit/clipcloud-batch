import csv

import pytest

from clipcloud_batch import cli
from clipcloud_batch import journal as J
from clipcloud_batch.journal import Journal
from clipcloud_batch.routes import DirectRoute

from fakes import FakeClipCloud, FakeHttp

BASE = "https://clipcloud.test"


@pytest.fixture
def fake(monkeypatch):
    http = FakeHttp()
    api = FakeClipCloud(http, BASE)
    monkeypatch.setattr(cli, "make_route", lambda name, key, soft_id=None: DirectRoute(key, BASE, soft_id, http))
    monkeypatch.setenv("CLIPCLOUD_API_KEY", "clip-test")
    return http, api


def run(*argv):
    return cli.main(list(argv))


def test_run_censored_retry(tmp_path, fake, capsys):
    http, api = fake
    src = tmp_path / "p.csv"
    src.write_text("prompt,style\na fox,lowquality\nblood moon,lowquality\n", "utf-8")
    out = tmp_path / "out"
    assert run("run", str(src), "-o", str(out), "--yes", "--poll-interval", "0") == 0
    j = Journal(out)
    assert j.get(3).state == J.CENSORED
    # same prompt is refused
    assert run("retry", str(out), "--rows", "3", "--yes", "--poll-interval", "0") == 1
    assert run("censored", str(out)) == 0
    rows = list(csv.DictReader(open(out / "censored.csv", encoding="utf-8-sig")))
    assert rows[0]["row"] == "3" and "blood" in rows[0]["hint"]
    with open(out / "censored.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["row", "prompt", "new_prompt", "hint"])
        w.writerow(["3", "blood moon", "a red moon over hills", ""])
    posts = http.count("POST", "/api/creation$")
    assert run("retry", str(out), "--from", str(out / "censored.csv"), "--yes", "--poll-interval", "0") == 0
    j2 = Journal(out)
    assert j2.get(3).state == J.DONE and j2.get(3).prompt == "a red moon over hills"
    assert http.count("POST", "/api/creation$") == posts + 1
    # running again sends nothing
    assert run("run", "-o", str(out), "--yes", "--poll-interval", "0") == 0
    assert http.count("POST", "/api/creation$") == posts + 1
    assert "Nothing to send" in capsys.readouterr().out


def test_uncertain_needs_flag(tmp_path, fake):
    http, api = fake
    out = tmp_path / "out"
    j = Journal(out)
    from clipcloud_batch.table import Job
    j.sync([Job(2, "a fox", "lowquality")])
    j.update(2, state=J.UNCERTAIN, error="timeout")
    j.close()
    assert run("retry", str(out), "--rows", "2", "--yes") == 1
    assert run("retry", str(out), "--rows", "2", "--resend-uncertain", "--yes", "--poll-interval", "0") == 0
    assert Journal(out).get(2).state == J.DONE


def test_free_only_refuses_with_paid_balance(tmp_path, fake, capsys):
    http, api = fake
    src = tmp_path / "p.txt"
    src.write_text("a\nb\nc\n", "utf-8")
    assert run("run", str(src), "-o", str(tmp_path / "o"), "--free-only", "--yes") == 2
    assert "paid balance" in capsys.readouterr().out
    api.balance = 0
    api.free = 2
    assert run("run", str(src), "-o", str(tmp_path / "o2"), "--free-only", "--yes", "--style", "lowquality",
               "--poll-interval", "0") == 0
    j = Journal(tmp_path / "o2")
    assert j.counts() == {J.DONE: 2, J.PENDING: 1}


def test_plan_command(tmp_path, fake, capsys):
    src = tmp_path / "p.txt"
    src.write_text("a\nb\n", "utf-8")
    assert run("plan", str(src), "--style", "lowquality") == 0
    text = capsys.readouterr().out
    assert "2 rows, 2 images" in text and "covers everything" in text


def test_default_folder_example_and_options(tmp_path, fake, capsys, monkeypatch):
    http, api = fake
    monkeypatch.chdir(tmp_path)
    assert run("example") == 0
    assert run("example") == 2                         # does not overwrite
    src = tmp_path / "prompts.csv"
    assert run("run", str(src), "--yes", "--poll-interval", "0", "--style", "lowquality",
               "--unknown-style", "default") == 0
    j = Journal(tmp_path / "prompts images")            # the default folder next to the table
    assert j.counts() == {J.DONE: 5}
    assert j.get(4).files == ["coffee-1.webp", "coffee-2.webp"]
    assert "unknown style 'watercolor', used lowquality" in capsys.readouterr().out


def test_run_defaults_and_retry_modes(tmp_path, fake, capsys):
    http, api = fake
    src = tmp_path / "list.txt"
    src.write_text("a fox\nexplode now\nBanana style row\n", "utf-8")
    assert run("run", str(src), "--yes", "--poll-interval", "0", "--style", "lowquality", "--count", "2") == 0
    out_dir = tmp_path / "list images"
    j = Journal(out_dir)
    assert j.get(1).state == J.DONE and len(j.get(1).files) == 2
    assert j.get(2).state == J.FAILED
    j.close()
    posts = http.count("POST", "/api/creation$")
    assert run("retry", str(out_dir), "--rows", "2", "--recheck", "--yes", "--poll-interval", "0") == 0
    assert http.count("POST", "/api/creation$") == posts         # checked, not sent
    assert run("retry", str(out_dir), "--all-failed", "--yes", "--poll-interval", "0") == 0
    assert http.count("POST", "/api/creation$") == posts + 1
    assert run("retry", str(out_dir), "--rows", "x-y") == 2
    assert "Rows look like" in capsys.readouterr().out


def test_unknown_style_option(tmp_path, fake):
    src = tmp_path / "p.csv"
    src.write_text("prompt,style\na,Banana\nb,LOWQUALITY\n", "utf-8")
    assert run("run", str(src), "-o", str(tmp_path / "o"), "--yes", "--poll-interval", "0") == 0
    j = Journal(tmp_path / "o")
    assert j.get(2).state == J.SKIPPED and j.get(3).state == J.DONE
    j.close()
    assert run("run", str(src), "-o", str(tmp_path / "o2"), "--yes", "--poll-interval", "0",
               "--unknown-style", "default", "--style", "lowquality") == 0
    j = Journal(tmp_path / "o2")
    assert j.get(2).state == J.DONE and j.get(2).style == "lowquality"


def test_missing_things_give_messages(tmp_path, fake, capsys, monkeypatch):
    assert run("run") == 2
    assert run("run", str(tmp_path / "nope.csv")) == 2
    assert run("status", str(tmp_path / "nothing")) == 2
    assert run("run", str(tmp_path / "x.txt"), "--count", "11") == 2
    monkeypatch.delenv("CLIPCLOUD_API_KEY")
    (tmp_path / "p.txt").write_text("a\n")
    assert run("plan", str(tmp_path / "p.txt")) == 2
    assert "free one" in capsys.readouterr().out
