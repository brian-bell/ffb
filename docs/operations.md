# Operations

This guide covers local data refresh, cache recovery, tracker development, and
production deployment. The pipeline never writes back to projection providers
or Yahoo.

## Data locations

Defaults are relative to the repository root:

| Data | Default | Override |
| --- | --- | --- |
| DuckDB cache | `data/ffb.duckdb` | `FFB_DB_PATH` |
| Raw snapshots | `snapshots/` | `FFB_SNAPSHOT_DIR` |
| Board exports | `exports/` | `FFB_EXPORT_DIR` |

All three default locations are gitignored. Tests use committed fixtures and
temporary directories instead of this operator state.

## Private operator setup

Keep these settings out of Git. Use the ignored `.env` (see [`.env.example`](../.env.example))
for `make refresh`, `FFB_ENV_FILE` to name another private file, or export them
in the environment before running the CLI directly. Load a shell env file with
`set -a; . "./.env"; set +a` only if you trust its contents.

- Set `FFB_TRACKER_URL` and `FFB_TRACKER_API_KEY` for authenticated tracker calls.
- Set `FFB_YAHOO_LEAGUE_KEY` to select the default Yahoo league, raw or
  `yahoo:`-prefixed. When several leagues are stored, commands without `--league`
  select the configured Yahoo league or stop if it is not found. You can select
  an older league with its full key via `--league`, without changing the default.
  A tracker import can read the Worker's authenticated default; refresh discovers
  it through `/api/leagues`.
- Set `FFB_YAHOO_LEAGUE_URL` and `FFB_YAHOO_TEAM_NAME` for browser capture.
  Set `FFB_SLEEPER_LEAGUE_ID` and `FFB_SLEEPER_USER_ID` for the existing Sleeper
  league and user. The aliases do not require publishing the identifiers.
- Keep saved real drafts in an ignored `private/` directory or outside the
  checkout; see [replay input and recovery](../drafts/README.md).

Before promoting a new release, provision the private deploy config using the
**same** existing resource IDs, route, Worker name and Yahoo key. Confirm that
an authenticated directory request lists the expected leagues, that an omitted
`league` reads the expected bundle and legacy report/actuals, and that a private
replay can be opened in the operator's browser without sending draft writes.
These are operator checks, not steps the offline test suite performs.

## Local Yahoo snapshot upgrade

The first lineup, retro (weekly or history), calibration backtest, or Yahoo
waiver command that opens the league snapshot cache moves old flat files to
league folders. This covers weekly lineup and actuals, lineup history,
prediction ledgers, calibration fits, and free-agent pools. The upgrade uses
only the league key in the file (or the full Yahoo team key in a lineup), never
the environment's default. Switching the default does not move a file again.
This does not contact the tracker or change its stored keys.

Files with unverifiable ownership or a conflicting destination are left where
they were and reported by category, without printing their contents or league
keys. The CLI does not read the remaining flat files as league data. Keep a
private backup before resolving a conflict: verify the owner and compare both
copies. Keep the intended canonical copy in the league folder and retain the
other outside the snapshot cache, or clear the destination by backing up its
contents and rerun the command to migrate the flat copy. Never infer ownership
just from the current setting. If a run was interrupted, rerun it: an intact
original or the same file at both paths can be migrated safely on retry.

## Synchronizing season data

```sh
uv run ffb season sync 2026                 # missing-only
uv run ffb season sync 2026 --refresh       # fetch all selected sources
uv run ffb season sync 2026 --offline       # cached snapshots only
uv run ffb season sync 2026 --offline --rebuild
uv run ffb season sync 2026 --source projections
uv run ffb season sync 2026 --week 1 --source projections
uv run ffb lineup 2026
uv run ffb lineup 2026 --league sleeper
uv run ffb retro 2026 --week 1 --fixture PATH
uv run ffb lineup 2026 --force              # replace the locked sit/start snapshot
uv run ffb retro 2026 --week 1 --fixture PATH --force   # replace locked actuals
FFB_TRACKER_URL=https://<worker> FFB_TRACKER_API_KEY=<key> uv run ffb retro 2026 --week 1
uv run ffb ros 2026
uv run ffb season sync 2026 --source ffc
uv run ffb season sync 2026 --source schedule
uv run ffb season sync 2026 --source injuries
uv run ffb season sync 2026 --source news
uv run ffb digest 2026
uv run ffb season status 2026 --json
FFB_TRACKER_URL=https://<worker> FFB_TRACKER_API_KEY=<key> uv run ffb league sync 2026 --from-tracker
FFB_TRACKER_URL=https://<worker> FFB_TRACKER_API_KEY=<key> uv run ffb lineup 2026 --publish
```

