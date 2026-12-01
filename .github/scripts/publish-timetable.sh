#!/usr/bin/env bash
# Publish a signed timetable build to the GitHub Release the app reads, or
# repair that release after an interrupted publish.
#
#   publish-timetable.sh publish DIST_DIR   # DIST_DIR from pipeline/sign.py
#   publish-timetable.sh repair [DIST_DIR]  # make sure a valid manifest is live
#   publish-timetable.sh fetch-live OUT_DIR # download and verify what is live now
#
# Environment: RELEASE_TAG (required), GH_TOKEN/GH_REPO for gh,
# BACKUP_DIR (where the live manifest pair is copied before it is replaced),
# PUBLISH_RETRIES (default 4), PUBLISH_RETRY_DELAY (seconds, default 5),
# PYTHON (default python3), VERIFY_CONFIG (Dart file with the public key;
# default app/lib/config.dart, as the app uses).
#
# Phones fetch manifest.json and manifest.json.sig, check the signature and
# then fetch manifest['file'] and its .sig; any failure keeps their current
# database (timetable_sync.dart). So what matters is that the live pair is
# always a valid signed manifest naming a file that is on the release, and
# that it is never missing for long (a new install has nothing to fall back on).
#
# How this keeps that true:
# - The new data file and its .sig get new names (sheffield-<version>...) and
#   are uploaded without --clobber, then downloaded again and compared.
# - The new manifest pair is uploaded under temporary names (*.new) and
#   checked the same way. Only then are the live names swapped, by renaming
#   assets (one API call each), never by delete-then-upload: the old pair is
#   renamed to *.prev and the new pair to the live names. A phone that lands
#   mid-swap sees a mismatched pair or a 404 for a fraction of a second and
#   keeps its database. Which of the two goes first doesn't matter for that.
# - If a rename fails, the swap is rolled back. The live pair is then checked
#   end to end, as a phone would; if it is wrong, the new pair is uploaded
#   under the live names directly, and failing that the previous pair is
#   restored from the copy taken at the start (BACKUP_DIR).
# - Nothing a live manifest names is ever replaced or deleted. Old versioned
#   files are pruned only after the new manifest is verified live: the newest
#   two and the previously live file are kept, older ones and the unversioned
#   sheffield.sqlite.gz (used before December 2026) go. A failed prune only warns.
set -euo pipefail

: "${RELEASE_TAG:?RELEASE_TAG is not set}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RETRIES=${PUBLISH_RETRIES:-4}
DELAY=${PUBLISH_RETRY_DELAY:-5}
VERIFY=("${PYTHON:-python3}" -I "$HERE/verify_timetable.py")
[ -z "${VERIFY_CONFIG:-}" ] || VERIFY+=(--config "$VERIFY_CONFIG")
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
BACKUP_DIR=${BACKUP_DIR:-$WORK/backup}
MANIFEST_PAIR=(manifest.json.sig manifest.json)
PROTECTED=()   # asset names a live manifest refers to: never replaced or deleted
LIVE_FILE=""   # set by verify_live

