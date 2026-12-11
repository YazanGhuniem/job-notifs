"""The application loop on top of the scraper.

  alert ──tap 📝──▶ approved ──(next run)──▶ resume PDF in Telegram (ready)
    │                                              │
    └─tap ✖─▶ skipped               ✅ Applied ◀───┘──▶ ✖ Not applying (passed)
                                         │
                              🎤 Interview / ❌ Rejected / 🎉 Offer

Everything here talks to Telegram through notify.Telegram and keeps its state
in vault.PrivateStore (encrypted). Each step is best-effort: a failure is
reported to you in Telegram and never takes down the scraping run.
"""

from __future__ import annotations

import hashlib
import html
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import ledger
from . import resume as resume_mod
from .describe import get_description
from .fit import score_job
from .vault import ACTIVE, PrivateStore, job_info

SITE_URL = "https://yazanghuniem.github.io/job-notifs/"

STATUS_LABEL = {
    "new": "New", "skipped": "Skipped", "approved": "Resume queued",
    "ready": "Resume ready", "applied": "Applied", "interview": "Interviewing",
    "offer": "Offer", "rejected": "Rejected", "passed": "Not applying",
}
# Callback code -> new status. Codes are 1 char to stay well under
# Telegram's 64-byte callback_data limit.
CODES = {"t": "approved", "s": "skipped", "n": "new", "a": "applied",
         "x": "passed", "y": "ready", "i": "interview", "o": "offer",
         "r": "rejected"}

HELP = (
    "🤖 <b>What I understand</b>\n"
    "• Tap <b>📝 Tailor resume</b> on an alert. The PDF arrives within ~5 min.\n"
    "• <b>Reply</b> to an alert with a note (\"lean on the ML work\"). That "
    "approves it and passes the note to the resume. Reply to a resume to "
    "rebuild it with changes.\n"
    "• <b>Paste any job link</b> and I'll tailor a resume for it. Page won't "
    "open? <b>Paste the job description</b> itself (or reply with it).\n"
    "• Edited a resume yourself? <b>Send the PDF</b> as a reply to the job's "
    "alert or resume (or with the job link in the caption). I'll save it as a "
    "new version. Add \"applied\" to the caption to log the application too.\n"
    "• Tapping ✅ Applied pins the exact resume you sent. 🎤 Interview sends it "
    "back to you to review.\n"
    "• <b>/resume acme</b>: send the Acme resume again (the one you applied "
    "with, else the newest; <code>/resume acme v1</code> for another). "
    "<b>/resume</b> alone lists them all.\n"
    "• /status: your pipeline · /recap: weekly summary now · "
    "/digest: send the low-fit digest now\n"
    f"• Everything is on the site, which can also build resumes and log "
    f"applications if Telegram is ever down: {SITE_URL}"
)


COMMANDS = [
    ("resume", "Get a resume again: /resume acme (or /resume for the list)"),
    ("status", "Your application pipeline"),
    ("recap", "Weekly summary now"),
    ("digest", "Send the low-fit digest now"),
    ("help", "What I understand"),
]


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> str:
    return _now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Buttons
# ---------------------------------------------------------------------------
def alert_buttons(uid: str, status: str) -> list:
    if status in ("new", ""):
        return [[("📝 Tailor resume", f"t:{uid}"), ("✖ Skip", f"s:{uid}")]]
    if status == "skipped":
        return [[("✖ Skipped · ↩ Undo", f"n:{uid}")]]
    if status == "approved":
        return [[("⏳ Resume queued", "noop"), ("↩ Cancel", f"n:{uid}")]]
    return [[(f"📄 {STATUS_LABEL.get(status, status)}", "noop")]]


def resume_buttons(uid: str, status: str) -> list:
    if status == "ready":
        return [[("✅ Applied", f"a:{uid}"), ("✖ Not applying", f"x:{uid}")]]
    if status == "applied":
        return [[("🎤 Interview", f"i:{uid}"), ("❌ Rejected", f"r:{uid}")]]
    if status == "interview":
        return [[("🎉 Offer", f"o:{uid}"), ("❌ Rejected", f"r:{uid}")]]
    if status == "passed":
        return [[("✖ Not applying · ↩ Undo", f"y:{uid}")]]
    if status == "rejected":
        return [[("❌ Rejected · ↩ Undo", f"a:{uid}")]]
    if status == "offer":
        return [[("🎉 Offer!", "noop")]]
    return []