`--publish` on `lineup`, `digest`, `retro`, `ros`, and `waivers` POSTs the report the
command just printed to the tracker's `/api/inseason/{kind}` route for the
`/command` dashboard. `ffb lineup --league sleeper` is local-only and rejects
`--publish`; it never writes DuckDB `league_*` or Worker KV. `ros --publish` always sends the all-position report and
rejects `-p`. `ffb waivers` on a Sleeper league reads the league sync. On a Yahoo league it
ranks the free-agent pool the Grok bot POSTed to `/api/free-agents`: pass
`--from-tracker` to pull it (or `--fixture PATH`); with neither it reuses the
last snapshot and exits 1 if there is none. A pool from another league is
rejected, and `--publish` refuses a pool scraped more than 5 days ago. A publish failure prints the Worker's error, exits 1, and leaves
local snapshots untouched. `league sync --from-tracker` pulls the Worker's last
accepted LeagueBundle and imports it exactly as `--fixture` does; it cannot be
combined with `--fixture` or `--refresh`.

`league sync S --league sleeper --push` runs the live Sleeper sync, then POSTs
the bundle it just imported to `/api/league/bundle?league=sleeper:<id>`. It
needs `FFB_TRACKER_URL` and `FFB_TRACKER_API_KEY` before it fetches, and it
rejects `--offline`, `--week`, `--fixture`, and `--from-tracker` because a
replayed or backfilled bundle must not replace the current one. A 409
`stale_bundle` means the Worker already holds a newer bundle; the command
prints `Not published` and exits 0. Any other rejection exits 1 after the
local import.

Every selected source is attempted and recorded independently. Validation keeps
an invalid or empty response from replacing a known-good snapshot or persisted
slice. `--verbose` logs cache decisions, safe request summaries, and processing
progress to stderr without headers or response bodies.

Read commands use persisted data only. Run an explicit refresh before export
when fresh projection, ADP, schedule, or injury data is required. Sleeper's
full player map is capped at one provider attempt per 24 hours. A healthy young
snapshot is replayed under `--refresh`. A corrupt or truncated cache can make
one guarded recovery attempt, but an accepted or rejected attempt suppresses
another call until the global 24-hour window expires. The attempt is claimed
under a process-safe local lock before the network call, so concurrent sync
processes share the same limit. The lock is released after the durable claim;
a crashed process cannot retain it. If the marker is up to 24 hours ahead of
the sync clock, the cache treats the difference as clock rollback, throttles
the call, and does not move the marker backward. A marker more than 24 hours
ahead is treated as corrupt. One claimant repairs it to the current attempt
time and proceeds while concurrent or subsequent claimants are throttled. This
provider-call marker is separate from accepted-snapshot freshness and never
makes rejected data current.

## In-season refresh runbook

The external morning job runs about 7:00 AM ET, Wednesday through Sunday;
Monday and Tuesday are idle. Before capture, the bot records the current
revision and runs `git pull --ff-only` only on a clean `main`. See
[the refresh job](refresh-job.md) for private setup, checkout rollback,
Yahoo sign-in and capture, and exit-code handling.

After the day's Yahoo posts, run one command from the repository root:

| Day | Run |
| --- | --- |
| Wed | `make refresh ARGS="--week-roll"` |
| Thu–Sat | `make refresh` |
| Sun | `make refresh ARGS="--sunday"` |

The script owns the CLI workflow for both leagues. It keeps an isolated ADP
failure soft, runs unaffected league work after a partial failure, and prints
card timestamps. Wednesday rolls the retros; Wednesday and Sunday publish
Yahoo waivers from the posted pool. Sleeper retro posts Sleeper actuals, so
no second upload is scheduled. See the [bot prompt](grok-bot-prompt.md) for
Yahoo capture contracts. The existing separate Sunday inactives check is not
part of this refresh.

When adopting this workflow, update the prepared checkout and replace the
external bot's prompt with the revised [bot prompt](grok-bot-prompt.md) together.
Remove any separately configured CLI steps or Sleeper actuals uploads now
owned by the script. Keep the existing schedule and private settings.

Card-by-card recovery when a badge is not green:

