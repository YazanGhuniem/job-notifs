#!/usr/bin/env bash
# Upload your experience file to GitHub as the PROFILE_MD secret, so the
# scheduled runs can score jobs and tailor resumes with it. Run this after
# every edit to profile/experience.md. (The file itself is gitignored — the
# repo is public.)
set -euo pipefail
cd "$(dirname "$0")/.."
f=profile/experience.md
[ -s "$f" ] || { echo "missing $f"; exit 1; }
gh secret set PROFILE_MD < "$f"
echo "PROFILE_MD updated ($(wc -c < "$f" | tr -d ' ') bytes) — used from the next run on."
