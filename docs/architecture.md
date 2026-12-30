# Architecture

`ffb` has two deployable parts joined by one file contract:

1. A Python data pipeline and CLI that owns ingestion, identity, scoring, and
   draft-board computation.
2. A TypeScript Cloudflare Worker that owns draft interaction and persistence.

The pipeline exports `board.json`; the tracker never imports or calls Python at
runtime.

## Python pipeline

### Write path

```text
ffb season sync
  → SeasonDataService
  → source fetch / SnapshotCache / pure parse
  → identity resolution
  → Store
  → DuckDB
```

`src/ffb/cli.py` renders commands and errors. `season_data.py` expands source
selectors, applies snapshot policy, attempts every requested source, and records
success or failure. `ingest.py` coordinates parsing, identity resolution, and
atomic slice replacement. Source modules contain only a thin fetch function and
a pure parser.

`store.py` is the only module that imports DuckDB. It owns all schema, writes,
queries, and transaction boundaries. The main stored domains are:

| Domain | Tables | Purpose |
| --- | --- | --- |
| Identity | `crosswalk`, `players` | Canonical and fallback player identities |
| Source data | `projections`, `adp`, `team_byes`, `schedule_games`, `injuries`, `headlines`, `headline_mentions` | Normalized raw values used at read time |
| Source health | `season_source_state` | Attempts, successes, counts, snapshots, and errors |
| League context | `league_settings`, `league_teams`, `league_rosters` | Validated fixture or live Yahoo league state |

The DuckDB file is a disposable cache. Raw snapshots are the replay boundary;
cross-version schema migration is deliberately unsupported.

### Read and compute path

```text
DuckDB projections ──→ scoring ──→ consensus ──┐
DuckDB ADP ────────────────────────────────────┤
DuckDB team byes ──────────────────────────────┤
DuckDB schedule games ─────────────────────────┤
DuckDB injuries ───────────────────────────────┤
DuckDB headlines ──────────────────────────────┤
stored/fallback league context ────────────────┘
                                                ↓
                                  player-pool selection
                                                ↓
                      VORP → tiers → ranks  |  ROS report  |  news digest
                                                ↓
                              terminal / Markdown / CSV / JSON
```

