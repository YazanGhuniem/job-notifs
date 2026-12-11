"""Generate the static page published to GitHub Pages.

Writes docs/jobs.json (data) and docs/index.html (viewer). The workflow commits
both every run, so the page tracks the notifier automatically.

Posted dates arrive in five different shapes across the providers — ISO
strings, epoch seconds, epoch milliseconds, "December 3, 2025", and Workday's
useless "Posted 30+ Days Ago" — so everything is normalised to YYYY-MM-DD here,
falling back to the date we first saw the job when the provider gives us
nothing usable.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import ledger
from .vault import encrypt

MONTHS = {
    m: i + 1
    for i, m in enumerate(
        "january february march april may june july august september "
        "october november december".split()
    )
}

_TEXT_DATE = re.compile(r"([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})")


def parse_date(raw: str) -> str:
    """Best-effort normalise a provider date to YYYY-MM-DD. '' if unknown."""
    if not raw:
        return ""
    raw = str(raw).strip()

    if raw.isdigit():
        n = int(raw)
        # Epoch milliseconds vs seconds.
        if n > 10_000_000_000:
            n //= 1000
        try:
            return datetime.fromtimestamp(n, timezone.utc).strftime("%Y-%m-%d")
        except (OSError, ValueError, OverflowError):
            return ""

    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except ValueError:
        pass

    m = _TEXT_DATE.search(raw)
    if m and m.group(1).lower() in MONTHS:
        try:
            return datetime(
                int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))
            ).strftime("%Y-%m-%d")
        except ValueError:
            return ""

    # e.g. Workday's "Posted 30+ Days Ago" — no date recoverable.
    return ""


def build(matches: list[tuple], state, out_dir: Path,
          priority: dict | None = None) -> int:
    """matches: list of (Job, Verdict). priority: {uid: "NYC"/"California"}.
    Returns number of jobs written."""
    priority = priority or {}
    rows = []
    for job, verdict in matches:
        first_seen = (state.seen.get(job.uid) or "")[:10]
        rows.append(
            {
                "id": job.uid,
                "pri": priority.get(job.uid, ""),
                "src": job.ats,
                "title": job.title,
                "company": job.company,
                "location": job.location,
                "url": job.url,
                # So a resume asked for on the site can fetch the full posting.
                "board": job.board,
                "jid": job.job_id,
                "posted": parse_date(job.posted_at) or first_seen,
                "found": first_seen,
                "phd": verdict.is_phd,
            }
        )

    # Newest first; jobs with no date sink to the bottom rather than the top.
    rows.sort(key=lambda r: (r["posted"] or "0000-00-00", r["company"]), reverse=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(rows),
        "jobs": rows,
    }
    (out_dir / "jobs.json").write_text(json.dumps(payload, indent=1))
    (out_dir / "index.html").write_text(PAGE)
    (out_dir / ".nojekyll").write_text("")
    return len(rows)


def write_private(store, out_dir: Path) -> bool:
    """docs/private.json: your fit scores + tracker, encrypted with the site
    passphrase so the page can show them after you unlock it. Rewritten only
    when the content changes (each rewrite is a new incompressible blob)."""
    if not store.persistent:
        return False
    keep = ("company", "title", "url", "location", "status", "history",
            "resume_file", "resume_name", "fit", "note", "priority",
            "first_seen", "applied_with", "applied_at", "err", "err_at")
    vkeep = ("v", "file", "text", "name", "at", "src", "note", "pages")

    def row(r: dict) -> dict:
        out = {k: r.get(k) for k in keep if r.get(k) not in (None, "")}
        vs = ledger.versions(r)
        if vs:
            out["resumes"] = [{k: v[k] for k in vkeep if v.get(k) not in (None, "")}
                              for v in vs]
        return out

    payload = {
        "fit": {u: [f.get("s"), f.get("st", ""), f.get("g", "")]
                for u, f in store.fit.items()},
        "jobs": {u: row(r) for u, r in store.jobs.items()},
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = out_dir / "private.json"
    if store.data.get("site_hash") == digest and path.exists():
        return False
    out_dir.mkdir(parents=True, exist_ok=True)
    env = encrypt(raw, store.passphrase)
    env["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    path.write_text(json.dumps(env))
    store.data["site_hash"] = digest
    return True


PAGE = (Path(__file__).parent / "page.html").read_text()