log() { echo "$*" >&2; }
summary() { [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "$*" >> "$GITHUB_STEP_SUMMARY"; }

# NOTE: these functions are often called from `if`/`until`/`||`, where bash
# ignores `set -e`, so every command that can fail is checked explicitly.

valid_name() { [[ $1 =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; }

list_assets() {
  gh api "repos/{owner}/{repo}/releases/tags/$RELEASE_TAG" \
    --jq '.assets[] | [.id, .name, .state] | @tsv' > "$WORK/assets.tmp" || return 1
  mv "$WORK/assets.tmp" "$WORK/assets"
}
asset_id() { awk -F'\t' -v n="$1" '$2 == n { print $1 }' "$WORK/assets"; }
asset_state() { awk -F'\t' -v n="$1" '$2 == n { print $3 }' "$WORK/assets"; }
asset_names() { cut -f2 "$WORK/assets"; }

is_protected() {
  local p
  for p in "${PROTECTED[@]}"; do [ "$p" = "$1" ] && return 0; done
  return 1
}

# fetch NAME DEST: download one asset (the name is matched exactly; names
# are checked to contain no glob characters).
fetch() {
  valid_name "$1" || { log "bad asset name: $1"; return 1; }
  rm -f "$2"
  gh release download "$RELEASE_TAG" --pattern "$1" --output "$2" --clobber >/dev/null || return 1
  [ -f "$2" ]
}

rename_asset() {  # ID NEWNAME
  [ -n "$1" ] || return 1
  gh api -X PATCH "repos/{owner}/{repo}/releases/assets/$1" -f "name=$2" --silent
}

retry() {
  local n=1
  until "$@"; do
    if [ "$n" -ge "$RETRIES" ]; then
      log "gave up after $n attempts: $*"
      return 1
    fi
    log "attempt $n failed: $*; retrying"
    sleep $((DELAY * n))
    n=$((n + 1))
  done
}

# put SRC NAME: make asset NAME hold exactly SRC. An existing asset with the
# same content is kept; a different or broken one is replaced, unless a live
# manifest names it. Confirmed by downloading it again.
put() {
  local src=$1 name=$2 attempt
  valid_name "$name" || { log "bad asset name: $name"; return 1; }
  mkdir -p "$WORK/stage" || return 1
  cp "$src" "$WORK/stage/$name" || return 1
  for ((attempt = 1; attempt <= RETRIES + 1; attempt++)); do
    if [ "$attempt" -gt 1 ]; then sleep $((DELAY * (attempt - 1))); fi
    list_assets || continue
    if [ -n "$(asset_id "$name")" ]; then
      if [ "$(asset_state "$name")" = uploaded ] && fetch "$name" "$WORK/check" \
          && cmp -s "$WORK/stage/$name" "$WORK/check"; then
        log "$name: on the release and verified"
        return 0
      fi
      if is_protected "$name"; then
        log "::error::$name is on the release with different content and a live manifest names it; not replacing it"
        return 1
      fi
      [ "$attempt" -le "$RETRIES" ] || break
      log "$name: replacing an incomplete or different copy"
      gh release delete-asset "$RELEASE_TAG" "$name" -y || continue
    fi
    [ "$attempt" -le "$RETRIES" ] || break
    gh release upload "$RELEASE_TAG" "$WORK/stage/$name" || log "upload of $name failed (attempt $attempt)"
  done
  log "::error::could not upload $name"
  return 1
}

# verify_live [EXPECTED_MANIFEST]: check the live pair and the file it names
# as a phone would. Leaves the files in $WORK/live and sets LIVE_FILE.
verify_live() {
  local d=$WORK/live f
  LIVE_FILE=""
  rm -rf "$d" && mkdir -p "$d" || return 1
  fetch manifest.json "$d/manifest.json" || { log "live manifest.json can't be downloaded"; return 1; }
  fetch manifest.json.sig "$d/manifest.json.sig" || { log "live manifest.json.sig can't be downloaded"; return 1; }
  if [ -n "${1:-}" ] && ! cmp -s "$1" "$d/manifest.json"; then
    log "live manifest.json is not the one just published"
    return 1
  fi
  f=$("${VERIFY[@]}" "$d" --manifest-only) || return 1
  fetch "$f" "$d/$f" || { log "$f (named by the live manifest) can't be downloaded"; return 1; }
  fetch "$f.sig" "$d/$f.sig" || { log "$f.sig can't be downloaded"; return 1; }
  LIVE_FILE=$("${VERIFY[@]}" "$d") || return 1
}

# Remove temporary manifest copies left by this or an interrupted run.
clean_staging() {
  local n
  list_assets || return 1
  for n in $(asset_names); do
    case $n in
      manifest.json.new | manifest.json.sig.new | manifest.json.prev | manifest.json.sig.prev)
        retry gh release delete-asset "$RELEASE_TAG" "$n" -y || return 1 ;;
    esac
  done
}

# heal: if the live pair is broken (e.g. a run was cancelled mid-swap), find a
# valid signed manifest among the live, *.new and *.prev assets or the local
# DIST_DIR/BACKUP_DIR copies, whose file is on the release, and put it live.
heal() {
  local dist=${1:-} d=$WORK/heal m s cand name src
  if retry verify_live; then return 0; fi
  log "::warning::the live manifest pair is missing or invalid; looking for a valid one to restore"
  rm -rf "$d" && mkdir -p "$d/server" || return 1
  list_assets || return 1
  for name in manifest.json manifest.json.sig manifest.json.new manifest.json.sig.new \
              manifest.json.prev manifest.json.sig.prev; do
    [ -z "$(asset_id "$name")" ] || fetch "$name" "$d/server/$name" || true
  done
  for src in server "$dist" "$BACKUP_DIR"; do
    [ -n "$src" ] || continue
    [ "$src" = server ] && src=$d/server
    for m in "" .new .prev; do
      for s in "" .new .prev; do
        [ -f "$src/manifest.json$m" ] && [ -f "$src/manifest.json.sig$s" ] || continue
        cand=$d/cand
        rm -rf "$cand" && mkdir -p "$cand" || return 1
        cp "$src/manifest.json$m" "$cand/manifest.json" && cp "$src/manifest.json.sig$s" "$cand/manifest.json.sig" || return 1
        name=$("${VERIFY[@]}" "$cand" --manifest-only 2>/dev/null) || continue
        # shellcheck disable=SC2015  # either fetch failing means: next candidate
        fetch "$name" "$cand/$name" && fetch "$name.sig" "$cand/$name.sig" || continue
        "${VERIFY[@]}" "$cand" >/dev/null || continue
        log "restoring a manifest naming $name (from $src, manifest.json$m + manifest.json.sig$s)"
        PROTECTED+=("$name" "$name.sig")
        put "$cand/manifest.json.sig" manifest.json.sig && put "$cand/manifest.json" manifest.json || return 1
        retry verify_live && return 0
      done
    done
  done
  log "no valid manifest could be found to restore"
  return 1
}

# swap: move the verified *.new pair to the live names by renaming. On any
# failure, undo what was done and return 1.
swap() {
  local name id done_live=() done_prev=()
  for name in "${MANIFEST_PAIR[@]}"; do
    list_assets || { rollback; return 1; }
    id=$(asset_id "$name")
    if [ -n "$id" ]; then
      retry rename_asset "$id" "$name.prev" || { rollback; return 1; }
      done_prev+=("$name")
    fi
    retry rename_asset "$(asset_id "$name.new")" "$name" || { rollback; return 1; }
    done_live+=("$name")
  done
  return 0
}
# rollback uses swap's locals (bash scoping is dynamic): put the new pair back
# to *.new, then the previous pair back to the live names.
rollback() {
  local name ok=0
  log "::warning::swapping the manifest failed; rolling back"
  list_assets || return 1
  for name in "${done_live[@]}"; do
    retry rename_asset "$(asset_id "$name")" "$name.new" || ok=1
  done
  list_assets || return 1
  for name in "${done_prev[@]}"; do
    retry rename_asset "$(asset_id "$name.prev")" "$name" || ok=1
  done
  return $ok
}

prune() {
  local keep=() n f
  list_assets || return 1
  mapfile -t keep < <(asset_names | grep -E '^sheffield-[0-9]{12}\.sqlite\.gz$' | sort -r | head -n 2)
  keep+=("${PROTECTED[@]}")
  for n in $(asset_names); do
    case $n in
      sheffield.sqlite.gz | sheffield-*.sqlite.gz) f=$n ;;
      sheffield.sqlite.gz.sig | sheffield-*.sqlite.gz.sig) f=${n%.sig} ;;
      *) continue ;;
    esac
    case " ${keep[*]} " in *" $f "*) continue ;; esac
    # Only the unversioned file and old versions go, each with its .sig (or a .sig
    # left without its file); anything else is not ours to delete.
    [[ $f =~ ^sheffield(-[0-9]{12})?\.sqlite\.gz$ ]] || continue
    log "pruning $n"
    retry gh release delete-asset "$RELEASE_TAG" "$n" -y || log "::warning::could not delete $n; the next run will try again"
  done
}