def refresh_buttons(tg, rec: dict, uid: str) -> None:
    st = rec.get("status", "new")
    if rec.get("alert_msg"):
        tg.edit_buttons(rec["alert_msg"], alert_buttons(uid, st))
    if rec.get("resume_msg"):
        tg.edit_buttons(rec["resume_msg"], resume_buttons(uid, st))


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------
def format_alert(job, is_phd: bool, fit: dict | None, priority: str | None) -> str:
    tags = ""
    if priority:
        tags += f"  ⭐ {_esc(priority)}"
    if is_phd:
        tags += "  <b>[PhD]</b>"
    lines = [f"🚨 <b>{_esc(job.company)}</b>{tags}", f"<b>{_esc(job.title)}</b>"]
    if job.location:
        loc = job.location if len(job.location) <= 90 else job.location[:87] + "…"
        lines.append(f"📍 {_esc(loc)}")
    if job.department:
        lines.append(f"🏷 {_esc(job.department[:80])}")
    if fit:
        lines.append(f"🎯 <b>Fit {fit['s']}/10</b> · {_esc(fit.get('st'))}")
        gap = (fit.get("g") or "").strip()
        if gap and not gap.lower().startswith("none"):
            lines.append(f"⚠️ {_esc(gap)}")
        if not fit.get("d"):
            lines.append("<i>(scored from the title only)</i>")
    lines.append(f'\n<a href="{_esc(job.url)}">Open posting →</a>')
    return "\n".join(lines)


def score_new(new: list, store: PrivateStore, llm, profile: str, session,
              cfg: dict) -> int:
    """Fit-score new jobs that aren't scored yet. Returns how many scored."""
    fcfg = cfg.get("fit") or {}
    if not (fcfg.get("enabled", True) and llm.available and profile):
        return 0
    budget, done = int(fcfg.get("max_per_run", 40)), 0
    for job, _v, _prio in new:
        if done >= budget:
            break
        if job.uid in store.fit:
            continue
        desc = get_description(session, job)
        res = score_job(llm, profile, job, desc, model=fcfg.get("model"),
                        effort=fcfg.get("effort", "low"))
        if res:
            store.fit[job.uid] = {"s": res["score"], "st": res["strength"],
                                  "g": res["gap"], "d": res["had_description"],
                                  "at": _now().isoformat(timespec="seconds")}
            done += 1
        elif llm.backend == "none":
            break
    return done


def send_alerts(tg, new: list, store: PrivateStore, max_alerts: int,
                digest_below: int) -> tuple[int, int]:
    """Send new jobs: strong/unscored ones as instant alerts with buttons,
    low-fit and overflow ones into the daily digest queue.

    new: [(Job, Verdict, priority_label)], already sorted best-first.
    Returns (alerts_sent, queued_for_digest).
    """
    sent = queued = 0
    for job, verdict, prio in new:
        store.remember(job.uid, job_info(job, prio))
        fit = store.fit.get(job.uid)
        low = bool(fit and digest_below and fit["s"] < digest_below)
        if low or sent >= max_alerts:
            if job.uid not in store.data["digest_queue"]:
                store.data["digest_queue"].append(job.uid)
            queued += 1
            continue
        mid = tg.send(format_alert(job, verdict.is_phd, fit, prio),
                      buttons=alert_buttons(job.uid, "new"))
        if mid:
            sent += 1
            store.link_message(mid, job.uid)
            store.recent[job.uid]["alert_msg"] = mid
        time.sleep(0.6)  # stay under Telegram's ~20 msg/min per-chat cap
    return sent, queued


