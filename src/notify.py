"""Telegram delivery."""

from __future__ import annotations

import html
import json
import os
import time

import requests

API = "https://api.telegram.org/bot{token}/{method}"
LIMIT = 4096
CAPTION_LIMIT = 1024


class Telegram:
    def __init__(self, token: str | None = None, chat_id: str | None = None):
        self.token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _call(self, method: str, payload: dict | None = None,
              files: dict | None = None, timeout: int = 25):
        """POST a Bot API method. Returns the `result` or None on failure."""
        if not self.configured:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set "
                "(see README step 1-2)."
            )
        url = API.format(token=self.token, method=method)
        for attempt in range(3):
            try:
                if files:
                    r = requests.post(url, data=payload, files=files, timeout=60)
                else:
                    r = requests.post(url, json=payload or {}, timeout=timeout)
            except requests.RequestException as e:
                # A dropped connection shouldn't kill the run; try again.
                print(f"  ! telegram {method}: {type(e).__name__}, retrying")
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                # Telegram tells us exactly how long to wait.
                wait = r.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(wait + 1)
                continue
            if not r.ok:
                print(f"  ! telegram {method} {r.status_code}: {r.text[:200]}")
                return None
            return r.json().get("result")
        return None

    def send(self, text: str, buttons: list | None = None,
             reply_to: int | None = None) -> int | None:
        """Send an HTML message. Returns its message_id (truthy) or None.

        buttons: rows of (label, callback_data) — or (label, "url:https://…")
        for a link button.
        """
        payload = {
            "chat_id": self.chat_id,
            "text": text[:LIMIT],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if buttons:
            payload["reply_markup"] = keyboard(buttons)
        if reply_to:
            payload["reply_parameters"] = {"message_id": reply_to,
                                           "allow_sending_without_reply": True}
        res = self._call("sendMessage", payload)
        return res.get("message_id") if isinstance(res, dict) else None

    def send_document(self, data: bytes, filename: str, caption: str = "",
                      buttons: list | None = None,
                      reply_to: int | None = None) -> int | None:
        payload = {"chat_id": self.chat_id, "caption": caption[:CAPTION_LIMIT],
                   "parse_mode": "HTML"}
        if buttons:
            payload["reply_markup"] = json.dumps(keyboard(buttons))
        if reply_to:
            payload["reply_parameters"] = json.dumps(
                {"message_id": reply_to, "allow_sending_without_reply": True})
        res = self._call("sendDocument", payload,
                         files={"document": (filename, data, "application/pdf")})
        return res.get("message_id") if isinstance(res, dict) else None

    def download(self, file_id: str, max_bytes: int = 10_000_000) -> bytes | None:
        """Fetch a file you sent the bot (e.g. a PDF). None if too big or gone."""
        info = self._call("getFile", {"file_id": file_id})
        path = (info or {}).get("file_path")
        if not path or (info.get("file_size") or 0) > max_bytes:
            return None
        try:
            r = requests.get(f"https://api.telegram.org/file/bot{self.token}/{path}",
                             timeout=60)
        except requests.RequestException:
            return None
        return r.content if r.ok else None

    def set_commands(self, commands: list[tuple[str, str]]) -> bool:
        """The menu Telegram shows when you type "/" on your phone."""
        return self._call("setMyCommands", {"commands": [
            {"command": c, "description": d} for c, d in commands]}) is not None

    def edit_buttons(self, message_id: int, buttons: list | None) -> bool:
        payload = {"chat_id": self.chat_id, "message_id": message_id,
                   "reply_markup": keyboard(buttons or [])}
        return self._call("editMessageReplyMarkup", payload) is not None

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        # Fails harmlessly when the tap is older than Telegram's window —
        # expected, since we only read taps every cron run.
        try:
            requests.post(API.format(token=self.token,
                                     method="answerCallbackQuery"),
                          json={"callback_query_id": callback_id,
                                "text": text[:200]}, timeout=10)
        except requests.RequestException:
            pass

    def get_updates(self, offset: int) -> list[dict]:
        res = self._call("getUpdates", {
            "offset": offset, "timeout": 0,
            "allowed_updates": ["message", "callback_query"],
        })
        return res if isinstance(res, list) else []


def keyboard(rows: list) -> dict:
    """[[(label, data), ...], ...] -> Telegram inline_keyboard markup."""
    out = []
    for row in rows:
        btns = []
        for label, data in row:
            if data.startswith("url:"):
                btns.append({"text": label, "url": data[4:]})
            else:
                btns.append({"text": label, "callback_data": data[:64]})
        out.append(btns)
    return {"inline_keyboard": out}


def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def send_digest(tg: Telegram, matches: list[tuple]) -> int:
    """Everything currently open, as a few compact grouped messages.

    Deliberately not one message per job — a digest of 70 would be unusable.
    """
    by_company: dict[str, list] = {}
    for job, verdict in matches:
        by_company.setdefault(job.company, []).append((job, verdict))

    header = (
        f"📋 <b>All open CS internships</b> — {len(matches)} across "
        f"{len(by_company)} companies\n"
    )
    # Flatten to individual lines. Packing per-company overflows the 4096-char
    # cap on its own once a company has ~20 roles, which truncates mid-<a> tag
    # and Telegram rejects the whole message.
    rows: list[str] = []
    for company in sorted(by_company):
        rows.append(f"\n<b>{_esc(company)}</b>")
        for job, verdict in sorted(by_company[company], key=lambda x: x[0].title):
            tag = " [PhD]" if verdict.is_phd else ""
            loc = job.location.split("|")[0].strip()[:34]
            rows.append(
                f'• <a href="{_esc(job.url)}">{_esc(job.title[:78])}</a>'
                f"{tag}\n  <i>{_esc(loc)}</i>"
            )

    sent, buf = 0, header
    for row in rows:
        if len(buf) + len(row) + 1 > 3800:
            if tg.send(buf):
                sent += 1
            time.sleep(0.6)
            buf = ""
        buf += "\n" + row
    if buf.strip() and tg.send(buf):
        sent += 1
    return sent
