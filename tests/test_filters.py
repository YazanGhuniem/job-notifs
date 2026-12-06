"""Filter regression tests.

These lock in the tricky cases found while tuning against ~16k real postings.
Run: python -m tests.test_filters   (or: pytest tests/)
"""

from datetime import date
from pathlib import Path

import yaml

from src.filters import Filters
from src.models import Job

ROOT = Path(__file__).resolve().parent.parent
F = Filters(yaml.safe_load((ROOT / "config" / "filters.yaml").read_text()))


def job(title, location="San Francisco, CA", department=""):
    return Job(company="Test", title=title, url="", job_id="1",
               location=location, department=department)


# (title, should_match, why)
TITLES = [
    # --- should match -----------------------------------------------------
    ("Software Engineer Intern", True, "the basic case"),
    ("Software Development Engineer Internship - Fall 2026 (US)", True, ""),
    ("Machine Learning Intern/Co-op (Fall, 2026)", True, ""),
    ("AI/ML Scientist Intern, AIMS AI Foundations (PhD)", True, ""),
    ("Data Science Intern", True, ""),
    ("Backend Engineering Intern", True, ""),
    ("Firmware Intern [Fall 2026]", True, "embedded software counts"),
    ("Research Internship (Fall, 2026)", True, "AI-lab research internship"),
    ("Video Algorithms Intern, Video Coding", True, ""),
    ("Forward Deployed Software Engineer, Internship", True, ""),
    ("Security Engineer Intern", True, ""),
    ("Site Reliability Engineering Co-op", True, ""),
    ("iOS Engineer Intern", True, ""),
    ("Fall 2026 Software Engineering Internship/Co-op", True, ""),
    ("ML Intern, Silicon Architecture", True, "override beats the silicon veto"),
    ("Software Engineer Intern, Supply Chain", True, "override beats veto"),

    # Enterprise/bank naming — these employers rarely put "software" in a
    # title, so the CS gate has to recognize IT / rotational-program wording.
    ("Information Technology Leadership Program Intern", True, ""),
    ("2027 IT Intern - Cincinnati", True, ""),
    ("Technology Development Program Intern", True, ""),
    ("2027 Technology Co-Op", True, ""),
    ("Information Security Intern", True, ""),
    ("Enterprise Data Intern", True, ""),

    # P&G. Its CS-relevant co-ops are titled "R&D Engineer", and embedded
    # roles rarely say "software" in the title.
    ("University of Cincinnati R&D Engineer Co-op", True, "R&D counts"),
    ("Purdue University R&D Engineer Co-op- Purdue Students Graduating in "
     "2028/2029 ONLY", True, ""),
    ("Research & Development Co-op - Summer 2027", True, ""),
    ("Embedded Systems Engineering Intern", True, "bare 'embedded'"),
    ("Embedded Engineer Co-op (Spring 2027)", True, ""),
    ("RTOS Intern", True, ""),

    # --- should NOT match -------------------------------------------------
    # ...but the bank patterns must not drag in the finance side of a bank.
    ("2027 Financial Audit Intern", False, "audit is out of scope"),
    ("2027 IT Audit Intern", False, "audit, despite the 'IT'"),
    ("Risk Internship Program - May 2027", False, ""),
    ("Investment Banking Summer Analyst", False, ""),
    ("Wealth Management Intern", False, ""),
    ("Internal Tools Engineer", False, "word-boundary trap: 'Intern'al"),
    ("International Payments Analyst", False, "word-boundary trap"),
    ("2027 Mechanical Engineer Intern", False, "generic match + veto"),
    ("2027 Electrical Engineer Intern", False, ""),
    ("Naval Architect Co-op - Winter 2027", False, ""),
    ("Technical Support Engineer Intern", False, "support, not dev"),
    ("Marketing Intern", False, ""),
    ("Sales Project Manager Intern (AI Innovation)", False, "AI in a sales role"),
    ("Product Management Intern (Summer 2027)", False, "PM is out of scope"),
    ("Recruiting Coordinator, Intern Program", False, ""),
    ("Intern Program Manager", False, "runs the program, isn't in it"),
    ("Apprentice Weld Support Technician", False, ""),
    ("Governance, Risk, and Compliance Intern", False, ""),
    ("UX Research Intern", False, "research, but not CS research"),
    ("Software Engineer II", False, "not an internship"),
    ("People Operations Apprentice", False, ""),

    # European gender tags. These reqs are never US, and their Workday
    # location often collapses to "2 Locations" where the location gate has
    # to fail open — so the title is the only thing that can catch them.
    ("IT Internship (m/f/d)", False, "German posting"),
    ("Internship or Thesis - Research & Development (m/f/d)", False, ""),
    ("Process & Engineering Internship/Thesis (m/w/d)", False, ""),
    ("Car Fleet Operations Internship (m/f/x)", False, ""),
    ("Apprenti Ingenieur HSE / HSE Engineer Apprentice (H/F/X)", False, ""),
    ("Engineering Internship - P&G CDMX Plants", False, "CDMX = Mexico City"),
    # ...but a US posting that merely has parentheses must survive.
    ("Software Engineer Intern (Summer 2027)", True, ""),
    ("Data Science Intern (Fall 2026)", True, ""),
]

