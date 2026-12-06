"""Y Combinator's public job board (ycombinator.com/jobs).

The pages are server-rendered with their data embedded as JSON in a
`data-page` attribute, so no browser is needed. We read the dedicated
internships page plus the engineering/science role pages for the NYC/CA
metros, and let the normal filters pick out the internships.

Postings whose company was last active a year or more ago are skipped — YC
leaves stale listings up for a long time.

cfg:
  pages: [...]   # optional override of PAGES below (paths under /jobs etc.)
"""

from __future__ import annotations

import html
import json
import re

from ..models import Job
from .base import TIMEOUT

BASE = "https://www.ycombinator.com"
PAGES = [
    "/internships",
    "/jobs/role/software-engineer",
    "/jobs/role/software-engineer/san-francisco",
    "/jobs/role/software-engineer/new-york",
    "/jobs/role/software-engineer/los-angeles",
    "/jobs/role/science",
]
DATA_RE = re.compile(r'data-page="([^"]+)"')


def parse_page(page_html: str) -> list[dict]:
    m = DATA_RE.search(page_html)
    if not m:
        return []
    props = json.loads(html.unescape(m.group(1))).get("props") or {}
    return props.get("jobPostings") or []


def fetch(session, company: str, cfg: dict) -> list[Job]:
    jobs: dict[str, Job] = {}
    reached = 0
    for path in cfg.get("pages") or PAGES:
        r = session.get(BASE + path, timeout=TIMEOUT,
                        headers={"Accept": "text/html"})
        if r.status_code != 200:
            continue
        reached += 1
        for p in parse_page(r.text):
            if "year" in str(p.get("lastActive") or ""):
                continue
            jid = str(p.get("id") or "")
            if not jid or jid in jobs:
                continue
            title = p.get("title") or ""
            # YC titles are often just "Intern"; the type field is reliable.
            if p.get("type") == "Internship" and not re.search(
                    r"\bintern", title, re.I):
                title = f"{title} Intern".strip()
            desc = " · ".join(str(x) for x in (
                p.get("companyOneLiner"), p.get("roleSpecificType"),
                p.get("salaryRange"), p.get("minExperience"), p.get("visa"),
                ", ".join(p.get("skills") or []),
            ) if x)
            jobs[jid] = Job(
                company=p.get("companyName") or "YC startup",
                title=title,
                url=BASE + (p.get("url") or ""),
                job_id=f"yc-{jid}",
                location=(p.get("location") or "").replace(" / ", " | "),
                department=f"{p.get('prettyRole') or ''} {p.get('roleSpecificType') or ''}".strip(),
                posted_at=p.get("createdAt") or "",
                raw_text=f"YC {p.get('companyBatchName') or ''}",
                description=desc,
            )
    if not reached:
        raise RuntimeError("no YC jobs page reachable")
    return list(jobs.values())
