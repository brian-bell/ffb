# Draft tracker

`tracker/` is a standalone TypeScript Cloudflare Worker and static client. It
consumes the Python pipeline's `board.json` v1 contract, serves a manual live
draft at `/`, and provides an isolated roster-aware simulation at `/mock`.

## Runtime model

The immutable board blob lives in KV under `board:current`; the Worker streams
it verbatim from authenticated `GET /api/board`. The last valid `LeagueBundle`
v2 lives under `league:bundle:{league}:current` and is accepted by
`POST /api/league/bundle`. That ingest path validates the closed Python
`parse_bundle` contract, never writes DuckDB, and never reads or mutates live
or mock draft tables. Draft state lives in D1. The static shell is public so
the user can enter a shared API key, but every data or mutation route requires
`Authorization: Bearer <TRACKER_API_KEY>`.

The browser saves the key in `localStorage` with an in-memory fallback. Board
version drift or malformed data produces an explicit recovery message instead
of attempting to render an unknown contract.

Player rows may carry an additive injury object with a canonical status and the
Sleeper snapshot's `fetched_at`. The shared live/mock renderer displays a short
text badge plus a full accessible label on every viewport. `UNKNOWN` is rendered
as neutral “Status”; old published and saved mock boards without the optional
object remain valid.

## League bundle ingest

`POST /api/league/bundle` is a producer sink for the closed `LeagueBundle` v2
JSON. Auth is the same bearer key as other `/api/*` data routes. A valid body
replaces KV `league:bundle:current` and returns counts only. Extra keys,
incomplete roster coverage, and other `parse_bundle` failures return 400
`invalid_bundle` and leave the previous value in place. A bundle whose
`synced_at` is older than the stored one returns 409 `stale_bundle`, and a
bundle whose season differs from the published board returns 409
`season_mismatch`; neither replaces the stored value. Bodies over 10 MiB
return 413 `payload_too_large` before validation. `GET /api/league/bundle`
returns the last accepted bundle so the CLI can fetch it later.

## Live draft

First use configures 2–20 ordered teams, exactly one user team, and 1–30 rounds.
The My team view lists only that user team’s saved picks, newest first, with
position filters and the same read-only snapshots as Drafted. It includes picks
missing from the current board and explains empty or unconfigured rosters.
The Worker derives snake order rather than persisting a pick schedule. Each pick
write includes the expected overall pick so a stale tab cannot silently advance
the draft.

| Method and route | Purpose |
| --- | --- |
| `GET /api/draft` | Read configured draft, picks, and next turn |
| `PUT /api/draft` | Configure the current draft before picks exist |
| `DELETE /api/draft` | Delete picks, teams, then draft configuration |
| `POST /api/picks` | Record one board player or validated manual snapshot |
| `DELETE /api/picks/latest` | Undo the displayed latest pick only |

Pick rows snapshot player name, position, and team as well as the board key, so
history remains legible after a board republish. The write API retains a
validated `manual_player` path for a Yahoo pick missing from the board; the
current UI intentionally uses board-row selection.

The live Available board evaluates Brian’s roster against the published board’s
actual dedicated starting slots plus `W/T` and `W/R/T` flex slots. An exact
weighted slot assignment measures each candidate’s increase to the best total
projected starting lineup. A player occupies at most one slot; bench contributes
no starting points. Dedicated starters and flex upgrades compete on their usable
point gain, so a first WR can precede a second TE while an exceptional TE or a
second TE that improves flex can still lead.

Before the user’s first pick, Available retains published board order, including
after opponent picks and replay rewinds. Raw season points do not override the
opening scarcity ranking. Once the user has a pick, rows are ordered by one
continuous opportunity-cost score in projected season points.
[starter-priority.md](starter-priority.md) documents the model, reason strings,
fallbacks, and a worked example; in brief:

- **Value now** is the lineup gain plus a depth share of the player’s remaining,
  non-starting points (`DEPTH_WEIGHT`, 0.25). A full starter counts all points.
  While no bench slot remains, depth is worth nothing.
- **Survival** is the chance the player is still available at the user’s own
  pick after the one they are about to make, from board ADP and `adp_stdev`
  (fallback spread `max(3, 10% of ADP)`). A player without ADP is treated as
  uncontested.
- **Score** is value now minus the expected best value now among available
  players at the same position, the candidate included, at that pick, each
  weighted by surviving while every better player is gone. A player sure to
  last scores about zero. At the last own pick the cost is zero.
- A pick that would leave more open starting slots than own picks remain sorts
  after every pick that keeps the roster completable.

