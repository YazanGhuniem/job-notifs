"""Hacker News "Ask HN: Who is hiring?" — the monthly startup hiring thread.

Read through HN's official Algolia search API (no scraping, no auth). Each
top-level comment is one company's post, conventionally headed

    Company | Role(s) | Location | ONSITE/REMOTE | ...

Only posts that mention interns/co-ops are kept. The comment body is the job
description, which makes these some of the best-scored jobs we get.

cfg:
  months: 2   # how many recent threads to read (posts stay open for weeks)
"""

from __future__ import annotations

import html
import re

from ..models import Job
from .base import TIMEOUT

SEARCH = ("https://hn.algolia.com/api/v1/search_by_date"
          "?tags=story,author_whoishiring&hitsPerPage=10")
ITEM = "https://hn.algolia.com/api/v1/items/{id}"
HN_URL = "https://news.ycombinator.com/item?id={id}"

INTERN_RE = re.compile(r"\b(intern(s|ship|ships)?|co-?op)\b", re.I)
# A header segment that reads like a place rather than a role.
LOCATION_HINT = re.compile(
    r"\b(remote|onsite|on-site|hybrid|[A-Z]{2}\b|nyc|new york|san francisco|sf|"
    r"bay area|los angeles|seattle|boston|austin|usa|us\b|united states)",
    re.I,
)
ROLE_HINT = re.compile(
    r"\b(engineer|engineering|developer|intern|scientist|researcher|swe|ml|ai|data|"
    r"software|backend|frontend|full[- ]?stack|infra)", re.I)
# Same, minus "intern": does a segment name an actual discipline?
DISCIPLINE = re.compile(
    r"\b(engineer|engineering|developer|scientist|researcher|swe|ml|ai|data|"
    r"software|backend|frontend|full[- ]?stack|infra|machine learning)", re.I)


def _text(comment_html: str) -> str:
    t = re.sub(r"<p>", "\n", comment_html or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return html.unescape(re.sub(r"[ \t]+", " ", t)).strip()


def parse_post(text: str) -> tuple[str, str, str] | None:
    """(company, title, location) from a post, or None if it isn't an
    internship post. Pure function so it can be unit-tested."""
    if not INTERN_RE.search(text):
        return None
    header = text.split("\n", 1)[0]
    segs = [s.strip() for s in re.split(r"\s+\|\s+|\s+\|\s*|\s*\|\s+", header)
            if s.strip()]
    if len(segs) < 2:
        return None
    company = re.sub(r"\s*\(.*?\)\s*$", "", segs[0])[:60]

    role_segs = [s for s in segs[1:] if ROLE_HINT.search(s)
                 and not s.lower().startswith(("http", "www"))]
    intern_seg = next((s for s in segs[1:] if INTERN_RE.search(s)), "")
    discipline = next((s for s in role_segs if DISCIPLINE.search(s)
                       and not INTERN_RE.search(s)), "")
    if intern_seg and DISCIPLINE.search(intern_seg):
        title = intern_seg                      # "Software Engineering Intern"
    elif discipline:
        title = f"{discipline} (Intern)"        # role named elsewhere in header
    else:
        # "Full time + Internships", or interns only mentioned in the body.
        title = "Software Engineering Intern"
    loc_segs = [s for s in segs[1:] if LOCATION_HINT.search(s)
                and s not in role_segs]
    location = " | ".join(loc_segs[:3])
    return company, title[:120], location


def fetch(session, company: str, cfg: dict) -> list[Job]:
    r = session.get(SEARCH, timeout=TIMEOUT)
    r.raise_for_status()
    threads = [h for h in r.json().get("hits", [])
               if (h.get("title") or "").lower().startswith("ask hn: who is hiring")]
    threads = threads[: int(cfg.get("months", 2))]
    if not threads:
        raise RuntimeError("no Who is hiring thread found")

    jobs: dict[str, Job] = {}
    # Threads come newest first, so the first post seen per company+role wins.
    # Keying the id on company+role (not the comment id) stops a company that
    # reposts every month from alerting every month.
    for t in threads:
        item = session.get(ITEM.format(id=t["objectID"]), timeout=TIMEOUT * 2)
        item.raise_for_status()
        for c in item.json().get("children") or []:
            text = _text(c.get("text") or "")
            parsed = parse_post(text)
            if not parsed:
                continue
            co, title, loc = parsed
            key = re.sub(r"[^a-z0-9]+", "-", f"{co} {title}".lower()).strip("-")
            if key in jobs:
                continue
            jobs[key] = (Job(
                company=co,
                title=title,
                url=HN_URL.format(id=c["id"]),
                job_id=f"hn-{key}",
                location=loc,
                department="Software Engineering",
                posted_at=c.get("created_at") or "",
                description=text[:12000],
            ))
    return list(jobs.values())