LOCATIONS = [
    ("San Francisco, CA", True),
    ("US, CA, Santa Clara", True),
    ("Los Gatos,California,United States of America", True),
    ("Seattle, Washington, USA", True),
    ("Austin, TX", True),
    ("Washington, D.C.", True),
    ("New York, NY (HQ) | San Francisco, CA | USA | Remote", True),
    ("Warsaw, Poland | New York, NY", True, ),
    ("San Francisco, CA; New York, NY", True),
    ("", True, ),
    ("Remote", True),
    ("3 Locations", True),
    ("Multiple Locations", True),
    ("Belgrade | Serbia", False),
    ("Bangalore, India", False),
    ("London, United Kingdom", False),
    ("Toronto, Ontario, Canada", False),
    ("Sydney, Australia", False),
    ("Zurich, Switzerland", False),
    ("Tel Aviv", False),
    ("Cluj-Napoca", False),
    ("Dublin, Ireland | London", False),
    # P&G writes its plants as unpunctuated names with no state.
    ("CINCINNATI GENERAL OFFICES", True),
    ("MASON BUS AND INNOVATION CTR", True),
    ("BOSTON GO & TECH CENTER", True),
    ("IOWA CITY PLANT", True),
    ("MEXICO CITY GENERAL OFFICE", False),
    ("SCHWALBACH GO & TECH CENTER", False),
    ("KUALA LUMPUR GENERAL OFFICE", False),
    # Cambridge is in US_CITIES for Cambridge, MA. The UK one must not ride
    # along — 9 Apple/Microsoft/Meta reqs did, Nov 2026.
    ("Cambridge, UK", False),
    ("Cambridge, U.K.", False),
    ("Cambridge, England", False),
    ("Edinburgh, Scotland", False),
    ("Cambridge, MA", True),
    ("Cambridge, Massachusetts", True),
    # ...and the token-only "uk" check must not fire inside a US city.
    ("Milwaukee, WI", True),
    ("Boston, MA (New England)", True),
    ("Cambridge, UK | Cambridge, MA", True),
]


AREAS = [
    # (location, targeted areas, should_match, why)
    ("New York, NY", ["new york"], True, ""),
    ("Brooklyn, New York", ["new york"], True, "suburb expansion"),
    ("Jersey City, NJ", ["new york"], True, "NYC metro"),
    ("San Francisco, CA • New York, NY", ["new york"], True, "any office counts"),
    ("Seattle, WA | Menlo Park, CA | NYC", ["new york"], True, "'nyc' alias"),
    ("San Francisco, CA", ["new york"], False, "US, but wrong metro"),
    ("Austin, TX", ["new york"], False, ""),
    ("Sunnyvale, CA", ["san francisco"], True, "Bay Area expansion"),
    ("CINCINNATI GENERAL OFFICES", ["cincinnati"], True, "P&G HQ"),
    ("MASON BUS AND INNOVATION CTR", ["cincinnati"], True, ""),
    ("Cincinnati, OH", ["new york", "cincinnati"], True, "multiple areas"),
    # No geography to judge — fail open, exactly like the US gate.
    ("Remote", ["new york"], True, "can't rule it out"),
    ("3 Locations", ["new york"], True, ""),
    ("", ["new york"], True, ""),
    ("Remote | Austin, TX", ["new york"], False, "one segment is judgeable"),
    # Substring traps.
    ("Germany", ["new york"], False, "'ny' inside Germany"),
    ("Albany, NY", ["new york"], False,
     "areas are metros, not states — Albany is 150mi from NYC"),
    # Targeting off = everything passes.
    ("Austin, TX", [], True, "no areas configured"),
]