def send_digest_queue(tg, store: PrivateStore, force: bool = False,
                      hour_utc: int = 13) -> int:
    """Once a day, the lower-fit and overflow jobs, with tap-to-tailor."""
    q = [u for u in store.data["digest_queue"] if store.lookup(u)]
    due = force or (_now().hour >= hour_utc
                    and store.data["last_digest"] != _today())
    if not q or not due:
        if due and not q:
            store.data["last_digest"] = _today()
        return 0

    def sort_key(u):
        f = store.fit.get(u, {})
        r = store.lookup(u) or {}
        return (0 if r.get("priority") else 1, -(f.get("s") or 0))
    q.sort(key=sort_key)

    msgs = 0
    for start in range(0, len(q), 10):
        chunk = q[start:start + 10]
        head = (f"🗞 <b>Daily digest</b>: {len(q)} lower-priority matches\n"
                if start == 0 else "")
        lines, btns = [head], []
        for n, uid in enumerate(chunk, start + 1):
            r = store.lookup(uid) or {}
            f = store.fit.get(uid)
            score = f"{f['s']}/10 · " if f else ""
            star = "⭐ " if r.get("priority") else ""
            lines.append(f'{n}. {star}{score}<b>{_esc(r.get("company"))}</b>: '
                         f'<a href="{_esc(r.get("url"))}">{_esc((r.get("title") or "")[:70])}</a>')
            btns.append((f"📝 {n}", f"t:{uid}"))
        rows = [btns[i:i + 5] for i in range(0, len(btns), 5)]
        if tg.send("\n".join(lines) + "\n\n<i>Tap a number to tailor a resume.</i>",
                   buttons=rows):
            msgs += 1
        time.sleep(0.6)
    store.data["digest_queue"] = []
    store.data["last_digest"] = _today()
    return msgs


# ---------------------------------------------------------------------------
# Incoming: button taps, replies, links, commands
# ---------------------------------------------------------------------------
URL_RE = re.compile(r"https?://\S+")
PASTE_MIN = 300   # chars: longer messages are job descriptions, shorter ones notes


def _approve(tg, store: PrivateStore, uid: str, info: dict | None,
             note: str = "", redo: bool = False) -> str:
    if info is None:
        return "I can't find that job any more."
    rec = store.track(uid, info)
    if note:
        rec["note"] = note[:500]
    if rec.get("status") in ("ready", "applied", "interview", "offer") and not redo:
        return "A resume was already sent for this one."
    rec.pop("attempts", None)
    if not rec.get("alert_msg") and info.get("alert_msg"):
        rec["alert_msg"] = info["alert_msg"]
    store.set_status(uid, "approved")
    refresh_buttons(tg, rec, uid)
    return "📝 Queued. Your resume arrives within ~5 min."


def handle_callback(tg, store: PrivateStore, cq: dict, by_uid: dict,
                    docs: Path | None = None) -> None:
    data = cq.get("data") or ""
    if data == "noop" or ":" not in data:
        tg.answer_callback(cq["id"])
        return
    code, uid = data.split(":", 1)
    status = CODES.get(code)
    info = store.lookup(uid) or (
        job_info(*by_uid[uid]) if uid in by_uid else None)
    msg_id = (cq.get("message") or {}).get("message_id")
    # Digest messages hold many jobs; only a job's own alert gets its buttons
    # rewritten.
    own_alert = msg_id if store.uid_for_message(msg_id) == uid else None
    if status == "approved":
        if info is not None and own_alert and not info.get("alert_msg"):
            info = dict(info, alert_msg=own_alert)
        tg.answer_callback(cq["id"], _approve(tg, store, uid, info))
        return
    if info is None:
        tg.answer_callback(cq["id"], "I can't find that job any more.")
        return
    rec = store.track(uid, info)
    if own_alert and not rec.get("alert_msg") and own_alert != rec.get("resume_msg"):
        rec["alert_msg"] = own_alert
    extra = apply_status(tg, store, uid, rec, status, docs)
    tg.answer_callback(cq["id"], f"Marked: {STATUS_LABEL.get(status, status)}{extra}")


def apply_status(tg, store: PrivateStore, uid: str, rec: dict, status: str,
                 docs: Path | None, version: int | None = None) -> str:
    """Move a tracked job to a new status, from a Telegram tap or the site.
    Returns a short note for the confirmation ("" if nothing to add)."""
    prev = rec.get("status")
    store.set_status(uid, status)
    extra = ""
    if status == "applied":
        v = ledger.pin_applied(rec, prev, version)
        if v:
            extra = f" · resume v{v['v']} saved as the one you sent"
    elif status == "interview" and prev != "interview":
        send_applied_resume(tg, store, rec, docs)
    refresh_buttons(tg, rec, uid)
    return extra