publish() {
  local dist=$1 new_file
  for f in manifest.json manifest.json.sig; do
    [ -f "$dist/$f" ] || { log "::error::$dist/$f is missing"; exit 1; }
  done
  # Same checks as a phone, locally, before touching the release: also catches
  # a DB_SIGNING_KEY that doesn't match the app's public key.
  new_file=$("${VERIFY[@]}" "$dist") || { log "::error::the build in $dist does not verify against the app's public key; nothing published"; exit 1; }
  log "publishing $new_file"

  if ! gh release view "$RELEASE_TAG" >/dev/null 2>&1; then
    retry gh release create "$RELEASE_TAG" --title "Timetable database" --latest=false \
      --notes "Built automatically every week from the Bus Open Data Service. The app downloads these files."
  fi

  local old_file=""
  if heal "$dist"; then
    old_file=$LIVE_FILE
    PROTECTED+=("$old_file" "$old_file.sig")
    mkdir -p "$BACKUP_DIR"
    cp "$WORK/live/manifest.json" "$WORK/live/manifest.json.sig" "$BACKUP_DIR/"
    log "currently live: $old_file (manifest pair copied to $BACKUP_DIR)"
  else
    log "::warning::no valid timetable is live; the new one will replace whatever is there"
  fi
  clean_staging

  # Data first: the manifest must only ever name a file that is already there.
  put "$dist/$new_file" "$new_file"
  put "$dist/$new_file.sig" "$new_file.sig"
  PROTECTED+=("$new_file" "$new_file.sig")
  put "$dist/manifest.json.sig" manifest.json.sig.new
  put "$dist/manifest.json" manifest.json.new

  if swap && retry verify_live "$dist/manifest.json"; then
    log "manifest swapped by rename"
  else
    log "::warning::renaming the new manifest into place failed; uploading it under the live names instead"
    if ! { put "$dist/manifest.json.sig" manifest.json.sig && put "$dist/manifest.json" manifest.json \
           && retry verify_live "$dist/manifest.json"; }; then
      log "::error::could not publish the new manifest; restoring the previous one"
      if [ -f "$BACKUP_DIR/manifest.json" ] && put "$BACKUP_DIR/manifest.json.sig" manifest.json.sig \
          && put "$BACKUP_DIR/manifest.json" manifest.json && retry verify_live "$BACKUP_DIR/manifest.json"; then
        log "previous manifest (naming $LIVE_FILE) is live again"
        summary "Publishing failed; the previous timetable ($LIVE_FILE) is still live."
      else
        log "::error::the release has no valid manifest; run this workflow again or restore manifest.json by hand"
        summary "Publishing failed and **the release has no valid manifest**: new installs can't get a timetable."
      fi
      exit 1
    fi
  fi
  [ "$LIVE_FILE" = "$new_file" ] || { log "::error::live manifest names $LIVE_FILE, expected $new_file"; exit 1; }
  log "live: $LIVE_FILE (verified as a phone would)"
  summary "Published \`$LIVE_FILE\` (manifest and file verified after upload)."

  clean_staging || log "::warning::could not remove temporary manifest copies; the next run will"
  PROTECTED=("$new_file" "$new_file.sig")
  [ -z "$old_file" ] || PROTECTED+=("$old_file" "$old_file.sig")
  prune || log "::warning::pruning old files failed; the next run will try again"
}