| Badge | Fix |
| --- | --- |
| Lineup: roster changed | `ffb league sync S --from-tracker` → `ffb lineup S --week W --force --publish` |
| Lineup: newer injury report | `ffb season sync S --source injuries --refresh` → `ffb lineup S --week W --force --publish` |
| Lineup: N players have no projection | `ffb season sync S --week W --source projections --refresh` → republish lineup. The same sync refreshes the crosswalk and fills a null `sleeper_id` from the cached Sleeper player map when a unique external id links the row. That player-map snapshot comes from an injuries sync; a projections-only command does not refetch it. |
| News: LLM skipped | set `ANTHROPIC_API_KEY` or `FFB_ANTHROPIC_API_KEY` → `ffb digest S --publish` |
| News: stale | news/injury sync → `ffb digest S --publish` |
| Retro: waiting for actuals | confirm Grok posted `/api/actuals` for week W-1, then `ffb retro S --week W-1 --publish` |
| Retro: not published | `ffb retro S --week W-1 --publish` |
| Retro: no sit/start snapshot (CLI error) | not recoverable for that week; `ffb lineup S --week W-1 --force --publish` writes post-hoc advice, which the retro then grades |
| Rest of season: stale | `ffb season sync S --refresh` → `ffb ros S --publish` |
| Waivers: rosters changed or stale | `ffb league sync S --league sleeper` → `ffb waivers S --league sleeper --publish` |
| Waivers (Yahoo): not published or stale | Grok re-scrapes and POSTs `/api/free-agents`, then `ffb waivers S --from-tracker --publish` |
| Waivers: N rostered players are unmatched | `ffb season sync S --refresh` → republish waivers |

## Rebuilding DuckDB

The store uses `CREATE TABLE IF NOT EXISTS` and intentionally has no migration
framework. If the schema changes, move the disposable database aside and replay
cached snapshots:

```sh
mv data/ffb.duckdb data/ffb.duckdb.bak
uv run ffb season sync 2026 --offline --rebuild
```

The store checks expected columns at open time and reports this recovery path
instead of failing later in a query. Content-only parser or normalization
changes may also require a rebuild even when columns are unchanged.

`schedule_games` gained nullable `gameday` and `gametime`. A database from
before those columns fails at open with that same move-aside message and is
not altered in place. `--offline --rebuild` replays the cached schedule,
which for 2026 has no kickoff times until one refresh:

```sh
mv data/ffb.duckdb data/ffb.duckdb.bak
uv run ffb season sync 2026 --offline --rebuild
uv run ffb season sync 2026 --source schedule --refresh
```

A schedule `--refresh` is rejected, and the old snapshot kept, when the
payload omits `gameday` or `gametime`, has no parseable kickoff, or has fewer
timed games than the cache. `--refresh` replaces a truncated or malformed
schedule file. Without `--refresh`, that file still raises.

## Retro history and calibration backtest

`ffb retro history` and `ffb calibrate backtest` score the newest ledger run
in each league-week, then each player's last prediction from before kickoff.
They drop, and the report notes:

- a prediction at or after kickoff when no earlier pre-kickoff row remains,
  and any player with no known kickoff. With no kickoff times at all the note
  is `no kickoff times available; predictions were not scored`
- an advice week that is not paired to the scored ledger:
  `no decision metrics: advice snapshot is not paired to the scored ledger`
- a mixed-run week (Thursday and Sunday players taken from different runs):
  `no decision metrics or league Brier: scored predictions do not share the advice ledger`

Source accuracy and the calibration fit still use the pre-kickoff rows. The
live lineup fit uses that same selection.

## One-time 2024–2025 prior backfill

`ffb calibrate priors` snapshots past-season weekly projections and nflverse
player stats so the lineup fit and `ffb calibrate backtest` can train on them.
It writes snapshots only. It does not write DuckDB, call Yahoo, or publish.
The daily refresh job does not run it. Run it once, after a Sleeper league
sync if Sleeper priors should be scored:

```sh
uv run ffb league sync 2026 --league sleeper
uv run ffb calibrate priors
uv run ffb calibrate waivers 2024 --week 1
```

`--season` repeats (the default is 2024 and 2025, weeks 1–18). `--offline`
replays the cache. `--refresh` fetches those keys again and replaces a file
only when its parser returns at least one usable row. A nonempty payload that
parses to nothing is rejected, the known-good snapshot stays, and the command
prints that and exits 1. Other seasons still complete. Re-running without
`--refresh` fetches only what is missing.

Older nflverse player-stat snapshots lack `fg_missed` and `pat_missed`.
Offline replay can split their 50–59 and 60+ makes, but cannot recover missed
kicks. Run `uv run ffb calibrate priors --refresh` once to refetch the default
2024 and 2025 seasons before fitting with corrected Sleeper kicker history.
Backtests and new weekly fits read the refreshed inputs. Existing weekly
calibration snapshots remain locked to preserve the models recorded in ledgers.

ESPN projection snapshots already contain the raw distance buckets and do not
need a refetch for this correction. To reparse an already-ingested slice that
contains 60+ makes, use `uv run ffb season sync SEASON --offline --rebuild
--source espn` and include `--week N` for a weekly slice.

