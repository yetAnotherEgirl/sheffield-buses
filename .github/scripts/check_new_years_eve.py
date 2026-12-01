#!/usr/bin/env python3
"""Refuse to publish a build that would get New Year's Eve wrong.

    python check_new_years_eve.py --feed input/yorkshire.zip --meta build/meta.json \
        [--published-manifest previous/manifest.json] [--force] [--github]

BODS writes New Year's Eve as 1 December, so build_db.py (fix_bods_calendar)
rebuilds 31 Dec from the feed's Christmas Eve rows. It can only do that when
the feed still has them: BODS feeds start on their publish date, so a feed
published after 24 Dec has none, and its own 31 Dec rows are wrong (in the
27 Dec 2026 feed First had 0 trips on New Year's Eve). The rule mirrors
build_db.py's: at least 50 services with a 24 Dec exception.

For a build made in December (the meta's built_for date):
- OK if the feed has the Christmas Eve rows, or the pipeline says it carried
  31 Dec forward from the previously published database (meta key
  `nye_carried_forward`, set by build_db.py --previous-db once it exists).
- Otherwise UNSAFE if the build date is 25-31 Dec, or if the published
  manifest shows a corrected 31 Dec (`calendar_fixes` names YYYY1231) that
  this build would lose.
- Otherwise only a warning: the published timetable can't be any better.

Exits 1 when unsafe, unless --force. --github writes the verdict to
$GITHUB_STEP_SUMMARY and `nye=ok|warning|unsafe|forced` to $GITHUB_OUTPUT.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import zipfile
from pathlib import Path

MIN_CHRISTMAS_EVE_SERVICES = 50  # same threshold as fix_bods_calendar


def services_with_exception_on(feed: Path, days: set[int]) -> dict[int, int]:
    found: dict[int, set[str]] = {d: set() for d in days}
    with zipfile.ZipFile(feed) as zf, zf.open("calendar_dates.txt") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            try:
                d = int(row["date"])
            except (KeyError, ValueError):
                continue
            if d in found:
                found[d].add(row.get("service_id", ""))
    return {d: len(s) for d, s in found.items()}


def verdict(built_for: dt.date, counts: dict[int, int], meta: dict, published: dict | None) -> tuple[str, str]:
    y = built_for.year
    dec24, dec31 = y * 10000 + 1224, y * 10000 + 1231
    if built_for.month != 12:
        return "ok", f"Built for {built_for}: New Year's Eve is not close; nothing to check."
    n24, n31 = counts[dec24], counts[dec31]
    facts = f"the feed has {n24} services with a 24 Dec exception and {n31} with a 31 Dec one"
    carried = str(meta.get("nye_carried_forward") or "").strip()
    if n24 >= MIN_CHRISTMAS_EVE_SERVICES:
        return "ok", f"New Year's Eve can be corrected from Christmas Eve ({facts}; calendar_fixes: {meta.get('calendar_fixes', '?')})."
    if carried and carried.lower() != "none":
        return "ok", f"New Year's Eve carried forward from the published timetable: {carried} ({facts})."
    published_fix = published is not None and str(dec31) in str(published.get("calendar_fixes", ""))
    pub = (f"the published timetable (`{published.get('file')}`, built for {published.get('built_for')})"
           if published else "the published timetable")
    if built_for.day >= 25:
        return "unsafe", (f"Built for {built_for}, after Christmas Eve: {facts}, so New Year's Eve can't be "
                          f"corrected and would be wrong (BODS's 1 Dec bug; First showed 0 trips in 2026). "
                          f"{pub[0].upper() + pub[1:]} stays live.")
    if published_fix:
        return "unsafe", (f"{facts}, so New Year's Eve can't be corrected, but {pub} has a corrected "
                          f"New Year's Eve ({published.get('calendar_fixes')}). Publishing would undo it.")
    return "warning", (f"{facts}, so New Year's Eve can't be corrected; {pub} has no correction either, "
                       f"so publishing anyway. Check New Year's Eve before 31 Dec.")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--feed", type=Path, required=True)
    p.add_argument("--meta", type=Path, required=True)
    p.add_argument("--published-manifest", type=Path)
    p.add_argument("--force", action="store_true")
    p.add_argument("--github", action="store_true")
    a = p.parse_args()

    meta = json.loads(a.meta.read_text())
    built_for = dt.date.fromisoformat(meta["built_for"])
    y = built_for.year
    counts = services_with_exception_on(a.feed, {y * 10000 + 1224, y * 10000 + 1231})
    published = None
    if a.published_manifest and a.published_manifest.is_file():
        published = json.loads(a.published_manifest.read_text())
    status, text = verdict(built_for, counts, meta, published)
    if status == "unsafe" and a.force:
        status, text = "forced", "Published anyway because the run was started with force: " + text
    icon = {"ok": "", "warning": "⚠️ ", "unsafe": "❌ ", "forced": "⚠️ "}[status]
    print(f"New Year's Eve check: {status}: {text}")
    if a.github:
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a") as f:
                f.write(f"\n### New Year's Eve\n\n{icon}{text}\n")
                if status == "unsafe":
                    f.write("\nNothing was published. To publish this build anyway (New Year's Eve will be "
                            "wrong), run the workflow by hand with **force** ticked.\n")
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a") as f:
                f.write(f"nye={status}\n")
        if status in ("warning", "forced"):
            print(f"::warning::New Year's Eve: {text}")
        elif status == "unsafe":
            print(f"::error::New Year's Eve would be wrong; not publishing. {text}")
    return 1 if status == "unsafe" else 0


if __name__ == "__main__":
    sys.exit(main())