Projection stat lines are stored, but fantasy points are not. Season and weekly
slices share the projections table and are keyed by `scope` (`season` or
`week{N}`). `scoring.py` applies the active league rules when data is read.
`consensus.py` scores each requested source independently and averages per
player; rankings and the board keep requesting the season slice. `ffb lineup`
reads `scope=week{N}` consensus plus stored `selected_position` for
`is_user_team`, then left-joins matched Sleeper injury status only when `N` is
the stored current week. Out, doubtful, IR, PUP, and NFI players are shown but
never assigned as optimal starters, and their current-lineup contribution is
zeroed in totals. Questionable remains eligible and is labeled. A Sleeper
lineup for week N keeps only players on that week's matchup `players` list,
so an add, drop, or trade that has not taken effect yet is not recommended.
A swap into or out of a player whose schedule kickoff is already at or before
the run is not recommended either; Yahoo uses that same kickoff rule. Yahoo
rosters are the scraped week-N bundle and are not filtered through Sleeper
matchups. Missing, failed,
or stale injury source state is warned before the report. `ffb ros` is another
season-slice read: it joins consensus to schedule-derived byes and
regular-season games, ranks playoff-week opponent DEF consensus, and (when a
user roster is stored) groups that roster by bye. `ffb lineup` writes an
immutable sit/start snapshot under `snapshots/lineup/` on the first run for a
week and refuses to replace it, skips past weeks as post-hoc, and replaces or
backfills only with `--force`. Every snapshot it writes is also kept under
`snapshots/lineup/history/`, and every run for the current or a future week
writes a `predlog.py` prediction ledger under `snapshots/predlog/`: weekly
consensus and per-source points for every rostered player in the league, the
input to the retro feedback loop in
[specs/retro-feedback-loop.md](specs/retro-feedback-loop.md). For the current or
a future week it also writes `snapshots/calibration/` once, fit walk-forward on
earlier weeks pooled across leagues, and stores that run's calibrated mean and
sd on the ledger. `ffb lineup --model raw|calibrated` chooses the advice
points; omitting `--model` uses calibrated only when the pooled promotion gate
passes, and otherwise stays on raw consensus. A missing params file or empty
history falls back to raw and reproduces today's sit/start. New lineup
snapshots are schema v2 (`model`, per-row `sd` / `p_start`); `parse_lineup_snapshot`
upgrades v1 files in place. Published `/command` cards add those fields
additively, so already-stored v1 payloads still render. `ffb retro` still
prints a shadow section for the lineup calibrated means would have started.
`ffb calibrate backtest` refits each week from earlier weeks only, compares raw
and calibrated advice, and prints whether the promotion gate passes. The fit
uses the same pre-kickoff roster rows as `ffb retro history`. When
`snapshots/nflverse/player_stats_{year}.json` exists for a year before the
target season, the fit and the backtest also train on those prior facts.
Prior rows use `generated_at` `prior`, require that season's kickoff, and are
not scored as sit/start decisions. Both drop a
prediction at or after kickoff, a player with no known kickoff, an advice
week that is not paired to the scored ledger, and a mixed-run week, and the
report notes each skip. `ffb retro history`
joins those ledgers to league-scoped actuals at read time and reports
cross-week source-by-position accuracy, sit/start regret, and the hit rate of
Questionable starts. Local lineup, ledger, actuals, calibration, and free-agent
snapshots use league directories, even for the default Yahoo league. The CLI
[upgrades old flat Yahoo snapshots](operations.md#local-yahoo-snapshot-upgrade)
from their recorded identities, independently of default league selection. A weekly
projection refresh archives the pull it replaces under `snapshots/archive/`.
`ffb retro --fixture` likewise refuses to
replace differing locked actuals without `--force`; `ffb retro` joins that
advice to a closed `WeeklyActualsBundle` (fixture, `snapshots/actuals/`, a
Sleeper `/matchups` cache via `--from-matchups`, or a one-time pull from the
Worker's `GET /api/actuals?league=`) and never stores actuals in
DuckDB. A finished Sleeper matchup snapshot without any games ends before
locking actuals or publishing a recap. The retro report keeps two additive
metrics: **advice** (`recommended_total` / `delta`) is snapshotted sit/start vs who started, and
**hindsight** (`hindsight_total` / `hindsight_delta`) is the greedy actuals
optimum from the snapshotted roster vs the started players on that roster,
ranked on unrounded actual points rather than display tenths. `ffb digest` is a
read-time headline report: stored ESPN/RSS articles
plus Sleeper injury labels for the user roster and unrostered mentions.
Haiku/Sonnet add flags and weekly-brief prose when an Anthropic key is
present, with every named player in the prompt labelled by who rosters them; headlines never enter scoring, consensus, VORP, or sit/start math.
Each of these four report commands accepts `--publish`, which wraps the exact
dict it rendered in the closed envelope from `inseason.py` and POSTs it to the
tracker; the Worker stores and serves reports but never computes them.
`board.py` merges consensus,
ADP, and byes, selects the requested player pool, then derives VORP, tiers, and
ranks.

This ordering matters: the default draftable filter runs before all derived
values, so replacement baselines and ranks describe the board that the user
actually sees.

## Identity and eligibility

The nflverse `ff_playerids` dataset is the canonical spine. Normal player rows
use `mfl_id` as `player_key`; source ids resolve through the crosswalk. Team
defenses are absent from that dataset and use `def:<canonical-team>`.

Unresolved source rows remain stored under source-specific fallback keys and
are exposed through `season unmatched`. They are excluded from rankings and the
board until a later crosswalk refresh lets cached snapshots self-heal. A native
id that maps to more than one `player_key` stays unmatched the same way;
guessing either key makes identity look stale forever.

nflverse sometimes has the player and still leaves `sleeper_id` null. Parse
fills that id from the cached Sleeper player map when `rotowire_id`,
`espn_id`, `gsis_id`, and `sportradar_id` agree on one Sleeper player, the
normalized names match, and known fantasy positions agree (`PK` counts as
`K`). A disagreement stays unset. An external id shared by two Sleeper
records also stays unset, even when another id on the row is unique. An
existing `sleeper_id` is never replaced. Projection ingest re-resolves the
cached stat line onto that canonical key, so a Sleeper roster row and the
Sleeper and ESPN projections meet on one `player_key`.

FFC ADP is the exception to id resolution because `ff_playerids` has no FFC id.
It matches by normalized name and position, drops free-agent candidates while
disambiguating, then uses canonical team as a tiebreak. Ambiguity is retained as
unmatched rather than guessed.

Draftability is distinct from identity. Projection parsers preserve each
provider's activity/team evidence. A consensus row is draftable when any
contributing projection source is affirmative; that projection evidence is
authoritative over ADP. A matched ADP-only row requires a current canonical FFC
team. Unknown evidence is negative.

## League context

`league.py` validates the closed provider-neutral `LeagueBundle` v2 before any
write. Schema v2 renamed the roster identity fields `yahoo_player_id` /
`yahoo_player_key` to the provider-neutral `native_id` / `native_player_key`,
because Sleeper bundles carried Sleeper ids under Yahoo-shaped names.
`parse_bundle` and `parse_actuals` still accept a `schema_version: 1` payload
and upgrade it in place — bundles written before the cutover are at rest in
Worker KV and in `snapshots/` — and reject one that carries both spellings.
The Worker mirrors both shims. Remove them once no v1 payload remains.

`league_context.py` loads synchronized scoring, roster slots, and team count
independently, falling back component by component to the confirmed 10-team
Yahoo settings in `config.py` — but only for a Yahoo or Yahoo-shaped fixture
league, for which those values *are* that league's own settings. For any other
provider they are a different league's rules, so `load_league_context` uses the
league's own partial rules when it has usable ones and otherwise raises
`LeagueSettingsUnavailable`. It never scores one league with another's weights.
`scoring_provenance` names the league (`synced-`/`partial-`/`configured-` plus
the namespaced league key), and `unmodeled_scoring` lists provider stats the
league scores that no projection source emits.

DuckDB `league_settings` / `league_teams` / `league_rosters` are keyed by
`(season, league_key)`, where `league_key` is the namespaced `provider:id`
partition key from `config.namespaced_league_key` and `provider_league_key`
holds the bundle's own raw `league.league_key`. `replace_league_state` replaces
one league's state rather than the season's, and resolves roster ids through
that league's own crosswalk column, so Yahoo and Sleeper coexist in one season.
Reads take an optional `league_key`; without one they use the season's only
league or the stored league in `FFB_YAHOO_LEAGUE_KEY`. Ambiguous default reads
stop instead of changing leagues based on sync order.

`lineup`, `retro`, `ros` and `digest` expose that as `--league`, resolved once
by `cli._select_league` and threaded into `store.league_context` /
`league_teams` / `league_roster_rows` and `load_league_context`. There are no
provider-specific command bodies; a second provider is a second stored league,
not a second code path.

There is no live Yahoo adapter: Yahoo API access was not obtainable (#94
removed the unused adapter). Yahoo league state arrives as a browser-captured
LeagueBundle posted to the tracker and pulled with
`ffb league sync --from-tracker`, or as a fixture through `FixtureLeagueSource`; both exercise the provider boundary and
storage model without network access.

`sources/sleeper_league.py` is a thin provider adapter. It maps raw Sleeper responses into the same
provider-neutral `LeagueBundle` Yahoo produces, validated by `parse_bundle`
(`source: "sleeper"`), so the later multi-league cutover widens one contract
rather than two. `ffb league sync --league sleeper` fetches or replays
namespaced snapshots and stores the bundle through `replace_league_state`
under its own league key, beside Yahoo. With `--push`, a live current-week
sync also POSTs that bundle to `/api/league/bundle?league=sleeper:<id>`, which
the Worker stores under `league:bundle:{league}:current`; it never writes the
Yahoo slot or the legacy `league:bundle:current` key. `--offline` and `--week`
bundles are never pushed, so a replay or backfill cannot replace the current
one.

## Board contract

`board.json` version 1 is a self-contained envelope:

- `version`, `season`, `generated_at`, and scoring provenance;
- league `num_teams` and `roster_slots`;
- ordered players with identity, position/team/bye, points, source count, VORP,
  tier, board/position/ADP ranks, ADP range fields, and an optional canonical
  injury indicator carrying the source snapshot fetch time.

The optional injury field is additive within version 1: old exports and saved
mock boards without it remain valid. The board left-joins it by canonical
player key, so unmatched Sleeper records never receive an indicator.

The tracker validates the version and player shape. The Python package owns the
contract; any breaking envelope or player-field change requires a version bump
and a coordinated tracker update.

## Tracker boundary

The Worker streams the current board from KV key `board:current`. The last
valid `LeagueBundle` v2 is stored under a separate KV key,
`league:bundle:current`, so a producer can POST league state without writing
DuckDB. Authenticated `POST /api/actuals` is its sibling: it validates a closed
`WeeklyActualsBundle` v2 and stores it under
`actuals:v2:{season}:{league}:{week}` in the same KV namespace, never DuckDB.
Reads of a Yahoo league still accept an unpartitioned `actuals:v1:{season}:{week}`
blob when the new key is empty. `POST /api/inseason/{kind}` stores the CLI's
published in-season report envelopes under `inseason:v1:{season}:{kind}:{week}`
and `GET /api/inseason` composes the read-only `/command` dashboard from them.
D1 stores mutable draft state separately:

- `drafts`, `teams`, and `picks` hold the one live manual draft;
- `mock_boards`, `mock_drafts`, `mock_teams`, `mock_picks`, and
  `mock_checkpoints` hold isolated simulation state.

The client combines an immutable board with server-authoritative picks by
stable player identity. Republish updates recommendations and available board
data without rewriting pick history. See [tracker.md](tracker.md) for route,
state, and simulation details.

## Enforced boundaries

- `test_layering.py` keeps DuckDB access in `store.py` and compute modules free
  from I/O imports.
- Source and league replacement operations are atomic.
- The tracker pins `board.json` version 1 in code and fixtures.
- Live and mock draft stores are separate; mock routes do not read or mutate
  live draft tables.
- Python tests, tracker tests, and the cross-stack backend journey are all
  deterministic and network-free.