def send_applied_resume(tg, store: PrivateStore, rec: dict, docs: Path | None) -> bool:
    """Interview prep: send back the exact resume you applied with."""
    v = ledger.applied(rec) or ledger.latest(rec)
    pdf = ledger.load_pdf(store, docs, v) if (v and docs is not None) else None
    if not pdf:
        return False
    when = (rec.get("applied_at") or v.get("at") or "")[:10]
    how = "your upload" if v.get("src") == "upload" else "tailored"
    cap = (f"🎤 <b>Interview: {_esc(rec.get('company') or 'this job')}</b>\n"
           f"{_esc(rec.get('title'))}\n\nThis is the exact resume you applied with "
           f"(v{v['v']}, {how}, {when}). Review it before you talk to them: "
           "every line on it is fair game.")
    return bool(tg.send_document(pdf, v.get("name") or "resume.pdf", cap,
                                 reply_to=rec.get("resume_msg")))


def resend_resume(tg, store: PrivateStore, query: str, docs: Path | None) -> None:
    """/resume [company] [vN]: any stored resume back on your phone, or a list."""
    m = re.search(r"\s+v(\d+)$", query.strip(), re.I)
    want_v = int(m.group(1)) if m else None
    q = (query[:m.start()] if m else query).strip().lower()
    have = [(u, r) for u, r in store.jobs.items() if ledger.versions(r)]
    have.sort(key=lambda x: (ledger.latest(x[1]) or {}).get("at", ""), reverse=True)
    hits = [(u, r) for u, r in have
            if q in f"{r.get('company', '')} {r.get('title', '')} {r.get('url', '')}".lower()]
    if not q or len(hits) > 1:
        rows = (hits if q else have)[:15]
        if not rows:
            tg.send("No resumes yet. Tap 📝 on an alert or paste a job link.")
            return
        lines = [f"• <b>{_esc(r.get('company'))}</b>: {_esc((r.get('title') or '')[:50])} · "
                 + " ".join(f"v{v['v']}{'✅' if (ledger.applied(r) or {}).get('v') == v['v'] else ''}"
                            for v in ledger.versions(r)) for _u, r in rows]
        head = f"{len(hits)} match {_esc(query)}; be more specific:" if q else "📄 <b>Your resumes</b> (✅ = sent)"
        tg.send(head + "\n" + "\n".join(lines) + "\n\n<i>Send /resume company to get one.</i>")
        return
    if not hits:
        tg.send(f"No resume for anything matching <b>{_esc(query)}</b>. /resume lists them all.")
        return
    _u, rec = hits[0]
    v = ledger.get(rec, want_v) if want_v else (ledger.applied(rec) or ledger.latest(rec))
    pdf = ledger.load_pdf(store, docs, v) if (v and docs is not None) else None
    if not pdf:
        tg.send("I have that resume on record but couldn't load the PDF." if v else
                f"There's no v{want_v} for {_esc(rec.get('company'))}.")
        return
    sent = (ledger.applied(rec) or {}).get("v") == v["v"]
    cap = (f"📄 <b>{_esc(rec.get('company'))}</b>: {_esc(rec.get('title'))} · v{v['v']}"
           + (" · ✅ the one you sent" if sent else "") + "\n"
           + (f'<a href="{_esc(rec.get("url"))}">Open posting →</a>' if rec.get("url") else ""))
    tg.send_document(pdf, v.get("name") or "resume.pdf", cap)


def _link_job(url: str) -> tuple[str, dict]:
    uid = hashlib.sha1(url.encode()).hexdigest()[:16]
    return uid, {"company": "", "title": "", "url": url, "location": "",
                 "ats": "link", "board": "", "job_id": url, "priority": "",
                 "at": _now().isoformat(timespec="seconds")}


