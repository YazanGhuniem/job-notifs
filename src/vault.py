"""Encryption for everything personal, so the repo and Pages site can stay public.

Format (one JSON envelope per blob; the browser decrypts the same format with
WebCrypto, see PAGE in src/site.py):

    {"v": 1, "salt": b64, "iv": b64, "ct": b64}

key = PBKDF2-HMAC-SHA256(passphrase, salt, ITERATIONS) -> 32 bytes
ct  = AES-256-GCM(key, iv, plaintext)  (16-byte tag appended, as WebCrypto does)

The passphrase is the SITE_PASSPHRASE secret. Without it the private store
runs in memory only and nothing personal is ever written to disk.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITERATIONS = 210_000


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


@lru_cache(maxsize=16)
def _key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=ITERATIONS)
    return kdf.derive(passphrase.encode())


def encrypt(data: bytes, passphrase: str, salt: bytes | None = None) -> dict:
    salt = salt or os.urandom(16)
    iv = os.urandom(12)
    ct = AESGCM(_key(passphrase, salt)).encrypt(iv, data, None)
    return {"v": 1, "salt": _b64(salt), "iv": _b64(iv), "ct": _b64(ct)}


def decrypt(env: dict, passphrase: str) -> bytes:
    salt = base64.b64decode(env["salt"])
    iv = base64.b64decode(env["iv"])
    ct = base64.b64decode(env["ct"])
    return AESGCM(_key(passphrase, salt)).decrypt(iv, ct, None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Statuses a tracked job moves through. "approved" = resume requested, not
# yet built; "ready" = resume sent; "passed" = you decided not to apply.
STATUSES = ("new", "skipped", "approved", "ready", "applied", "interview",
            "offer", "rejected", "passed")
ACTIVE = ("approved", "ready", "applied", "interview")

# Retention. The store is re-encrypted (so it can't delta-compress) and
# committed whenever it changes, so short-lived data is kept short-lived:
FIT_DAYS = 45          # fit scores (shown on the site)
RECENT_DAYS = 10       # job details for alerts you might still tap
MSG_DAYS = 10          # message_id -> job, for reply-with-a-note
SKIP_DAYS = 30         # skipped jobs; everything you acted on is kept forever


def _older_than(ts: str, days: int) -> bool:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    return (ts or "") < cutoff.isoformat(timespec="seconds")


def job_info(job, priority: str | None = None) -> dict:
    """The fields we need to act on a job later, from a models.Job."""
    return {"company": job.company, "title": job.title, "url": job.url,
            "location": job.location, "ats": job.ats, "board": job.board,
            "job_id": job.job_id, "priority": priority or "", "at": _now()}


class PrivateStore:
    """Encrypted JSON state: the tracker, fit scores and bot bookkeeping."""

    def __init__(self, path: Path, passphrase: str | None = None):
        self.path = path
        self.passphrase = passphrase if passphrase is not None else \
            os.environ.get("SITE_PASSPHRASE", "")
        self.data: dict = {"jobs": {}, "fit": {}, "recent": {}, "msg": {},
                           "digest_queue": [], "tg_offset": 0,
                           "last_digest": "", "last_recap": "", "warned": {}}
        self._loaded_raw = b""
        self.load_error = ""
        self._load()

    @property
    def persistent(self) -> bool:
        return bool(self.passphrase)

    def _load(self) -> None:
        if not (self.persistent and self.path.exists()):
            return
        try:
            env = json.loads(self.path.read_text())
            raw = decrypt(env, self.passphrase)
            self.data.update(json.loads(raw))
            self._loaded_raw = raw
        except Exception as e:  # noqa: BLE001
            # Wrong passphrase or corrupt file. Refuse to overwrite it, so a
            # misconfigured secret can't wipe your application history.
            self.load_error = f"{type(e).__name__}: {e}"
            self.passphrase = ""
            print(f"  ! private store unreadable ({self.load_error}); "
                  "running without it this run")

    # -- shorthands ----------------------------------------------------------
    @property
    def jobs(self) -> dict:
        return self.data["jobs"]

    @property
    def fit(self) -> dict:
        return self.data["fit"]

    @property
    def recent(self) -> dict:
        return self.data["recent"]

    def remember(self, uid: str, info: dict) -> None:
        self.recent[uid] = info

    def lookup(self, uid: str) -> dict | None:
        """Everything known about a job: tracker record, else recent info."""
        return self.jobs.get(uid) or self.recent.get(uid)

    def track(self, uid: str, info: dict) -> dict:
        """Start tracking a job you acted on (copies its details)."""
        rec = self.jobs.get(uid)
        if rec is None:
            rec = {k: info.get(k, "") for k in
                   ("company", "title", "url", "location", "ats", "board",
                    "job_id", "priority")}
            rec.update(status="new", history=[], first_seen=info.get("at") or _now())
            if uid in self.fit:
                rec["fit"] = self.fit[uid].get("s")
            self.jobs[uid] = rec
        return rec

    def set_status(self, uid: str, status: str) -> dict | None:
        rec = self.jobs.get(uid)
        if rec is None or status not in STATUSES:
            return None
        if rec.get("status") != status:
            rec["status"] = status
            rec.setdefault("history", []).append([_now(), status])
        return rec

    def link_message(self, msg_id: int | None, uid: str) -> None:
        if msg_id:
            self.data["msg"][str(msg_id)] = [uid, _now()]

    def uid_for_message(self, msg_id) -> str | None:
        hit = self.data["msg"].get(str(msg_id))
        return hit[0] if hit else None

    # -- persistence -------------------------------------------------------
    def _prune(self) -> None:
        d = self.data
        d["fit"] = {u: f for u, f in d["fit"].items()
                    if not _older_than(f.get("at", ""), FIT_DAYS)
                    or u in d["jobs"]}
        d["recent"] = {u: r for u, r in d["recent"].items()
                       if not _older_than(r.get("at", ""), RECENT_DAYS)
                       or u in d["digest_queue"]}
        d["msg"] = {m: v for m, v in d["msg"].items()
                    if not _older_than(v[1], MSG_DAYS)}
        d["jobs"] = {u: r for u, r in d["jobs"].items()
                     if not (r.get("status") in ("new", "skipped")
                             and _older_than(r.get("first_seen", ""), SKIP_DAYS))}

    def save(self) -> bool:
        """Encrypt and write — only when something actually changed, since
        every rewrite is a fresh incompressible blob in git history."""
        if not self.persistent:
            return False
        self._prune()
        raw = json.dumps(self.data, sort_keys=True).encode()
        if raw == self._loaded_raw and self.path.exists():
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(encrypt(raw, self.passphrase)))
        self._loaded_raw = raw
        return True