Scores are rounded to 0.1 points. Rows explain their starter/flex gain or bench
depth value plus the survival phrase (“likely gone by your next pick”, “coin
flip to last”, or “should last to your next pick”), omitted at the last pick or
without value. These are season projections from a pre-draft ADP snapshot, not
weekly forecasts or a model of this league’s draft pace. Unprojected players
follow all scored rows: open starter fillers, then RB/WR/TE depth in positions
supported by the league, then other depth. If any own pick lacks a current
board projection, the entire roster falls back to open-slot matching and board
rank, with an explicit incomplete-projection message; no numeric gain is
invented. Missing and ambiguous identities retain their pick position for
occupancy. Unknown candidate projections are labeled on the row.

Original board ranks, VORP, and tiers remain visible as static scarcity context.
For equal scores (and within unscored groups), each same-position bye overlap
adds five board-rank places as a soft tiebreak. Unknown byes are neutral, and a
“Bye clash” badge explains overlaps. Bye penalties never erase a higher score.
Positional views preserve tier groups, applying lineup ordering within each
tier. Search relevance and newest-first history
remain unchanged. Only unique own picks count, and the Need summary and gains
recompute after picks and undo. Once starters are filled, the summary announces
depth building while scores continue to rank upgrades and depth.
Mock drafts retain their saved league shape and existing strategy.

## Mock draft

Starting a mock copies the published board into an immutable D1 snapshot. Team
count and rounds come from that snapshot's league shape. The user chooses a
draft slot, unsigned seed, and Calm, Realistic, or Wild opponent variance.

New simulations use the versioned `market-need-v1` strategy; existing
`seeded-market-v0` sessions remain resumable. Opponents combine market order,
open starter need, tier value, specialist timing, and seeded Gumbel variance.
Seed zero normalizes to a nonzero RNG state.

One user decision is one authoritative Worker transition: record the choice,
advance CPU turns until the next user decision or completion, and return the
full pick snapshot. The client rebuilds every view from that response and the
saved board rather than updating optimistically.

Mock lifecycle writes require both `mock_id` and the displayed monotonic
`expected_revision`:

| Route | Effect |
| --- | --- |
| `POST /api/mocks` | Start a new mock from the current board |
| `GET /api/mocks/current` | Load the current isolated session |
| `POST /api/mocks/current/picks` | Record the user's decision and CPU response |
| `POST /api/mocks/current/pause` | Pause the session |
| `POST /api/mocks/current/resume` | Resume the session |
| `DELETE /api/mocks/current/picks/latest` | Rewind the latest user decision and following CPU picks |
| `POST /api/mocks/current/reset` | Replay the seeded opening in the same session |
| `DELETE /api/mocks/current` | Discard only the mock session |

Before each user decision, the store checkpoints pick count and RNG state. Undo
removes the user's latest decision plus all CPU picks it caused and restores the
checkpoint. Restart keeps the mock id, board, strategy, variance, and user slot
while rebuilding the initial seeded prefix.

## Weekly actuals ingest

Sibling of any LeagueBundle ingest route. A producer `POST`s a closed
`WeeklyActualsBundle` v2 to `/api/actuals` with the same
`Authorization: Bearer <TRACKER_API_KEY>` gate. The Worker validates exact keys
and stores the payload in KV as `actuals:v2:{season}:{league}:{week}`, where
`league` is the percent-encoded namespaced key derived from the bundle
(`source` plus `league.league_key`). `fixture` and `yahoo` share the `yahoo:`
namespace. `source` may also be `sleeper`. A Sleeper playoff week may list
fewer than `num_teams / 2` pairings; bye teams appear in `players` and not in
`matchups`. Yahoo and fixture bundles still require every team to be paired.
An optional `?league=` on POST must
match that key; omitting it still stores under the bundle's own league, except
that a `yahoo` bundle outside the default league is refused (400) unless
`?league=` names it, so a stale game key cannot land where a plain GET never
reads.
`GET /api/actuals?season=&week=&league=` reads that slot. Omitting `league`
means the default league, Yahoo MCFFL (`yahoo:470.l.928421`).

Writes never touch the old unpartitioned key. Reads of any `yahoo:` league
fall back to `actuals:v1:{season}:{week}` when the v2 key is empty, so blobs
posted before the rekey (only fixture/yahoo sources were accepted then) still
grade Yahoo retro, whatever that season's game key. A Sleeper league does not
fall back, and must never be served Yahoo's blob. Live scores never belong in git.

