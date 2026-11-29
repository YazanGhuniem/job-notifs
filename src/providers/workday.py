"""Workday tenants (NVIDIA, Fifth Third, P&G, Etsy, many enterprises).

The only provider needing POST + pagination. Config needs:
    tenant: nvidia
    host:   nvidia.wd5.myworkdayjobs.com
    site:   NVIDIAExternalCareerSite

Rate limiting
-------------
Workday sits behind Cloudflare and throttles hard: roughly a dozen quick
requests and you get 429s. The limit is shared across tenants on the same
cluster, so NVIDIA's paging also blocks Fifth Third's. Two consequences:

* Every Workday request in the process goes through one lock with a minimum
  gap between requests, so boards fetch one at a time even though main.py
  runs providers on a thread pool.
* A 429 waits and retries (15s, 30s, 60s, 60s) instead of failing the board.

Keeping the request count down matters as much
-----------------------------------------------
Workday's searchText is fuzzy. "intern" matches "Internal", "International"
and so on (1,102 of NVIDIA's 2,000 reqs), and "co-op" matches *every* req —
it's split into "co" and "op". Searching pulls most of the board anyway. So:

1. If the board has a job-type facet with an intern/co-op value (NVIDIA's
   "Intern (Fixed Term)", P&G's "Intern/Co-Op (Fixed Term) (Trainee)"),
   filter on that server-side. Workday's own classification, ~12 pages.
2. Otherwise, if the board is small enough, page through all of it. Cheaper
   than three fuzzy searches and can't miss a "Co-op" title.
3. Otherwise fall back to text search.

`search: [...]` in companies.yaml forces text search (mode 3).
"""

from __future__ import annotations

import re
import threading
import time

from ..models import Job
from .base import TIMEOUT, clean, make_session

PAGE = 20          # Workday caps limit at 20 regardless of what you ask for.
MAX_PAGES = 60     # 1,200 jobs per pass — a guard, not a normal stop.
FULL_SCAN_MAX = 1000  # page a whole board without a facet up to this size
DEFAULT_SEARCHES = ["intern", "internship"]

# Measured Nov 2026: ~10-12 requests a minute go through, then 429s for
# 40-70s. Pacing under that is faster overall than tripping it and waiting.
MIN_GAP = 4.0                       # seconds between any two Workday requests
BACKOFF = (15, 30, 60, 60)          # waits after successive 429s

# Facet values that mean "this req is an internship / co-op".
INTERN_FACET_RE = re.compile(r"\bintern|\bco-?op\b", re.I)

_lock = threading.Lock()
_last_request = 0.0
_session = None
# Set once a request is still 429 after every backoff. GitHub Actions runners
# share IPs that Workday blocks from the first request, and the limit is
# shared across tenants — so once one board is shut out, the rest will be too.
# Fail them fast instead of burning ~3 minutes each and risking the job's
# timeout (a cancelled run sends alerts but never saves state).
_blocked = False


class WorkdayBlocked(RuntimeError):
    pass


def _post(api: str, body: dict) -> dict:
    """One paced, rate-limit-aware Workday request. Serialised process-wide."""
    global _last_request, _session, _blocked
    with _lock:
        if _blocked:
            raise WorkdayBlocked("skipped: Workday already rate-limited this run")
        if _session is None:
            _session = make_session(retry_429=False)
        for wait in (*BACKOFF, None):
            gap = _last_request + MIN_GAP - time.monotonic()
            if gap > 0:
                time.sleep(gap)
            r = _session.post(
                api,
                json=body,
                headers={"Content-Type": "application/json"},
                timeout=TIMEOUT,
            )
            _last_request = time.monotonic()
            if r.status_code != 429 or wait is None:
                break
            time.sleep(wait)
        if r.status_code == 429:
            _blocked = True
        r.raise_for_status()
        return r.json()


def _intern_facets(facets: list[dict]) -> dict[str, list[str]]:
    """Find facet values that mark a req as an internship.

    Only looks at job-type style facets — a location called "Great Lakes
    Campus" or a category with "Intern" buried in it must not narrow the
    search. Returns {facetParameter: [value ids]}, or {} if none.
    """
    out: dict[str, list[str]] = {}
    for f in facets:
        param = f.get("facetParameter") or ""
        label = (f.get("descriptor") or "").lower()
        if not (param in ("workerSubType", "Job_Profiles")
                or "type" in label or "profile" in label):
            continue
        ids = [
            v["id"] for v in f.get("values") or []
            if v.get("id") and INTERN_FACET_RE.search(v.get("descriptor") or "")
        ]
        if ids:
            out[param] = ids
    # Two facets that both mean "intern" would AND together and could drop
    # reqs tagged in only one. Prefer the job-type one.
    if "workerSubType" in out:
        return {"workerSubType": out["workerSubType"]}
    return dict(list(out.items())[:1])


def _pages(api: str, facets: dict, search: str, first: dict | None = None):
    """Yield every jobPostings batch for one query."""
    offset, total = 0, None
    for _ in range(MAX_PAGES):
        data = first if (first is not None and offset == 0) else _post(api, {
            "appliedFacets": facets,
            "limit": PAGE,
            "offset": offset,
            "searchText": search,
        })
        batch = data.get("jobPostings") or []
        if not batch:
            return
        # Workday only reports `total` on the first page — every later page
        # says 0. Latch it, or pagination stops after page one.
        if total is None:
            total = data.get("total") or 0
        yield batch
        offset += PAGE
        if len(batch) < PAGE or offset >= total:
            return


def fetch(session, company: str, cfg: dict) -> list[Job]:
    host, tenant, site = cfg["host"], cfg["tenant"], cfg["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"

    searches = cfg.get("search")
    if isinstance(searches, str):
        searches = [searches]

    if searches:
        queries = [({}, s, None) for s in searches]
    else:
        # Unfiltered first page: gives us the facet list and the board size,
        # and doubles as page one of a full scan.
        first = _post(api, {"appliedFacets": {}, "limit": PAGE,
                            "offset": 0, "searchText": ""})
        facets = _intern_facets(first.get("facets") or [])
        if facets:
            queries = [(facets, "", None)]
        elif (first.get("total") or 0) <= FULL_SCAN_MAX:
            queries = [({}, "", first)]
        else:
            queries = [({}, s, None) for s in DEFAULT_SEARCHES]

    jobs: dict[str, Job] = {}
    for facets, search, first_page in queries:
        for batch in _pages(api, facets, search, first_page):
            for j in batch:
                path = j.get("externalPath", "")
                jid = (j.get("bulletFields") or [path])[0]
                if jid in jobs:
                    continue
                jobs[jid] = Job(
                    company=company,
                    title=clean(j.get("title")),
                    url=f"https://{host}/en-US/{site}{path}",
                    job_id=jid,
                    location=j.get("locationsText", ""),
                    posted_at=j.get("postedOn", ""),
                )

    return list(jobs.values())