repair() {
  if heal "${1:-}"; then
    log "live: $LIVE_FILE (verified)"
    summary "Release check after the failed run: \`$LIVE_FILE\` is live and valid."
    clean_staging || log "::warning::could not remove temporary manifest copies"
  else
    log "::error::the release has no valid manifest; new installs can't get a timetable"
    summary "Release check after the failed run: **no valid manifest is live**."
    exit 1
  fi
}

# fetch_live OUT_DIR: copy the verified live manifest pair, file and .sig to OUT_DIR.
fetch_live() {
  if ! retry verify_live; then
    log "no valid timetable is live"
    exit 1
  fi
  mkdir -p "$1"
  cp "$WORK/live/manifest.json" "$WORK/live/manifest.json.sig" "$WORK/live/$LIVE_FILE" "$WORK/live/$LIVE_FILE.sig" "$1/"
  echo "$LIVE_FILE"
}

case ${1:-} in
  fetch-live) [ -n "${2:-}" ] || { log "usage: $0 fetch-live OUT_DIR"; exit 2; }; fetch_live "$2" ;;
  publish) [ -n "${2:-}" ] || { log "usage: $0 publish DIST_DIR"; exit 2; }; publish "$2" ;;
  repair) repair "${2:-}" ;;
  *) log "usage: $0 publish DIST_DIR | repair [DIST_DIR] | fetch-live OUT_DIR"; exit 2 ;;
esac
