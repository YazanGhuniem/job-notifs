"""Tests for the application loop: parsing new sources, encryption, priority
labels and the Telegram button/reply flow (against a fake Telegram).

Run: pytest tests/
"""

import html
import json
from pathlib import Path

import pytest
import yaml

from src import ledger, pipeline
from src.site import write_private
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

    def download(self, file_id):
        return b"%PDF-1.4 uploaded " + file_id.encode()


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


# -- resume ledger ----------------------------------------------------------------
def _built(store, tg, docs, j, n=1):
    """Simulate n resume builds for job j (what build_resumes records)."""
    pipeline.send_alerts(tg, [(j, Verdict(True), None)], store, 10, 0)
    rec = store.track(j.uid, store.lookup(j.uid))
    for i in range(n):
        ledger.add_version(store, j.uid, rec, f"%PDF v{i + 1}".encode(),
                           name="Y_Acme_Resume.pdf", content={"name": "Y", "experience": [
                               {"heading": "Intern", "subheading": "NLign", "dates": "2026",
                                "bullets": [f"Built **thing {i + 1}**"]}]},
                           note="ml" if i else "", model="m", profile="# profile", docs=docs)
    store.set_status(j.uid, "ready")
    rec["resume_msg"] = 555
    store.link_message(555, j.uid)
    return rec


def test_legacy_single_resume_migrates():
    rec = {"resume_file": "r/abc.json", "resume_name": "x.pdf", "resume_at": "2026-12-01"}
    assert ledger.versions(rec) == [{"v": 1, "file": "r/abc.json", "name": "x.pdf",
                                     "at": "2026-12-01", "src": "ai"}]
    assert ledger.latest(rec)["v"] == 1 and ledger.applied(rec) is None
    bare = {"status": "skipped"}
    assert ledger.versions(bare) == [] and "resumes" not in bare   # no bloat


def test_versions_are_kept_and_encrypted(store, tmp_path):
    tg, j = FakeTG(), job()
    rec = _built(store, tg, tmp_path, j, n=2)
    vs = ledger.versions(rec)
    assert [v["v"] for v in vs] == [1, 2] and vs[1]["note"] == "ml"
    assert ledger.load_pdf(store, tmp_path, vs[0]) == b"%PDF v1"     # v1 not overwritten
    assert "thing 2" in ledger.as_text(ledger.load_content(store, tmp_path, vs[1]))
    assert b"PDF" not in (tmp_path / vs[1]["file"]).read_bytes()      # encrypted at rest
    snap = tmp_path / "p" / f"{vs[0]['profile']}.json"
    assert decrypt(json.loads(snap.read_text()), "pw") == b"# profile"


def test_applied_pins_version_and_rebuild_does_not_move_it(store, tmp_path):
    tg, j = FakeTG(), job()
    rec = _built(store, tg, tmp_path, j, n=2)
    _tap(store, tg, f"a:{j.uid}", 555)
    assert rec["applied_with"] == 2 and "v2" in tg.answers[-1]
    ledger.add_version(store, j.uid, rec, b"%PDF v3", name="n", content={}, docs=tmp_path)
    _tap(store, tg, f"r:{j.uid}", 555)          # rejected
    _tap(store, tg, f"a:{j.uid}", 555)          # undo -> applied again
    assert rec["applied_with"] == 2             # still what was actually sent


def test_interview_sends_back_the_applied_resume(store, tmp_path):
    tg, j = FakeTG(), job()
    _built(store, tg, tmp_path, j, n=2)
    _tap(store, tg, f"a:{j.uid}", 555)
    pipeline.handle_callback(tg, store, {"id": "c", "data": f"i:{j.uid}",
                                         "message": {"message_id": 555, "chat": {"id": 42}}},
                             {}, tmp_path)
    assert tg.docs and "exact resume you applied with (v2" in tg.docs[-1][2]


