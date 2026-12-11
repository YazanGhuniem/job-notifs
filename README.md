# Internship Notifier

Telegram alerts the moment one of ~85 companies posts a CS internship in the US.

Polls each company's job board directly through its applicant-tracking system's
public JSON API — no scraping, nothing to break when someone restyles a careers
page. Runs on GitHub Actions every 30 minutes, so it works with your laptop shut.

Currently watching **116 boards (incl. 54 NYC/California startups, YC's job
board and HN "Who is hiring") plus a 25-company aggregator feed / ~25,000 live
postings**, of which ~750 match (after capping TikTok).

---

## The application loop (v2)

```
new posting ──▶ fit score + ⭐ NYC/California badge ──▶ Telegram alert
                                                       [📝 Tailor resume] [✖ Skip]
   tap 📝 (or reply with a note, or paste any job link)
        ──▶ tailored one-page PDF in Telegram within ~10-30 min
                                                       [✅ Applied] [✖ Not applying]
        ──▶ 🎤 Interview / 🎉 Offer / ❌ Rejected   ──▶ tracker on the site + weekly recap
```

- **Fit score (1-10)** with one strength and one gap on every alert. Jobs
  below `fit.digest_below` (config/ai.yaml) skip the ping and arrive in one
  **daily digest** instead, with tap-to-tailor buttons. So does overflow
  beyond `max_alerts_per_run`.
- **Priority areas** (`priority_areas` in config/filters.yaml): NYC and
  California jobs get ⭐, are sent first and float to the top of the site.
- **Resumes** are built only from `profile/experience.md`, your master
  experience file. It's gitignored and reaches CI through the `PROFILE_MD`
  secret (`tools/push_profile.sh`). The method is isolated in
  `src/resume.py` (`tailor()` + `render()`), so it can be swapped.
