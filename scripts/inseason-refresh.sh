#!/usr/bin/env bash
# In-season refresh: the CLI half of the scheduled runs in docs/operations.md.
# Yahoo capture and POST happen before this script. It imports the Yahoo
# league, pulls Sleeper state, and publishes both leagues' command-center cards.
#
# Usage: scripts/inseason-refresh.sh [--dry-run] [--week-roll] [--sunday]
#                                    [--skip-sync] [--yahoo-only]
#                                    [--allow-stale] [--week N]
#   --dry-run      read-only: show week, bundle freshness, and the commands
#   --week-roll    Wednesday: add W-1 retro and Yahoo waivers from the posted pool
#   --sunday       pre-kickoff: sync projections/injuries/news, add Yahoo waivers
#   --skip-sync    skip season sync
#   --yahoo-only   skip every Sleeper step
#   --allow-stale  publish Yahoo cards even from a stale Yahoo bundle
#   --week N       override the week (default: Sleeper /state/nfl)
#
# Configuration comes from the environment, loaded from .env (or
# $FFB_ENV_FILE) when present: FFB_TRACKER_URL, FFB_TRACKER_API_KEY,
# FFB_SLEEPER_LEAGUE_ID, FFB_SLEEPER_USER_ID, FFB_YAHOO_LEAGUE_KEY (or authenticated discovery),
# and ANTHROPIC_API_KEY or FFB_ANTHROPIC_API_KEY for the digest narrative.
# Redacted CLI output goes to data/refresh-logs/<timestamp>.log; stdout carries
# summary lines. Missing ADP alone is a warning. Exit 1 reports a hard failure
# after independent league work finishes; exit 3 reports a stale or missing
# Yahoo bundle with no hard failures (make refresh treats 3 as success).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128 Safari/537.36'

dry=false week_roll=false sunday=false skip_sync=false yahoo_only=false
allow_stale=false W=''
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=true ;;
    --week-roll) week_roll=true ;;
    --sunday) sunday=true ;;
    --skip-sync) skip_sync=true ;;
    --yahoo-only) yahoo_only=true ;;
    --allow-stale) allow_stale=true ;;
    --week) W="${2:?--week needs a value}"; shift ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

cd "$REPO"
ENV_FILE="${FFB_ENV_FILE:-$REPO/.env}"
# shellcheck source=/dev/null
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
for v in FFB_TRACKER_URL FFB_TRACKER_API_KEY FFB_SLEEPER_LEAGUE_ID FFB_SLEEPER_USER_ID; do
  [ -n "${!v:-}" ] || { echo "error: $v is not set (environment or private env file)" >&2; exit 1; }
done
[ -n "${ANTHROPIC_API_KEY:-}${FFB_ANTHROPIC_API_KEY:-}" ] \
  || echo "warning: no Anthropic key; digests publish without the narrative" >&2

SLEEPER_KEY="sleeper:$FFB_SLEEPER_LEAGUE_ID"

export COLUMNS=200  # keep rich output on one line for the summary filter
LOG_DIR="$REPO/data/refresh-logs"
umask 077
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/$(date +%Y%m%d-%H%M%S).log"

api() {  # GET a tracker route; fails on 4xx/5xx
  printf "Authorization: Bearer %s\n" "$FFB_TRACKER_API_KEY" |
    curl -fs -A "$UA" -H @- "$FFB_TRACKER_URL$1"
}

state=$(curl -fsS https://api.sleeper.app/v1/state/nfl)
S=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["season"])' <<<"$state")
[ -n "$W" ] || W=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["week"])' <<<"$state")
PREV=$((W - 1))
echo "season $S week $W  (log: $LOG)"

