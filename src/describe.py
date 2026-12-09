"""Get the full text of a job posting, for fit scoring and resume tailoring.

Cheapest source first:
  1. Already on the job (Ashby, Lever, HN and YC hand it to us for free).
  2. Greenhouse's per-job API (the list endpoint omits bodies).
  3. The posting page itself: embedded app data (YC's Inertia props, Apple's
     React Router hydration JSON), schema.org JobPosting JSON-LD (Workday,
     iCIMS, SmartRecruiters and most career sites emit it), else visible text.

Returns "" when nothing usable comes back. Callers must cope with that —
JS-only pages give us nothing, and scoring then falls back to the title.
"""

from __future__ import annotations

import html
import json
import re

MAX_CHARS = 14000
GH_JOB = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{id}"

_LD_RE = re.compile(
    r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)


def _strip(markup: str) -> str:
    t = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ",
               markup or "")
    t = re.sub(r"(?i)<br\s*/?>|</(p|li|div|h\d)>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def _from_json_ld(page: str) -> str:
    for block in _LD_RE.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for it in items:
            if isinstance(it, dict) and it.get("@type") == "JobPosting":
                desc = _strip(html.unescape(it.get("description") or ""))
                if len(desc) > 200:
                    return desc
    return ""


def _from_inertia(page: str) -> str:
    """YC's job pages embed {job, company} JSON in a data-page attribute."""
    m = re.search(r'data-page="([^"]+)"', page)
    if not m:
        return ""
    try:
        props = json.loads(html.unescape(m.group(1))).get("props") or {}
    except ValueError:
        return ""
    job, co = props.get("job") or {}, props.get("company") or {}
    if not job.get("description"):
        return ""
    parts = [f"{job.get('title', '')} at {co.get('name', '')}: {co.get('one_liner', '')}",
             _strip(job.get("description") or ""),
             f"Skills: {', '.join(job.get('skills') or [])}" if job.get("skills") else "",
             f"Visa: {job.get('visa')}" if job.get("visa") else "",
             f"About the company: {_strip(co.get('long_description') or '')}"]
    return "\n".join(p for p in parts if p)


_HYDRATION_RE = re.compile(
    r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\(("(?:[^"\\]|\\.)*")\)')


def _from_router_hydration(page: str) -> str | None:
    """Apple's job pages are client-rendered; the posting rides along as
    React Router hydration JSON. Returns None if the page isn't one of these,
    "" if it is but holds no job (the role is gone), else the posting text."""
    m = _HYDRATION_RE.search(page)
    if not m:
        return None
    try:
        data = json.loads(json.loads(m.group(1)))
    except ValueError:
        return None
    job = ((data.get("loaderData") or {}).get("jobDetails") or {}).get("jobsData") or {}
    if not isinstance(job, dict) or not (job.get("description") or job.get("jobSummary")):
        return ""
    parts = [job.get("postingTitle") or "",
             _strip(job.get("jobSummary") or ""),
             _strip(job.get("description") or ""),
             "Minimum qualifications:\n" + _strip(job["minimumQualifications"])
             if job.get("minimumQualifications") else "",
             "Preferred qualifications:\n" + _strip(job["preferredQualifications"])
             if job.get("preferredQualifications") else ""]
    return "\n\n".join(p for p in parts if p)


def get_description(session, job) -> str:
    """job: a models.Job or a tracker record dict with the same fields."""
    g = (lambda k: getattr(job, k, "")) if not isinstance(job, dict) \
        else (lambda k: job.get(k, ""))

    if g("description"):
        return g("description")[:MAX_CHARS]

    try:
        if g("ats") == "greenhouse" and g("board") and g("job_id"):
            r = session.get(GH_JOB.format(token=g("board"), id=g("job_id")),
                            timeout=20)
            if r.ok:
                text = _strip(html.unescape(r.json().get("content") or ""))
                if text:
                    return text[:MAX_CHARS]

        url = g("url")
        if not url:
            return ""
        r = session.get(url, timeout=20, headers={"Accept": "text/html"})
        if not r.ok or "html" not in r.headers.get("Content-Type", "html"):
            return ""
        hydrated = _from_router_hydration(r.text)
        if hydrated is not None:          # Apple: the posting, or "" if it's gone
            return hydrated[:MAX_CHARS]
        text = _from_inertia(r.text) or _from_json_ld(r.text) or _strip(r.text)
        # A JS shell page strips down to a few hundred chars of nav junk.
        return text[:MAX_CHARS] if len(text) > 400 else ""
    except Exception:  # noqa: BLE001 - description is best-effort
        return ""
