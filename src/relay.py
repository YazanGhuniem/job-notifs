"""The website's way to ask for things without Telegram.

The site is static (GitHub Pages), so it has nowhere to send a request to.
It publishes it to a private ntfy.sh topic instead, and the bot reads the
topic on every run (and the listener watches it so a run starts right away):

    site ──POST (encrypted)──▶ ntfy.sh/<topic> ◀──poll── listener / --respond

Nothing on the topic is readable or forgeable without SITE_PASSPHRASE:

  * the topic name is derived from the passphrase, so nobody can find it;
  * every request is the same AES-GCM envelope the rest of the site uses
    (src/vault.py), so a message that doesn't decrypt is dropped;
  * each request carries a random id and a timestamp; ids are remembered and
    anything older than MAX_AGE is ignored, so a request can't be replayed.

ntfy.sh keeps messages for 12 hours, and a body over 4 KB arrives as a
3-hour attachment (a pasted job description), which fetch() follows.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import requests

from .vault import decrypt

SERVER = "https://ntfy.sh"
MAX_AGE = timedelta(hours=48)
KINDS = ("tailor", "status")


def topic(passphrase: str) -> str:
    """Must match topicFor() in src/page.html."""
    return "radar-" + hashlib.sha256(
        ("job-notifs relay v1:" + passphrase).encode()).hexdigest()[:32]


def poll(passphrase: str, since: str = "all", timeout: int = 15) -> list[dict]:
    """Raw ntfy messages on the topic (oldest first). Raises on network errors."""
    r = requests.get(f"{SERVER}/{topic(passphrase)}/json",
                     params={"poll": "1", "since": since}, timeout=timeout)
    r.raise_for_status()
    out = []
    for line in r.text.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("event") == "message":
            out.append(m)
    return out


def _body(msg: dict, timeout: int = 15) -> str:
    att = msg.get("attachment") or {}
    if att.get("url"):
        if (att.get("size") or 0) > 200_000:
            return ""
        r = requests.get(att["url"], timeout=timeout)
        return r.text if r.ok else ""
    return msg.get("message") or ""


def decode(body: str, passphrase: str, now: datetime | None = None) -> dict | None:
    """A request, or None if it isn't one of ours, is malformed or stale."""
    try:
        env = json.loads(body)
        req = json.loads(decrypt(env, passphrase))
    except Exception:  # noqa: BLE001 - not ours / tampered / garbage
        return None
    if not isinstance(req, dict) or req.get("kind") not in KINDS:
        return None
    rid = str(req.get("rid") or "")
    if not (8 <= len(rid) <= 64):
        return None
    try:
        at = datetime.fromisoformat(str(req.get("at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    now = now or datetime.now(timezone.utc)
    if at.tzinfo is None or not (now - MAX_AGE <= at <= now + timedelta(minutes=10)):
        return None
    return req


def fetch(passphrase: str) -> list[dict]:
    """Every valid request currently on the topic (oldest first)."""
    out = []
    for msg in poll(passphrase):
        try:
            body = _body(msg)
        except requests.RequestException:
            continue
        req = decode(body, passphrase) if body else None
        if req:
            out.append(req)
    return out