def test_areas():
    import copy

    base = yaml.safe_load((ROOT / "config" / "filters.yaml").read_text())
    failures = []
    for loc, areas, expected, why in AREAS:
        cfg = copy.deepcopy(base)
        cfg["location"]["areas"] = areas
        got = Filters(cfg).area_ok(loc)
        if got != expected:
            failures.append(f"  {loc!r} vs {areas}: expected {expected}, "
                            f"got {got}{'  <- ' + why if why else ''}")
    assert not failures, "area filter:\n" + "\n".join(failures)


def test_titles():
    failures = []
    for title, expected, why in TITLES:
        # Pinned date: the table names Fall 2026 roles, which the season gate
        # would (correctly) start dropping once 2026 is over.
        got = F.evaluate(job(title), today=date(2026, 6, 1)).ok
        if got != expected:
            failures.append(f"  {title!r}: expected {expected}, got {got}"
                            f"{'  <- ' + why if why else ''}")
    assert not failures, "title filter:\n" + "\n".join(failures)


def test_locations():
    failures = []
    for loc, expected in LOCATIONS:
        got = F.location_ok(loc)
        if got != expected:
            failures.append(f"  {loc!r}: expected {expected}, got {got}")
    assert not failures, "location filter:\n" + "\n".join(failures)


def test_assume_us_bypasses_location():
    j = job("Software Engineer Intern", location="Flexible - Any SpaceX Site")
    assert not F.evaluate(j).ok
    assert F.evaluate(j, assume_us=True).ok


def test_company_caps_keep_newest():
    import copy
    from src.filters import Verdict
    cfg = copy.deepcopy(yaml.safe_load((ROOT / "config" / "filters.yaml").read_text()))
    cfg["company_caps"] = {"tiktok": 2}
    f = Filters(cfg)
    mk = lambda co, jid, d: (Job(company=co, title="SWE Intern", url="",
                                 job_id=jid, posted_at=d), Verdict(True))
    matches = [mk("TikTok", "a", "2026-11-01"), mk("Meta", "m", "2026-01-01"),
               mk("TikTok", "b", "2026-11-20"), mk("TikTok", "c", ""),
               mk("TikTok", "d", "2026-11-10")]
    kept, dropped = f.apply_caps(matches)
    assert [j.job_id for j, _ in kept] == ["m", "b", "d"], kept
    assert sorted(j.job_id for j, _ in dropped) == ["a", "c"]


def test_uid_is_stable_across_title_edits():
    a = Job(company="X", title="SWE Intern", url="", job_id="99")
    b = Job(company="X", title="SWE Intern (Summer 2027)", url="", job_id="99")
    assert a.uid == b.uid


# --- data-correctness fixes (Dec 2026 audit) --------------------------------

def test_season_end_parsing():
    from src.filters import season_end
    assert season_end("Software Engineer Intern") is None
    assert season_end("SWE Intern (Summer 2027)") == date(2027, 8, 31)
    assert season_end("2027 Summer Intern, MS/PhD") == date(2027, 8, 31)
    assert season_end("Intern (Fall 2025/Summer 2026)") == date(2026, 8, 31)
    assert season_end("Intern - Winter/Spring 2027") == date(2027, 5, 31)
    assert season_end("Firmware Intern [Winter 2027]") == date(2028, 4, 30)
    assert season_end("Software Engineering Intern (2027)") == date(2027, 12, 31)
    assert season_end("Intern, req 2026.11") is None, "not a year"