The tracker does not import Python; `ffb retro` consumes a local snapshot,
`--fixture`, or `--from-matchups` (Sleeper only: the cached `/matchups`
snapshot, no network). When none of those exist, the CLI pulls
`GET /api/actuals` with the selected league, using `FFB_TRACKER_URL` and
`FFB_TRACKER_API_KEY`, validates the blob, and snapshots it under
`snapshots/actuals/` before the retro runs.

| Method and route | Purpose |
| --- | --- |
| `POST /api/actuals` | Validate and store one week's scoreboard + player actuals for the bundle's league |
| `GET /api/actuals?season=&week=&league=` | Read that league's stored actuals. Absent `league` is Yahoo MCFFL |

## Free-agent pool ingest

Yahoo exposes no free-agent API to the CLI, so the Grok bot reads the pool from
the live Yahoo UI and `POST`s a closed `FreeAgentsBundle` v1 to
`/api/free-agents` (same bearer gate). The bundle is identity only: `source`
(`yahoo` or `fixture`), `synced_at`, the actuals-shaped `league` object, and
`players` (`native_id`, `native_player_key`, `name`, nullable `nfl_team`,
`primary_position`, `eligible_positions`). Extra keys, an empty pool (a failed
scrape), and duplicate ids are refused (400 `invalid_free_agents`). The Worker
keeps the latest pool per season and league in KV as
`freeagents:v1:{season}:{league}`; league resolution matches actuals (a
non-default `yahoo` bundle must name its slot with `?league=`). A pool older
than the stored one is refused (409 `stale_free_agents`); an equal `synced_at`
is an idempotent replay. `GET /api/free-agents?season=&league=` reads it.

`ffb waivers S --league yahoo --from-tracker` pulls, validates, and snapshots the
pool under `snapshots/free_agents/`, resolves ids through the Yahoo crosswalk
column, and ranks only those players. The Worker never ranks anything.

| Method and route | Purpose |
| --- | --- |
| `POST /api/free-agents` | Validate and store the current free-agent pool for the bundle's league |
| `GET /api/free-agents?season=&league=` | Read that league's stored pool. Absent `league` is Yahoo MCFFL |

## In-season command center

`GET /command` is a read-only desktop dashboard for the five in-season CLI
reports. The Python CLI stays the only place a report is computed: `ffb lineup`,
`ffb digest`, `ffb retro`, `ffb ros`, and `ffb waivers` each accept `--publish`, which POSTs
the exact dict the command just rendered inside a closed, versioned envelope
(`src/ffb/inseason.py`). Lineup reports may add `model`, per-row `sd` / `p_start`,
and close-call `p_win`; the Worker treats those as optional so v1 cards already
in KV still parse. The Worker validates the envelope plus the minimal
report shape the page renders (`src/inseason.ts`), stores the body verbatim in
KV, and composes one dashboard view per week. No DuckDB, D1, scoring, or LLM
work happens in the Worker. The design record is
[specs/in-season-command-center.md](specs/in-season-command-center.md).

| Method and route | Purpose |
| --- | --- |
| `POST /api/inseason/{kind}` | Validate and store one envelope (`lineup`, `digest`, `retro`, `ros`, `waivers`) |
| `GET /api/inseason?season=&week=` | Compose the dashboard view for one week |
| `GET /api/leagues` | List the leagues a bundle is stored for, for the header picker |

Envelopes live under `inseason:v2:{season}:{league}:{kind}:{week}`. The POST route
reuses the league bundle vocabulary: 400 `invalid_report` for an envelope or
report shape failure or a kind that does not match the route, 409
`stale_report` when the stored document has a strictly newer `generated_at`
(an equal timestamp is an idempotent re-POST), 409 `season_mismatch` against
the published board, and 413 `payload_too_large` over the 10 MiB cap. The
`week` field is the report week for `lineup` and `digest`, the scored week for
`retro`, and the stored `current_week` at generation for `ros` and `waivers`.

The GET view resolves requested week `W` as lineup, digest, and waivers at `W`,
retro at `W-1` (absent for week 1), and the newest `ros` document with week
`≤ W`. It also carries `league_key` (the league the view answers for), `league` (`synced_at` and `current_week` from
`league:bundle:current`, or `null`), `actuals_available` for week `W-1`,
`weeks` with at least one lineup or digest document, and `server_now`. When
`week` is omitted the Worker uses the league's current week, then the newest
published week; when `season` is omitted it uses the league bundle's season,
then the board's.

