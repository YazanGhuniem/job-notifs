"""Score how well a posting fits Yazan's profile, 1-10, with one strength and
one gap. Shown on every alert; low scores get folded into the daily digest.
"""

from __future__ import annotations

from .llm import LLM

SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer"},
        "strength": {"type": "string"},
        "gap": {"type": "string"},
    },
    "required": ["score", "strength", "gap"],
    "additionalProperties": False,
}

SYSTEM = """You screen internship postings for one candidate and rate how worth applying each one is.

Candidate profile (the only source of truth about them):
<profile>
{profile}
</profile>

Score 1-10:
- 9-10: squarely their strengths (Python/TypeScript, LLM/ML pipelines, full-stack web, data work) and they meet the stated requirements.
- 7-8: solid match, maybe one notable gap.
- 5-6: plausible stretch.
- 3-4: weak match: wrong specialty, or heavy requirements they lack.
- 1-2: not for them: requires a PhD or graduate enrollment, is a non-CS discipline, or excludes them (for example a citizenship or graduation-year requirement they fail).
Internships rarely demand everything they list, so don't over-penalise nice-to-haves. Weigh hard requirements (degree level, graduation window, clearance) heavily.

strength: the single most relevant thing they bring, under 12 words, citing a specific item from the profile.
gap: the most important missing requirement or risk, under 12 words. Write "none" if there's nothing notable.
Never invent experience the profile doesn't contain."""


def score_job(llm: LLM, profile: str, job, description: str,
              model: str, effort: str = "low") -> dict | None:
    if not (llm.available and profile):
        return None
    body = description.strip() or "(No description available. Judge from the title.)"
    prompt = (
        f"Company: {job.company}\nTitle: {job.title}\n"
        f"Location: {job.location}\nDepartment: {job.department}\n\n"
        f"Posting:\n{body[:9000]}"
    )
    res = llm.json(system=SYSTEM.format(profile=profile), prompt=prompt,
                   schema=SCHEMA, model=model, effort=effort, max_tokens=4000)
    if not res:
        return None
    try:
        score = max(1, min(10, int(res.get("score", 0))))
    except (TypeError, ValueError):
        return None
    return {
        "score": score,
        "strength": str(res.get("strength", ""))[:140],
        "gap": str(res.get("gap", ""))[:140],
        "had_description": bool(description.strip()),
    }
