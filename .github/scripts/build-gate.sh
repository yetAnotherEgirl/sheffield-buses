#!/usr/bin/env bash
# Decide whether this run builds, before spending time on it.
#
# BODS feeds start on their publish date, so a feed published from 25 Dec on
# has no Christmas Eve rows, and build_db.py needs them to rebuild New Year's
# Eve (BODS writes it as 1 Dec). A build made 25-31 Dec (UTC) would publish a
# wrong New Year's Eve, so:
#   - scheduled runs skip it, and the published timetable stays live;
#   - manual runs stop with an error unless started with force=true;
#   - both build normally if pipeline/build_db.py can carry 31 Dec forward
#     from the published database (--previous-db).
# The build job's New Year's Eve check (check_new_years_eve.py) looks at the
# feed itself, so it also catches a stale or early feed, whatever the date.
#
# Environment: EVENT (github.event_name), FORCE ("true" to override),
# GATE_TODAY (YYYY-MM-DD, for tests; default today in UTC), RELEASE_TAG.
# Writes build=, forced= to $GITHUB_OUTPUT and a note to $GITHUB_STEP_SUMMARY.
set -euo pipefail

today=${GATE_TODAY:-$(date -u +%F)}
month=$((10#${today:5:2}))
day=$((10#${today:8:2}))
forced=false
[ "${EVENT:-}" = workflow_dispatch ] && [ "${FORCE:-false}" = true ] && forced=true
out() { [ -z "${GITHUB_OUTPUT:-}" ] || echo "$1" >> "$GITHUB_OUTPUT"; echo "$1"; }
note() { [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "$1" >> "$GITHUB_STEP_SUMMARY"; echo "$1" >&2; }

# What stays live if this run doesn't publish (best effort: only for the message).
published() {
  local m
  m=$(gh release download "${RELEASE_TAG:-timetable-latest}" --pattern manifest.json --output - 2>/dev/null) || m=""
  # shellcheck disable=SC2016  # the backticks are Markdown
  python3 -c 'import json,sys
try:
    m = json.loads(sys.argv[1])
    print("the timetable built for %s (`%s`)" % (m["built_for"], m["file"]))
except Exception:
    print("the last published timetable")' "$m"
}

out "forced=$forced"
if [ "$month" -ne 12 ] || [ "$day" -lt 25 ]; then
  out "build=true"
  exit 0
fi
if [ -f pipeline/build_db.py ] && python3 pipeline/build_db.py --help 2>/dev/null | grep -q -- --previous-db; then
  note "Building on $today: build_db.py carries New Year's Eve forward from the published timetable."
  out "build=true"
  exit 0
fi
if [ "$forced" = true ]; then
  note "⚠️ Building on $today with **force**: feeds published after Christmas Eve can't give a correct New Year's Eve, so New Year's Eve will be wrong in this build."
  echo "::warning::Forced build on $today: New Year's Eve will be wrong in the published timetable."
  out "build=true"
  exit 0
fi
live=$(published)
out "build=false"
if [ "${EVENT:-}" = workflow_dispatch ]; then
  note "❌ Not building on $today: feeds published after Christmas Eve can't give a correct New Year's Eve (BODS writes it as 1 Dec, and build_db.py rebuilds it from 24 Dec). Phones keep $live. To build anyway, run the workflow again with **force** ticked; New Year's Eve will then be wrong."
  echo "::error::Not building between 25 and 31 December without force; phones keep $live."
  exit 1
fi
note "Skipping the scheduled build on $today: feeds published after Christmas Eve can't give a correct New Year's Eve. Phones keep $live; weekly builds resume in January."