def test_upload_by_reply_then_applied(store, tmp_path):
    tg, j = FakeTG(), job()
    pipeline.send_alerts(tg, [(j, Verdict(True), None)], store, 10, 0)
    alert = tg.sent[0][0]
    doc = {"file_id": "F1", "file_name": "mine.pdf", "mime_type": "application/pdf"}
    pipeline.handle_message(tg, store, {"message_id": 7, "document": doc,
                                        "reply_to_message": {"message_id": alert}}, {}, tmp_path)
    rec = store.jobs[j.uid]
    assert rec["status"] == "ready" and ledger.latest(rec)["src"] == "upload"
    assert ledger.load_pdf(store, tmp_path, ledger.latest(rec)).startswith(b"%PDF")
    _tap(store, tg, f"a:{j.uid}", rec["resume_msg"])
    assert rec["applied_with"] == 1


def test_upload_with_link_and_applied_caption(store, tmp_path):
    tg = FakeTG()
    doc = {"file_id": "F2", "file_name": "r.pdf", "mime_type": "application/pdf"}
    pipeline.handle_message(tg, store, {"message_id": 8, "document": doc,
                                        "caption": "applied https://jobs.x.com/9"}, {}, tmp_path)
    rec = next(r for r in store.jobs.values() if r["url"] == "https://jobs.x.com/9")
    assert rec["status"] == "applied" and rec["applied_with"] == 1
    # A PDF with no job attached is never filed silently.
    pipeline.handle_message(tg, store, {"message_id": 9, "document": doc}, {}, tmp_path)
    assert "Which job" in tg.sent[-1][1] and len(store.jobs) == 1


def test_site_payload_carries_versions(store, tmp_path):
    tg, j = FakeTG(), job()
    _built(store, tg, tmp_path, j, n=2)
    _tap(store, tg, f"a:{j.uid}", 555)
    write_private(store, tmp_path)
    data = json.loads(decrypt(json.loads((tmp_path / "private.json").read_text()), "pw"))
    row = data["jobs"][j.uid]
    assert row["applied_with"] == 2 and [v["v"] for v in row["resumes"]] == [1, 2]


# -- resume truth check and fitting --------------------------------------------
PROFILE = "Python (strong), C++ (used), Claude/OpenAI APIs. Filled 13,500+ fields, cut cleanup 90%. R² 0.94."


def test_verify_drops_invented_skills_and_flags_numbers():
    from src.resume import verify
    r = {"skills": [{"label": "Lang", "items": "Python, C++ (RAII, smart pointers), Rust"},
                    {"label": "X", "items": "shell scripting"}],
         "experience": [{"bullets": ["Filled 13,500+ fields, cutting cleanup 90% and latency 35%"]}]}
    issues = verify(r, PROFILE)
    assert [s["items"] for s in r["skills"]] == ["Python, C++ (RAII, smart pointers)"]
    assert "Rust" in issues[0] and "shell scripting" in issues[0]
    assert "35" in issues[1] and "13,500" not in issues[1]


def test_trim_cuts_least_important_first():
    from src.resume import trim
    r = {"projects": [{"heading": "A", "bullets": ["a1", "a2"]}, {"heading": "B", "bullets": ["b1"]},
                      {"heading": "C", "bullets": ["c1", "c2"]}],
         "skills": [{"label": str(i), "items": "x"} for i in range(4)],
         "experience": [{"heading": "Job", "bullets": ["j1", "j2"]}]}
    cuts = [trim(r) for _ in range(6)]
    assert cuts[:2] == ["a bullet from C", "a bullet from A"]      # project bullets first
    assert cuts[2] == "the 3 skills line" and cuts[3] == "the C project"
    assert cuts[4] == "a bullet from Job" and cuts[5] is None


_PROFILE = """## Skills (with honest proficiency)
- **Languages:** Python (strong), Go (used), C++ (used)
- **AI/ML:** LLM pipelines and structured extraction (strong), PyTorch (used, personal projects only), Pandas/NumPy (strong)
- **Infra/Data:** Supabase incl. RLS and edge functions (used), AWS (familiar) [CONFIRM]

## Never claim
- nothing
"""


