# Wed–Sun refresh job

The morning job keeps `/command` current for both leagues. The external job
runs at about 7:00 AM ET, with work Wednesday through Sunday and no refresh
Monday or Tuesday. This repository does not manage the schedule.

## Checkout and private setup

- Before Yahoo capture, record the current revision. If the checkout is on
  `main` and clean, update with `git pull --ff-only`; stop and report if the
  pull fails. Otherwise keep the checkout as prepared. Never switch branches,
  stash, edit, or commit. If a missing setting stops a command, report the
  setting name only and stop. Restore the previous working revision before
  the next refresh through the operator's rollback procedure; do not rerun
  the scheduled job on the stopped revision.
- Use the [private operator setup](operations.md#private-operator-setup).
  `make refresh` loads `.env` or `FFB_ENV_FILE` when present; the process
  environment can also provide settings. The job needs `FFB_TRACKER_URL`,
  `FFB_TRACKER_API_KEY`, `FFB_SLEEPER_LEAGUE_ID`, and `FFB_SLEEPER_USER_ID`.
  The Yahoo capture needs `FFB_YAHOO_LEAGUE_URL`, `FFB_YAHOO_TEAM_NAME`,
  and the configured Yahoo key. The script can discover the default Yahoo
  key through the authenticated tracker directory if `FFB_YAHOO_LEAGUE_KEY`
  is unset. Without `ANTHROPIC_API_KEY` or `FFB_ANTHROPIC_API_KEY`, digests
  publish without the narrative.
- All example league facts, team names, roster slots, and payloads are
  fictional. Get real settings only from the private environment and real
  Yahoo league facts only from the signed-in Yahoo page. Never echo settings
  or paste a response body into a report. Remove league keys (namespaced and
  bare), private names, URLs, and tokens before quoting any error line.

## Yahoo sign-in and capture

Before any Yahoo scrape, open the privately configured Yahoo league in the
signed-in browser. If Yahoo is signed out or shows a login, passkey, QR, or
SSO screen, stop and notify the operator. Resume capture only after they sign
in; do not use a cookie-seed workaround. Use same-origin page reads only;
never change anything on Yahoo or call Yahoo APIs.

Use the [Yahoo league bundle skill](../.claude/skills/yahoo-league-bundle/SKILL.md)
for the LeagueBundle and the [bot prompt](grok-bot-prompt.md#what-you-scrape-from-yahoo)
for exact schemas, validation, and tracker POST handling. Tracker data routes
require bearer authentication and the browser User-Agent. Keep capture files
in private scratch space and out of git. On Wednesday, check if `W-1` Yahoo
actuals and retro already exist; skip recapturing actuals when both are present
unless correcting scores. Do not post a partial scoreboard.

## One command per active day

Once Yahoo capture and POST are complete, invoke the wrapper once from the
repository root. `W` is the current week; the script discovers it from Sleeper.

| Day | Yahoo posts before running | Run |
| --- | --- | --- |
| Mon–Tue | None | No refresh |
| Wednesday | Final `W-1` actuals if needed, current LeagueBundle, free-agent pool | `make refresh ARGS="--week-roll"` |
| Thu–Sat | Current LeagueBundle | `make refresh` |
| Sunday | Current LeagueBundle, free-agent pool | `make refresh ARGS="--sunday"` |

Without `make`, run `./scripts/inseason-refresh.sh` with the same flags. The
script owns sync, publication, and dashboard summaries. Wednesday also rolls
both retros (Yahoo when actuals are present); the Sleeper retro posts its own
actuals. Sunday refreshes projections, injuries, and news before kickoff.
There is no separate waiver command: the script ranks the Yahoo pool on the
two days it is posted, and computes Sleeper waivers on every active day.

Append `--dry-run` to preview or `--week N` to override the week. For recovery
only, `--skip-sync` skips season sync and `--yahoo-only` skips Sleeper. Do not
use `--allow-stale` in a scheduled run. Keep one quoted `ARGS` string with `make`.

### Outcomes

- `WARN sync` for an isolated FFC ADP failure is soft; report it. The script
  continues without fresh ADP; do not rerun. Any other season-sync failure
  blocks both leagues.
- `FAIL` or another non-zero result reports a hard failure. Check both
  leagues' results before reporting: a league sync failure skips that
  league's dependent reports, and a failed backfill skips its retro, but
  unrelated work continues. Report the failed step and first redacted error.
- `next:` means Yahoo was stale or missing for today's date and current week.
  The script skips Yahoo and attempts the Sleeper work. It exits 3 (which
  `make refresh` maps to 0) if no hard failure occurred. A hard failure still
  makes the run fail even if it also prints `next:`. Pass the Yahoo sign-in
  check, finish the Yahoo posts for that day, and run the printed Yahoo-only
  command once. It keeps the day's flags. Report a second `next:`; do not
  loop or rerun both leagues.
- A stale or missing Sleeper bundle is re-posted by its league sync.
  `Not published` with `409 stale_bundle` means the Worker already holds a
  newer copy.

Lead the report with actionable Start/Sit changes (and Δ) or no swap for each
league. Follow with publication status, timestamps, and any skipped, soft,
or hard failures. Full redacted CLI output is in `data/refresh-logs/`.
Use the [operations recovery table](operations.md#in-season-refresh-runbook)
for single-card repairs outside the scheduled flow.

## Wednesday Yahoo actuals capture

Scrape the `WeeklyActualsBundle` for the finished week `W-1`: every team,
including bench players, and the week's matchups. The fictional example has 10
teams and up to 15 players per team; a regular week has 5 matchups, and a
playoff bye week may have fewer pairings with unpaired teams still present in
`players`. Starter points must match the scoreboard. Never paste next week's
projections into actuals.

Read Yahoo in the Claude in Chrome extension (`navigate` plus
`javascript_tool`) only after the [Yahoo sign-in](#yahoo-sign-in) check.
Computer-use grants for Chrome are refused in scheduled runs, and
`get_page_text` returns only the page header, so pull the table with
JavaScript.

- Team page for a past week:
  `$FFB_YAHOO_LEAGUE_URL/<team_id>/team?week=<W-1>`
  (use the team IDs from the league page). The page without `?week=` shows the live week's
  partial points. Never use it for actuals.
- Cells in each `table tbody tr` `td`: `[0]` slot (`QB`, `RB`, `WR`, `TE`,
  `W/T`, `W/R/T`, `BN`, `DEF`); `[1]` player text such as
  `Name Tm - Pos Final W 20-3 vs Pit`; `[2]` bye; `[3]` fan points; `[4]`
  projected points. Strip `Video Forecast`, `Player Note`, and
  `New Player Note`, then split the name on `/ [A-Z][A-Za-z]{1,2} - /`. A
  trailing injury letter can stick to the name (`Example BackO`). Skip rows with
  fewer than 6 cells (the tier legend) and `(Empty)` rows. On the live,
  editable week an extra slot-eligibility cell (for example `QBBN`) sits at
  `[1]` and shifts everything after it right by one; past weeks do not have it.
- Check that each team's non-`BN` starter points sum to its weekly score and
  that each matchup total matches the header and scoreboard.
- Stored shape (as `GET /api/actuals` returns it):

  ```text
  {schema_version: 2, source: "yahoo", synced_at,
   league: {league_id, league_key, name, season, week, num_teams},
   matchups: [{matchup_id, week, teams: [{team_key: "470.l.999999.t.N", points}]}],
   players: [{native_id, native_player_key, name, team_key, selected_position, points}]}
  ```

POST it to `/api/actuals?league=<namespaced Yahoo key>` with the browser
User-Agent. The contract is in [grok-bot-prompt.md](grok-bot-prompt.md) and
[tracker.md](tracker.md).

To correct actuals that were already graded, POST the corrected bundle, save
the same JSON to a scratch file, and regrade from it:

```sh
uv run ffb retro S --week W-1 --league yahoo --fixture <file> --force --publish
```

Without `--fixture`, retro keeps grading the locked local copy; `--force`
alone does not re-pull from the tracker.

## Recovering a missing Sleeper actuals upload

When an older week was locked before the retro uploaded actuals, or the upload
failed, manually POST the locked `WeeklyActualsBundle` from the Sleeper league's
local actuals snapshots to `/api/actuals` using that league's full key and the
browser User-Agent. Verify the read-back has `source: "sleeper"` and that the
Yahoo slot is unchanged. This is not a scheduled step.

## Schedule kickoffs

`schedule_games` now has `gameday` and `gametime`. An older DuckDB file fails
open and must be moved aside; the error names the commands. Kickoff times
still need one refresh after that, because `--offline --rebuild` replays the
untimed 2026 snapshot. Do this once before the next retro or backtest:

```sh
mv data/ffb.duckdb data/ffb.duckdb.bak
uv run ffb season sync 2026 --offline --rebuild
uv run ffb season sync 2026 --source schedule --refresh
```

A schedule refresh that drops `gameday` or `gametime`, or that has no timed
games or fewer than the cache, is rejected and the old snapshot stays.
`--refresh` replaces a truncated schedule file; without it, that file errors.
`retro history` and `calibrate backtest` then drop post-kickoff predictions,
players with no kickoff, unpaired advice weeks, and mixed-run weeks, and each
report notes those skips. Details are in
[operations.md](operations.md#rebuilding-duckdb).

## One-time prior backfill

Do not add this to `make refresh` or the scheduled job. It is a snapshot
backfill for 2024 and 2025, and a later `--refresh` would rewrite those
historical files. Run it once from an authenticated shell when the calibration
fit should see earlier seasons:

```sh
uv run ffb league sync 2026 --league sleeper
uv run ffb calibrate priors
```

`ffb calibrate waivers 2024 --week 1` grades that week's Sleeper free agents
from the snapshots. Neither command publishes or writes Yahoo. See
[operations.md](operations.md#one-time-20242025-prior-backfill).
