"""Data-quality audit: are we collecting the right internships, all of them,
with sane dates, and nothing from a season that's already over?

    python -m tools.audit            # full report (~2 min, read-only)

Nothing is sent and no state is written. Four checks:

1. Board health   — boards that errored, or answered with zero postings
                    (usually a company that moved ATS, like Vercel did).
2. Coverage       — independent cross-check against the SimplifyJobs list:
                    for every company we scrape directly, each current CS/US
                    internship Simplify knows about is looked up in what we
                    fetched, by job id in the URL. Misses are split into
                    "never fetched" (wrong/extra board) vs "fetched but our
                    filter rejected it" (a filter bug).
3. Correctness    — of what we DO keep: past-season titles (should be 0),
                    future or missing posting dates, very old postings.
4. Near-misses    — rejected internships whose titles look technical, for a
                    human to eyeball. New filter gaps show up here first.
"""

from __future__ import annotations

import concurrent.futures as cf
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.filters import Filters, season_over  # noqa: E402
from src.main import fetch_company, make_session  # noqa: E402
from src.models import Job  # noqa: E402
from src.site import parse_date  # noqa: E402

TECH = re.compile(r"\b(software|engineer\w*|develop\w*|data|ai|ml|machine|"
                  r"research\w*|scien\w*|security|cloud|platform|systems?)\b", re.I)


def norm(s: str) -> str:
    return "".join(c for c in (s or "").lower() if c.isalnum())


def ids_in(url: str) -> set[str]:
    return set(re.findall(r"\d{5,}|[0-9a-f]{8}-[0-9a-f-]{27}", url or ""))


def main() -> int:
    filters = Filters(yaml.safe_load((ROOT / "config/filters.yaml").read_text()))
    comp = yaml.safe_load((ROOT / "config/companies.yaml").read_text())
    comp = comp.get("companies", comp)
    comp = {k: v for k, v in comp.items() if v.get("enabled", True)}
    session = make_session()

    print(f"fetching {len(comp)} boards…", flush=True)
    fetched: dict[str, list[Job]] = {}
    errors: dict[str, str] = {}
    with cf.ThreadPoolExecutor(12) as pool:
        for name, jobs, err in pool.map(
                lambda k: fetch_company(session, k, comp[k]), comp):
            if err:
                errors[name] = err
            fetched[name] = jobs

    # 1. board health --------------------------------------------------------
    empty = sorted(k for k, j in fetched.items() if not j and k not in errors)
    print("\n== 1. Board health")
    print(f"   {len(comp) - len(errors) - len(empty)}/{len(comp)} boards returned postings")
    for k, e in sorted(errors.items()):
        print(f"   ✗ ERROR  {k}: {e[:100]}")
    for k in empty:
        print(f"   ∅ EMPTY  {k} ({comp[k].get('ats')}:{comp[k].get('token', '')})"
              " — moved ATS? try tools/discover.py")

    # 2. coverage vs Simplify -----------------------------------------------
    print("\n== 2. Coverage vs SimplifyJobs (companies we scrape directly)")
    feeds = next((v.get("feeds") for v in comp.values()
                  if v.get("ats") == "simplify"), []) or []
    rows = []
    for url in reversed(feeds):            # newest season first
        r = session.get(url, timeout=60)
        if r.ok:
            rows = r.json()
            break
    direct = {norm(v.get("name", k)): k for k, v in comp.items()
              if v.get("ats") not in ("simplify", "hackernews", "yc")}
    tally, misses = Counter(), []
    today = date.today()
    for row in rows:
        key = direct.get(norm(row.get("company_name")))
        terms = [t for t in row.get("terms") or [] if t and t != "N/A"]
        if (not key or not row.get("active") or not terms
                or all(season_over(t, today) for t in terms)):
            continue
        probe = Job(company=row["company_name"], title=row.get("title", ""),
                    url=row.get("url", ""), job_id="probe",
                    location=" | ".join(row.get("locations") or []))
        if not filters.evaluate(probe, comp[key].get("assume_us", False)).ok:
            continue                       # not a CS/US role by our rules
        tally["listed by Simplify"] += 1
        want = ids_in(row.get("url"))
        hit = next((j for j in fetched.get(key, [])
                    if want & (ids_in(j.url) | ids_in(j.job_id))), None)
        if key in errors:
            tally["board errored"] += 1
            misses.append(("board error", key, row["title"], row.get("url", "")))
        elif hit is None:
            tally["never fetched"] += 1
            misses.append(("never fetched", key, row["title"], row.get("url", "")))
        else:
            v = filters.evaluate(hit, comp[key].get("assume_us", False))
            if v.ok:
                tally["found ✓"] += 1
            else:
                tally["filtered out"] += 1
                misses.append((f"filtered: {v.reason}", key, hit.title, hit.location))
    n = tally["listed by Simplify"] or 1
    print(f"   {tally['found ✓']}/{tally['listed by Simplify']} found "
          f"({100 * tally['found ✓'] // n}%)   " +
          "  ".join(f"{k}: {v}" for k, v in tally.items()
                    if k not in ("found ✓", "listed by Simplify")))
    for why, key, title, extra in sorted(misses):
        print(f"   - [{why}] {key}: {title[:70]}  {extra[:60]}")

    # 3. correctness of what we keep ----------------------------------------
    print("\n== 3. Correctness of kept jobs")
    kept, rejected = [], []
    for key, jobs in fetched.items():
        for j in jobs:
            v = filters.evaluate(j, comp[key].get("assume_us", False))
            (kept if v.ok else rejected).append((j, v))
    soon = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()
    year_ago = (today - timedelta(days=365)).isoformat()
    past = [j for j, _ in kept if season_over(j.title, today)]
    future = [j for j, _ in kept if parse_date(j.posted_at) > soon]
    undated = Counter(j.ats or "?" for j, _ in kept if not parse_date(j.posted_at))
    old = [j for j, _ in kept if "" < parse_date(j.posted_at) < year_ago]
    print(f"   {len(kept)} kept")
    print(f"   past-season titles: {len(past)}   (must be 0)")
    print(f"   future posting dates: {len(future)}   (must be 0)")
    for j in past + future:
        print(f"     ! {j.company}: {j.title[:70]} [{j.posted_at}]")
    print(f"   no posting date (site shows first-seen instead): "
          f"{sum(undated.values())}  {dict(undated)}")
    print(f"   posted over a year ago: {len(old)}  (evergreen reqs — check "
          "titles name a current season)")
    for j in old[:10]:
        print(f"     · {parse_date(j.posted_at)} {j.company}: {j.title[:70]}")

    # 4. near-misses --------------------------------------------------------
    near = sorted({(v.reason, j.company, j.title) for j, v in rejected
                   if v.reason in ("no-cs-signal", "non-cs-discipline")
                   and TECH.search(j.title)})
    print(f"\n== 4. Rejected but technical-sounding ({len(near)}) — eyeball these")
    for reason, co, title in near:
        print(f"   [{reason}] {co}: {title[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