def test_profile_skills_strips_annotations():
    from src.resume import profile_skills
    assert profile_skills(_PROFILE) == ["Python", "Go", "C++", "LLM pipelines", "structured extraction",
                                        "PyTorch", "Pandas", "NumPy", "Supabase", "AWS"]


def test_posting_keywords_uses_posting_wording_and_ignores_the_verb_go():
    from src.resume import posting_keywords
    kws = posting_keywords(_PROFILE, "You'll go deep on large language models in Python and PyTorch.")
    assert kws == ["Python", "large language models (LLM pipelines)", "PyTorch"]
    assert "Go" in posting_keywords(_PROFILE, "Backend in Go.")


def test_coverage_reports_skills_missing_from_the_resume():
    from src.resume import coverage
    r = {"skills": [{"label": "Languages", "items": "Python"}],
         "experience": [{"heading": "X", "subheading": "", "dates": "",
                         "bullets": ["Built an LLM pipeline over 90,000 records."]}]}
    issues = coverage(r, _PROFILE, "Python, LLMs and PyTorch required.")
    assert r["coverage"] == {"matched": 2, "of": 3, "missing": ["PyTorch"]}
    assert "PyTorch" in issues[0]


def test_lint_fixes_safe_things_and_flags_the_rest():
    from src.resume import lint
    r = {"skills": [{"label": "L", "items": "C++ (projects), Python (strong), Supabase (RLS, edge functions)"}],
         "experience": [{"heading": "Intern", "subheading": "", "dates": "Aug 2024-Dec 2024",
                         "bullets": ["utilized Python to build  a tool ,fast",
                                     "Responsible for tests.", "Building a robust thing for us."]}]}
    issues = lint(r)
    e = r["experience"][0]
    assert r["skills"][0]["items"] == "C++, Python, Supabase (RLS, edge functions)"
    assert e["dates"] == "Aug 2024 – Dec 2024"
    assert e["bullets"][0] == "Used Python to build a tool, fast."
    text = issues[0]
    for want in ("weak opener", '"robust"', "pronoun", "past tense"):
        assert want in text


def test_lint_leaves_numbers_and_domains_alone():
    from src.resume import lint
    r = {"experience": [{"heading": "X", "subheading": "", "dates": "",
                         "bullets": ["Processed 90,000+ records for a .edu-only app at 3.5x speed (R²: 0.94)."]}]}
    lint(r)
    assert r["experience"][0]["bullets"][0] == \
        "Processed 90,000+ records for a .edu-only app at 3.5x speed (R²: 0.94)."


def test_lint_is_quiet_on_a_clean_resume():
    from src.resume import lint
    r = {"skills": [{"label": "L", "items": "Python"}],
         "experience": [{"heading": "Intern", "subheading": "", "dates": "Aug 2024 – Dec 2024",
                         "bullets": ["Built a tool.", "Shipped a site.", "Cut costs by 10%."]}]}
    assert lint(r) == []


class _ScriptedLLM:
    """Returns the given drafts in order and records the prompts it saw."""
    def __init__(self, *drafts):
        self.drafts, self.prompts = list(drafts), []

    def json(self, *, prompt, **_kw):
        self.prompts.append(prompt)
        return json.loads(json.dumps(self.drafts.pop(0))) if self.drafts else None


def _draft(bullet: str, skills: str = "Python, PyTorch") -> dict:
    return {"company": "Acme", "job_title": "ML Intern", "name": "Y", "contact": [],
            "education": [], "projects": [], "notes": "ok",
            "skills": [{"label": "L", "items": skills}],
            "experience": [{"heading": "Intern", "subheading": "", "dates": "Aug 2024 – Dec 2024",
                            "bullets": [bullet]}]}


