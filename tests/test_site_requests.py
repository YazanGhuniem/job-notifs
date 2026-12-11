"""Tests for the Telegram-free path: requests from the website (src/relay.py,
pipeline.process_site_requests) and the listener that starts runs
(src/listen.py).

Run: pytest tests/
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src import ledger, listen, pipeline, relay
from src.site import write_private
from src.vault import PrivateStore, decrypt, encrypt

from tests.test_pipeline import FakeTG, _build, _JD

PW = "pw"


@pytest.fixture
def store(tmp_path):
    return PrivateStore(tmp_path / "p.json", passphrase=PW)


def req(kind="tailor", at=None, **kw):
    return {"kind": kind, "rid": uuid.uuid4().hex,
            "at": (at or datetime.now(timezone.utc)).isoformat(), **kw}


def envelope(r: dict, pw: str = PW) -> str:
    return json.dumps(encrypt(json.dumps(r).encode(), pw))


# -- relay -----------------------------------------------------------------
def test_topic_is_private_and_stable():
    assert relay.topic("a") == relay.topic("a") != relay.topic("b")
    assert relay.topic("a").startswith("radar-") and len(relay.topic("a")) == 38


def test_decode_accepts_only_fresh_requests_sealed_with_the_passphrase():
    r = req(id="0123456789abcdef")
    assert relay.decode(envelope(r), PW)["id"] == "0123456789abcdef"
    assert relay.decode(envelope(r, "other"), PW) is None           # forged / wrong key
    assert relay.decode(json.dumps(r), PW) is None                  # plaintext
    assert relay.decode("not json", PW) is None
    stale = req(at=datetime.now(timezone.utc) - timedelta(days=3))
    assert relay.decode(envelope(stale), PW) is None                # replay window
    assert relay.decode(envelope(req(kind="rm -rf")), PW) is None   # unknown kind
    assert relay.decode(envelope(dict(r, rid="x")), PW) is None     # no real id


def test_fetch_follows_attachments(monkeypatch):
    big = req(desc=_JD * 10)
    small = req(url="https://x/1")

    class R:
        def __init__(self, text): self.text, self.ok = text, True
        def raise_for_status(self): pass

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/json"):
            lines = [{"id": "a", "event": "open"},
                     {"id": "b", "event": "message", "message": envelope(small)},
                     {"id": "c", "event": "message", "message": "You received a file",
                      "attachment": {"url": "https://ntfy.sh/file/c.txt", "size": 9000}},
                     {"id": "d", "event": "message", "message": "junk"}]
            return R("\n".join(json.dumps(x) for x in lines))
        return R(envelope(big))
    monkeypatch.setattr(relay.requests, "get", fake_get)
    got = relay.fetch(PW)
    assert [g["rid"] for g in got] == [small["rid"], big["rid"]]


# -- site requests ---------------------------------------------------------
def run(store, tg, tmp_path, *reqs):
    return pipeline.process_site_requests(tg, store, tmp_path, fetch=lambda pw: list(reqs))


def listed(**kw):
    return req(id="0123456789abcdef", company="Acme", title="SWE Intern",
               url="https://boards.greenhouse.io/acme/jobs/9", location="New York, NY",
               ats="greenhouse", board="acme", job_id="9", **kw)


def test_tailor_from_the_site_queues_a_resume_once(store, tmp_path):
    tg = FakeTG()
    r = listed(note="lean on ML")
    assert run(store, tg, tmp_path, r) == 1
    rec = store.jobs["0123456789abcdef"]
    assert rec["status"] == "approved" and rec["note"] == "lean on ML"
    assert (rec["board"], rec["job_id"], rec["company"]) == ("acme", "9", "Acme")
    assert run(store, tg, tmp_path, r) == 0          # same request id: ignored
    assert len(rec["history"]) == 1


def test_site_resume_builds_like_a_telegram_one(store, tmp_path, monkeypatch):
    tg = FakeTG()
    run(store, tg, tmp_path, req(desc=_JD, note="short"))
    uid, rec = next(iter(store.jobs.items()))
    assert uid.startswith("t") and rec["desc"] == _JD.strip()
    _build(monkeypatch, store, tg, tmp_path)
    assert rec["status"] == "ready" and ledger.latest(rec)["v"] == 1
    assert (tmp_path / ledger.latest(rec)["file"]).exists()
    assert tg.docs                                   # also lands in Telegram


def test_link_request_matches_the_telegram_uid(store, tmp_path):
    tg = FakeTG()
    url = "https://jobs.example.com/42"
    run(store, tg, tmp_path, req(url=url))
    assert pipeline._link_job(url)[0] in store.jobs


def test_unreadable_page_reports_an_error_for_the_site(store, tmp_path, monkeypatch):
    tg = FakeTG()
    run(store, tg, tmp_path, req(url="https://linkedin.com/jobs/view/1"))
    _build(monkeypatch, store, tg, tmp_path)
    rec = next(iter(store.jobs.values()))
    assert rec["status"] == "new" and "Paste the job description" in rec["err"]
    # Sending the description from the site clears it and builds.
    run(store, tg, tmp_path, req(url="https://linkedin.com/jobs/view/1", desc=_JD))
    assert rec["status"] == "approved" and "err" not in rec
    _build(monkeypatch, store, tg, tmp_path)
    assert rec["status"] == "ready"


def test_rebuild_needs_redo_and_keeps_versions(store, tmp_path, monkeypatch):
    tg = FakeTG()
    run(store, tg, tmp_path, listed())
    _build(monkeypatch, store, tg, tmp_path)
    rec = store.jobs["0123456789abcdef"]
    run(store, tg, tmp_path, listed(note="again"))   # no redo: refused, with a reason
    assert rec["status"] == "ready" and "already" in rec["err"]
    run(store, tg, tmp_path, listed(note="again", redo=True))
    assert rec["status"] == "approved" and "err" not in rec
    _build(monkeypatch, store, tg, tmp_path)
    assert [v["v"] for v in ledger.versions(rec)] == [1, 2]


def test_status_from_the_site_pins_the_chosen_version(store, tmp_path, monkeypatch):
    tg = FakeTG()
    run(store, tg, tmp_path, listed())
    _build(monkeypatch, store, tg, tmp_path)
    run(store, tg, tmp_path, listed(redo=True))
    _build(monkeypatch, store, tg, tmp_path)
    rec = store.jobs["0123456789abcdef"]
    run(store, tg, tmp_path, req("status", id="0123456789abcdef", status="applied", v=1))
    assert rec["status"] == "applied" and rec["applied_with"] == 1
    run(store, tg, tmp_path, req("status", id="0123456789abcdef", status="interview"))
    assert rec["status"] == "interview" and rec["applied_with"] == 1
    assert tg.docs[-1][2].startswith("🎤")           # interview prep resend, as on Telegram
    run(store, tg, tmp_path, req("status", id="0123456789abcdef", status="approved"))
    assert rec["status"] == "interview"              # not a status the site may set


def test_bad_requests_are_skipped_not_fatal(store, tmp_path):
    tg = FakeTG()
    n = run(store, tg, tmp_path, req(id="../../etc"), req(url="javascript:alert(1)"),
            req(desc="too short"), listed())
    assert n == 4 and list(store.jobs) == ["0123456789abcdef"]


def test_relay_outage_is_not_fatal(store, tmp_path):
    def boom(pw):
        raise ConnectionError("down")
    assert pipeline.process_site_requests(FakeTG(), store, tmp_path, fetch=boom) == 0


def test_old_request_ids_are_forgotten(store, tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds")
    store.data["relay_done"] = {"oldrid00": old}
    run(store, FakeTG(), tmp_path)
    assert store.data["relay_done"] == {}


def test_private_json_carries_errors_and_resume_text(store, tmp_path, monkeypatch):
    tg = FakeTG()
    run(store, tg, tmp_path, listed())
    _build(monkeypatch, store, tg, tmp_path)
    store.jobs["0123456789abcdef"]["err"] = "boom"
    write_private(store, tmp_path)
    data = json.loads(decrypt(json.loads((tmp_path / "private.json").read_text()), PW))
    row = data["jobs"]["0123456789abcdef"]
    assert row["err"] == "boom" and row["resumes"][0]["text"].endswith(".txt.json")


# -- listener --------------------------------------------------------------
def runrec(wf, status="completed", conclusion="success", mins_ago=0):
    at = datetime.now(timezone.utc) - timedelta(minutes=mins_ago)
    return {"path": f".github/workflows/{wf}", "status": status, "conclusion": conclusion,
            "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_check_due_ignores_cancelled_runs():
    now = datetime.now(timezone.utc).timestamp()
    assert listen.check_due([], now)
    assert not listen.check_due([runrec("check.yml", mins_ago=10)], now)
    assert listen.check_due([runrec("check.yml", mins_ago=31)], now)
    assert listen.check_due([runrec("check.yml", conclusion="cancelled", mins_ago=2),
                             runrec("check.yml", mins_ago=40)], now)
    assert not listen.check_due([runrec("check.yml", "in_progress", None, 50)], now)


class FakeGH:
    def __init__(self, runs=None):
        self._runs, self.sent = runs or [], []

    def runs(self):
        return self._runs

    def dispatch(self, wf):
        self.sent.append(wf)
        self._runs.append(runrec(wf, "queued", None))
        return True


def fresh():
    return {"seen_relay": None, "tg_sent": None, "relay_new": False,
            "t_tg": 0.0, "t_relay": 0.0, "t_runs": 0.0}


def test_listener_dispatches_once_per_telegram_update(monkeypatch):
    pending = [7]
    monkeypatch.setattr(listen, "tg_peek", lambda tok: pending[0])
    gh = FakeGH([runrec("check.yml", mins_ago=5)])
    st = listen.step(gh, "tok", "", fresh())
    assert gh.sent == ["respond.yml"]
    gh._runs[-1]["status"] = "in_progress"           # it started, hasn't acked yet
    st["t_tg"] = 0
    listen.step(gh, "tok", "", st)
    assert gh.sent == ["respond.yml"]                # same update: no second run
    pending[0] = 8                                   # a new tap while it runs
    st["t_tg"] = 0
    listen.step(gh, "tok", "", st)
    assert gh.sent == ["respond.yml", "respond.yml"]


def test_listener_relies_on_a_waiting_run(monkeypatch):
    monkeypatch.setattr(listen, "tg_peek", lambda tok: 7)
    gh = FakeGH([runrec("check.yml", "pending", None)])
    listen.step(gh, "tok", "", fresh())
    assert gh.sent == []                             # the waiting scrape will handle it


def test_listener_retries_an_update_nobody_handled(monkeypatch):
    monkeypatch.setattr(listen, "tg_peek", lambda tok: 7)
    gh = FakeGH([runrec("check.yml", mins_ago=5)])
    st = listen.step(gh, "tok", "", fresh())
    gh._runs[-1].update(status="completed", conclusion="failure")
    st["t_tg"], st["tg_sent"] = 0, (7, st["tg_sent"][1] - listen.RETRY_AFTER)
    listen.step(gh, "tok", "", st)
    assert gh.sent == ["respond.yml", "respond.yml"]


def test_listener_wakes_respond_for_new_site_requests(monkeypatch):
    msgs = [{"id": "a"}]
    monkeypatch.setattr(listen.relay, "poll", lambda pw: list(msgs))
    gh = FakeGH([runrec("check.yml", mins_ago=5)])
    st = listen.step(gh, "", PW, fresh())
    assert gh.sent == ["respond.yml"]
    gh._runs[-1].update(status="completed", conclusion="success")
    st["t_relay"] = 0
    listen.step(gh, "", PW, st)
    assert gh.sent == ["respond.yml"]                # already seen
    msgs.append({"id": "b"})
    st["t_relay"] = 0
    listen.step(gh, "", PW, st)
    assert gh.sent == ["respond.yml", "respond.yml"]


def test_listener_schedules_the_scrape(monkeypatch):
    monkeypatch.setattr(listen, "tg_peek", lambda tok: None)
    gh = FakeGH([runrec("check.yml", mins_ago=45)])
    listen.step(gh, "tok", "", fresh())
    assert gh.sent == ["check.yml"]
    gh2 = FakeGH([runrec("check.yml", mins_ago=45), runrec("respond.yml", "queued", None)])
    listen.step(gh2, "tok", "", fresh())
    assert gh2.sent == []                            # don't bump a waiting respond
