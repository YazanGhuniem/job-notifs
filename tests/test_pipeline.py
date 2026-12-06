"""Tests for the application loop: parsing new sources, encryption, priority
labels and the Telegram button/reply flow (against a fake Telegram).

Run: pytest tests/
"""

import html
import json
from pathlib import Path

import pytest
import yaml

from src import pipeline
from src.describe import _from_inertia, _from_json_ld
from src.filters import Filters, Verdict
from src.models import Job
from src.providers.hackernews import parse_post
from src.providers.yc import parse_page
from src.resume import to_html
from src.vault import PrivateStore, decrypt, encrypt

ROOT = Path(__file__).resolve().parent.parent
F = Filters(yaml.safe_load((ROOT / "config" / "filters.yaml").read_text()))


class FakeTG:
    chat_id = "42"

    def __init__(self):
        self.sent, self.edits, self.answers, self.docs = [], [], [], []
        self._mid = 100

    def send(self, text, buttons=None, reply_to=None):
        self._mid += 1
        self.sent.append((self._mid, text, buttons))
        return self._mid

    def send_document(self, data, filename, caption="", buttons=None, reply_to=None):
        self._mid += 1
        self.docs.append((self._mid, filename, caption, buttons))
        return self._mid

    def edit_buttons(self, message_id, buttons):
        self.edits.append((message_id, buttons))
        return True

    def answer_callback(self, cid, text=""):
        self.answers.append(text)

    def get_updates(self, offset):
        return []


def job(uid_seed="1", company="Acme", title="Software Engineer Intern",
        location="New York, NY"):
    return Job(company=company, title=title, url=f"https://x/{uid_seed}",
               job_id=uid_seed, location=location, ats="greenhouse", board="acme")


@pytest.fixture
def store(tmp_path):
    return PrivateStore(tmp_path / "p.json", passphrase="pw")


# -- sources ---------------------------------------------------------------
def test_hn_parse():
    assert parse_post("Acme | Senior Backend Engineer | NYC\nNo students") is None
    co, title, loc = parse_post(
        "Acme (YC W21) | Software Engineering Intern | New York, NY | ONSITE\nbody")
    assert (co, title) == ("Acme", "Software Engineering Intern")
    assert "New York" in loc
    _, title, _ = parse_post("Beta | Full time + Internships | Berkeley, CA\nwe hire")
    assert title == "Software Engineering Intern"


def test_yc_parse():
    props = {"props": {"jobPostings": [{"id": 1, "title": "Intern"}]}}
    page = f'<div data-page="{html.escape(json.dumps(props))}"></div>'
    assert parse_page(page)[0]["id"] == 1
    assert parse_page("<html></html>") == []


def test_description_extractors():
    ld = {"@type": "JobPosting", "description": "<p>" + "Build things. " * 30 + "</p>"}
    page = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    assert _from_json_ld(page).startswith("Build things.")
    props = {"props": {"job": {"title": "SWE Intern", "description": "<b>Do</b> work"},
                       "company": {"name": "Co"}}}
    page = f'<div data-page="{html.escape(json.dumps(props))}"></div>'
    assert "Do work" in _from_inertia(page)


# -- encryption ------------------------------------------------------------
def test_encrypt_roundtrip():
    env = encrypt(b"secret", "pw")
    assert decrypt(env, "pw") == b"secret"
    with pytest.raises(Exception):
        decrypt(env, "nope")


def test_wrong_passphrase_never_overwrites(tmp_path):
    p = tmp_path / "s.json"
    s = PrivateStore(p, "right")
    s.jobs["u"] = {"status": "applied", "first_seen": "2026-11-01T00:00:00+00:00"}
    s.save()
    before = p.read_text()
    bad = PrivateStore(p, "wrong")
    assert not bad.persistent
    bad.jobs["x"] = {}
    assert bad.save() is False
    assert p.read_text() == before


# -- priority --------------------------------------------------------------
@pytest.mark.parametrize("loc,label", [
    ("New York, NY", "NYC"), ("Hoboken, NJ", "NYC"), ("Palo Alto, CA", "California"),
    ("US, CA, Santa Clara", "California"), ("Seattle, WA", None), ("Remote", None),
    ("Austin, TX | Los Angeles, CA", "California"), ("Chicago, IL", None),
])
def test_priority(loc, label):
    assert F.priority_label(loc) == label