def handle_upload(tg, store: PrivateStore, msg: dict, docs: Path | None) -> None:
    """A PDF you sent: file it as a new resume version for the right job."""
    doc = msg["document"]
    me = msg.get("message_id")
    name = doc.get("file_name") or "resume.pdf"
    if not (doc.get("mime_type") == "application/pdf" or name.lower().endswith(".pdf")):
        tg.send("Send resumes as a PDF and I'll file them.", reply_to=me)
        return
    caption = (msg.get("caption") or "").strip()
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    uid = store.uid_for_message(reply_to) if reply_to else None
    info = store.lookup(uid) if uid else None
    m = URL_RE.search(caption)
    if not uid and m:
        uid, info = _link_job(m.group(0).rstrip(").,>"))
    if not uid or info is None:
        tg.send("Which job is this for? Reply to the job's alert or resume with "
                "the PDF, or put the job link in the caption.", reply_to=me)
        return
    pdf = tg.download(doc["file_id"])
    if not pdf:
        tg.send("⚠️ I couldn't download that PDF (10 MB max). Try again?", reply_to=me)
        return
    rec = store.track(uid, info)
    prev = rec.get("status")
    note = (caption[:m.start()] + caption[m.end():]).strip() if m else caption
    ver = ledger.add_version(store, uid, rec, pdf, name=name,
                             content=ledger.pdf_text(pdf), src="upload", note=note,
                             pages=resume_mod.page_count(pdf), docs=docs)
    who = _esc(rec.get("company") or "that job")
    if prev in ledger.SENT or re.search(r"\bappl(ied|y)\b", caption, re.I):
        if prev not in ledger.SENT:
            store.set_status(uid, "applied")
        ledger.pin_applied(rec, None, ver["v"])
        text = f"📎 Saved as v{ver['v']} and pinned as the resume you sent {who}."
    else:
        store.set_status(uid, "ready")
        text = (f"📎 Saved as v{ver['v']} for {who}. "
                "Tap ✅ Applied when you send it and I'll pin this version.")
    mid = tg.send(text, buttons=resume_buttons(uid, rec["status"]), reply_to=me)
    if mid:
        store.link_message(mid, uid)
        rec["resume_msg"] = mid
    refresh_buttons(tg, rec, uid)


def handle_message(tg, store: PrivateStore, msg: dict, ai_cfg: dict,
                   docs: Path | None = None) -> None:
    if msg.get("document"):
        handle_upload(tg, store, msg, docs)
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd = text.split()[0].lower().split("@")[0]
    if cmd in ("/start", "/help"):
        tg.send(HELP)
        if hasattr(tg, "set_commands"):
            tg.set_commands(COMMANDS)     # refresh the phone's "/" menu
        return
    if cmd == "/status":
        tg.send(status_text(store))
        return
    if cmd == "/recap":
        tg.send(recap_text(store))
        return
    if cmd == "/digest":
        if not send_digest_queue(tg, store, force=True):
            tg.send("Digest queue is empty.")
        return
    if cmd == "/resume":
        resend_resume(tg, store, text.split(None, 1)[1] if " " in text else "", docs)
        return

    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    uid = store.uid_for_message(reply_to) if reply_to else None
    if uid:
        rec = store.jobs.get(uid) or {}
        redo = reply_to == rec.get("resume_msg")
        if len(text) >= PASTE_MIN:          # a pasted job description, not a note
            out = _approve(tg, store, uid, store.lookup(uid), redo=redo)
            if uid in store.jobs:
                store.jobs[uid]["desc"] = text[:15000]
            tg.send(f"📄 Got the job description. {out}", reply_to=msg.get("message_id"))
            return
        out = _approve(tg, store, uid, store.lookup(uid), note=text, redo=redo)
        if redo:
            out = "🔁 Rebuilding the resume with your note (~5 min)."
        tg.send(f"{out}\n<i>Note: {_esc(text[:200])}</i>",
                reply_to=msg.get("message_id"))
        return

    m = URL_RE.search(text)
    if m:
        url = m.group(0).rstrip(").,>")
        uid, info = _link_job(url)
        rest = (text[:m.start()] + text[m.end():]).strip()
        pasted = len(rest) >= PASTE_MIN            # link + the description itself
        out = _approve(tg, store, uid, info, note="" if pasted else rest)
        if pasted and uid in store.jobs:
            store.jobs[uid]["desc"] = rest[:15000]
        tg.send(out, reply_to=msg.get("message_id"))
        return

    if len(text) >= PASTE_MIN:
        # A job description pasted on its own (e.g. a page I can't open).
        uid = "t" + hashlib.sha1(text[:2000].encode()).hexdigest()[:15]
        info = {"company": "", "title": "", "url": "", "location": "", "ats": "text",
                "board": "", "job_id": uid, "priority": "",
                "at": _now().isoformat(timespec="seconds")}
        out = _approve(tg, store, uid, info)
        store.jobs[uid]["desc"] = text[:15000]
        tg.send(f"📄 Got a job description. {out}", reply_to=msg.get("message_id"))
        return

    tg.send(HELP)