Freshness is decided only by `cardFreshness(kind, view, now)` in
`src/inseason-view.ts`, a pure function of that view and the client clock.
States are `fresh`, `stale` (roster changed after the lineup was built, a
newer injury report in the digest, or aged past 5 days for lineup and news or
8 days for rest of season; waivers go stale like lineup), `degraded` (missing
projections, LLM skipped, missing actuals, or unmatched or unprojected rostered
players on the waiver card), `waiting` (no prior week or actuals not posted yet), and
`missing` (nothing published; the card shows the command to run). Retro never
ages out. The header strip shows the week, team, and the oldest source on
screen; clicking a published card opens a right-side panel with the full
report. Narrative, notes, and headlines are rendered with `textContent`, and a
headline becomes a link only when its URL is `https:`. The page reuses the
stored API key flow and the dark tokens; below 1100 px the grid collapses to
two columns and below 760 px to one.

## Roster safety and identity

`roster-fit.ts` uses exact capacity matching across dedicated positions,
`W/T`, `W/R/T`, and bench. Every accepted user or CPU position must preserve a
path for every team to complete its roster from the remaining league-wide
supply.

`player-identity.ts` centralizes canonical, fallback, manual, and DEF/DST
equivalence. Search, availability, suggestions, and writes share the same
identity rules. Bridging stays conservative: if the board itself has duplicate
canonical rows with one normalized `(position, name, team)` signature, fallback
or manual picks do not hide either canonical row by guesswork.

## Shared client behavior

Live and mock clients share board view state, player-pool construction, search,
availability, rendering, selection, progressive loading, and snake-clock
presentation.

- Available and Drafted modes are independent from position filters.
- Available positional views use tier dividers; Drafted shows the most recent pick first.
- Lists render in 50-row windows and re-render a larger prefix on “load more.”
  Tier survivor counts always describe the full remaining tier.
- Pick recording preserves the grown list limit so DOM fast paths and state do
  not diverge.
- Mock “Likely next” suggestions show up to three market-leading available
  players restricted to roster-completable positions. Suggestions are advisory;
  the Worker remains authoritative.

At widths of 1024px and above, `/mock` uses a two-pane workspace with an
independently scrolling board and bounded decision rail. Below that breakpoint,
the same state and controls use a single-column layout with a remembered Pick
tools disclosure. Viewport changes never mutate board state or send a request.
The detailed implemented specification remains in
[specs/mock-draft-responsive-desktop.md](specs/mock-draft-responsive-desktop.md).

