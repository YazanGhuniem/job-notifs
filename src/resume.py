"""Tailored one-page resume: profile + posting -> structured JSON -> HTML -> PDF.

Deliberately split in two so the method can be swapped later:
  * tailor()  — the AI step. Picks and lightly rewords content from the
                profile's bullet bank. It may not invent facts.
  * render()  — deterministic. A fixed HTML template printed to PDF by
                headless Chrome (installed on GitHub's runners and on your Mac).
                Shrinks the type in small steps until the PDF fits one page.
"""

from __future__ import annotations

import html
import io
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .llm import LLM

_ENTRY = {
    "type": "object",
    "properties": {
        "heading": {"type": "string"},      # job title / project name / school
        "subheading": {"type": "string"},   # org / role / degree line
        "dates": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["heading", "subheading", "dates", "bullets"],
    "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "company": {"type": "string"},
        "job_title": {"type": "string"},
        "name": {"type": "string"},
        "contact": {"type": "array", "items": {"type": "string"}},
        "education": {"type": "array", "items": _ENTRY},
        "experience": {"type": "array", "items": _ENTRY},
        "projects": {"type": "array", "items": _ENTRY},
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"label": {"type": "string"},
                               "items": {"type": "string"}},
                "required": ["label", "items"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["company", "job_title", "name", "contact", "education",
                 "experience", "projects", "skills", "notes"],
    "additionalProperties": False,
}

SYSTEM = """You tailor a one-page internship resume for one candidate, for one specific job posting.

The candidate's master experience file is the ONLY source of facts:
<profile>
{profile}
</profile>

Hard rules:
1. Truth. Every claim must come from the profile. You may reorder, select, shorten and reword bullets to put what matters for this job first, and use the posting's vocabulary where it honestly describes the same thing. Never add tools, metrics, responsibilities or outcomes that aren't in the profile. Copy every number exactly. Obey the "Never claim" section.
2. Unverified content. Text tagged [CONFIRM] isn't verified yet. Where a tag offers alternatives, use the first-listed value. Use [CONFIRM]-tagged items only when nothing untagged covers what the job needs, and if you do, say so in notes. Never print the tags themselves.
3. Exactly one full page (US Letter, about 10.5pt). A sparse page looks weak, so fill it. Budget: Education (1 entry, at most 2 lines); 4-5 experience entries with 2-3 bullets for the most relevant and 1-2 for the rest; 2-3 projects with 2 bullets each; a skills section of 3-4 lines. About 17-20 bullets in total, each about 20-32 words (one to two printed lines). Only drop an entry when it really is irrelevant and the page is already full.
4. Bullets lead with a strong verb, then what was built and with what, then the measurable result. You may wrap at most one key metric or term per bullet in **double asterisks**.
5. Skills: only skills from the profile; job-relevant ones first; leave out "familiar" skills unless the posting asks for them. Never print the proficiency labels (strong/used/familiar).
6. Order: Education, then Experience (most relevant and most recent first; keep the dates as written), then Projects, then Skills.
7. contact: the header items from the profile in order (location, phone, email, portfolio, LinkedIn); drop work authorization.
8. company and job_title: as named in the posting.
9. notes: 2-3 plain sentences for the candidate: what you emphasized and why, the posting's requirements they don't meet, and any [CONFIRM] content you used."""


def tailor(llm: LLM, profile: str, *, company: str, title: str,
           description: str, note: str = "", model: str,
           effort: str = "high") -> dict | None:
    prompt = (f"Company: {company or 'unknown (read it from the posting)'}\n"
              f"Job title: {title or 'unknown (read it from the posting)'}\n")
    if note:
        prompt += f"\nCandidate's instruction for this application: {note}\n"
    prompt += f"\nJob posting:\n{description[:12000] or '(no description available)'}"
    return llm.json(system=SYSTEM.format(profile=profile), prompt=prompt,
                    schema=SCHEMA, model=model, effort=effort,
                    max_tokens=16000, cache_system=True)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _inline(text: str) -> str:
    t = html.escape(text or "", quote=False)
    t = re.sub(r"\[CONFIRM[^\]]*\]\s*", "", t)          # belt and braces
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)


def _entries(items: list[dict]) -> str:
    out = []
    for e in items:
        bullets = "".join(f"<li>{_inline(b)}</li>" for b in e.get("bullets") or [])
        sub = (f'<div class="row sub"><span>{_inline(e.get("subheading"))}</span></div>'
               if e.get("subheading") else "")
        out.append(
            f'<div class="entry"><div class="row"><b>{_inline(e.get("heading"))}</b>'
            f'<span class="dates">{_inline(e.get("dates"))}</span></div>{sub}'
            + (f"<ul>{bullets}</ul>" if bullets else "") + "</div>")
    return "".join(out)