def process_updates(tg, store: PrivateStore, by_uid: dict, ai_cfg: dict,
                    docs: Path | None = None) -> int:
    """Read everything you tapped/sent since the last run. Returns count."""
    offset = int(store.data.get("tg_offset") or 0)
    updates = tg.get_updates(offset)
    for u in updates:
        store.data["tg_offset"] = u["update_id"] + 1
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                chat = ((cq.get("message") or {}).get("chat") or {}).get("id")
                if str(chat) == str(tg.chat_id):
                    handle_callback(tg, store, cq, by_uid, docs)
            elif "message" in u:
                msg = u["message"]
                if str((msg.get("chat") or {}).get("id")) == str(tg.chat_id):
                    handle_message(tg, store, msg, ai_cfg, docs)
        except Exception as e:  # noqa: BLE001 - one bad update mustn't block the rest
            print(f"  ! update {u.get('update_id')}: {type(e).__name__}: {e}")
    if updates:
        # Acknowledge, so Telegram drops them even if this run dies later.
        tg.get_updates(store.data["tg_offset"])
    return len(updates)


# ---------------------------------------------------------------------------
# Requests from the website (src/relay.py)
# ---------------------------------------------------------------------------
SITE_STATUSES = ("ready", "applied", "interview", "offer", "rejected", "passed",
                 "skipped", "new")
RELAY_KEEP_DAYS = 3


def _fail(rec: dict, why: str) -> None:
    """err / err_at: why the last attempt for this job failed, shown on the
    site until something succeeds."""
    rec["err"] = str(why)[:300]
    rec["err_at"] = _now().isoformat(timespec="seconds")


def _clear_err(rec: dict) -> None:
    rec.pop("err", None)
    rec.pop("err_at", None)


def _clip(v, n: int) -> str:
    return str(v or "").strip()[:n]


def _site_job(req: dict) -> tuple[str, dict] | None:
    """(uid, info) for a site request: a job from the list, a link, or a
    pasted description. None if the request doesn't name a job."""
    url = _clip(req.get("url"), 2000)
    if url and not re.match(r"https?://", url):
        url = ""
    uid = _clip(req.get("id"), 32)
    if uid and not re.fullmatch(r"[0-9a-z]{16}", uid):
        uid = ""
    info = {"company": _clip(req.get("company"), 120), "title": _clip(req.get("title"), 200),
            "url": url, "location": _clip(req.get("location"), 300),
            "ats": _clip(req.get("ats"), 30), "board": _clip(req.get("board"), 120),
            "job_id": _clip(req.get("job_id"), 120), "priority": _clip(req.get("pri"), 30),
            "at": _now().isoformat(timespec="seconds")}
    if uid:
        if not info["ats"]:
            # Not from the list: a link (the bot asks for the description if
            # it can't read the page) or a pasted description.
            info["ats"] = "link" if url else "text"
        return uid, info
    if url:
        luid, linfo = _link_job(url)
        linfo.update({k: v for k, v in info.items() if v and k in ("company", "title", "location")})
        return luid, linfo
    desc = str(req.get("desc") or "").strip()
    if len(desc) >= 100:
        tuid = "t" + hashlib.sha1(desc[:2000].encode()).hexdigest()[:15]
        return tuid, dict(info, ats="text", job_id=tuid)
    return None


def handle_site_request(tg, store: PrivateStore, req: dict, docs: Path | None) -> str:
    """Apply one request from the site. Returns what happened, for the log."""
    hit = _site_job(req)
    if hit is None:
        return "no job named"
    uid, info = hit
    known = store.lookup(uid)
    if known:
        # What the bot already knows beats what the page sent.
        info = dict(info, **{k: v for k, v in known.items() if v})
    if req["kind"] == "tailor":
        note = _clip(req.get("note"), 500)
        rec = store.track(uid, info)
        _clear_err(rec)
        out = _approve(tg, store, uid, info, note=note, redo=bool(req.get("redo")))
        desc = str(req.get("desc") or "").strip()
        if desc and len(desc) >= 100:
            rec["desc"] = desc[:15000]
        if rec.get("status") != "approved":
            _fail(rec, out)
        return f"tailor {uid}: {out}"
    status = req.get("status")
    if status not in SITE_STATUSES:
        return f"bad status {status!r}"
    rec = store.track(uid, info)
    v = req.get("v")
    apply_status(tg, store, uid, rec, status, docs,
                 version=v if isinstance(v, int) else None)
    return f"status {uid}: {status}"


