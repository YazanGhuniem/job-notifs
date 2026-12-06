"""Persistent state: which jobs we've already told the user about.

Committed back to the repo by CI each run, so it survives across runs.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 120
# Alert once when a company has failed this many runs in a row, so a broken
# token surfaces instead of the company silently going dark.
FAILURE_ALERT_THRESHOLD = 5
# Alert once when a board that answers fine has listed nothing at all for this
# many days — the usual sign it moved to a different ATS (Vercel did) and we're
# polling an abandoned, empty board.
EMPTY_ALERT_DAYS = 7


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class State:
    def __init__(self, path: Path):
        self.path = path
        self.seen: dict[str, str] = {}
        # uid -> date it was last seen still listed. `seen` keeps the FIRST
        # sighting (the site shows it as "found"); pruning goes by this one,
        # so a posting that stays open for months is never forgotten and
        # re-alerted as new.
        self.last: dict[str, str] = {}
        # company -> date its board first came back empty (cleared on any hit)
        self.empty: dict[str, str] = {}
        self.failures: dict[str, int] = {}
        self.alerted: list[str] = []
        self._load()

    @property
    def is_bootstrap(self) -> bool:
        """True on the very first run — nothing has ever been recorded."""
        return not self.seen

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError):
            # A corrupt state file would otherwise re-notify everything. Treat
            # it as a fresh bootstrap instead of blasting the user.
            return
        self.seen = data.get("seen", {})
        self.last = data.get("last", {})
        self.empty = data.get("empty", {})
        self.failures = data.get("failures", {})
        self.alerted = data.get("alerted", [])

    def has_seen(self, uid: str) -> bool:
        return uid in self.seen

    def mark_seen(self, uid: str) -> None:
        self.seen.setdefault(uid, _now())

    def touch(self, uids) -> None:
        """Record that these postings are still listed today."""
        today = _today()
        for uid in uids:
            self.last[uid] = today

    def record_count(self, company: str, n: int) -> bool:
        """Track boards that answer but list nothing. True = alert now."""
        key = f"empty:{company}"
        if n:
            self.empty.pop(company, None)
            if key in self.alerted:
                self.alerted.remove(key)
            return False
        since = self.empty.setdefault(company, _today())
        days = (datetime.now(timezone.utc).date()
                - datetime.fromisoformat(since).date()).days
        if days >= EMPTY_ALERT_DAYS and key not in self.alerted:
            self.alerted.append(key)
            return True
        return False

    def record_success(self, company: str) -> None:
        self.failures.pop(company, None)
        if company in self.alerted:
            self.alerted.remove(company)

    def record_failure(self, company: str) -> bool:
        """Increment the failure count. Returns True if this warrants an alert."""
        self.failures[company] = self.failures.get(company, 0) + 1
        if (
            self.failures[company] >= FAILURE_ALERT_THRESHOLD
            and company not in self.alerted
        ):
            self.alerted.append(company)
            return True
        return False

    def forget_companies_except(self, active: set[str]) -> None:
        """Drop health counters for companies no longer configured.

        Nothing else ever resets them: a removed or disabled board never
        records a success, so its old failure count would sit in the state
        file forever (Uber's did, after it moved to the aggregator).
        """
        self.failures = {k: v for k, v in self.failures.items() if k in active}
        self.empty = {k: v for k, v in self.empty.items() if k in active}
        self.alerted = [k for k in self.alerted
                        if k.removeprefix("empty:") in active]

    def _prune(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
        keep = {}
        for uid, ts in self.seen.items():
            # Newest of first-seen and last-seen: a job still listed today is
            # kept no matter how long ago it first appeared.
            latest = max(ts, self.last.get(uid, ""))
            try:
                when = datetime.fromisoformat(latest)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when >= cutoff:
                    keep[uid] = ts
            except ValueError:
                keep[uid] = ts
        self.seen = keep
        self.last = {u: d for u, d in self.last.items() if u in keep}

    def save(self) -> None:
        self._prune()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _now(),
            "seen": self.seen,
            "last": self.last,
            "empty": self.empty,
            "failures": self.failures,
            "alerted": self.alerted,
        }
        self.path.write_text(json.dumps(payload, indent=1, sort_keys=True))
