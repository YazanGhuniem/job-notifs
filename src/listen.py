"""Keeps the bot answering within about a minute.

GitHub's cron is best-effort. In practice (Dec 2026) it fired respond.yml
and check.yml about twice a DAY instead of every 10 / 30 minutes, so taps
sat unanswered for up to 12 hours. Manually dispatched runs, by contrast,
start within seconds. So this runs as one long Actions job (listen.yml) that:

  * peeks at Telegram every few seconds (without consuming anything) and
    dispatches respond.yml as soon as something is waiting;
  * watches the site's relay topic (src/relay.py) the same way;
  * dispatches check.yml every 30 minutes, replacing the unreliable cron;
  * shortly before the 6-hour job limit, dispatches its own successor.

It never touches state itself. The work happens in respond / check, which
share one concurrency group so they can't race on the state files. That
group keeps at most one waiting run and cancels an older waiting one, so
this never queues a run while one is already waiting to start; a run that
is waiting covers everything, since both workflows handle Telegram, site
requests and resumes.

    python -m src.listen            # in CI (needs GITHUB_TOKEN etc.)
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

import requests

from . import relay

GH = "https://api.github.com"
CHECK_EVERY = 30 * 60        # seconds between scrapes
RETRY_AFTER = 5 * 60         # re-dispatch if a waiting update wasn't handled
TG_EVERY, RELAY_EVERY, RUNS_EVERY = 5, 10, 60
WAITING = ("queued", "pending", "waiting", "requested")


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc):%H:%M:%S} {msg}", flush=True)


class GitHub:
    def __init__(self, repo: str, token: str, ref: str):
        self.repo, self.ref = repo, ref
        self.h = {"Authorization": f"Bearer {token}",
                  "Accept": "application/vnd.github+json",
                  "X-GitHub-Api-Version": "2022-11-28"}

    def runs(self) -> list[dict]:
        r = requests.get(f"{GH}/repos/{self.repo}/actions/runs",
                         params={"per_page": 40}, headers=self.h, timeout=20)
        r.raise_for_status()
        return r.json().get("workflow_runs", [])

    def dispatch(self, workflow: str) -> bool:
        for attempt in range(3):
            try:
                r = requests.post(
                    f"{GH}/repos/{self.repo}/actions/workflows/{workflow}/dispatches",
                    json={"ref": self.ref}, headers=self.h, timeout=20)
                if r.status_code == 204:
                    log(f"dispatched {workflow}")
                    return True
                log(f"dispatch {workflow}: {r.status_code} {r.text[:200]}")
            except requests.RequestException as e:
                log(f"dispatch {workflow}: {type(e).__name__}")
            time.sleep(5 * (attempt + 1))
        return False


def _wf(run: dict) -> str:
    return (run.get("path") or "").rsplit("/", 1)[-1]


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def worker_waiting(runs: list[dict]) -> bool:
    """A respond/check run that hasn't started yet will see anything new."""
    return any(_wf(r) in ("respond.yml", "check.yml") and r["status"] in WAITING
               for r in runs)


def worker_active(runs: list[dict]) -> bool:
    return any(_wf(r) in ("respond.yml", "check.yml") and r["status"] != "completed"
               for r in runs)


def check_due(runs: list[dict], now: float) -> bool:
    """No scrape running or waiting, and none started in the last 30 min.
    Cancelled runs (bumped out of the concurrency queue) don't count."""
    checks = [r for r in runs if _wf(r) == "check.yml"]
    if any(r["status"] != "completed" for r in checks):
        return False
    real = [r for r in checks if r.get("conclusion") != "cancelled"]
    last = max((_ts(r["created_at"]) for r in real), default=0)
    return now - last >= CHECK_EVERY


def tg_peek(token: str) -> int | None:
    """update_id of the oldest unhandled Telegram update, or None. Reading
    without an offset leaves the update in place for respond to handle."""
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                     params={"limit": 1, "timeout": 0}, timeout=15)
    res = r.json().get("result") or []
    return res[0]["update_id"] if res else None


def main() -> int:
    gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"],
                os.environ.get("GITHUB_REF_NAME") or "main")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    passphrase = os.environ.get("SITE_PASSPHRASE", "")
    stop_at = time.time() + float(os.environ.get("LISTEN_MINUTES", "340")) * 60

    state = {"seen_relay": None, "tg_sent": None, "relay_new": False,
             "t_tg": 0.0, "t_relay": 0.0, "t_runs": 0.0}
    log(f"listening until {datetime.fromtimestamp(stop_at, timezone.utc):%H:%M} UTC "
        f"(telegram: {'on' if tg_token else 'off'}, site relay: {'on' if passphrase else 'off'})")

    while time.time() < stop_at:
        try:
            state = step(gh, tg_token, passphrase, state)
        except Exception as e:  # noqa: BLE001 - keep listening; the next pass retries
            log(f"error: {type(e).__name__}: {e}")
            time.sleep(TG_EVERY)
        time.sleep(1)

    log("time's up; handing over to the next listener")
    gh.dispatch("listen.yml")
    return 0


def step(gh: GitHub, tg_token: str, passphrase: str, st: dict) -> dict:
    """One pass of the loop. st is what the loop remembers between passes:
    seen_relay (relay ids seen; None until the first poll), tg_sent
    ((update_id, when) last dispatched for), relay_new, and timers."""
    now = time.time()
    tg_pending = None
    try:
        if tg_token and now - st["t_tg"] >= TG_EVERY:
            st["t_tg"] = now
            tg_pending = tg_peek(tg_token)
        if passphrase and now - st["t_relay"] >= RELAY_EVERY:
            st["t_relay"] = now
            ids = {m["id"] for m in relay.poll(passphrase)}
            # On the first poll everything counts as new: it may predate this
            # listener, so respond gets it once (it de-duplicates requests).
            if ids - (st["seen_relay"] or set()):
                st["relay_new"] = True
            st["seen_relay"] = ids | (st["seen_relay"] or set())
    except (requests.RequestException, ValueError, KeyError) as e:
        log(f"peek failed: {type(e).__name__}")

    need = st["relay_new"]
    if tg_pending is not None:
        sent = st["tg_sent"]
        if sent is None or sent[0] != tg_pending or now - sent[1] >= RETRY_AFTER:
            need = True      # new, or dispatched for but still not handled

    if not (need or now - st["t_runs"] >= RUNS_EVERY):
        return st
    try:
        runs = gh.runs()
    except requests.RequestException as e:
        log(f"listing runs failed: {type(e).__name__}")
        return st
    st["t_runs"] = now
    if need:
        if worker_waiting(runs) or gh.dispatch("respond.yml"):
            st["relay_new"] = False
            if tg_pending is not None:
                st["tg_sent"] = (tg_pending, now)
    elif check_due(runs, now) and not worker_waiting(runs):
        gh.dispatch("check.yml")
        st["t_runs"] = 0          # re-read soon so the new run is seen
    return st

if __name__ == "__main__":
    raise SystemExit(main())