def process_site_requests(tg, store: PrivateStore, docs: Path | None = None,
                          fetch=None) -> int:
    """Act on new requests from the website. Never raises: a relay outage
    must not stop Telegram or the scrape."""
    if not store.persistent:
        return 0
    from . import relay
    try:
        reqs = (fetch or relay.fetch)(store.passphrase)
    except Exception as e:  # noqa: BLE001
        print(f"  ! site requests unavailable: {type(e).__name__}: {e}")
        return 0
    done = store.data.setdefault("relay_done", {})
    n = 0
    for req in reqs:
        rid = str(req["rid"])
        if rid in done:
            continue
        done[rid] = _now().isoformat(timespec="seconds")
        try:
            print(f"  site request: {handle_site_request(tg, store, req, docs)}")
            n += 1
        except Exception as e:  # noqa: BLE001 - one bad request mustn't block the rest
            print(f"  ! site request {rid}: {type(e).__name__}: {e}")
    cutoff = (_now().timestamp() - RELAY_KEEP_DAYS * 86400)
    store.data["relay_done"] = {r: t for r, t in done.items()
                                if datetime.fromisoformat(t).timestamp() >= cutoff}
    return n


# ---------------------------------------------------------------------------
# Resumes
# ---------------------------------------------------------------------------
def build_resumes(tg, store: PrivateStore, llm, profile: str, session,
                  ai_cfg: dict, by_uid: dict, docs: Path, out_dir: Path | None) -> int:
    rcfg = ai_cfg.get("resume") or {}
    pending = [u for u, r in store.jobs.items() if r.get("status") == "approved"]
    if not pending:
        return 0
    if not (rcfg.get("enabled", True) and llm.available and profile):
        if not store.data["warned"].get("resume_unavailable"):
            why = "no AI credentials" if not llm.available else "no profile"
            tg.send(f"⚠️ {len(pending)} resume(s) queued, but resume generation "
                    f"is off ({why}). Add the ANTHROPIC_API_KEY / PROFILE_MD "
                    "secrets on GitHub. They'll build on the next run after that.")
            store.data["warned"]["resume_unavailable"] = _today()
        return 0
    store.data["warned"].pop("resume_unavailable", None)

    built = 0
    for uid in pending[: int(rcfg.get("max_per_run", 4))]:
        rec = store.jobs[uid]
        src = by_uid[uid][0] if uid in by_uid else rec
        desc = rec.get("desc") or get_description(session, src)
        if not desc and rec.get("ats") == "link":
            mid = tg.send(f"⚠️ I couldn't read that page: {_esc(rec.get('url'))}\n"
                          "<b>Reply to this message</b> with the job description "
                          "(copy it from the posting) and I'll build from that.")
            store.link_message(mid, uid)
            store.set_status(uid, "new")
            _fail(rec, "Couldn't read the job page. Paste the job description "
                       "and build again.")
            continue
        data = resume_mod.tailor(
            llm, profile, company=rec.get("company"), title=rec.get("title"),
            description=desc, note=rec.get("note", ""),
            model=rcfg.get("model"), effort=rcfg.get("effort", "high"))
        if not data:
            rec["attempts"] = rec.get("attempts", 0) + 1
            if rec["attempts"] >= 3:
                store.set_status(uid, "new")
                _fail(rec, f"Resume failed 3 times ({llm.error}). Try again.")
                tg.send(f"⚠️ Resume for <b>{_esc(rec.get('company'))}</b> failed "
                        f"3 times ({_esc(llm.error)}). Tap 📝 again to retry.")
                refresh_buttons(tg, rec, uid)
            continue
        try:
            pdf, pages = resume_mod.render(data)
        except Exception as e:  # noqa: BLE001
            tg.send(f"⚠️ Couldn't render the PDF for {_esc(rec.get('company'))}: "
                    f"{_esc(e)}")
            _fail(rec, f"Couldn't render the PDF: {e}")
            # Back to "new": left approved, every run would pay for a rebuild.
            store.set_status(uid, "new")
            refresh_buttons(tg, rec, uid)
            continue

        rec["company"] = rec.get("company") or data.get("company", "")
        rec["title"] = rec.get("title") or data.get("job_title", "")
        fname = resume_mod.filename(data, rec["company"])
        ver = ledger.add_version(store, uid, rec, pdf, name=fname, content=data,
                                 src="ai", note=rec.get("note", ""),
                                 model=rcfg.get("model") or "", profile=profile,
                                 pages=pages, docs=docs)
        tag = f" · v{ver['v']}" if ver["v"] > 1 else ""
        cov = data.get("coverage") or {}
        if cov.get("of"):
            tag += f" · 🔑 {cov['matched']}/{cov['of']} keywords"
        caption = (f"📄 <b>{_esc(rec['company'])}</b>: {_esc(rec['title'])}{tag}\n"
                   + (f'<a href="{_esc(rec.get("url"))}">Open posting →</a>\n' if rec.get("url") else "")
                   + f"\n<i>{_esc((data.get('notes') or '')[:600])}</i>")
        if pages > 1:
            caption += f"\n⚠️ Runs to {pages} pages. Trim before sending."
        store.set_status(uid, "ready")
        _clear_err(rec)
        mid = tg.send_document(pdf, fname, caption,
                               buttons=resume_buttons(uid, "ready"),
                               reply_to=rec.get("alert_msg"))
        rec["resume_msg"] = mid
        store.link_message(mid, uid)
        refresh_buttons(tg, rec, uid)
        if out_dir:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / fname).write_bytes(pdf)
        built += 1
    return built