The speaker button in both headers plays the ESPN draft chime on demand.
Repeated clicks restart the same clip; playback never starts automatically.
The bundled `public/audio/espn-draft-chime.mp3` comes from the
[NFL Draft Chime download](https://instantsbutton.com/sound/nfl-draft-chime)
(retrieved September 6, 2026). Playback failures show a retry message.

## Local validation

Use the exact versions pinned by `.nvmrc` and `package.json`:

```sh
cd tracker
nvm use
npm ci
npm run typecheck
npm test
npm run build:client
npm run test:browser
```

The Playwright suite covers phone, minimum desktop, standard desktop, and short
desktop viewports against committed fixtures, plus `/command` at standard and
minimum desktop widths with every freshness state. It does not read or mutate local
Wrangler KV or D1 state. Run `make test-backend-e2e` from the repository root
when Worker routes, APIs, D1 behavior, or the board boundary change.

## Recommendation backtest

`tracker/src/backtest.ts` scores draft rankers against a completed saved draft
without network, D1, or KV. A ranker is any `{ name, order(context) }` that
returns the available pool best-first given the board and the draft state at
the user's turn, with an optional `explain(context, player)` note for the
per-turn report. `backtestDraft(saved, board, rankers)` reports two things per
ranker:

- **Per-turn comparison.** At each recorded own pick, given the actual history
  to that point, what the ranker would have recommended, whether it agreed with
  the recorded pick, and the projected starting-lineup gain of each choice
  against the roster actually held then.
- **Followed replay.** The whole draft replayed with every own pick following
  the ranker while every opponent pick stays as recorded. A recorded opponent
  pick the ranker already took vanishes from that opponent rather than
  displacing the user. The result is the final projected starting lineup
  (`projectedLineup` over the board's roster slots; bench never scores).

Built-in rankers are `board` (published rank), `market` (ADP order, as mock
suggestions use), and `live` (the live Available ordering, sharing
`liveStarterPriority` and `lineupPriorityOrder` with the renderer; its per-turn
lines print the score, survival, and row reason). Output is deterministic for a
given board and draft. Run it locally against an exported board:

```sh
cd tracker
npm run backtest -- --board ../exports/board.json --draft ../drafts/mcffl-2026.json
npm run backtest -- --delta 0.1,0.25   # sweep DEPTH_WEIGHT as live@N rankers
npm run backtest -- --all-teams           # replay from every team's seat
npm run backtest -- --json    # machine-readable report
```

The saved league draft has no frozen projections, so results depend on the
board you pass; the September 6, 2026 export is the one the draft was made
with. The saved pick order is Brian's own record and may contain errors.
`--all-teams` reruns the same comparison with each team in turn as the user
(`asUserTeam`), keeping every other team's recorded picks, and prints followed
totals by draft slot. Results for the September 6 board are in
[starter-priority.md](starter-priority.md#validation). A replacement ranker
should not lower `live`'s followed total for Brian's seat or across every
seat by more than noise.

## Saved draft replay

Board settings offers **Replay MCFFL 2026 Draft**, using the completed 150-pick
archive bundled into the client at build time. Resetting the live draft only
deletes its live picks and teams; the bundled archive remains replayable. Replay
uses the normal live-board client, current `GET /api/board` data, and current
recommendation code. Only a prefix of the saved pick list is presented as draft
state. No replay action writes live or mock D1
state, and the shared write function refuses all writes while replay is active.

The replay controls step backward/forward, jump to just before the next own
pick, seek to any saved pick, and refresh the current board. The original teams
and picks remain fixed; a missing player retains its saved identity and position
for the existing incomplete-projection fallback. The board is not frozen into
the archive. Refresh and reload use the current published board.

Replay state is held in sessionStorage for this tab and survives reload when
storage is available. It falls back to memory if storage fails. Exiting replay
reloads the live draft without changing it. Saved replay sessions must contain
a valid ordered snake draft with unique players, contiguous picks, and one user team.
The saved JSON contains teams and picks, not credentials or a board snapshot.
The completed MCFFL 2026 draft is preserved in
[`drafts/mcffl-2026.json`](../drafts/mcffl-2026.json) for repeatable replay.
No file import or download is needed to replay it.


## League-keyed KV

Every KV key carries the league it belongs to, so two leagues coexist:

- `league:bundle:{league}:current`
- `inseason:v2:{season}:{league}:{kind}:{week}`

`{league}` is the percent-encoded namespaced key (`yahoo%3A470.l.928421`), which
matters because league keys contain a colon and KV keys are colon-delimited —
`inseason:v2:2026:yahoo:470.l.928421:lineup:3` would otherwise have two
readings. `src/league-keys.ts` owns the encoding and the default.

Routes take an optional `?league=`. Absent means the default league, which is
what the pre-rekey keys held, so existing callers keep reading their own data; a
blank value is rejected rather than defaulted. The dashboard's season,
default week and freshness come from the *selected* league's bundle, and the
`/command` client forwards the page's own `?league=`, so a non-default
league's published reports are reachable at `/command?league=<key>`.

`GET /api/leagues` is how the page learns those keys — a league key is a
provider id, so nothing on the client can derive one. It lists the
`league:bundle:` prefix, reads only the header fields out of each bundle
(never the rosters), and answers `{default_league, leagues[]}`; the default
league's v2 key wins over its v1 key, and a bundle that will not parse is
skipped so one bad value cannot make every other league unpickable.
`src/league-directory.ts` holds the pure ordering (default first, then by
name) and labelling (the provider is appended only to names that collide).

The `/command` header renders that list as a `<select>`, hidden when there is
nothing to choose — one league, or a directory that failed to load, which is
not fatal because the dashboard has already rendered. Choosing a league
rewrites `?league=` and reloads: season, week and `weeks` are all per-league,
so the old view is dropped and the request names no week, letting the API
answer with that league's own current week. The stale `week` goes out of the
URL with it. A `?league=` the directory does not list is still shown and kept
selected rather than silently swapped, so a bookmark survives.

Writes go only to the new keys. Reads fall back to the old single-league keys
(`league:bundle:current`, `inseason:v1:...`) when the new one is missing **and**
the requested league is the default — another league finding nothing has
nothing, and must never be served Yahoo's documents. Week listings union both
prefixes so the dashboard's week picker still shows pre-rekey weeks. Drop the
fallback once nothing is left under the v1 keys.

`actuals:v2:{season}:{league}:{week}` is the league-scoped actuals key. Reads of
a Yahoo league still accept `actuals:v1:{season}:{week}` when the v2 key
is empty. Drop that fallback once nothing is left under the v1 prefix.