def test_past_season_dropped():
    dec = date(2026, 12, 5)
    v = F.evaluate(job("Software Engineer Intern (Fall 2025/Summer 2026)"), today=dec)
    assert (v.ok, v.reason) == (False, "past-season")
    assert F.evaluate(job("Full Stack Engineer, Intern Summer 2026"), today=dec).reason == "past-season"
    assert F.evaluate(job("Software Engineer Intern (Summer 2027)"), today=dec).ok
    assert F.evaluate(job("2026 Fall Software Engineering Intern"), today=dec).ok, "fall runs to Dec 31"
    assert F.evaluate(job("Software Engineering Intern (2026-2027)"), today=dec).ok, "any future year keeps it"
    assert F.evaluate(job("Software Engineer Intern"), today=dec).ok, "no year = keep"


def test_audit_misses_now_match():
    for title, dept in [
        ("2027 Applied Science Internship - Gen AI & Large Language Models - "
         "United States, PhD Student Science Recruiting", "Applied Science"),
        ("Area Manager Intern - Summer 2027 (California), University Recruiting", ""),
        ("AI Engineering Intern, Operational Safety [Summer 2027]",
         "Safety Policy and Strategy"),
        ("Member of Technical Staff, Intern", ""),
        ("Full Stack Engineer Intern", ""),
        ("Enterprise Security Intern (Summer 2027)", ""),
        ("Finance AI Engineer Intern", ""),
        ("2027 Summer Intern, MS/PhD, Research, Perception Foundation Models", ""),
    ]:
        expect = not title.startswith("Area Manager")
        got = F.evaluate(job(title, department=dept), today=date(2026, 12, 5)).ok
        assert got == expect, (title, got)
    # still vetoed
    assert not F.evaluate(job("Sourcing Recruiter Intern")).ok
    assert not F.evaluate(job("Engineering Intern", department="Mechanical")).ok, \
        "department still vetoes when it supplied no CS signal of its own"


def test_us_shorthand_beats_foreign_offices():
    assert F.location_ok("NY, SF, London (UK) & Toronto (CA) (In-Person)")
    assert not F.location_ok("London (UK) & Toronto (CA)")


def test_still_listed_jobs_are_never_pruned(tmp_path):
    from src.state import State
    st = State(tmp_path / "s.json")
    st.seen = {"old_open": "2026-01-01T00:00:00+00:00",
               "old_gone": "2026-01-01T00:00:00+00:00"}
    st.touch(["old_open"])
    st.save()
    st2 = State(tmp_path / "s.json")
    assert st2.has_seen("old_open"), "still listed -> must not re-alert"
    assert not st2.has_seen("old_gone")
    assert st2.seen["old_open"].startswith("2026-01-01"), "first-seen kept"


def test_empty_board_alerts_once_after_a_week(tmp_path):
    from src.state import State
    st = State(tmp_path / "s.json")
    assert not st.record_count("vercel", 0)
    st.empty["vercel"] = "2026-01-01"
    assert st.record_count("vercel", 0)
    assert not st.record_count("vercel", 0), "only once"
    assert not st.record_count("vercel", 5) and "vercel" not in st.empty


def test_simplify_stale_rows():
    import time
    from src.providers.simplify import _stale
    old = time.time() - 200 * 86400
    new = time.time() - 10 * 86400
    assert _stale({"terms": ["Summer 2025"], "date_posted": old})
    assert not _stale({"terms": ["Summer 2025"], "date_posted": new}), \
        "fresh row with a stale tag is kept"
    assert not _stale({"terms": ["Summer 2025", "Summer 2099"], "date_posted": old})
    assert not _stale({"terms": ["N/A"], "date_posted": old})


if __name__ == "__main__":
    passed = failed = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"PASS  {name}")
            passed += 1
        except AssertionError as e:
            print(f"FAIL  {name}\n{e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
