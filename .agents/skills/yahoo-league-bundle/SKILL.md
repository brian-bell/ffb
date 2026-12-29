---
name: yahoo-league-bundle
description: Capture the configured Yahoo league from the signed-in Yahoo Fantasy UI and POST a validated LeagueBundle to the tracker when the Yahoo bundle is missing, stale, or requested.
---

# Yahoo league bundle

Produce one `LeagueBundle` for the privately configured Yahoo league
from the live Yahoo UI, validate it with the repo's own
contract, POST it to the tracker, and read it back. The contract, stat map,
and error table live in [docs/grok-bot-prompt.md](../../../docs/grok-bot-prompt.md);
the Worker side is in [docs/tracker.md](../../../docs/tracker.md).

## Guardrails

- Read-only on Yahoo: same-origin GETs only. Never change a lineup, waiver,
  or setting, and never call Yahoo APIs.
- Secrets come only from the repo `.env` and process environment (`FFB_TRACKER_URL`,
  `FFB_TRACKER_API_KEY`). Get the existing Yahoo key, Yahoo page, and team name
  from `FFB_YAHOO_LEAGUE_KEY`, `FFB_YAHOO_LEAGUE_URL`, and `FFB_YAHOO_TEAM_NAME`. Source it inside each Bash call and never print it.
- Manager nicknames only. The capture never reads the Teams page email
  column; the builder rejects any `@` or `<` in the bundle.
- Keep captures and bundles in the scratchpad, never in git.
- Do not run `uv run ffb league sync` or `make refresh` unless asked; this
  skill ends at the tracker ingest.

## Steps

Run shell steps from the repo root. Shell state does not persist between
tool calls, so set `SCRATCH` (the session scratchpad, or `mktemp -d`), `UA`,
and the sourced `.env` in every call that uses them.

1. **Previous bundle and freshness.** Save what the Worker holds now so the
   builder can diff against it:

   ```bash
   set -a && . ./.env && set +a
   UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128 Safari/537.36'
   curl -s -H "Authorization: Bearer $FFB_TRACKER_API_KEY" -A "$UA" \
     "$FFB_TRACKER_URL/api/league/bundle?league=yahoo:${FFB_YAHOO_LEAGUE_KEY#yahoo:}" > "$SCRATCH/previous.json"
   ```

2. **Capture.** In Chrome (Claude in Chrome: `navigate` +
   `javascript_tool`; Chrome is already signed in to Yahoo), open
   the configured `FFB_YAHOO_LEAGUE_URL` and run the full
   contents of [scripts/capture.js](scripts/capture.js). It reads the league
   home, Settings, Teams, and all ten roster pages and returns a summary.
   Expect the configured game key, the league’s actual name, the current `week`,
   `teams: 10`, `slots: 150`, and up to 15 players per team. A thrown error
   names the roster row it could not parse; stop and report it rather than
   patching data by hand. Note the summary's `bytes`, `sha256`, and `parts`;
   step 4 needs the first two. `sha256` is a 16-character prefix because the
   extension blocks longer hex runs as encoded data.

