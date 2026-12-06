"""Decide whether a posting is a CS internship in the US.

Four gates, in order: internship → CS allowlist → veto → location.
Every gate is driven by config/filters.yaml so tuning needs no code change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .models import Job

# US states + DC + PR, as full names and postal codes.
US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC", "puerto rico": "PR",
}

US_CITIES = {
    "san francisco", "sf", "new york", "nyc", "seattle", "austin", "boston",
    "cambridge", "chicago", "los angeles", "san jose", "palo alto",
    "mountain view", "sunnyvale", "santa clara", "menlo park", "redmond",
    "bellevue", "denver", "atlanta", "dallas", "houston", "miami", "phoenix",
    "portland", "san diego", "pittsburgh", "philadelphia", "detroit",
    "minneapolis", "salt lake city", "boulder", "raleigh", "durham",
    "arlington", "bethesda", "mclean", "reston", "irvine", "culver city",
    "brooklyn", "oakland", "berkeley", "washington dc", "nashville",
    "columbus", "ann arbor", "madison", "st. louis", "kirkland", "hillsboro",
    # P&G's US sites. Workday gives them as unpunctuated plant names with no
    # state ("CINCINNATI GENERAL OFFICES", "MASON BUS AND INNOVATION CTR"),
    # which the state/postal-code checks below can't see. Deliberately NOT
    # adding P&G's Lima, Ohio plant — "LIMA GO" is indistinguishable from
    # Lima, Peru, and a wrong US call is worse than a missed plant req.
    "cincinnati", "mason", "iowa city", "west chester", "greensboro",
    "cape girardeau", "box elder", "brown summit", "tabler station",
    "st. bernard", "oxnard", "sacramento",
}

# Substrings that positively identify the US.
US_MARKERS = (
    "united states", "u.s.", "usa", "u.s.a", "remote - us", "remote, us",
    "us-remote", "remote us", "us remote",
)

CANADA_MARKERS = (
    "canada", "toronto", "vancouver", "montreal", "ottawa", "waterloo",
    "calgary", "edmonton", "mississauga", "ontario", "quebec",
    "british columbia", "alberta",
)

# Countries/cities that positively identify a NON-US posting. Used to reject
# when no US marker is present.
NON_US_MARKERS = (
    "united kingdom", "london", "ireland", "dublin", "germany", "berlin",
    "munich", "france", "paris", "netherlands", "amsterdam", "spain",
    "madrid", "barcelona", "italy", "milan", "rome", "switzerland", "zurich",
    "geneva", "sweden", "stockholm", "norway", "oslo", "denmark",
    "copenhagen", "finland", "helsinki", "poland", "warsaw", "krakow",
    "portugal", "lisbon", "belgium", "brussels", "austria", "vienna",
    "czech", "prague", "romania", "bucharest", "greece", "athens",
    "india", "bangalore", "bengaluru", "hyderabad", "mumbai", "delhi",
    "gurgaon", "gurugram", "pune", "chennai", "noida",
    "china", "beijing", "shanghai", "shenzhen", "hong kong", "taiwan",
    "taipei", "japan", "tokyo", "korea", "seoul", "singapore", "malaysia",
    "kuala lumpur", "indonesia", "jakarta", "thailand", "bangkok",
    "vietnam", "philippines", "manila", "australia", "sydney", "melbourne",
    "new zealand", "auckland", "brazil", "sao paulo", "mexico",
    "guadalajara", "mexico city", "argentina", "chile", "colombia",
    "bogota", "costa rica", "israel", "tel aviv", "uae", "dubai",
    "saudi", "riyadh", "egypt", "cairo", "south africa", "nigeria",
    "kenya", "turkey", "istanbul", "ukraine", "kyiv",
    # UK nations and cities. Needed because "Cambridge, UK" otherwise hits
    # Cambridge (MA) in US_CITIES. "england" is checked with "new england"
    # stripped out first — see _segment_ok.
    "england", "scotland", "wales", "edinburgh", "manchester", "glasgow",
    "cambridgeshire", "belfast",
)

# Non-US codes that are only safe as whole tokens — as a substring "uk"
# fires inside "Milwaukee".
NON_US_TOKENS = {"uk", "u.k", "u.k.", "gb", "gbr"}

# Named metros for the optional `location.areas` targeting list. Each entry
# expands to the spellings ATS boards actually use, because a posting in
# Brooklyn or Sunnyvale never says "New York" or "Bay Area".
#
# Two-letter codes are matched as whole tokens, everything else as a
# substring — "ny" as a substring fires inside "Germany".
#
# An `areas` entry that isn't listed here is used as a literal substring, so
# you can write any city without touching this table.
METRO_ALIASES = {
    "new york": (
        "new york", "nyc", "manhattan", "brooklyn", "queens", "bronx",
        # NYC-metro offices that people commute to from the city.
        "jersey city", "hoboken", "newark", "long island city",
    ),
    "san francisco": (
        "san francisco", "sf", "bay area", "palo alto", "mountain view",
        "sunnyvale", "santa clara", "menlo park", "san jose", "san mateo",
        "redwood city", "oakland", "berkeley", "cupertino", "foster city",
    ),
    "seattle": ("seattle", "bellevue", "redmond", "kirkland"),
    "boston": ("boston", "cambridge", "somerville", "waltham"),
    "los angeles": ("los angeles", "culver city", "santa monica", "pasadena"),
    "chicago": ("chicago", "evanston"),
    "washington dc": (
        "washington dc", "washington, d.c", "arlington", "bethesda",
        "mclean", "reston", "alexandria",
    ),
    "cincinnati": ("cincinnati", "mason", "west chester", "st. bernard"),
    "austin": ("austin",),
    "atlanta": ("atlanta",),
    "denver": ("denver", "boulder"),
    "philadelphia": ("philadelphia", "philly"),
    "pittsburgh": ("pittsburgh",),
    "san diego": ("san diego",),
    "dallas": ("dallas", "plano", "irving"),
    "detroit": ("detroit", "ann arbor"),
    "raleigh": ("raleigh", "durham", "chapel hill", "research triangle"),
    # Whole state — for priority_areas. "ca" is matched as a whole token, so
    # "San Diego, CA" hits and "Chicago" doesn't. Canada is already gone by
    # the time this runs (gate 4).
    "california": (
        "california", "ca", "san francisco", "bay area", "palo alto",
        "mountain view", "sunnyvale", "santa clara", "menlo park", "san jose",
        "san mateo", "redwood city", "oakland", "berkeley", "cupertino",
        "foster city", "los angeles", "culver city", "santa monica",
        "pasadena", "san diego", "irvine", "sacramento", "el segundo",
        "hawthorne", "emeryville", "south san francisco", "burlingame",
    ),
}

# Locations carrying no geography at all. The area gate can't judge these, so
# they follow fail_open like the US gate does.
NO_GEOGRAPHY_RE = re.compile(
    r"[\s|,\-]*(remote|anywhere|global|flexible|in-office"
    r"|multiple locations|\d+\s+locations?)[\s|,\-]*",
    re.I,
)

PHD_RE = re.compile(r"\b(ph\.?d|doctoral|doctorate)\b", re.I)

# City shorthands that only ever mean the US. Checked before the non-US
# markers, so "NY, SF, London (UK) & Toronto (CA)" still counts as US.
STRONG_US_TOKENS = {"nyc", "ny", "sf", "sfo"}

# -- season gate --------------------------------------------------------------
_SEASON = r"(spring|summer|fall|autumn|winter)"
_YEAR_RE = re.compile(r"(?<![\d.])(20[2-3]\d)(?![\d.])")


def _season_end(season: str | None, year: int) -> date:
    """Last day an internship labelled `season year` could still be running.

    Generous on purpose: "Winter 2026" means Jan-Apr 2026 to some companies
    and Dec 2026 - Apr 2027 to others, so it runs to April of the next year.
    """
    if season == "winter":
        return date(year + 1, 4, 30)
    if season == "spring":
        return date(year, 5, 31)
    if season == "summer":
        return date(year, 8, 31)
    return date(year, 12, 31)          # fall / autumn / bare year


def season_end(text: str) -> date | None:
    """Latest end date of any season/year named in `text`; None if no year.

    "Fall 2025/Summer 2026" -> 2026-08-31. "2027 Summer Intern" -> 2027-08-31.
    """
    text = (text or "").lower()
    ends = []
    for m in _YEAR_RE.finditer(text):
        before = re.findall(_SEASON, text[max(0, m.start() - 16):m.start()])
        after = re.match(r"[\s\-,]*" + _SEASON, text[m.end():m.end() + 12])
        season = before[-1] if before else (after.group(1) if after else None)
        if season == "autumn":
            season = "fall"
        ends.append(_season_end(season, int(m.group(1))))
    return max(ends) if ends else None


def season_over(text: str, today: date | None = None) -> bool:
    """True when every season/year named in `text` has already ended."""
    end = season_end(text)
    return end is not None and end < (today or date.today())


def _compile(patterns: list[str]) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in patterns or []]


def _any(pats: list[re.Pattern], text: str) -> bool:
    return any(p.search(text) for p in pats)


@dataclass
class Verdict:
    ok: bool
    reason: str = ""
    is_phd: bool = False


class Filters:
    def __init__(self, cfg: dict):
        self.internship = _compile(cfg.get("internship", []))
        self.internship_exclude = _compile(cfg.get("internship_exclude", []))
        self.cs_include = _compile(cfg.get("cs_include", []))
        self.cs_include_generic = _compile(cfg.get("cs_include_generic", []))
        self.cs_exclude = _compile(cfg.get("cs_exclude", []))
        self.cs_exclude_override = _compile(cfg.get("cs_exclude_override", []))

        loc = cfg.get("location") or {}
        self.loc_mode = loc.get("mode", "us")
        self.loc_fail_open = loc.get("fail_open", True)
        # Optional metro targeting. Empty list = no targeting, which is the
        # default and matches the behaviour before this existed.
        self.areas = self._expand_areas(loc.get("areas") or [])
        # Priority metros: matching jobs are badged and sent first. Unlike
        # `areas`, this never drops anything. {label: [area names]}
        self.priority = {
            str(label): self._expand_areas(names or [])
            for label, names in (cfg.get("priority_areas") or {}).items()
        }
        self.exclude_phd = cfg.get("exclude_phd", False)
        self.drop_past_seasons = cfg.get("drop_past_seasons", True)
        self.max_alerts = cfg.get("max_alerts_per_run", 15)
        self.company_caps = {
            str(k).strip().lower(): int(v)
            for k, v in (cfg.get("company_caps") or {}).items()
        }

    def apply_caps(self, matches: list) -> tuple[list, list]:
        """Trim companies in `company_caps` to their newest N matches.

        Takes and returns (Job, Verdict) pairs: (kept, dropped). Order of the
        kept list is preserved. Jobs with no parseable date sort as oldest.
        """
        if not self.company_caps:
            return matches, []
        from .site import parse_date  # local: site imports nothing from here

        by_company: dict[str, list] = {}
        for pair in matches:
            key = pair[0].company.lower()
            if key in self.company_caps:
                by_company.setdefault(key, []).append(pair)

        drop_ids = set()
        for key, pairs in by_company.items():
            pairs.sort(key=lambda p: parse_date(p[0].posted_at), reverse=True)
            drop_ids.update(id(p) for p in pairs[self.company_caps[key]:])

        kept = [p for p in matches if id(p) not in drop_ids]
        dropped = [p for p in matches if id(p) in drop_ids]
        return kept, dropped

    @staticmethod
    def _expand_areas(names: list[str]) -> list[tuple[str, ...]]:
        """Turn ["new york", "cincinnati"] into their alias tuples.

        An unknown name is kept as-is, so any city works without editing
        METRO_ALIASES — you just don't get the surrounding suburbs.
        """
        out = []
        for name in names:
            key = str(name).strip().lower()
            if not key:
                continue
            out.append(METRO_ALIASES.get(key, (key,)))
        return out

    # -- gate 5 (optional) -------------------------------------------------
    def area_ok(self, raw: str) -> bool:
        """Is this posting in one of the targeted metros?

        Off unless `location.areas` is set. Runs after the US gate, so it only
        ever narrows an already-US posting. Multi-office postings pass if ANY
        office is in a targeted metro, and postings with no geography at all
        ("Remote", "3 Locations") follow fail_open — same reasoning as gate 4:
        a missed posting costs more than an extra notification.
        """
        if not self.areas:
            return True
        hit = self._in_areas(raw, self.areas)
        return self.loc_fail_open if hit is None else hit

    def priority_label(self, raw: str) -> str | None:
        """'NYC' / 'California' / … if the posting is in a priority metro."""
        for label, areas in self.priority.items():
            if self._in_areas(raw, areas):
                return label
        return None

    @staticmethod
    def _in_areas(raw: str, areas: list) -> bool | None:
        """True/False, or None when the location carries no geography."""
        raw = (raw or "").strip()
        if not raw:
            return None

        segments = [s for s in re.split(r"[|;]", raw) if s.strip()] or [raw]
        judged_any = False
        for seg in segments:
            loc = seg.strip().lower()
            if NO_GEOGRAPHY_RE.fullmatch(loc):
                continue  # tells us nothing; let another segment decide
            judged_any = True
            tokens = set(re.split(r"[,|/()\-\s]+", loc))
            for aliases in areas:
                for alias in aliases:
                    hit = alias in tokens if len(alias) == 2 else alias in loc
                    if hit:
                        return True

        # Every segment was "Remote"/"3 Locations" — nothing to judge.
        return None if not judged_any else False

    # -- gate 4 ------------------------------------------------------------
    def location_ok(self, raw: str) -> bool:
        """A named location must show positive evidence of being in the US.

        Fail-open applies only when there's nothing to go on (blank, or a bare
        "Remote"). Anything else that names a place we can't confirm as US is
        rejected — otherwise foreign cities we don't have in NON_US_MARKERS
        (Belgrade, Cluj, Wrocław, ...) sail straight through.
        """
        if self.loc_mode == "anywhere":
            return True

        raw = (raw or "").strip()
        if not raw:
            return self.loc_fail_open

        # Providers join multiple offices with "|" or ";". Evaluate each
        # separately and accept if ANY is in the US — otherwise a posting
        # listing "Warsaw, Poland | New York, NY" gets vetoed by Warsaw.
        segments = [s for s in re.split(r"[|;]", raw) if s.strip()]
        if len(segments) > 1:
            return any(self._segment_ok(s) for s in segments)
        return self._segment_ok(raw)

    def _segment_ok(self, raw: str) -> bool:
        loc = raw.strip().lower()
        if not loc:
            return False

        allow_ca = self.loc_mode == "us_ca"
        tokens = set(re.split(r"[,|/()\-\s]+", loc))
        # "New England" is a US region; don't let it read as England.
        loc_for_markers = loc.replace("new england", "")
        has_non_us = (any(m in loc_for_markers for m in NON_US_MARKERS)
                      or bool(tokens & NON_US_TOKENS))
        is_canada = any(m in loc for m in CANADA_MARKERS)

        # A posting listing several offices counts if ANY of them is in the US.
        if any(m in loc for m in US_MARKERS) or tokens & STRONG_US_TOKENS:
            return True
        if allow_ca and is_canada:
            return True

        if not has_non_us:
            if any(name in loc for name in US_STATES):
                return True
            if any(c in loc for c in US_CITIES):
                return True
            # Postal codes as standalone tokens: "US, CA, Santa Clara",
            # "Austin, TX". Substring matching would fire on "IN" inside
            # "Bangalore, India", hence the tokenization.
            if tokens & {c.lower() for c in US_STATES.values()}:
                return True

        if has_non_us or (is_canada and not allow_ca):
            return False

        # No geography attached at all — can't rule it out, so don't.
        # Workday in particular collapses multi-office reqs to "3 Locations".
        if re.fullmatch(
            r"[\s|,\-]*(remote|anywhere|global|flexible|in-office"
            r"|multiple locations|\d+\s+locations?)[\s|,\-]*",
            loc,
        ):
            return self.loc_fail_open

        # Named a place, but nothing identifies it as US.
        return False

    # -- full evaluation ---------------------------------------------------
    def evaluate(self, job: Job, assume_us: bool = False,
                 today: date | None = None) -> Verdict:
        title = job.title.lower()
        # Department is included for the CS gate only: "Intern" in a
        # department name shouldn't satisfy gate 1.
        cs_text = f"{title} {job.department.lower()}"

        if not _any(self.internship, title):
            return Verdict(False, "not-an-internship")
        if _any(self.internship_exclude, title):
            return Verdict(False, "internship-role-excluded")

        # "Software Engineer Intern (Summer 2026)" in December 2026: still
        # listed, long over. Only the title counts — descriptions mention
        # graduation years and past cohorts all the time.
        if self.drop_past_seasons and season_over(title, today):
            return Verdict(False, "past-season")

        if not (_any(self.cs_include, cs_text)
                or _any(self.cs_include_generic, cs_text)):
            return Verdict(False, "no-cs-signal")

        # The veto always applies — generic allow patterns like "engineering
        # intern" would otherwise wave through "Mechanical Engineer Intern".
        # cs_exclude_override immunizes titles that are unambiguously software
        # even with a veto word present ("ML Intern, Silicon Architecture").
        # When the title carries its own CS signal, only the title is vetoed:
        # Amazon files "Data Center Infrastructure Engineer" under
        # "Facilities", Zoox files "AI Engineering Intern" under "Safety
        # Policy and Strategy". The department only gets a say when it was
        # the department that supplied the CS signal in the first place.
        # The override still reads the department too ("Research Scientist
        # Intern - Robot Policy" filed under Machine Learning stays in).
        veto_text = title if _any(self.cs_include, title) else cs_text
        if _any(self.cs_exclude, veto_text) and not _any(
            self.cs_exclude_override, cs_text
        ):
            return Verdict(False, "non-cs-discipline")

        # assume_us: for companies that only hire in the US but write
        # non-geographic locations ("Flexible - Any SpaceX Site").
        if not assume_us and not self.location_ok(job.location):
            return Verdict(False, "location")

        # Metro targeting, if configured. assume_us companies are exempt from
        # gate 4 but NOT from this one — "Flexible - Any SpaceX Site" carries
        # no geography, so it falls through to fail_open below.
        if not self.area_ok(job.location):
            return Verdict(False, "outside-target-area")

        is_phd = bool(PHD_RE.search(job.title))
        if is_phd and self.exclude_phd:
            return Verdict(False, "phd-required")

        return Verdict(True, "match", is_phd)