leagues=$(api /api/leagues) || { echo "error: tracker GET /api/leagues failed" >&2; exit 1; }
YAHOO_KEY=$(python3 -c '
import json, os, re, sys
key = os.environ.get("FFB_YAHOO_LEAGUE_KEY", "").strip() or json.load(sys.stdin).get("default_league")
raw = key.strip().removeprefix("yahoo:") if isinstance(key, str) else ""
if not re.fullmatch(r"[0-9]+\.l\.[0-9]+", raw):
    sys.exit("error: set FFB_YAHOO_LEAGUE_KEY or configure the tracker Yahoo default")
print("yahoo:" + raw)
' <<<"$leagues") || exit 1
export FFB_YAHOO_LEAGUE_KEY="$YAHOO_KEY"
freshness=$(python3 - "$W" "$YAHOO_KEY" "$SLEEPER_KEY" 3<<<"$leagues" <<'EOF'
import datetime as dt, json, sys
week = int(sys.argv[1])
today = dt.date.today()  # local date: runs are scheduled in local (ET) time
labels = dict(zip(sys.argv[2:], ("Yahoo", "Sleeper")))
with open(3) as source:
    leagues = json.load(source)["leagues"]
for league in leagues:
    label = labels.get(league["league_key"])
    if label is None or not league.get("synced_at"):
        continue
    synced = dt.datetime.fromisoformat(league["synced_at"].replace("Z", "+00:00"))
    fresh = synced.astimezone().date() == today and league["current_week"] == week
    print(f"bundle {label}: week {league['current_week']} "
          f"synced {league['synced_at']} -> {'fresh' if fresh else 'STALE'}")
EOF
)
printf '%s\n' "$freshness"
# The live Sleeper sync re-posts its bundle unless the tracker's copy is
# already today's; a missing bundle counts as stale.
sleeper_push=(--push)
if grep -q "^bundle Sleeper: .* -> fresh\$" <<<"$freshness"; then sleeper_push=(); fi
# Yahoo cards read the tracker's Yahoo bundle, so a stale one skips them
# unless --allow-stale; the rerun after a fresh post needs no season sync.
yahoo_stale=false
if ! $allow_stale && ! grep -q "^bundle Yahoo: .* -> fresh\$" <<<"$freshness"; then
  yahoo_stale=true
fi

redact_output() {
  python3 -c '
import json, os, sys
with open(3) as source:
    directory = json.load(source)
values = {os.environ.get(name, "") for name in (
    "FFB_TRACKER_URL", "FFB_TRACKER_API_KEY", "FFB_YAHOO_LEAGUE_KEY",
    "FFB_SLEEPER_LEAGUE_ID", "FFB_SLEEPER_USER_ID", "FFB_YAHOO_TEAM_NAME",
    "FFB_YAHOO_LEAGUE_URL", "ANTHROPIC_API_KEY", "FFB_ANTHROPIC_API_KEY",
)}
for entry in directory["leagues"]:
    values.update(entry.get(field) or "" for field in ("league_key", "name", "team_name"))
for value in tuple(values):
    if value.startswith(("yahoo:", "sleeper:")):
        values.add(value.split(":", 1)[1])
text = sys.stdin.read()
for value in sorted(values - {""}, key=len, reverse=True):
    text = text.replace(value, "[redacted]")
sys.stdout.write(text)
' 3<<<"$leagues"
}

# The CLI reports one result per season source. Only a completed sync with
# FFC as its sole failed source is safe to use for in-season reports.
adp_only_failure() {
  [ "$1" = sync ] && [ "$2" -eq 1 ] &&
    grep -q '^ready crosswalk:' <<<"$3" &&
    [ "$(grep -c '^failed ' <<<"$3")" -eq 1 ] &&
    grep -q '^failed ffc:' <<<"$3"
}

# run LABEL ffb-args...: full output to the log, summary lines to stdout.
run() {
  local label="$1" out status=0
  shift
  if $dry; then echo "would run: ffb $*"; return; fi
  echo "== $label: ffb $*" >>"$LOG" || { echo "FAIL $label: could not open refresh log"; return 1; }
  out=$(uv run --quiet ffb "$@" 2>&1) || status=$?
  if adp_only_failure "$label" "$status" "$out"; then
    echo "WARN sync: ADP refresh failed; continuing without fresh ADP"
    status=0
  fi
  out=$(redact_output <<<"$out") || { echo "FAIL $label: could not redact output"; return 1; }
  printf '%s\n' "$out" >>"$LOG" || { echo "FAIL $label: could not write refresh log"; return 1; }
  if [ "$status" -ne 0 ]; then
    echo "FAIL $label: ffb $*"
    printf '%s\n' "$out" | tail -n 15
    return 1
  fi
  printf '%s\n' "$out" \
    | grep -E '^(ready|Synced|Published|Not published|Start |Sit |Close |Current |Stored lineup|⚠)|unmatched' \
    | cut -c1-220 | sed "s/^/  [$label] /" || true
}

# yahoo_step LABEL ffb-args...: run a step that reads the tracker's Yahoo bundle.
yahoo_step() {
  local label="$1"
  shift
  if ! $yahoo_stale; then run "$label" "$@"
  elif $dry; then echo "would skip: ffb $*"
  else echo "  [$label] skipped: Yahoo bundle is STALE"
  fi
}

dashboard() {
  local label="$1" view
  view=$(api "/api/inseason?season=$S&week=$W&league=$2") || return 1
  # A large dashboard can exceed the Linux argv/env per-string limit.
  python3 -c '
import json, sys
view = json.load(sys.stdin)
print("dashboard {}: actuals weeks {}".format(sys.argv[1], sorted(view.get("actuals_available", {}))))
for kind, card in sorted((view.get("cards") or {}).items()):
    envelope = (card or {}).get("envelope") or {}
    print("  {:7} week {}  generated {}".format(kind, envelope.get("week"), envelope.get("generated_at")))
' "$label" <<<"$view"
}

if ! $skip_sync; then
  if $sunday; then
    run sync season sync "$S" --week "$W" --source projections --source injuries --source news --refresh || exit 1
  else
    run sync season sync "$S" --week "$W" --refresh || exit 1
  fi
fi

failed=false
refresh_yahoo() {
  yahoo_step yahoo-league league sync "$S" --from-tracker || { failed=true; return; }
  if $week_roll; then
    if $yahoo_stale || api "/api/actuals?season=$S&week=$PREV&league=$YAHOO_KEY" >/dev/null 2>&1; then
      yahoo_step yahoo-retro retro "$S" --week "$PREV" --league yahoo --publish || failed=true
    else
      echo "  [yahoo-retro] skipped: no week $PREV Yahoo actuals on the Worker yet"
    fi
  fi
  yahoo_step yahoo-ros ros "$S" --league yahoo --publish || failed=true
  yahoo_step yahoo-lineup lineup "$S" --week "$W" --league yahoo --force --publish || failed=true
  yahoo_step yahoo-digest digest "$S" --league yahoo --publish || failed=true
  # Only these runs capture a new pool; don't republish from older pools on other days.
  if $week_roll || $sunday; then
    yahoo_step yahoo-waivers waivers "$S" --league yahoo --from-tracker --publish || failed=true
  fi
}

refresh_sleeper() {
  run sleeper-league league sync "$S" --league sleeper ${sleeper_push[@]+"${sleeper_push[@]}"} || { failed=true; return; }
  if $week_roll; then
    if run sleeper-backfill league sync "$S" --league sleeper --week "$PREV"; then
      run sleeper-retro retro "$S" --week "$PREV" --league sleeper --from-matchups --publish || failed=true
    else
      failed=true
    fi
  fi
  run sleeper-ros ros "$S" --league sleeper --publish || failed=true
  run sleeper-lineup lineup "$S" --week "$W" --league sleeper --force --publish || failed=true
  run sleeper-digest digest "$S" --league sleeper --publish || failed=true
  run sleeper-waivers waivers "$S" --league sleeper --publish || failed=true
}

refresh_yahoo
if ! $yahoo_only; then refresh_sleeper; fi
if ! $yahoo_stale && ! dashboard Yahoo "$YAHOO_KEY"; then
  echo "error: Yahoo dashboard read failed" >&2
  failed=true
fi
if ! $yahoo_only && ! dashboard Sleeper "$SLEEPER_KEY"; then
  echo "error: Sleeper dashboard read failed" >&2
  failed=true
fi

if $yahoo_stale; then
  rerun="--skip-sync --yahoo-only --week $W"
  if $week_roll; then rerun+=" --week-roll"; fi
  if $sunday; then rerun+=" --sunday"; fi
  echo "next: Yahoo bundle is STALE; run the yahoo-league-bundle skill, then: make refresh ARGS=\"$rerun\""
fi
if $failed; then exit 1; fi
if $yahoo_stale && ! $dry; then exit 3; fi
