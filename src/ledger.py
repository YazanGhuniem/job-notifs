"""The resume ledger: every resume ever made for a job, and which one you sent.

A tracked job (vault.PrivateStore.jobs[uid]) carries:

    "resumes": [            # oldest first, never rewritten
        {"v": 1, "file": "r/<uid>-v1.json",      # encrypted PDF
         "text": "r/<uid>-v1.txt.json",          # encrypted exact content
         "name": "Yazan_Ghuniem_Acme_Resume.pdf",
         "at": "2026-12-08T…", "src": "ai" | "upload",
         "note": "lean on the ML work", "model": "claude-…",
         "profile": "3f9a1c2b7d10",              # which master file it came from
         "pages": 1},
        …],
    "applied_with": 2,      # the version you actually sent; pinned when you
                            # tap ✅ Applied and never moved by a later rebuild

Files live under docs/ next to the site, encrypted with the site passphrase
like everything personal. Profile snapshots (docs/p/<hash>.json) record the
exact master file each AI resume was built from, so you can always see what
facts it was allowed to use.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path

from .vault import decrypt, encrypt

# Statuses that mean "you sent an application". Moving into "applied" from
# anything else pins the current resume; moving between these never re-pins.
SENT = ("applied", "interview", "offer", "rejected")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def profile_hash(profile: str) -> str:
    return hashlib.sha256((profile or "").encode()).hexdigest()[:12]


def versions(rec: dict) -> list[dict]:
    """All resume versions for a job, migrating the old single-file format."""
    vs = rec.get("resumes")
    if vs is None:
        vs = []
        if rec.get("resume_file"):
            vs.append({"v": 1, "file": rec["resume_file"],
                       "name": rec.get("resume_name") or "resume.pdf",
                       "at": rec.get("resume_at") or "", "src": "ai"})
            rec["resumes"] = vs       # migrate; jobs with no resume stay untouched
    return vs


def latest(rec: dict) -> dict | None:
    vs = versions(rec)
    return vs[-1] if vs else None


def get(rec: dict, v: int | None) -> dict | None:
    return next((x for x in versions(rec) if x["v"] == v), None)


def applied(rec: dict) -> dict | None:
    """The version you applied with (None if not applied or no resume)."""
    return get(rec, rec.get("applied_with"))


def pin_applied(rec: dict, prev_status: str | None, version: int | None = None) -> dict | None:
    """Called when a job becomes "applied". Pins the current resume unless
    this is just moving between sent states (e.g. undoing a rejection)."""
    if prev_status in SENT and rec.get("applied_with"):
        return applied(rec)
    v = get(rec, version) if version else latest(rec)
    if v:
        rec["applied_with"] = v["v"]
        rec["applied_at"] = _now()
    return v


def add_version(store, uid: str, rec: dict, pdf: bytes, *, name: str,
                content, src: str = "ai", note: str = "", model: str = "",
                profile: str = "", pages: int = 1, docs: Path | None = None) -> dict:
    """Record a new resume version and, if the store is persistent, write its
    encrypted PDF and content next to the site."""
    vs = versions(rec)
    n = (vs[-1]["v"] + 1) if vs else 1
    ver = {"v": n, "file": f"r/{uid}-v{n}.json", "text": f"r/{uid}-v{n}.txt.json",
           "name": name, "at": _now(), "src": src, "pages": pages}
    if note:
        ver["note"] = note[:300]
    if model:
        ver["model"] = model
    if profile:
        ver["profile"] = profile_hash(profile)
    vs.append(ver)
    rec["resumes"] = vs
    # Kept in step for older readers of the store.
    rec["resume_file"], rec["resume_name"], rec["resume_at"] = ver["file"], name, ver["at"]

    if docs is not None and store.persistent:
        (docs / "r").mkdir(parents=True, exist_ok=True)
        (docs / ver["file"]).write_text(json.dumps(encrypt(pdf, store.passphrase)))
        body = json.dumps(content, ensure_ascii=False).encode()
        (docs / ver["text"]).write_text(json.dumps(encrypt(body, store.passphrase)))
        if profile:
            snap = docs / "p" / f"{ver['profile']}.json"
            if not snap.exists():
                snap.parent.mkdir(parents=True, exist_ok=True)
                snap.write_text(json.dumps(encrypt(profile.encode(), store.passphrase)))
    return ver


def load_pdf(store, docs: Path, ver: dict) -> bytes | None:
    try:
        return decrypt(json.loads((docs / ver["file"]).read_text()), store.passphrase)
    except Exception:  # noqa: BLE001 - missing file or no passphrase
        return None


def load_content(store, docs: Path, ver: dict):
    """The structured resume (AI builds) or extracted text (uploads)."""
    if not ver.get("text"):
        return None
    try:
        raw = decrypt(json.loads((docs / ver["text"]).read_text()), store.passphrase)
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def pdf_text(pdf: bytes) -> str:
    """Best-effort text of an uploaded PDF, so its content is searchable later."""
    try:
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf)).pages)
    except Exception:  # noqa: BLE001
        return ""


def as_text(content) -> str:
    """Plain text of a version's content, whichever shape it was stored in."""
    if isinstance(content, str):
        return content
    if not isinstance(content, dict):
        return ""
    out = [content.get("name", ""), " | ".join(content.get("contact") or [])]
    for sec in ("education", "experience", "projects"):
        if content.get(sec):
            out.append(f"\n{sec.upper()}")
        for e in content.get(sec) or []:
            out.append(f"{e.get('heading', '')} — {e.get('subheading', '')} ({e.get('dates', '')})")
            out += [f"  • {b.replace('**', '')}" for b in e.get("bullets") or []]
    if content.get("skills"):
        out.append("\nSKILLS")
        out += [f"{s['label']}: {s['items']}" for s in content["skills"]]
    return "\n".join(out).strip()