# -- alerts & digest -------------------------------------------------------
def test_alerts_split_low_fit_and_overflow(store):
    tg = FakeTG()
    jobs = [job(str(i)) for i in range(4)]
    store.fit[jobs[1].uid] = {"s": 3, "st": "x", "g": "y", "d": True, "at": "2026-11-29T00:00:00+00:00"}
    new = [(j, Verdict(True), "NYC") for j in jobs]
    sent, queued = pipeline.send_alerts(tg, new, store, max_alerts=2, digest_below=5)
    assert (sent, queued) == (2, 2)            # one low fit + one overflow
    assert jobs[1].uid in store.data["digest_queue"]
    assert "⭐ NYC" in tg.sent[0][1]
    assert tg.sent[0][2][0][0][1] == f"t:{jobs[0].uid}"


def test_format_alert_fit_line():
    text = pipeline.format_alert(job(), False, {"s": 8, "st": "LLM work", "g": "None notable", "d": True}, "NYC")
    assert "Fit 8/10" in text and "⚠️" not in text


# -- taps and replies ----------------------------------------------------------
def _tap(store, tg, data, msg_id):
    cq = {"id": "c", "data": data, "message": {"message_id": msg_id, "chat": {"id": 42}}}
    pipeline.handle_callback(tg, store, cq, {})


def test_tailor_skip_and_lifecycle(store):
    tg = FakeTG()
    j = job()
    pipeline.send_alerts(tg, [(j, Verdict(True), None)], store, 10, 0)
    alert_mid = tg.sent[0][0]

    _tap(store, tg, f"t:{j.uid}", alert_mid)
    assert store.jobs[j.uid]["status"] == "approved"
    assert tg.edits[-1] == (alert_mid, pipeline.alert_buttons(j.uid, "approved"))

    _tap(store, tg, f"n:{j.uid}", alert_mid)          # cancel
    assert store.jobs[j.uid]["status"] == "new"
    _tap(store, tg, f"s:{j.uid}", alert_mid)          # skip
    assert store.jobs[j.uid]["status"] == "skipped"
    assert [h[1] for h in store.jobs[j.uid]["history"]] == ["approved", "new", "skipped"]


def test_digest_tap_does_not_rewrite_digest_buttons(store):
    tg = FakeTG()
    j = job()
    store.remember(j.uid, {"company": "Acme", "title": "t", "url": "u",
                           "at": "2026-11-29T00:00:00+00:00"})
    store.data["digest_queue"] = [j.uid]
    pipeline.send_digest_queue(tg, store, force=True)
    digest_mid = tg.sent[-1][0]
    _tap(store, tg, f"t:{j.uid}", digest_mid)
    assert store.jobs[j.uid]["status"] == "approved"
    assert all(mid != digest_mid for mid, _ in tg.edits)


def test_reply_note_and_pasted_link(store):
    tg = FakeTG()
    j = job()
    pipeline.send_alerts(tg, [(j, Verdict(True), None)], store, 10, 0)
    alert_mid = tg.sent[0][0]
    pipeline.handle_message(tg, store, {"message_id": 1, "text": "lean on ML",
                                        "reply_to_message": {"message_id": alert_mid}}, {})
    assert store.jobs[j.uid]["status"] == "approved"
    assert store.jobs[j.uid]["note"] == "lean on ML"

    pipeline.handle_message(tg, store, {"message_id": 2,
                                        "text": "https://jobs.example.com/123 focus on data"}, {})
    linked = [r for r in store.jobs.values() if r["ats"] == "link"]
    assert linked and linked[0]["status"] == "approved"
    assert linked[0]["note"] == "focus on data"


def test_resume_html_strips_tags_and_bolds():
    doc = to_html({"name": "Y", "contact": ["a"], "education": [], "projects": [],
                   "skills": [], "experience": [{"heading": "Intern", "subheading": "Co",
                                                 "dates": "2026", "bullets": ["Did **90%** [CONFIRM] work"]}]})
    assert "<b>90%</b>" in doc and "CONFIRM" not in doc