# ---------------------------------------------------------------------------
# Status / recap
# ---------------------------------------------------------------------------
def _since(rec: dict, status: str, days: int) -> bool:
    cutoff = (_now().timestamp() - days * 86400)
    for ts, st in rec.get("history") or []:
        if st == status:
            try:
                if datetime.fromisoformat(ts).timestamp() >= cutoff:
                    return True
            except ValueError:
                pass
    return False


def status_text(store: PrivateStore) -> str:
    counts: dict[str, int] = {}
    for r in store.jobs.values():
        counts[r.get("status")] = counts.get(r.get("status"), 0) + 1
    order = ["approved", "ready", "applied", "interview", "offer", "rejected",
             "passed", "skipped"]
    parts = [f"{STATUS_LABEL[s]}: <b>{counts[s]}</b>" for s in order if counts.get(s)]
    lines = ["📊 <b>Your pipeline</b>", " · ".join(parts) or "Nothing tracked yet."]
    active = [r for r in store.jobs.values() if r.get("status") in ACTIVE]
    for r in sorted(active, key=lambda r: r.get("status")):
        v = ledger.applied(r)
        lines.append(f"• {STATUS_LABEL[r['status']]}: <b>{_esc(r['company'])}</b>, "
                     f'<a href="{_esc(r["url"])}">{_esc(r["title"][:60])}</a>'
                     + (f" · 📄 v{v['v']}" if v else ""))
    lines.append(f"\n{SITE_URL}")
    return "\n".join(lines[:40])


def recap_text(store: PrivateStore) -> str:
    jobs = store.jobs.values()
    applied = [r for r in jobs if _since(r, "applied", 7)]
    interviews = [r for r in jobs if _since(r, "interview", 7)]
    offers = [r for r in jobs if _since(r, "offer", 7)]
    stale = [r for r in jobs if r.get("status") == "ready"
             and not _since(r, "ready", 2)]
    waiting = [r for r in jobs if r.get("status") == "applied"]
    fits = [f for f in store.fit.values()
            if (_now().timestamp() - datetime.fromisoformat(f["at"]).timestamp())
            < 7 * 86400]
    lines = [
        "📅 <b>Weekly recap</b>",
        f"New matches scored: <b>{len(fits)}</b>"
        + (f" (avg fit {sum(f['s'] for f in fits) / len(fits):.1f})" if fits else ""),
        f"Applied this week: <b>{len(applied)}</b> · Interviews: "
        f"<b>{len(interviews)}</b> · Offers: <b>{len(offers)}</b>",
        f"Waiting to hear back: <b>{len(waiting)}</b>",
    ]
    if stale:
        lines.append("\n⏰ <b>Resume ready but not applied:</b>")
        lines += [f'• <a href="{_esc(r["url"])}">{_esc(r["company"])}: '
                  f'{_esc(r["title"][:60])}</a>' for r in stale[:10]]
    lines.append(f"\n{SITE_URL}")
    return "\n".join(lines)


def maybe_recap(tg, store: PrivateStore, cfg: dict) -> bool:
    rc = cfg.get("recap") or {}
    now = _now()
    if (now.weekday() == int(rc.get("weekday", 6))
            and now.hour >= int(rc.get("hour_utc", 14))
            and store.data["last_recap"] != _today()):
        store.data["last_recap"] = _today()
        return bool(tg.send(recap_text(store)))
    return False