def test_tailor_revises_once_when_checks_find_fixable_issues():
    from src.resume import tailor
    llm = _ScriptedLLM(_draft("Responsible for a robust tool.", "Python"),
                       _draft("Built an LLM pipeline in PyTorch."))
    r = tailor(llm, _PROFILE, company="Acme", title="ML Intern",
               description="Python, PyTorch and LLMs.", model="m")
    assert len(llm.prompts) == 2
    assert "weak opener" in llm.prompts[1] and "PyTorch" in llm.prompts[1]
    assert r["experience"][0]["bullets"] == ["Built an LLM pipeline in PyTorch."]
    assert r["coverage"]["missing"] == [] and "⚠️" not in r["notes"]


def test_tailor_skips_revision_when_clean_and_keeps_draft_if_revision_is_worse():
    from src.resume import tailor
    clean = _ScriptedLLM(_draft("Built an LLM pipeline in PyTorch."))
    tailor(clean, _PROFILE, company="A", title="T", description="Python, PyTorch, LLMs.", model="m")
    assert len(clean.prompts) == 1
    worse = _ScriptedLLM(_draft("Built a tool.", "Python"),
                         _draft("Helped with a robust, innovative tool for us.", "Python"))
    r = tailor(worse, _PROFILE, company="A", title="T", description="Python and PyTorch.", model="m")
    assert r["experience"][0]["bullets"] == ["Built a tool."]


def _cmd(store, tg, tmp_path, text):
    pipeline.handle_message(tg, store, {"message_id": 1, "text": text}, {}, tmp_path)


def test_resume_command_lists_and_resends_from_the_phone(store, tmp_path):
    tg = FakeTG()
    a, b = job("1", company="Acme"), job("2", company="Beta")
    _built(store, tg, tmp_path, a, n=2)
    _built(store, tg, tmp_path, b, n=1)
    _tap(store, tg, f"a:{a.uid}", 555)              # applied to Acme with v2
    tg.docs.clear()

    _cmd(store, tg, tmp_path, "/resume")
    listing = tg.sent[-1][1]
    assert "Acme" in listing and "Beta" in listing and "v2✅" in listing

    _cmd(store, tg, tmp_path, "/resume acme")
    _mid, name, cap, _b = tg.docs[-1]
    assert "v2" in cap and "the one you sent" in cap and "Open posting" in cap

    _cmd(store, tg, tmp_path, "/resume ACME v1")
    assert "v1" in tg.docs[-1][2] and "the one you sent" not in tg.docs[-1][2]

    _cmd(store, tg, tmp_path, "/resume nobody")
    assert "No resume" in tg.sent[-1][1]
    _cmd(store, tg, tmp_path, "/resume acme v9")
    assert "no v9" in tg.sent[-1][1]


def test_gpa_under_floor_is_dropped_unless_the_posting_asks():
    from src.resume import gpa_rule
    def edu(line):
        return {"education": [{"heading": "UC", "subheading": "B.S. CS", "dates": "", "bullets": [line]}]}
    r = edu("GPA: 3.4 | Relevant Coursework: DSA, Databases.")
    gpa_rule(r, "Python, SQL.")
    assert r["education"][0]["bullets"] == ["Relevant Coursework: DSA, Databases."]
    r = edu("GPA: 3.4")
    gpa_rule(r, "Python.")
    assert r["education"][0]["bullets"] == []
    r = edu("GPA: 3.8/4.0 | Coursework: X")
    gpa_rule(r, "Python.")
    assert "3.8" in r["education"][0]["bullets"][0]
    r = edu("GPA: 3.4 | Coursework: X")
    gpa_rule(r, "Minimum GPA of 3.0 required.")
    assert "3.4" in r["education"][0]["bullets"][0]


def test_experience_is_sorted_newest_first_with_incoming_on_top():
    from src.resume import order_experience
    r = {"experience": [{"heading": h, "dates": d} for h, d in [
        ("NLign", "Aug 2026 – Dec 2026"), ("Headstarter", "Jul 2024 – Aug 2024"),
        ("Tenet3", "Aug 2024 – Dec 2024"), ("Fifth Third", "Spring 2027"),
        ("Freelance", "Sep 2024 – Present")]]}
    order_experience(r)
    assert [e["heading"] for e in r["experience"]] == \
        ["Fifth Third", "NLign", "Freelance", "Tenet3", "Headstarter"]


