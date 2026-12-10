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
import json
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

Who reads it, and what wins (patterns from student resumes that landed big-tech and top-startup internships):
- Big tech (Google, Apple, Meta, NVIDIA…): recruiters pattern-match on recognizable employers and titles, scale numbers, CS fundamentals (systems, data structures, ML infrastructure) and technologies named in the posting. Lead with the most technically deep, largest-scale work.
- Startups (YC-backed and other early or growth-stage companies): founders read closely and look for people who ship complete products end to end and own them. Lead with shipped, owned work (products with real users or clients, apps in production, founder work) and use ownership language: founded, shipped, launched, built end to end.
Judge which kind of company this is from the posting.

How it will be read: a recruiter skims for 7-30 seconds, mostly job titles, company names, numbers and recognizable technologies, and the top third of the page does most of the work. An applicant-tracking system parses it first and ranks it on the posting's keywords. Language errors are the strongest measured predictor of rejection. Write for all three.

Hard rules:
1. Truth. Every claim must come from the profile. You may reorder, select, shorten and reword bullets to put what matters for this job first, and use the posting's vocabulary where it honestly describes the same thing. Never add tools, metrics, responsibilities or outcomes that aren't in the profile. Copy every number exactly; never estimate one. Obey the "Never claim" section.
2. Unverified content. Text tagged [CONFIRM] isn't verified yet. Where a tag offers alternatives, use the first-listed value. Use [CONFIRM]-tagged items only when nothing untagged covers what the job needs, and if you do, say so in notes. Never print the tags themselves.
3. Exactly one full page (US Letter, 10.5pt). Budget: Education (1 entry, at most 2 lines: degree line, then coursework of the 4-5 courses most relevant to this posting; list GPA only if it is 3.5 or higher or the posting asks for GPA); 4-5 experience entries with 3 bullets for the most relevant, 1-2 for the rest; 2-3 projects with 1-2 bullets each; skills in 3-4 lines. About 13-16 bullets in total. Each bullet is either one full printed line (about 14-16 words) or two full lines (about 28-32 words); never let a second line hold only a few words.
4. Bullet formula (Google's X-Y-Z): strong past-tense action verb + what was built or done, with which technology + the measurable result or scale. Put a number in every bullet the profile supports (a metric, a count, records, users, team size); where it has none, name the concrete scope instead. Start each bullet with a different verb. You may wrap at most one key metric or term per bullet in **double asterisks**.
5. Language. Past tense for finished roles, present tense only for ongoing work. No pronouns (I, my, we, our). Never use "responsible for", "helped", "worked on", "assisted", "participated in", "utilized", "leveraged", "spearheaded", "seamless(ly)", "robust", "cutting-edge", "state-of-the-art", "passionate", "innovative", "various", "synergy". Use plain, specific words. Every sentence must be grammatically correct and consistently punctuated: end every bullet with a period.
6. Keywords. Where the candidate genuinely has a skill the posting asks for, use the posting's exact wording for it (e.g. "large language models" vs "LLMs") and make it appear in Skills and, where true, in at least one bullet. The prompt lists the posting keywords the profile supports; work in as many as honestly fit.
7. Skills: only skills from the profile, grouped into 3-4 labeled lines of at most 9 items (Languages at most 6, the ones the candidate could be interviewed on first); job-relevant ones first; leave out "familiar" skills unless the posting asks for them. Print only skill names: never proficiency labels (strong/used/familiar) or any other parenthetical note from the profile such as "(projects)" or "(pretrained)".
8. Order: Education, then Experience (reverse-chronological by start date, incoming roles first; relevance sets how many bullets a role gets, not its position; keep the dates as written), then Projects (most relevant first), then Skills.
9. Entries. Experience: heading = the job title, subheading = "Organization · City, ST". Projects: heading = "Name — short descriptor", subheading = the key technologies (plus the project's link if the profile gives one). A project bullet says what it does, the hard technical problem it solved, and its users, clients or scale when the profile has them. Dates as "Mon YYYY – Mon YYYY" (en dash) or as the profile writes them.
10. contact: the header items from the profile in order (location, phone, email, portfolio, LinkedIn); drop work authorization.
11. company and job_title: as named in the posting.
12. notes: 2-3 plain sentences for the candidate: what you emphasized and why, the posting's requirements they don't meet, and any [CONFIRM] content you used."""


def tailor(llm: LLM, profile: str, *, company: str, title: str,
           description: str, note: str = "", model: str,
           effort: str = "high") -> dict | None:
    prompt = (f"Company: {company or 'unknown (read it from the posting)'}\n"
              f"Job title: {title or 'unknown (read it from the posting)'}\n")
    if note:
        prompt += f"\nCandidate's instruction for this application: {note}\n"
    kws = posting_keywords(profile, description)
    if kws:
        prompt += f"\nPosting keywords the profile supports: {', '.join(kws)}\n"
    prompt += f"\nJob posting:\n{description[:12000] or '(no description available)'}"
    system = SYSTEM.format(profile=profile)
    r = llm.json(system=system, prompt=prompt, schema=SCHEMA, model=model,
                 effort=effort, max_tokens=16000, cache_system=True)
    if not r:
        return r
    issues = check(r, profile, description)
    fixable = [i for i in issues if i.startswith(("Style:", "The posting mentions"))]
    if fixable:
        # One revision pass: same rules (cached system prompt), only these fixes.
        draft = {k: v for k, v in r.items() if k != "coverage"}
        r2 = llm.json(system=system, schema=SCHEMA, model=model, effort=effort,
                      max_tokens=16000, cache_system=True, prompt=(
                          prompt + "\n\nYour draft:\n" + json.dumps(draft, ensure_ascii=False)
                          + "\n\nAutomated review found: " + " ".join(fixable)
                          + "\nReturn the full resume with only these fixed. Keep every other "
                            "choice. Add a missing keyword only where the profile truly supports it."))
        if r2:
            issues2 = check(r2, profile, description)
            if len(issues2) <= len(issues):
                r, issues = r2, issues2
    if issues:
        r["notes"] = (r.get("notes") or "").strip() + " ⚠️ " + " ".join(issues)
    return r


def check(r: dict, profile: str, description: str) -> list[str]:
    """Every deterministic check, in order. Mutates r (safe fixes, coverage)."""
    gpa_rule(r, description)
    return verify(r, profile) + lint(r) + coverage(r, profile, description)


_GPA = re.compile(r"\s*(?:[|;,·]\s*)?\bGPA\b:?\s*(\d\.\d{1,2})(?:\s*/\s*4(?:\.0+)?)?\s*(?:[|;,·]\s*)?", re.I)
GPA_FLOOR = 3.5   # below this, students' resumes that land offers leave it off


def gpa_rule(r: dict, description: str) -> None:
    """Drop a GPA under 3.5 unless the posting asks about GPA. Mutates r."""
    if re.search(r"\bG\.?P\.?A\b|grade point", description or "", re.I):
        return

    def strip(text: str) -> str:
        def one(m):
            if float(m.group(1)) >= GPA_FLOOR:
                return m.group(0)
            # keep one separator if text continues on both sides
            return " | " if m.start() > 0 and m.end() < len(text) else ""
        return _GPA.sub(one, text or "").strip(" |;,·")

    for e in r.get("education") or []:
        e["subheading"] = strip(e.get("subheading", ""))
        e["bullets"] = [b for b in (strip(b) for b in e.get("bullets") or []) if b.strip(" .")]


# ---------------------------------------------------------------------------
# Truth check: the prompt says "only facts from the profile"; this enforces it
# for the two things that can be checked mechanically.
# ---------------------------------------------------------------------------
def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9+#]", "", (s or "").lower())


def _split_items(items: str) -> list[str]:
    """Comma-split a skills line, ignoring commas inside parentheses."""
    out, depth, cur = [], 0, ""
    for ch in items or "":
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth <= 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return [x for x in out + [cur.strip()] if x]


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


def verify(r: dict, profile: str) -> list[str]:
    """Drop skills the profile never mentions; flag numbers it doesn't contain.
    Mutates r. Returns human-readable issues (empty when clean)."""
    prof = _compact(profile)
    prof_nums = {n.replace(",", "") for n in _NUM.findall(profile or "")}
    issues, dropped = [], []
    for line in r.get("skills") or []:
        keep = []
        for item in _split_items(line.get("items", "")):
            base = _compact(re.sub(r"\(.*?\)", "", item))
            if not base or base in prof or base.rstrip("s") in prof:
                keep.append(item)
            else:
                dropped.append(item)
        line["items"] = ", ".join(keep)
    r["skills"] = [x for x in r.get("skills") or [] if x.get("items")]
    if dropped:
        issues.append(f"Removed skills not in your profile: {', '.join(dropped)}.")
    bad = []
    for sec in ("education", "experience", "projects"):
        for e in r.get(sec) or []:
            for b in e.get("bullets") or []:
                bad += [n for n in _NUM.findall(b) if n.replace(",", "") not in prof_nums]
    if bad:
        issues.append(f"Check these numbers, not found in your profile: {', '.join(sorted(set(bad)))}.")
    return issues


# ---------------------------------------------------------------------------
# Keywords: which of the posting's asks the profile can honestly cover, and
# whether the finished resume actually shows them (ATS ranking runs on these).
# ---------------------------------------------------------------------------
def profile_skills(profile: str) -> list[str]:
    """Skill names from the profile's Skills section, annotations stripped."""
    m = re.search(r"^##\s+Skills.*?$(.*?)(?=^##\s|\Z)", profile or "", re.M | re.S)
    out: list[str] = []
    for line in (m.group(1) if m else "").splitlines():
        if not line.lstrip().startswith("-") or ":**" not in line:
            continue
        for item in _split_items(line.split(":**", 1)[1]):
            item = re.sub(r"\(.*?\)|\[.*?\]", "", item)
            item = re.split(r"\s+incl\.?\s", item)[0]
            for part in re.split(r"\s*/\s*|\s+\+\s+|\s+and\s+", item):
                part = part.strip(" .")
                if part and part not in out:
                    out.append(part)
    return out


def _mentions(term: str, text: str) -> bool:
    """Whole-word match; short terms (Go, SQL, AWS) are case-sensitive so the
    verb "go" doesn't count as the language."""
    pat = r"(?<![\w+#])" + re.escape(term) + r"(?![\w+#])"
    return bool(re.search(pat, text or "", 0 if len(term) <= 3 else re.I))


# Too generic to count as a skill match on their own.
_GENERIC = {"prompt", "semantic", "embeddings", "structured extraction", "reranking"}
# Other ways a posting writes a skill the profile names. First = profile term.
_ALIASES = {
    "LLM pipelines": ["LLM", "LLMs", "large language model", "large language models"],
    "OpenAI APIs": ["OpenAI"], "Claude": ["Anthropic"], "PostgreSQL": ["Postgres"],
    "GitHub Actions CI": ["GitHub Actions", "CI/CD", "continuous integration"],
    "Hugging Face Transformers": ["Hugging Face", "HuggingFace", "Transformers"],
    "scikit-learn": ["sklearn"], "Capacitor iOS": ["iOS"], "Node.js": ["NodeJS"],
    "vector search": ["vector database", "vector databases", "RAG", "retrieval-augmented generation"],
    "hybrid retrieval": ["information retrieval", "search ranking"],
    "JavaScript": ["JS"], "TypeScript": ["TS"], "Next.js": ["NextJS"], "React": ["React.js", "ReactJS"],
}


def _forms(term: str) -> list[str]:
    return [term] + _ALIASES.get(term, [])


def posting_keywords(profile: str, description: str) -> list[str]:
    """Profile skills the posting asks for, in the posting's own wording."""
    out = []
    for t in profile_skills(profile):
        if t.lower() in _GENERIC:
            continue
        hit = next((f for f in _forms(t) if _mentions(f, description)), None)
        if hit and hit not in out:
            out.append(hit if hit == t else f"{hit} ({t})")
    return out


def _resume_text(r: dict) -> str:
    parts = [s.get("items", "") for s in r.get("skills") or []]
    for sec in ("education", "experience", "projects"):
        for e in r.get(sec) or []:
            parts += [e.get("heading", ""), e.get("subheading", "")] + list(e.get("bullets") or [])
    return "\n".join(parts).replace("**", "")


def coverage(r: dict, profile: str, description: str) -> list[str]:
    """Record keyword coverage on r and report skills you have that the posting
    asks for but the resume never shows."""
    want = posting_keywords(profile, description)
    text = _resume_text(r)
    # "LLMs (LLM pipelines)" counts as shown if either form is on the page.
    def shown(k: str) -> bool:
        posting, _, prof = k.partition(" (")
        prof = prof.rstrip(")") or posting
        return any(_mentions(f, text) for f in [posting] + _forms(prof))
    missing = [k.partition(" (")[0] for k in want if not shown(k)]
    r["coverage"] = {"matched": len(want) - len(missing), "of": len(want), "missing": missing}
    if missing:
        return [f"The posting mentions {', '.join(missing)}, which you have but this resume doesn't show."]
    return []


# ---------------------------------------------------------------------------
# Language lint. Errors are the best-measured reason resumes get rejected, so
# the safe things are fixed outright and the rest flagged. Mutates r.
# ---------------------------------------------------------------------------
_ANNOTATION = re.compile(
    r"\s*\((?:[^()]*\b(?:strong|used|familiar|projects?|pretrained|coursework|personal)\b[^()]*)\)", re.I)
_SWAPS = [(r"\butiliz(?:e|es)\b", "use"), (r"\butilized\b", "used"), (r"\butilizing\b", "using"),
          (r"\bleverag(?:e|es)\b", "use"), (r"\bleveraged\b", "used"), (r"\bleveraging\b", "using")]
_WEAK = re.compile(r"^(responsible for|helped|worked on|assisted|participated|involved in|tasked with)\b", re.I)
_FLUFF = re.compile(r"\b(spearhead\w*|seamless\w*|robust|cutting[- ]edge|state[- ]of[- ]the[- ]art|"
                    r"passionate|innovative|various|synerg\w*|world[- ]class|best[- ]in[- ]class)\b", re.I)
_PRONOUN = re.compile(r"\b(I|my|me|we|our|us)\b")
_DATE_RANGE = re.compile(r"(\w)(?:\s*[-—–]\s*|\s+to\s+)(\d{4}|[A-Z][a-z]{2,8}\b|Present)")


def _swap(text: str) -> str:
    for pat, rep in _SWAPS:
        text = re.sub(pat, lambda m, rep=rep: rep.capitalize() if m.group(0)[0].isupper() else rep,
                      text, flags=re.I)
    return text


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\s+([,;:]|\.(?!\w))", r"\1", text)           # "tool ,x" / "end ." but not " .edu"
    return re.sub(r"(?<!\d)([,;])(?=[A-Za-z])", r"\1 ", text)     # ",fast" but not "90,000" or "a:b"


_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_SEASONS = {"winter": 1, "spring": 3, "summer": 6, "fall": 9, "autumn": 9}


def _start(dates: str) -> tuple[int, int]:
    """(year, month) an entry starts, for sorting; (0, 0) if unreadable."""
    m = re.search(r"(?:([A-Za-z]+)\.?\s+)?(\d{4})", dates or "")
    if not m:
        return (0, 0)
    word = (m.group(1) or "").lower()
    return (int(m.group(2)), _MONTHS.get(word[:3]) or _SEASONS.get(word, 1))


def order_experience(r: dict) -> None:
    """Reverse-chronological by start date (incoming roles land on top).
    Stable, so ties keep the model's order. Mutates r."""
    if r.get("experience"):
        r["experience"].sort(key=lambda e: _start(e.get("dates", "")), reverse=True)


def lint(r: dict) -> list[str]:
    order_experience(r)
    flags: list[str] = []
    for s in r.get("skills") or []:
        s["items"] = _clean(_ANNOTATION.sub("", s.get("items", "")))
        if len(_split_items(s["items"])) > 10:
            flags.append(f'the {s.get("label", "")} skills line has more than 9 items')
    verbs: dict[str, int] = {}
    for sec in ("education", "experience", "projects"):
        for e in r.get(sec) or []:
            e["dates"] = _DATE_RANGE.sub(r"\1 – \2", _clean(e.get("dates", "")))
            ongoing = "present" in e["dates"].lower() or "incoming" in e.get("heading", "").lower()
            fixed = []
            for b in e.get("bullets") or []:
                b = _swap(_clean(b))
                if b and b[-1] not in ".!?":
                    b += "."
                b = b[:1].upper() + b[1:]
                plain = b.replace("**", "")
                lead = plain.split(" ", 1)[0].lower().strip(",")
                verbs[lead] = verbs.get(lead, 0) + 1
                if _WEAK.search(plain):
                    flags.append(f'weak opener "{plain[:30]}…"')
                for w in {m.group(0).lower() for m in _FLUFF.finditer(plain)}:
                    flags.append(f'filler word "{w}"')
                if _PRONOUN.search(plain):
                    flags.append(f'pronoun in "{plain[:30]}…"')
                if not ongoing and sec == "experience" and lead.endswith("ing"):
                    flags.append(f'"{lead}" should be past tense')
                if b.count("**") > 2:
                    flags.append(f'more than one bold phrase in "{plain[:30]}…"')
                if len(plain.split()) > 36:
                    flags.append(f'bullet over two lines ("{plain[:30]}…")')
                fixed.append(b)
            if e.get("bullets") is not None:
                e["bullets"] = fixed
    flags += [f'"{v}" starts {n} bullets' for v, n in verbs.items() if n >= 3]
    return [f"Style: {'; '.join(dict.fromkeys(flags))}."] if flags else []


def ats_check(pdf: bytes, r: dict) -> list[str]:
    """Read the PDF back the way a parser would and check nothing got lost."""
    try:
        from pypdf import PdfReader
        text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf)).pages)
    except Exception:  # noqa: BLE001 - pypdf missing or unreadable PDF
        return []
    flat = re.sub(r"\s+", " ", text).lower()
    lost = [h for h in ("Education", "Experience", "Projects", "Technical Skills")
            if r.get(h.split()[-1].lower()) and h.lower() not in flat]
    for c in [r.get("name") or ""] + [c for c in r.get("contact") or [] if "@" in c]:
        if c and c.lower() not in flat:
            lost.append(c)
    for sec in ("experience", "projects"):
        for e in r.get(sec) or []:
            for b in e.get("bullets") or []:
                head = " ".join(b.replace("**", "").split()[:5]).lower()
                if head and head not in flat:
                    lost.append(f'"{head}…"')
    return [f"ATS check: a text parser couldn't read {', '.join(lost[:5])}."] if lost else []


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
@page { size: Letter; margin: 0.45in 0.5in; }
:root { --s: {{SCALE}}; }
* { box-sizing: border-box; }
body { margin: 0; color: #000; font-family: "Times New Roman", Times, "Liberation Serif", serif;
       font-size: calc(10.5pt * var(--s)); line-height: 1.22; }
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