def to_html(r: dict, scale: float = 1.0) -> str:
    contact = " | ".join(_inline(c) for c in r.get("contact") or [])
    skills = "".join(f'<div class="skill"><b>{_inline(s["label"])}:</b> '
                     f'{_inline(s["items"])}</div>' for s in r.get("skills") or [])
    sections = [("Education", _entries(r.get("education") or [])),
                ("Experience", _entries(r.get("experience") or [])),
                ("Projects", _entries(r.get("projects") or [])),
                ("Technical Skills", skills)]
    body = "".join(f"<h2>{h}</h2>{c}" for h, c in sections if c)
    return TEMPLATE.replace("{{SCALE}}", f"{scale:.3f}") \
        .replace("{{NAME}}", _inline(r.get("name") or "")) \
        .replace("{{CONTACT}}", contact).replace("{{BODY}}", body)


TEMPLATE = """<!doctype html><html><head><meta charset="utf-8"><style>
@page { size: Letter; margin: 0.45in 0.55in; }
:root { --s: {{SCALE}}; }
* { box-sizing: border-box; }
body { margin: 0; color: #000; font-family: "Times New Roman", Times, "Liberation Serif", serif;
       font-size: calc(10.6pt * var(--s)); line-height: 1.22; }
h1 { text-align: center; font-size: calc(19pt * var(--s)); margin: 0; letter-spacing: .5px; }
.contact { text-align: center; font-size: calc(9.8pt * var(--s)); margin: 2px 0 4px; }
h2 { font-size: calc(11.2pt * var(--s)); text-transform: uppercase; margin: calc(7pt * var(--s)) 0 3px;
     border-bottom: 1px solid #000; padding-bottom: 1px; }
.entry { margin-bottom: calc(4pt * var(--s)); page-break-inside: avoid; }
.row { display: flex; justify-content: space-between; gap: 12px; }
.row.sub { font-style: italic; }
.dates { white-space: nowrap; font-weight: bold; }
ul { margin: 1px 0 0; padding-left: 16px; }
li { margin: 0 0 1px; }
.skill { margin: 1px 0; }
</style></head><body>
<h1>{{NAME}}</h1><div class="contact">{{CONTACT}}</div>
{{BODY}}
</body></html>"""

CHROME_CANDIDATES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_chrome() -> str | None:
    if os.environ.get("CHROME_PATH"):
        return os.environ["CHROME_PATH"]
    for c in CHROME_CANDIDATES:
        path = shutil.which(c) or (c if os.path.exists(c) else None)
        if path:
            return path
    return None


def page_count(pdf: bytes) -> int:
    try:
        from pypdf import PdfReader
        return len(PdfReader(io.BytesIO(pdf)).pages)
    except Exception:  # noqa: BLE001
        return len(re.findall(rb"/Type\s*/Page(?!s)", pdf)) or 1


def html_to_pdf(doc: str, chrome: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "r.html", Path(tmp) / "r.pdf"
        src.write_text(doc)
        subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
             "--no-pdf-header-footer", "--print-to-pdf-no-header",
             f"--user-data-dir={tmp}/profile",
             f"--print-to-pdf={out}", src.as_uri()],
            capture_output=True, timeout=90, check=False)
        if not out.exists():
            raise RuntimeError("chrome produced no PDF")
        return out.read_bytes()


def render(r: dict) -> tuple[bytes, int]:
    """Returns (pdf_bytes, pages). Tries progressively tighter type."""
    chrome = find_chrome()
    if not chrome:
        raise RuntimeError("no Chrome/Chromium found for PDF rendering")
    pdf, pages = b"", 0
    for scale in (1.0, 0.96, 0.92, 0.88, 0.85):
        pdf = html_to_pdf(to_html(r, scale), chrome)
        pages = page_count(pdf)
        if pages <= 1:
            break
    return pdf, pages


def filename(r: dict, fallback_company: str = "") -> str:
    name = re.sub(r"[^A-Za-z]+", "_", r.get("name") or "Resume").strip("_")
    co = re.sub(r"[^A-Za-z0-9]+", "", r.get("company") or fallback_company)[:30]
    return f"{name}_{co or 'Tailored'}_Resume.pdf"