3. **Export.** The JavaScript tool cuts any single string longer than 1000
   characters but returns an array of shorter strings whole, as JSON. Run
   [scripts/export-chunk.js](scripts/export-chunk.js) once per part
   (`CHUNK = 0 … parts-1`; a week's capture is one part) and paste each
   returned array verbatim, in order, into one file:

   ```bash
   cat <<'EOF' > "$SCRATCH/capture.parts"
   <array from CHUNK 0>
   <array from CHUNK 1, if any>
   EOF
   ```

   Keep the JSON escapes (`\"`, `\\`) exactly as printed; the builder parses
   the arrays and joins their strings. If the extension blocks an output as
   sensitive, narrow what you return; do not encode around the filter.

4. **Build and validate.** Pass the `sha256` and `bytes` from the capture
   summary. The builder refuses an export whose reassembled text does not
   match them; run step 3 again rather than editing the file.

   ```bash
   uv run python .agents/skills/yahoo-league-bundle/scripts/build_bundle.py \
     "$SCRATCH/capture.parts" --season 2026 --out "$SCRATCH/bundle.json" \
     --expect-sha256 <sha256> --expect-bytes <bytes> \
     --user-team "$FFB_YAHOO_TEAM_NAME" --league-key "$FFB_YAHOO_LEAGUE_KEY" \
     --previous "$SCRATCH/previous.json"
   ```

   It maps the Settings scoring rows through the stat map, derives roster
   slots from "Roster Positions", builds player keys as `470.p.<id>`, checks
   that every known scoring category was captured, team count, one user team,
   roster/team key parity, nonempty rosters, that each team's rendered slot
   labels match Roster Positions (so a table cut off partway fails; the only
   allowed extra is one BN row per empty starting slot, see below), that
   every player sits in a rendered slot, and unique player ids, then runs
   `ffb.league.parse_bundle`. It prints a one-line
   summary and the roster changes versus the previous bundle.

5. **POST, then read back.**

   ```bash
   set -a && . ./.env && set +a
   UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128 Safari/537.36'
   H=(-H "Authorization: Bearer $FFB_TRACKER_API_KEY" -A "$UA"
      -H "Origin: $FFB_TRACKER_URL" -H "Referer: $FFB_TRACKER_URL/command")
   URL="$FFB_TRACKER_URL/api/league/bundle?league=yahoo:${FFB_YAHOO_LEAGUE_KEY#yahoo:}"
   curl -s -w '\nHTTP %{http_code}\n' -X POST "${H[@]}" \
     -H 'Content-Type: application/json' --data-binary @"$SCRATCH/bundle.json" "$URL"
   curl -s "${H[@]}" "$URL" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["synced_at"], d["league"]["current_week"], len(d["teams"]), sum(len(r["players"]) for r in d["rosters"]))'
   ```

   Expect `200` with `{ok, season, current_week, teams, players, source,
   synced_at}` and a read-back with the same `synced_at`. Cloudflare rejects
   bare script user agents (error 1010), so always send the browser UA. For
   `400`/`409`/`401`/`5xx`, follow the error table in
   `docs/grok-bot-prompt.md`.

6. **Report** season, week, teams, players, `synced_at`, and the roster
   changes the builder printed. Notify the operator if they are away. If `make refresh`
   ended with a `next:` line for the stale bundle, run the command it printed
   (`make refresh ARGS="--skip-sync --yahoo-only --week W"`); otherwise offer
   it if the Yahoo command-center cards should pick up the new rosters.

## What the page gives you (verified 2026-09-26)

- The roster is the `tbody tr` rows of `table#statTable0` (offense: QB, RB,
  WR, TE, W/T, W/R/T ×2, then 6 BN) and `table#statTable1` (DEF, 1 BN). Each
  Roster Positions slot renders as one row whose first cell is the slot label,
  in page order rather than Settings order. All ten teams matched Roster
  Positions exactly in weeks 1–4 of 2026. The same page also has a position
  legend and notes table whose rows begin with `QB`, `BN`, `IR`, and so on, so
  the capture reads only `statTable*` rows. A roster row without a slot label,
  or a filled row it cannot parse, stops the capture.
- The capture records every row's slot label under `slots`, filled or not, and
  the builder requires that multiset to match Roster Positions. Rows whose text
  contains `(Empty)` count as slots but not players. Yahoo limits the roster
  by total size, so each `(Empty)` starting slot adds one extra BN row (week 7
  of 2026: Maple Meteors started no QB and rendered an empty QB row plus 8
  BN rows for 7 BN positions, all 8 filled). The builder allows extra BN rows
  up to the number of empty starting slots and rejects any other extra. The
  capture expects the slot label to stay in the first cell. If Yahoo instead
  drops the row or blanks that label, the team fails closed ("roster row
  without a slot label" or "missing" slots). Check the page before relaxing
  either check. The example league has no IR/IL slots.
- Filled rows have at least six cells. The player id is in
  `pid=`/`playerid="…"` attributes, the name is `a.name`, and
  `"<Tm> - <POS[,POS]>"` gives team and positions. The user’s own (editable) team
  page has one fewer cell per row than other teams' pages, which is why the
  script does not index cells.
- Yahoo never renders player keys; `470.l.999999` on the Settings page
  confirms the game key, so keys are `<game>.p.<id>`.
- Team defenses have ids `1000NN` and positions `DEF`. Their display names are
  nicknames ("Lions", "49ers").
- Team abbreviations are passed through upper-cased (`JAX`, `KC`, `LV`); the
  pipeline canonicalizes them in `identity.canonical_team`.
- Settings list 7 bench slots (15-man rosters) as of 2026, not 8.
- Scoring rows sit under "Offense" and "Defense/Special Teams" headers; the
  section disambiguates labels like "Interception" and "Touchdown". An
  unknown row stops the builder. Add it to `STAT_MAP` or `UNMAPPED` in
  `build_bundle.py` with the real Yahoo stat id; never guess an id. "Extra
  Point Returned" (id 82) has no projection line and stays unmapped. A known
  category missing from the capture also stops the builder; suspect changed
  Settings markup, and drop it from the maps only if the league removed it.
- The same player on two rosters means a transaction is in flight: stop and
  retry later rather than choosing one.

The builder emits schema v2 (`native_id` / `native_player_key`). The Worker
still upgrades v1 (`yahoo_player_id` / `yahoo_player_key`) on ingest, but v2
is the current contract.