def test_lint_flags_long_skill_lines():
    from src.resume import lint
    r = {"skills": [{"label": "AI/ML", "items": ", ".join(f"s{i}" for i in range(12))}],
         "experience": [{"heading": "I", "subheading": "", "dates": "Aug 2024 – Dec 2024",
                         "bullets": ["Built a tool."]}]}
    assert "AI/ML skills line" in lint(r)[0]


_JD = ("Acme is hiring a Machine Learning Intern. You'll build LLM pipelines in Python and "
       "PyTorch, ship features end to end, and work with a small team. ") * 4


class _LLMOn:
    available, error = True, ""


def _build(monkeypatch, store, tg, tmp_path):
    seen = {}
    def fake_tailor(llm, profile, *, description, **kw):
        seen["desc"] = description
        return {"company": "Acme", "job_title": "ML Intern", "notes": "ok"}
    monkeypatch.setattr(pipeline.resume_mod, "tailor", fake_tailor)
    monkeypatch.setattr(pipeline.resume_mod, "render", lambda d: (b"%PDF x", 1))
    monkeypatch.setattr(pipeline, "get_description", lambda s, j: "")   # page unreadable
    pipeline.build_resumes(tg, store, _LLMOn(), "# profile", None, {}, {}, tmp_path, None)
    return seen


def test_pasted_description_builds_a_resume(store, tmp_path, monkeypatch):
    tg = FakeTG()
    _cmd(store, tg, tmp_path, _JD)
    uid, rec = next(iter(store.jobs.items()))
    assert rec["status"] == "approved" and rec["desc"].startswith("Acme is hiring")
    assert "Got a job description" in tg.sent[-1][1]
    seen = _build(monkeypatch, store, tg, tmp_path)
    assert seen["desc"].startswith("Acme is hiring")
    assert store.jobs[uid]["company"] == "Acme" and store.jobs[uid]["status"] == "ready"
    assert "Open posting" not in tg.docs[-1][2]          # no empty link for pasted jobs


def test_unreadable_link_then_reply_with_description(store, tmp_path, monkeypatch):
    tg = FakeTG()
    _cmd(store, tg, tmp_path, "https://linkedin.com/jobs/view/123")
    _build(monkeypatch, store, tg, tmp_path)               # page can't be read
    ask = tg.sent[-1]
    assert "Reply to this message" in ask[1]
    pipeline.handle_message(tg, store, {"message_id": 2, "text": _JD,
                                        "reply_to_message": {"message_id": ask[0]}}, {}, tmp_path)
    rec = next(iter(store.jobs.values()))
    assert rec["status"] == "approved" and rec["desc"] == _JD.strip() and not rec.get("note")
    seen = _build(monkeypatch, store, tg, tmp_path)
    assert seen["desc"] == _JD.strip() and rec["status"] == "ready"


def test_link_plus_pasted_description_and_short_note(store, tmp_path):
    tg = FakeTG()
    _cmd(store, tg, tmp_path, "https://jobs.x.com/1 " + _JD)
    rec = next(r for r in store.jobs.values() if r["url"] == "https://jobs.x.com/1")
    assert rec["desc"] == _JD.strip() and not rec.get("note")
    _cmd(store, tg, tmp_path, "https://jobs.x.com/2 lean on the ML work")
    rec2 = next(r for r in store.jobs.values() if r["url"] == "https://jobs.x.com/2")
    assert rec2["note"] == "lean on the ML work" and "desc" not in rec2


def test_telegram_retries_a_dropped_connection(monkeypatch):
    import requests
    from src import notify
    calls = []
    class Ok:
        status_code, ok = 200, True
        def json(self):
            return {"result": {"message_id": 9}}
    def flaky(url, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise requests.ConnectionError("Connection reset by peer")
        return Ok()
    monkeypatch.setattr(notify.requests, "post", flaky)
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    assert notify.Telegram("t", "1").send("hi") == 9 and len(calls) == 2
