"""Your applications and the exact resume you sent each one.

    python -m tools.resumes                    # every application + its resumes
    python -m tools.resumes show acme          # what you sent Acme, as text
    python -m tools.resumes get acme           # save that PDF into out/
    python -m tools.resumes get acme -v 1      # a specific version
    python -m tools.resumes find "vLLM"        # which applications claimed this
    python -m tools.resumes profile acme       # the master file that resume was built from

Reads the encrypted state with SITE_PASSPHRASE (from .env). GitHub Actions
writes the state, so `git pull` first to see the latest.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

from src import ledger
from src.main import DOCS, OUT, PRIVATE, load_dotenv
from src.vault import PrivateStore, decrypt

ORDER = ("offer", "interview", "applied", "rejected", "ready", "approved",
         "passed", "new", "skipped")


def _matches(store: PrivateStore, query: str) -> list[tuple[str, dict]]:
    q = query.lower()
    hits = [(u, r) for u, r in store.jobs.items()
            if q in f"{r.get('company', '')} {r.get('title', '')} {r.get('url', '')} {u}".lower()]
    return sorted(hits, key=lambda x: ORDER.index(x[1].get("status", "new"))
                  if x[1].get("status") in ORDER else 99)


def _pick(store: PrivateStore, query: str) -> tuple[str, dict] | None:
    hits = [h for h in _matches(store, query) if ledger.versions(h[1])]
    if not hits:
        print(f"No resumes for an application matching {query!r}.")
        return None
    if len(hits) > 1:
        print(f"{len(hits)} matches; using the first. Be more specific to pick another:")
        for u, r in hits[:8]:
            print(f"  {u}  {r.get('company')}: {r.get('title')}")
    return hits[0]


def _version(rec: dict, v: int | None) -> dict | None:
    return ledger.get(rec, v) if v else (ledger.applied(rec) or ledger.latest(rec))


def cmd_list(store: PrivateStore, _args) -> None:
    rows = [(u, r) for u, r in store.jobs.items()
            if ledger.versions(r) or r.get("status") in ledger.SENT]
    rows.sort(key=lambda x: (ORDER.index(x[1].get("status")) if x[1].get("status") in ORDER else 99,
                             -(int(bool(x[1].get("applied_at"))))))
    if not rows:
        print("No resumes or applications tracked yet.")
        return
    for _u, r in rows:
        vs, ap = ledger.versions(r), ledger.applied(r)
        sent = f"sent v{ap['v']} on {(r.get('applied_at') or '')[:10]}" if ap else (
            "applied, no resume on file" if r.get("status") in ledger.SENT else "")
        tags = " ".join(f"v{v['v']}{'*' if ap and v['v'] == ap['v'] else ''}"
                        f"({'up' if v.get('src') == 'upload' else 'ai'})" for v in vs)
        print(f"{r.get('status', ''):10} {r.get('company', '')[:22]:22} {r.get('title', '')[:42]:42} "
              f"{tags:22} {sent}")
    print("\n* = the version you applied with · ai = tailored · up = your upload")


def cmd_show(store: PrivateStore, args) -> None:
    hit = _pick(store, args.query)
    if not hit:
        return
    _u, r = hit
    v = _version(r, args.version)
    if not v:
        print("No such version.")
        return
    print(f"{r.get('company')}: {r.get('title')}  ·  v{v['v']} "
          f"({'your upload' if v.get('src') == 'upload' else 'tailored'}, {v.get('at', '')[:10]})"
          + ("  ·  ✅ the one you sent" if ledger.applied(r) is v else ""))
    if v.get("note"):
        print(f"note: {v['note']}")
    print("-" * 72)
    text = ledger.as_text(ledger.load_content(store, DOCS, v))
    print(text or "(no stored text for this version — open the PDF with `get`)")


def cmd_get(store: PrivateStore, args) -> None:
    hit = _pick(store, args.query)
    if not hit:
        return
    _u, r = hit
    v = _version(r, args.version)
    pdf = ledger.load_pdf(store, DOCS, v) if v else None
    if not pdf:
        print("That PDF isn't in docs/ — run `git pull` and try again.")
        return
    OUT.mkdir(exist_ok=True)
    stem = re.sub(r"\.pdf$", "", v.get("name") or "resume", flags=re.I)
    path = OUT / f"{stem}_v{v['v']}.pdf"
    path.write_bytes(pdf)
    print(f"wrote {path}")


def cmd_find(store: PrivateStore, args) -> None:
    q = args.query.lower()
    found = 0
    for _u, r in store.jobs.items():
        v = ledger.applied(r) or ledger.latest(r)
        if not v:
            continue
        lines = [ln for ln in ledger.as_text(ledger.load_content(store, DOCS, v)).splitlines()
                 if q in ln.lower()]
        if lines:
            found += 1
            print(f"{r.get('company')}: {r.get('title')} (v{v['v']}, {r.get('status')})")
            for ln in lines[:4]:
                print(f"    {ln.strip()[:150]}")
    if not found:
        print(f"No stored resume mentions {args.query!r}.")


def cmd_profile(store: PrivateStore, args) -> None:
    hit = _pick(store, args.query)
    if not hit:
        return
    v = _version(hit[1], args.version)
    h = (v or {}).get("profile")
    if not h:
        print("That version has no profile snapshot (uploads and older builds don't).")
        return
    try:
        print(decrypt(json.loads((DOCS / "p" / f"{h}.json").read_text()), store.passphrase).decode())
    except FileNotFoundError:
        print(f"Snapshot {h} isn't in docs/p/ — run `git pull`.")


def main() -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    for name in ("show", "get", "profile"):
        p = sub.add_parser(name)
        p.add_argument("query")
        p.add_argument("-v", "--version", type=int)
    sub.add_parser("find").add_argument("query")
    args = ap.parse_args()

    store = PrivateStore(PRIVATE)
    if not store.persistent:
        print("Can't read state/private.json: set SITE_PASSPHRASE in .env"
              + (f" ({store.load_error})" if store.load_error else ""))
        return 1
    {"show": cmd_show, "get": cmd_get, "find": cmd_find, "profile": cmd_profile}.get(
        args.cmd, cmd_list)(store, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