Sleeper's past-week endpoint does return per-player weekly forecasts. Its
`updated_at` is a later storage rewrite, often after kickoff, so prior rows
use `generated_at` `prior` and are kept only when that season's schedule has
a kickoff for the team-week. `hours_before_kickoff` stays null. Details and
the third-source evaluation are in
[retro-feedback-loop.md](specs/retro-feedback-loop.md).

`ffb calibrate waivers SEASON --week N` grades free agents from those priors.
It defaults to the league selected by `FFB_SLEEPER_LEAGUE_ID`. With no setting,
pass `--league` with a full Sleeper key. Yahoo is not supported. This needs
that season’s snapshots and Sleeper scoring in the store.

## Local tracker

```sh
uv run ffb board export 2026

cd tracker
nvm use
npm ci
npx wrangler d1 migrations apply ffb-tracker --local
npm run publish:board
npm run dev
```

Put `TRACKER_API_KEY=<anything>` in gitignored `tracker/.dev.vars`. Local D1 and
KV are Miniflare state and are separate from production. Re-export the board and
rerun `npm run publish:board` after local data changes. To fill the local
`/command` page, point `FFB_TRACKER_URL` at the dev server and run the report
commands with `--publish`.

## Production resources and secrets

`tracker/wrangler.jsonc` is local-only and contains disposable binding IDs.
Keep the deployment copy next to it as the ignored `tracker/wrangler.private.json`
so relative paths still resolve. The private file must be plain JSON without comments. Preserve the existing Worker name, route,
KV `BOARD` ID, D1 `DB` ID and migrations directory, asset binding, and settings.
Keep `upload_source_maps` disabled: Wrangler’s local dry-run map can include
an absolute checkout path and is not a release artifact.
Provision `FFB_YAHOO_LEAGUE_KEY` as a Worker secret with the exact existing Yahoo
key so Wrangler does not print it as a deploy variable. Keep `TRACKER_API_KEY`
provisioned as a Worker secret too. Neither value belongs in deploy JSON. Add
`"secrets": {"required": ["TRACKER_API_KEY", "FFB_YAHOO_LEAGUE_KEY"]}` to the
private config. `make deploy-app` checks those secret names before migrations,
and Wrangler also requires them when deploying.

Set `FFB_WRANGLER_CONFIG` to the private file's absolute path for Make. For the
release workflow, set the protected `FFB_WRANGLER_CONFIG_JSON` GitHub secret to
that private JSON (without comments), alongside `CLOUDFLARE_API_TOKEN` and
`CLOUDFLARE_ACCOUNT_ID`. It is materialized only on the runner and is not
packaged as a public asset. The workflow registers the deployment route, zone,
and KV/D1 identifiers for masking before running Wrangler. Provision and verify those inputs before creating
a release; do not run the release workflow to test this configuration.

## Deploying

Use the root Makefile:

```sh
uv run ffb season sync 2026 --refresh  # only when fresh inputs are needed
make deploy-board SEASON=2026
make deploy-app
make deploy-all SEASON=2026
```

`deploy-board` is data-only. It exports the persisted default draftable pool,
refuses an empty board, requires at least `MIN_BOARD_PLAYERS` players (100 by
default), and publishes `exports/board.json` to production KV without deploying
code.

`deploy-app` runs tracker type checking and Vitest, applies pending remote D1
migrations, then builds and deploys the Worker and static assets. `deploy-all`
deploys the application first and then exports and publishes board data.

Publishing a GitHub Release runs `make deploy-app` against the release tag.
Release deployment never publishes board data; update the board separately from
an authenticated development machine.

## Validation matrix

| Change | Minimum relevant checks |
| --- | --- |
| Python parsing, scoring, identity, store, or CLI | Targeted pytest, full pytest, Ruff check and format check |
| Tracker domain, API, store, or client | Typecheck, Vitest, client build |
| Responsive tracker UI | Typecheck, Vitest, client build, Playwright viewport suite |
| Ingestion fixture, board export/contract, D1, KV, or Worker API | All relevant local checks plus `make test-backend-e2e` |
| In-season publish envelope, `/api/inseason`, or `/command` | Targeted pytest, tracker typecheck, Vitest, Playwright `command.spec.ts`, and `make test-backend-e2e` |
| Tracker dependency or lockfile | Run under `nvm use`; commit `tracker/package-lock.json` |
| Python dependency or lockfile | Update `uv.lock`; verify `uv sync --frozen` |

The backend end-to-end harness generates a real board from committed snapshots,
publishes it to isolated KV, applies D1 migrations, and exercises the Worker API
without live network or Cloudflare dependencies. It also runs the four report
commands with `--publish` against a local capture server and replays the
captured envelopes through the real `/api/inseason` routes. Set `FFB_E2E_KEEP_TMP=1` to
retain temporary state while diagnosing a failure.