- **Resume quality checks** (rules from Tech Interview Handbook, interviewing.io's
  hiring data, the Ladders eye-tracking study and Google's X-Y-Z bullet formula).
  After the AI drafts a resume, code checks it: no skill or number that isn't in
  your profile, a language lint (weak openers, filler, pronouns, tense, repeated
  verbs, punctuation; the safe fixes are applied automatically), **keyword
  coverage** (posting asks you genuinely have vs. what the page shows, as
  `🔑 n/m` on the Telegram caption), and an **ATS parse test** that reads the
  finished PDF back as text. If the lint or coverage finds anything, the draft
  goes back for one targeted revision. Body text never goes below 10pt; if it
  still doesn't fit, the least important bullets are cut.
- **Big tech vs. startups:** the AI judges the company type from the posting.
  For big tech it leads with scale, recognizable technologies and CS depth; for
  startups, with shipped, owned products. Experience is always sorted newest
  first in code. A GPA under 3.5 is left off unless the posting asks for one.
  Coursework is trimmed to the 4-5 courses most relevant to the posting.
- **Resume ledger** (`src/ledger.py`): every resume made for a job is kept
  as a numbered version (v1, v2…), never overwritten. Each version keeps its
  encrypted PDF, its exact text, your note, the model, and a fingerprint of the
  profile it was built from (`docs/p/`). Tapping **✅ Applied** pins the version
  you sent, and later rebuilds don't move it. Tapping **🎤 Interview** sends
  that exact PDF back to you so you can review what you claimed.
- **Your own edits count:** send a PDF to the bot as a reply to the job's
  alert or resume, or with the job link in the caption. It's saved as a new
  version. Put "applied" in the caption to log the application and pin it in
  one go. This also covers jobs you found outside the pipeline.
- **Look things up locally:** `python -m tools.resumes` lists every
  application and the version you sent. `show <company>` prints it as text,
  `get <company>` saves the PDF to `out/`, `find "vLLM"` lists which
  applications claimed something, and `profile <company>` shows the master
  file it was built from. Run `git pull` first, since Actions writes the state.
- **Bot commands:** `/status`, `/recap`, `/digest`, `/help`.
- **Privacy:** the repo and site are public, so everything personal (fit
  scores, statuses, resumes) is AES-encrypted with `SITE_PASSPHRASE`. The site
  decrypts it in your browser after you click **Unlock**.
- **Use it from the site, no Telegram needed:** unlock the site, then tap
  **📝 Resume** on any role (or **＋ Resume for any job** for a link or a
  pasted description). The resume appears under **Applications**, usually in
  2-5 minutes, next to the job: every version, the PDF, the full text, keyword
  coverage and the AI's notes. Mark ✅ Applied (it pins the version you chose),
  🎤 Interview, 🎉 Offer, ❌ Rejected or Not applying from there, and rebuild
  with a note. The page sends requests through a private ntfy.sh topic, named
  after and encrypted with `SITE_PASSPHRASE` (`src/relay.py`), so only someone
  with the passphrase can read or send them.
- **Timing:** GitHub's cron turned out to fire only about twice a day, so
  `listen.yml` (`src/listen.py`) runs nonstop instead. It watches Telegram and
  the site's requests every few seconds and starts `respond.yml` the moment
  something is waiting, so answers come within about a minute (plus 2-5 min
  for a resume). It starts `check.yml` every 30 min and restarts itself
  before Actions' 6-hour job limit. The crons remain only as a fallback.

Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (required);
`ANTHROPIC_API_KEY` (fit + resumes), `PROFILE_MD`, `SITE_PASSPHRASE` (optional,
and each feature switches off cleanly without its secret). Locally, `.env` is
read automatically, and with no API key the `claude` CLI is used instead.

---

## Setup (about 5 minutes)

### 1. Make a Telegram bot

Message [@BotFather](https://t.me/BotFather) → `/newbot` → follow the prompts →
copy the token (looks like `8123456789:AAH...`).

### 2. Get your chat ID

**Send your new bot a message first** — any text. Bots can't open a conversation
with you, so nothing works until you do. Then visit:

```
https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates
```

Copy `result[0].message.chat.id` — a number like `123456789`.

### 3. Try it locally

```bash
pip install -r requirements.txt

export TELEGRAM_BOT_TOKEN="8123456789:AAH..."
export TELEGRAM_CHAT_ID="123456789"

python -m src.main --test-notify     # should ping your phone
python -m src.main --dry-run         # see what it finds, sends nothing
```

### 4. Put it on GitHub

```bash
git init && git add . && git commit -m "internship notifier"
git branch -M main
git remote add origin https://github.com/<you>/job-notifs.git
git push -u origin main
```

Then **Settings → Secrets and variables → Actions → New repository secret**, and
add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

> **Make the repo public.** Actions minutes are unlimited on public repos; on a
> private one this eats roughly your entire free 2000 min/month. No secrets are
> committed — they live in Actions secrets, not the code.

Kick off the first run from **Actions → check-internships → Run workflow**. You'll
get one "notifier is live" message establishing a baseline, and after that only
genuinely new postings.

---

## Commands

```bash
python -m src.main                        # normal run
python -m src.main --dry-run              # fetch + filter, send nothing
python -m src.main --dry-run --show-rejected   # see near-misses and why they failed
python -m src.main --company anthropic    # test one board
python -m src.main --test-notify          # check Telegram wiring
python -m src.main --bootstrap            # re-baseline without alerting
python -m src.main --dry-run --score      # + AI fit scores
python -m src.main --tailor <job-url>     # one tailored resume into out/
python -m src.main --respond              # only handle Telegram / resumes
tools/push_profile.sh                     # upload profile/experience.md to CI

pytest tests/                             # all tests
python tools/discover.py "Company Name"   # find a company's ATS
```

---

## Adding a company

```bash
$ python tools/discover.py Rippling Datadog
✓ Datadog: greenhouse/Datadog  n=418
✗ Rippling: no public ATS found

# --- paste into config/companies.yaml ---
  datadog:
    name: Datadog
    ats: greenhouse
    token: Datadog
```

Paste the block into [config/companies.yaml](config/companies.yaml). That's it.

If it comes back "no public ATS found", that company uses a custom or
JS-only careers site and needs a purpose-built scraper.

---

## Tuning what counts as interesting

Everything lives in [config/filters.yaml](config/filters.yaml) — no code changes.
Four gates run in order:

1. **`internship`** — is it an internship at all? Uses `\bintern\b` word
   boundaries, because a bare substring match flags "**Intern**al Tools Engineer".
2. **`cs_include`** — is it computer-science relevant? SWE, AI/ML, data, infra,
   security, mobile, systems.
3. **`cs_exclude`** — veto list. Mechanical, electrical, marketing, sales,
   recruiting, PM, support, and so on. Always applied, because generic patterns
   like "engineering intern" also match "Mechanical Engineer Intern".
4. **`cs_exclude_override`** — beats the veto. `Software Engineer Intern, Supply
   Chain` should survive the `supply chain` veto; `ML Intern, Silicon
   Architecture` should survive `silicon`.

Then a **location** gate (US only). A named location must show positive evidence
of being in the US; only blank, `Remote`, or `3 Locations` fail open. Multi-office
postings match if *any* office is in the US.

Useful knobs at the bottom of the file:

| Setting | Default | Does |
|---|---|---|
| `location.mode` | `us` | `us` · `us_ca` · `anywhere` |
| `exclude_phd` | `false` | Drop PhD-only roles. Off — they're tagged `[PhD]` instead |
| `max_alerts_per_run` | `15` | Rest roll up into one "…and N more" message |

**After any edit, run `python -m tests.test_filters`** — it locks in ~35 tricky
cases found while tuning against 16k real postings.

---

## How it works

```
config/companies.yaml ─→ providers/*.py ─→ filters.py ─→ state.py ─→ notify.py
   63 sources             normalize to Job   4 gates      dedupe     Telegram
```

- **`src/providers/`** — one module per ATS. Boards fetch concurrently
  (8 threads). Every call is isolated: one dead board can't abort the run.
  The exception is **Workday**, which rate-limits at roughly 10–12 requests a
  minute across all its tenants: those boards share one paced queue, use the
  tenant's own intern job-type filter where it has one, and retry 429s. That
  makes a full run take a few minutes rather than seconds.
- **`src/state.py`** — `state/seen.json`, keyed on a hash of company + ATS job
  ID so re-worded titles don't re-notify. Pruned after 120 days. Committed back
  to the repo by CI each run.
- **Bootstrap** — on an empty state file it marks everything seen and sends one
  summary instead of 68 notifications.
- **Health alerts** — if a board fails 5 runs in a row you get one message
  naming it, so a moved endpoint surfaces instead of going quietly silent.

### Supported ATS types

`greenhouse` · `ashby` · `lever` · `workday` · `smartrecruiters` · `eightfold`
· `amazon` · `google` · `microsoft` (disabled) · `simplify` (aggregator feed)

---

## Known gaps

**Covered only through the aggregator.** Apple, Meta, Microsoft, Uber,
Salesforce, Atlassian, Rippling, Retool, HashiCorp, Grammarly, Hugging Face,
Mistral, TikTok and the rest of `only_companies` in
[config/companies.yaml](config/companies.yaml) have no usable public board, so
they're read from the community-maintained SimplifyJobs internship lists. That
means they alert when the list picks a posting up, not the moment it goes live.
Google is fetched directly (`ats: google`).

Apple has an API that responds, but it rejects every documented search and
filter form — you can only pull all ~6000 reqs, too heavy to poll every 30
minutes.

**Workday blocks GitHub Actions (Nov 2026).** Workday answers 429 to GitHub's
shared runner IPs from the very first request, so NVIDIA, Procter & Gamble and
Fifth Third are `enabled: false`. NVIDIA and P&G come through the aggregator
instead; **Fifth Third isn't on it and is currently not covered.** Etsy is
the one Workday board still enabled. The direct fetchers work fine from a home
connection (`--company nvidia` after flipping `enabled`), so they're kept.

**TikTok is capped** at its newest 30 matches (`company_caps` in
[config/filters.yaml](config/filters.yaml)) — uncapped it was ~30% of every
match.

**Not covered at all:** Fifth Third (see above), Zoom, eBay, Yelp, Bloomberg, Two Sigma, Citadel,
Capital One, Rokt. They run custom or locked-down sites and aren't on the
aggregator allowlist; each would need its own scraper.

**Uber moved to the aggregator (Aug 2026).** Its own careers API
(`loadSearchJobsResults`) started returning 404 when Uber migrated to
`jobs.uber.com`. There the job-search endpoint is behind a Cloudflare JS
challenge that `requests` can't pass, and the listing page is an edge-cached
page-1 snapshot — 10 of 662 jobs, ignoring every pagination param. Uber's
`university-uber.icims.com` portal returns zero postings. So Uber is now read
from the SimplifyJobs feed like Apple/Meta/Microsoft.

**Microsoft is disabled.** `gcsservices.careers.microsoft.com` serves a
certificate that doesn't cover that hostname — from GitHub Actions as well as
locally, so the endpoint is genuinely gone rather than being blocked. No public
replacement exists. The provider code is kept; flip `enabled: true` in
`config/companies.yaml` if Microsoft republishes an API. Until then Microsoft
internships still arrive through the aggregator (~50 matching), just with the
aggregator's delay.

**Timing.** GitHub's scheduled runs are best-effort and can lag 5–15 minutes
under load. Change the cron in
[.github/workflows/check.yml](.github/workflows/check.yml) if you want tighter.