MIN_SCALE = 10 / 10.5  # 10pt body text: the floor recruiters and ATS guides recommend


def trim(r: dict) -> str | None:
    """Remove the least important line of content. Returns what was cut, or
    None when nothing sensible is left to cut. Mutates r."""
    projects, exp, skills = r.get("projects") or [], r.get("experience") or [], r.get("skills") or []
    for e in reversed(projects):                     # 1. extra project bullets
        if len(e.get("bullets") or []) > 1:
            e["bullets"].pop()
            return f"a bullet from {e.get('heading', 'a project')}"
    if len(skills) > 3:                              # 2. a 4th+ skills line
        return f"the {skills.pop().get('label', '')} skills line"
    if len(projects) > 2:                            # 3. a third project
        return f"the {projects.pop().get('heading', '')} project"
    for e in reversed(exp):                          # 4. older experience bullets
        if len(e.get("bullets") or []) > 1:
            e["bullets"].pop()
            return f"a bullet from {e.get('heading', 'a role')}"
    return None


def render(r: dict) -> tuple[bytes, int]:
    """Returns (pdf_bytes, pages). Tightens the type a little, then trims the
    least important content until it fits one page. Cuts go into r["notes"]."""
    chrome = find_chrome()
    if not chrome:
        raise RuntimeError("no Chrome/Chromium found for PDF rendering")
    pdf, pages, cuts = b"", 0, []
    for scale in (1.0, 0.975, MIN_SCALE):
        pdf = html_to_pdf(to_html(r, scale), chrome)
        pages = page_count(pdf)
        if pages <= 1:
            return _checked(pdf, r), pages
    for _ in range(10):
        cut = trim(r)
        if not cut:
            break
        cuts.append(cut)
        pdf = html_to_pdf(to_html(r, MIN_SCALE), chrome)
        pages = page_count(pdf)
        if pages <= 1:
            break
    if cuts:
        r["notes"] = (r.get("notes") or "").strip() + f" To fit one page I cut {'; '.join(cuts)}."
    return _checked(pdf, r), pages


def _checked(pdf: bytes, r: dict) -> bytes:
    issues = ats_check(pdf, r)
    if issues:
        r["notes"] = (r.get("notes") or "").strip() + " ⚠️ " + " ".join(issues)
    return pdf


def filename(r: dict, fallback_company: str = "") -> str:
    name = re.sub(r"[^A-Za-z]+", "_", r.get("name") or "Resume").strip("_")
    co = re.sub(r"[^A-Za-z0-9]+", "", r.get("company") or fallback_company)[:30]
    return f"{name}_{co or 'Tailored'}_Resume.pdf"
