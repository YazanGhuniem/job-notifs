"""Internship notifier — fetch, filter, alert.

    python -m src.main --dry-run                    # no messages sent
    python -m src.main --dry-run --show-rejected    # filter tuning
    python -m src.main --company anthropic
    python -m src.main --test-notify
    python -m src.main --dry-run --score            # + fit scores (uses AI)
    python -m src.main --respond                    # only handle Telegram taps,
                                                    #   digests and resumes
    python -m src.main --tailor <job-url>           # build one resume to out/
    python -m src.main                              # real run
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import sys
from pathlib import Path

import yaml

from . import pipeline
from . import resume as resume_mod
from .describe import get_description
from .filters import Filters
from .llm import LLM, load_ai_config
from .models import Job
from .notify import Telegram, send_digest
from .providers import REGISTRY
from .providers.base import make_session
from .site import build as build_site
from .site import write_private
from .state import State
from .vault import PrivateStore

ROOT = Path(__file__).resolve().parent.parent
COMPANIES = ROOT / "config" / "companies.yaml"
FILTERS = ROOT / "config" / "filters.yaml"
STATE = ROOT / "state" / "seen.json"
PRIVATE = ROOT / "state" / "private.json"
DOCS = ROOT / "docs"
OUT = ROOT / "out"
WORKERS = 8


def load_yaml(path: Path) -> dict:
    with path.open() as f:
        return yaml.safe_load(f) or {}


def fetch_company(session, name: str, cfg: dict) -> tuple[str, list[Job], str]:
    """Returns (name, jobs, error). Never raises — one dead board must not
    take down the whole run."""
    try:
        provider = REGISTRY.get(cfg.get("ats", ""))
        if provider is None:
            return name, [], f"unknown ats '{cfg.get('ats')}'"
        jobs = provider(session, cfg.get("name", name), cfg)
        for j in jobs:
            j.ats = cfg.get("ats", "")
            j.board = cfg.get("token", "")
        return name, jobs, ""
    except Exception as e:  # noqa: BLE001 - deliberate catch-all
        return name, [], f"{type(e).__name__}: {e}"


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Local convenience: read KEY=value lines from .env. Never overrides a
    variable that's already set (CI secrets always win)."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def load_profile(ai_cfg: dict) -> str:
    """The experience file: PROFILE_MD secret in CI, the local file otherwise."""
    if os.environ.get("PROFILE_MD", "").strip():
        return os.environ["PROFILE_MD"]
    path = ROOT / (ai_cfg.get("profile_path") or "profile/experience.md")
    return path.read_text() if path.exists() else ""


def interact(tg, store, llm, profile, session, ai_cfg, by_uid, local) -> None:
    """Everything that answers you: taps/replies, digest, resumes, recap."""
    n = pipeline.process_updates(tg, store, by_uid, ai_cfg, DOCS)
    if n:
        print(f"handled {n} Telegram updates")
    n = pipeline.process_site_requests(tg, store, DOCS)
    if n:
        print(f"handled {n} site requests")
    pipeline.send_digest_queue(
        tg, store, hour_utc=int((ai_cfg.get("digest") or {}).get("hour_utc", 13)))
    built = pipeline.build_resumes(tg, store, llm, profile, session, ai_cfg,
                                   by_uid, DOCS, OUT if local else None)
    if built:
        print(f"built {built} resumes")
    pipeline.maybe_recap(tg, store, ai_cfg)


def tailor_one(url: str, llm, profile, session, ai_cfg) -> int:
    """Local helper: build one resume for any posting URL into out/."""
    if not (llm.available and profile):
        print("need AI credentials (or the claude CLI) and a profile")
        return 1
    desc = get_description(session, {"url": url})
    if not desc:
        print("couldn't read that page; nothing to tailor against")
        return 1
    rcfg = ai_cfg.get("resume") or {}
    data = resume_mod.tailor(llm, profile, company="", title="",
                             description=desc, model=rcfg.get("model"),
                             effort=rcfg.get("effort", "high"))
    if not data:
        print(f"AI call failed: {llm.error}")
        return 1
    pdf, pages = resume_mod.render(data)
    OUT.mkdir(exist_ok=True)
    path = OUT / resume_mod.filename(data)
    path.write_bytes(pdf)
    (OUT / (path.stem + ".html")).write_text(resume_mod.to_html(data))
    print(f"wrote {path} ({pages} page{'s' if pages != 1 else ''})")
    cov = data.get("coverage") or {}
    if cov.get("of"):
        print(f"keywords: {cov['matched']}/{cov['of']} of the posting's asks you have are on the page")
    print(f"notes: {data.get('notes')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="internship-notifier")
    ap.add_argument("--dry-run", action="store_true", help="don't send or save")
    ap.add_argument("--show-rejected", action="store_true",
                    help="print near-miss internships and why they failed")
    ap.add_argument("--company", help="only check this company key")
    ap.add_argument("--test-notify", action="store_true",
                    help="send a test Telegram message and exit")
    ap.add_argument("--bootstrap", action="store_true",
                    help="force: mark everything seen without alerting")
    ap.add_argument("--digest", action="store_true",
                    help="send every currently-open match, not just new ones")
    ap.add_argument("--build-site", action="store_true",
                    help="regenerate docs/ only; send nothing, don't touch state")
    ap.add_argument("--score", action="store_true",
                    help="with --dry-run: also fit-score the new jobs")
    ap.add_argument("--respond", action="store_true",
                    help="skip scraping; only handle Telegram, digest, resumes")
    ap.add_argument("--tailor", metavar="URL",
                    help="build one tailored resume for URL into out/ and exit")
    args = ap.parse_args()

    load_dotenv()
    tg = Telegram()

    if args.test_notify:
        tg.send("✅ <b>Internship notifier</b>\nTelegram is wired up correctly.",
                buttons=[[("📝 Tailor resume", "noop"), ("✖ Skip", "noop")]])
        print("sent")
        return 0

    ai_cfg = load_ai_config()
    profile = load_profile(ai_cfg)
    llm = LLM()
    store = PrivateStore(PRIVATE)
    local = not os.environ.get("GITHUB_ACTIONS")
    print(f"AI: {llm.backend} · profile: {'yes' if profile else 'no'} · "
          f"private store: {'on' if store.persistent else 'OFF (no SITE_PASSPHRASE)'}")

    if args.tailor:
        return tailor_one(args.tailor, llm, profile, make_session(), ai_cfg)

    if args.respond:
        interact(tg, store, llm, profile, make_session(), ai_cfg, {}, local)
        write_private(store, DOCS)
        store.save()
        return 0

    companies = load_yaml(COMPANIES).get("companies", {})
    companies = {k: v for k, v in companies.items() if v.get("enabled", True)}
    if args.company:
        if args.company not in companies:
            print(f"unknown company '{args.company}'. known: "
                  f"{', '.join(sorted(companies))}")
            return 1
        companies = {args.company: companies[args.company]}

    filters = Filters(load_yaml(FILTERS))
    state = State(STATE)
    bootstrap = args.bootstrap or state.is_bootstrap

    session = make_session()
    all_jobs: list[Job] = []
    errors: list[tuple[str, str]] = []
    counts: dict[str, int] = {}

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [
            pool.submit(fetch_company, session, name, cfg)
            for name, cfg in companies.items()
        ]
        for fut in cf.as_completed(futures):
            name, jobs, err = fut.result()
            if err:
                errors.append((name, err))
                print(f"  ✗ {name}: {err}", file=sys.stderr)
            else:
                all_jobs.extend(jobs)
                counts[name] = len(jobs)
                print(f"  ✓ {name}: {len(jobs)} postings")

    print(f"\nfetched {len(all_jobs)} postings from "
          f"{len(companies) - len(errors)}/{len(companies)} companies")

    # Display name -> whether the company only hires in the US.
    us_only = {
        cfg.get("name", key): cfg.get("assume_us", False)
        for key, cfg in companies.items()
    }

    matches, rejected = [], []
    for job in all_jobs:
        v = filters.evaluate(job, assume_us=us_only.get(job.company, False))
        if v.ok:
            matches.append((job, v))
        elif args.show_rejected and v.reason != "not-an-internship":
            rejected.append((job, v))

    print(f"{len(matches)} match the CS/US internship filter")

    # Per-company caps (config/filters.yaml: company_caps). Capped-out jobs
    # are marked seen so they can't surface as "new" later on.
    matches, capped = filters.apply_caps(matches)
    for job, _ in capped:
        state.mark_seen(job.uid)
    # Everything still listed gets its last-seen date refreshed, so a posting
    # open for months is never pruned from state and re-sent as "new".
    state.touch(j.uid for j, _ in matches + capped)
    if capped:
        print(f"{len(capped)} dropped by company_caps")

    if args.show_rejected:
        print(f"\n--- rejected internships ({len(rejected)}) ---")
        for job, v in sorted(rejected, key=lambda x: x[1].reason):
            print(f"  [{v.reason:24}] {job.company:14} {job.title[:70]}"
                  f"  ({job.location[:40]})")

    by_uid = {j.uid: (j, filters.priority_label(j.location)) for j, _ in matches}
    new = [(j, v, by_uid[j.uid][1]) for j, v in matches
           if not state.has_seen(j.uid)]
    print(f"{len(new)} are new since last run")

    # Answer taps first, so a resume you asked for isn't stuck behind alerts.
    if not args.dry_run and tg.configured and not args.build_site:
        n = pipeline.process_updates(tg, store, by_uid, ai_cfg, DOCS)
        if n:
            print(f"handled {n} Telegram updates")
    if not args.dry_run and not args.build_site:
        n = pipeline.process_site_requests(tg, store, DOCS)
        if n:
            print(f"handled {n} site requests")

    if (not args.dry_run or args.score) and not bootstrap and not args.digest \
            and not args.build_site:   # a site rebuild must never spend AI calls
        n = pipeline.score_new(new, store, llm, profile, session, ai_cfg)
        if n:
            print(f"fit-scored {n} jobs")

    def rank(item):
        job, _v, prio = item
        fit = store.fit.get(job.uid, {}).get("s") or 0
        return (0 if prio else 1, -fit, job.company, job.title)
    new.sort(key=rank)

    if args.dry_run:
        print("\n--- would notify ---")
        for job, v, prio in new:
            phd = " [PhD]" if v.is_phd else ""
            star = f" ⭐{prio}" if prio else ""
            f = store.fit.get(job.uid)
            fit = f" [fit {f['s']}: {f['st']} / gap: {f['g']}]" if f else ""
            print(f"  {job.company:14} {job.title[:72]}{phd}{star}{fit}")
            print(f"  {'':14} {job.location[:60]}  {job.url}")
        print("\n(dry run — nothing sent, state not saved)")
        return 0

    def publish() -> None:
        """Regenerate the GitHub Pages view. Runs on every real path."""
        n = build_site(matches, state, DOCS, priority={
            u: p for u, (_j, p) in by_uid.items() if p})
        write_private(store, DOCS)
        print(f"wrote docs/ with {n} jobs")

    if args.build_site:
        publish()
        return 0

    if args.digest:
        matches.sort(key=lambda x: (x[0].company, x[0].title))
        n = send_digest(tg, matches)
        # A digest also counts as having seen everything, so the next scheduled
        # run doesn't re-alert on all of it.
        for job, _ in matches:
            state.mark_seen(job.uid)
        publish()
        state.save()
        store.save()
        print(f"sent digest of {len(matches)} jobs in {n} messages")
        return 0

    if bootstrap:
        for job, _ in matches:
            state.mark_seen(job.uid)
        publish()
        tg.send(
            "🤖 <b>Internship notifier is live.</b>\n"
            f"Watching <b>{len(companies)}</b> companies · "
            f"<b>{len(matches)}</b> open CS internships in the US right now.\n\n"
            "<i>These are your baseline — you'll only be pinged about postings "
            "that go up from here.</i>"
        )
        state.save()
        print("bootstrapped: baseline recorded, no per-job alerts sent")
        return 0

    fcfg = ai_cfg.get("fit") or {}
    sent, queued = pipeline.send_alerts(
        tg, new, store, filters.max_alerts,
        int(fcfg.get("digest_below", 0)) if fcfg.get("enabled", True) else 0)
    for job, _v, _p in new:
        state.mark_seen(job.uid)
    print(f"sent {sent} alerts, {queued} queued for the daily digest")

    # Digest, resumes and the weekly recap (process_updates already ran).
    pipeline.send_digest_queue(
        tg, store, hour_utc=int((ai_cfg.get("digest") or {}).get("hour_utc", 13)))
    built = pipeline.build_resumes(tg, store, llm, profile, session, ai_cfg,
                                   by_uid, DOCS, OUT if local else None)
    if built:
        print(f"built {built} resumes")
    pipeline.maybe_recap(tg, store, ai_cfg)
    publish()

    # Health tracking: alert once when a board has been broken for a while.
    # Skipped on --company runs, where `companies` is just the one board.
    if not args.company:
        state.forget_companies_except(set(companies))
    ok_names = {c for c in companies} - {n for n, _ in errors}
    for name in ok_names:
        state.record_success(name)
        if state.record_count(name, counts.get(name, 0)):
            tg.send(
                f"⚠️ <b>{name}</b>'s job board has listed nothing for a week.\n\n"
                "<i>It probably moved to a different ATS. "
                "Run tools/discover.py to find the new one.</i>"
            )
    for name, err in errors:
        if state.record_failure(name):
            tg.send(
                f"⚠️ <b>{name}</b> has failed {state.failures[name]} runs in a row.\n"
                f"<code>{err[:200]}</code>\n\n"
                "<i>Its job board endpoint probably moved. "
                "Run tools/discover.py to find the new one.</i>"
            )

    state.save()
    store.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
