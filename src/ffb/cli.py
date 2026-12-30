"""``ffb`` command line — the display end of the spine."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import typer
from rich.console import Console
from rich.table import Table

from ffb import board as board_mod
from ffb import config, paths
from ffb import digest as digest_mod
from ffb import ros as ros_mod
from ffb import waivers as waivers_mod
from ffb.actuals import parse_actuals
from ffb.backtest import resolve_advice_model, walk_forward_backtest
from ffb.calibration import (
    annotate_players,
    apply_advice_points,
    calibration_params_key,
    decorate_advice_report,
    fit_calibration,
    parse_calibration_params,
)
from ffb.claude import (
    HAIKU_MODEL,
    SONNET_MODEL,
    HeadlineOwners,
    api_key_from_env,
    complete_claude,
    haiku_system_prompt,
    haiku_user_prompt,
    sonnet_system_prompt,
    sonnet_user_prompt,
)
from ffb.consensus import consensus_rows
from ffb.free_agents import (
    POOL_MAX_AGE,
    free_agents_snapshot_key,
    parse_free_agents,
    pool_age,
    resolve_free_agents,
)
from ffb.inseason import build_envelope, utc_now
from ffb.league import FixtureLeagueSource, parse_bundle
from ffb.league_context import LeagueSettingsUnavailable, load_league_context
from ffb.lineup import (
    attach_injuries,
    attach_kickoffs,
    attach_weekly_points,
    compare_lineup,
    injury_badge,
    projection_key,
)
from ffb.outcomes import (
    fact_table,
    history_report,
    paired_advice,
    roster_generated_at,
    select_scoring_facts,
)
from ffb.predlog import build_prediction_ledger, parse_prediction_ledger, prediction_ledger_key
from ffb.prior_data import PRIOR_SEASONS, load_prior_facts, seasons_with_stats, sync_priors
from ffb.priors import grade_free_agents
from ffb.retro import (
    LINEUP_MODELS,
    RAW_CONSENSUS_WARNING,
    actuals_snapshot_key,
    build_lineup_snapshot,
    league_snapshot_segment,
    lineup_history_key,
    lineup_snapshot_key,
    parse_lineup_snapshot,
    retro_report,
    shadow_report,
    snapshot_now,
)
from ffb.season_data import SeasonDataService
from ffb.snapshot import SnapshotCache, SnapshotPolicy
from ffb.sources import espn, schedule, sleeper, sleeper_league
from ffb.sources.sleeper_league import SleeperLeagueError
from ffb.sources.tracker import (
    TrackerConfig,
    TrackerConfigError,
    TrackerPublishError,
    fetch_actuals,
    fetch_free_agents,
    fetch_league_bundle,
    publish_actuals,
    publish_inseason,
    publish_league_bundle,
)
from ffb.store import LeagueSelectionUnavailable, SchemaMismatchError, Store
from ffb.yahoo_snapshot_migration import migrate_flat_yahoo_snapshots

app = typer.Typer(help="Fantasy football pipeline (walking skeleton).", no_args_is_help=True)
league_app = typer.Typer(help="Sync and inspect stored league state.", no_args_is_help=True)
season_app = typer.Typer(help="Synchronize and inspect season datasets.", no_args_is_help=True)
board_app = typer.Typer(help="Show or export the persisted draft board.", no_args_is_help=True)
app.add_typer(league_app, name="league")
app.add_typer(season_app, name="season")
app.add_typer(board_app, name="board")


class _RetroGroup(typer.core.TyperGroup):
    """``ffb retro SEASON`` stays the weekly grade; ``history`` is the new subcommand."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        if not args or args[0] != "history":
            args = ["run", *args]
        return super().parse_args(ctx, args)


retro_app = typer.Typer(
    cls=_RetroGroup,
    help="Compare a snapshotted sit/start run to ingested weekly actuals. "
    "Cross-week feedback: ffb retro history SEASON.",
    add_completion=False,
)
app.add_typer(retro_app, name="retro")
calibrate_app = typer.Typer(
    help="Walk-forward sit/start calibration. "
    "ffb calibrate backtest SEASON compares raw and calibrated advice. "
    "ffb calibrate priors backfills 2024–2025 training rows.",
    no_args_is_help=True,
)
app.add_typer(calibrate_app, name="calibrate")
console = Console()

# Per-source columns shown by --show-sources, in display order.
_SOURCE_COLUMNS = ("sleeper", "espn")


@app.callback()
def main() -> None:
    """Keep subcommand names (e.g. ``ffb rankings``) even with one command."""


def _open_store() -> Store:
    """Open the persisted store, reporting a stale schema as a directed error."""
    store = Store(paths.db_path())
    try:
        store.init_schema()
    except SchemaMismatchError as exc:
        store.close()
        console.print(f"[red]Stored database is out of date:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    return store


@league_app.command("sync")
def league_sync(  # noqa: B008
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    fixture: Path | None = typer.Option(  # noqa: B008
        None, "--fixture", help="Offline LeagueBundle JSON fixture."
    ),
    from_tracker: bool = typer.Option(
        False,
        "--from-tracker",
        help="Pull the Worker's last accepted LeagueBundle (GET /api/league/bundle).",
    ),
    league: str | None = typer.Option(
        None,
        "--league",
        help="Provider to sync: live Sleeper by default, or Yahoo with --from-tracker. "
        "An explicit Sleeper tracker import uses the configured Sleeper key.",
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Sleeper only: replay snapshots; never hit the network."
    ),
    week: int | None = typer.Option(
        None,
        "--week",
        help="Sleeper only: backfill a past week's starters from /matchups.",
    ),
    push: bool = typer.Option(
        False,
        "--push",
        help="Live Sleeper only: POST the imported bundle to the tracker "
        "(POST /api/league/bundle).",
    ),
) -> None:
    """Validate and atomically import live, tracker, or fixture-backed league state."""
    if from_tracker and fixture is not None:
        raise typer.BadParameter("--from-tracker cannot be combined with --fixture")
    provider = (league or ("yahoo" if from_tracker else "sleeper")).strip().lower()
    if provider not in {"yahoo", "sleeper"}:
        raise typer.BadParameter("--league must be yahoo or sleeper")
    if offline and provider != "sleeper":
        raise typer.BadParameter("--offline applies only to --league sleeper")
    if week is not None:
        if week < 1:
            raise typer.BadParameter("week must be a positive integer")
        if provider != "sleeper" or fixture is not None or from_tracker:
            raise typer.BadParameter(
                "--week backfills a past week from Sleeper's /matchups; it applies "
                "only to a live --league sleeper sync"
            )
    sleeper_live = provider == "sleeper" and fixture is None and not from_tracker
    tracker_cfg: TrackerConfig | None = None
    if push:
        if not sleeper_live or offline or week is not None:
            raise typer.BadParameter(
                "--push posts the bundle a live current-week sync just pulled; it applies "
                "only to --league sleeper without --fixture, --from-tracker, --offline, or --week"
            )
        # Fail before the live pull, not after a local import it cannot publish.
        try:
            tracker_cfg = TrackerConfig.from_env()
        except TrackerConfigError as exc:
            console.print(f"[red]Bundle push unavailable:[/red] {exc}")
            raise typer.Exit(code=2) from exc
    if provider == "yahoo" and fixture is None and not from_tracker:
        console.print(
            "[yellow]No live Yahoo sync; nothing synced. Use --from-tracker "
            "(browser-captured bundle), --fixture, or --league sleeper.[/yellow]"
        )
        return
    if fixture is not None:
        source: object = FixtureLeagueSource(fixture)
    elif from_tracker:
        try:
            source = _TrackerLeagueSource(TrackerConfig.from_env(), provider)
        except TrackerConfigError as exc:
            console.print(f"[red]Tracker league sync unavailable:[/red] {exc}")
            raise typer.Exit(code=2) from exc
    elif sleeper_live:
        try:
            source = sleeper_league.league_source_from_env(SnapshotCache(paths.snapshot_dir()))
        except SleeperLeagueError as exc:
            console.print(f"[red]Sleeper league sync unavailable:[/red] {exc}")
            raise typer.Exit(code=2) from exc
    label = "fixture/mock" if fixture is not None else "tracker" if from_tracker else "live Sleeper"
    try:
        # SleeperLeagueSource replays snapshots rather than caching them, so it
        # takes --offline where the fixture and tracker sources take --refresh.
        bundle = (
            source.fetch(season, offline=offline, week=week)
            if sleeper_live
            else source.fetch(season, refresh=False)
        )
    except SleeperLeagueError as exc:
        console.print(f"[red]Sleeper league unavailable:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except FileNotFoundError as exc:
        console.print(f"[red]Sleeper snapshots missing:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        noun = "fixture" if fixture is not None else "state"
        console.print(f"[red]League {noun} rejected:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        if from_tracker:
            # Never echo the exception body: the request carried the bearer key.
            console.print(f"[red]Tracker fetch failed:[/red] {type(exc).__name__}")
        else:
            console.print(f"[red]Sleeper fetch failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    if bundle is None:
        console.print(f"No Sleeper matchup rosters for week {week}; nothing to backfill.")
        return
    store = _open_store()
    try:
        result = store.replace_league_state(bundle)
    except ValueError as exc:
        store.close()
        console.print(f"[red]League state rejected:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    store.close()
    scope = "" if week is None else f" for week {week}"
    console.print(
        f"[green]Synced {label} league state{scope}:[/green] {result['teams']} team(s), "
        f"{result['players']} roster player(s), {result['matched']} matched, "
        f"{result['unmatched']} unmatched."
    )
    if week is not None:
        console.print(
            f"[dim]Backfilled week {week} starters from /matchups; the league's "
            f"current week is unchanged.[/dim]"
        )
    if tracker_cfg is not None:
        _push_league_bundle(tracker_cfg, bundle)


def _push_league_bundle(cfg: TrackerConfig, bundle) -> None:
    """POST the bundle just imported to its league's tracker slot; failures exit 1.

    A 409 ``stale_bundle`` means the Worker already holds a newer bundle for
    this league, so there is nothing to publish; that is reported, not failed.
    """
    league_key = config.namespaced_league_key(bundle.data["source"], bundle.league["league_key"])
    try:
        with _tracker_client() as client:
            summary = publish_league_bundle(client, cfg, bundle.data, league_key)
    except TrackerPublishError as exc:
        console.print(
            f"[red]Tracker rejected the {league_key} bundle:[/red] {exc.error} — {exc.message}. "
            "Local league state was already imported."
        )
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        # Never echo the exception body: the request carried the bearer key.
        console.print(f"[red]Tracker bundle push failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    if isinstance(summary, dict) and summary.get("error") == "stale_bundle":
        console.print(
            f"[yellow]Not published: the tracker already holds a newer {league_key} "
            f"bundle.[/yellow] {summary.get('message', '')}"
        )
        return
    synced_at = summary.get("synced_at") if isinstance(summary, dict) else None
    console.print(
        f"[green]Published league bundle {league_key} week {bundle.league['current_week']} "
        f"to the tracker[/green] (synced_at {synced_at or bundle.data['synced_at']})."
    )


@league_app.command("show")
def league_show(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    rosters: bool = typer.Option(False, "--rosters", help="Expand current-week roster players."),
) -> None:
    """Display persisted league source state without network access."""
    store = _open_store()
    key = _select_league(store, season, None, accepts_league=False)
    context = store.league_context(season, key)
    heading = "Live Yahoo settings" if context["source"] == "yahoo" else "Mock fixture settings"
    console.print(
        f"[yellow]{heading}[/yellow] — {context['name']} "
        f"({context['source']} synced {context['synced_at']})"
    )
    console.print(f"Week {context['current_week']} · {context['num_teams']} team(s)")
    console.print(
        "Scoring rules: "
        + ", ".join(f"{r['provider_name']} ({r['points']})" for r in context["scoring_rules"])
    )
    if context["unmapped_scoring_rules"]:
        console.print(
            "Unmapped scoring rules: "
            + ", ".join(
                f"{r['provider_name']} ({r['points']})" for r in context["unmapped_scoring_rules"]
            )
        )
    console.print(
        "Roster slots: "
        + ", ".join(f"{r['position']} × {r['count']}" for r in context["roster_slots"])
    )
    teams = store.league_teams(season, key)
    roster_rows = store.league_roster_rows(season, league_key=key)
    for team in teams:
        count = sum(r["team_key"] == team["team_key"] for r in roster_rows)
        managers = ", ".join(team["managers"]) or "no manager listed"
        console.print(f"{team['name']} ({managers}) — {count} roster player(s)")
    if rosters:
        for row in roster_rows:
            console.print(f"{row['team_key']}: {row['full_name']} ({row['primary_position']})")
    store.close()


def _service(store: Store) -> SeasonDataService:
    return SeasonDataService(store, SnapshotCache(paths.snapshot_dir()))


@contextmanager
def _verbose_sync_logging(enabled: bool) -> Iterator[None]:
    """Temporarily show INFO progress from the ffb package for one sync."""
    if not enabled:
        yield
        return

    logger = logging.getLogger("ffb")
    previous_level = logger.level
    previous_propagate = logger.propagate
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


@season_app.command("sync")
def season_sync(  # noqa: B008
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Data season."),
    source: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--source",
        help="all, projections, adp, sleeper, espn, ffc, schedule, injuries, or news; "
        "repeatable. Default syncs every source including news.",
    ),
    missing_only: bool = typer.Option(
        False, "--missing-only", help="Fetch only missing snapshots."
    ),
    refresh: bool = typer.Option(False, "--refresh", help="Fetch every selected snapshot."),
    offline: bool = typer.Option(False, "--offline", help="Prohibit network access."),
    rebuild: bool = typer.Option(False, "--rebuild", help="Reprocess cached data."),
    verbose: bool = typer.Option(
        False, "-v", "--verbose", help="Log API calls and processing steps."
    ),
    week: int | None = typer.Option(
        None,
        "--week",
        help="Also ingest weekly Sleeper/ESPN projections for this week.",
    ),
) -> None:
    """Synchronize selected season datasets and record each outcome."""
    selected_policies = sum((missing_only, refresh, offline))
    if selected_policies > 1:
        raise typer.BadParameter("choose only one of --missing-only, --refresh, or --offline")
    if offline and refresh:
        raise typer.BadParameter("--offline and --refresh cannot be combined")
    if week is not None and week < 1:
        raise typer.BadParameter("week must be a positive integer")
    policy = (
        SnapshotPolicy.REFRESH
        if refresh
        else SnapshotPolicy.OFFLINE
        if offline
        else SnapshotPolicy.MISSING_ONLY
    )
    store = _open_store()
    try:
        with _verbose_sync_logging(verbose):
            results = _service(store).sync(
                season, selectors=source, policy=policy, rebuild=rebuild, week=week
            )
    except ValueError as exc:
        store.close()
        raise typer.BadParameter(str(exc)) from exc
    store.close()
    failed = False
    for result in results:
        if result.state == "ready":
            console.print(
                f"[green]ready[/green] {result.source}: {result.rows} row(s), "
                f"{result.matched} matched"
            )
        else:
            failed = True
            console.print(f"[red]failed[/red] {result.source}: {result.error}")
    if failed:
        raise typer.Exit(code=1)


@season_app.command("status")
def season_status(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Data season."),
    as_json: bool = typer.Option(False, "--json", help="Emit versioned JSON."),
) -> None:
    """Report persisted source and league state without network access."""
    store = _open_store()
    status = _service(store).status(season)
    store.close()
    if as_json:
        console.print_json(data=status)
        return
    completeness = (
        "[green]complete[/green]" if status["complete"] else "[yellow]incomplete[/yellow]"
    )
    console.print(f"{season} season data: {completeness}")
    table = Table()
    table.add_column("Source")
    table.add_column("Kind")
    table.add_column("State")
    table.add_column("Rows", justify="right")
    table.add_column("Matched", justify="right")
    table.add_column("Last success")
    table.add_column("Snapshot")
    for source_status in status["sources"]:
        table.add_row(
            source_status["name"],
            source_status["kind"],
            source_status["state"],
            str(source_status["row_count"]),
            str(source_status["match_count"]),
            source_status["last_success_at"] or "—",
            source_status["snapshot"]["key"] if source_status["snapshot"] else "—",
        )
    console.print(table)
    for source_status in status["sources"]:
        if source_status["error"]:
            console.print(f"[red]{source_status['name']}:[/red] {source_status['error']}")
    state = status["league"]["state"]
    if state == "ambiguous":
        console.print("League: several stored. Set FFB_YAHOO_LEAGUE_KEY to select a default.")
    else:
        console.print(f"League: {state}")


@season_app.command("unmatched")
def season_unmatched(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Data season."),
    source: str | None = typer.Option(
        None, "--source", help="Filter to sleeper, espn, ffc, injuries, or news."
    ),
) -> None:
    """List current rows that did not resolve to canonical identities."""
    store = _open_store()
    try:
        rows = _service(store).unmatched(season, source)
    except ValueError as exc:
        store.close()
        raise typer.BadParameter(str(exc)) from exc
    store.close()
    if not rows:
        scope = f" for {source}" if source else ""
        console.print(f"No unmatched rows for {season}{scope}.")
        return
    table = Table()
    table.add_column("Source")
    table.add_column("Native ID")
    table.add_column("Player Key")
    table.add_column("Name")
    table.add_column("Pos")
    table.add_column("Team")
    for row in rows:
        table.add_row(
            row["source"],
            row["native_id"],
            row["player_key"],
            row["full_name"],
            row["position"] or "—",
            row["team"] or "—",
        )
    console.print(table)


#: --league accepts a provider name ("yahoo", "sleeper") or a full namespaced
#: league key ("sleeper:1000000000000000042"), so one selector serves every
#: in-season command and no command grows a provider-specific body.
LEAGUE_OPTION_HELP = (
    "Which stored league to read: a provider name (yahoo, sleeper) or a full "
    "league key. Defaults to the season's only league, else the one in FFB_YAHOO_LEAGUE_KEY."
)


def _no_league_state(season: int) -> None:
    console.print(
        f"[yellow]No league state for {season}. Run: ffb league sync "
        f"{season} --fixture PATH[/yellow]"
    )


def _select_league(
    store: Store,
    season: int,
    league: str | None,
    *,
    required: bool = True,
    accepts_league: bool = True,
) -> str | None:
    """Resolve the report's stored league independently of snapshot layout.

    With required=False, a report that needs no roster can run before any league
    is synced. An explicit --league must still match rather than falling back.
    """
    keys = store.league_keys(season)
    if not keys:
        if not required and league is None:
            return None
        store.close()
        _no_league_state(season)
        raise typer.Exit(code=1)
    if league is None:
        try:
            selected = store.resolve_league_key(season)
        except LeagueSelectionUnavailable as exc:
            store.close()
            message = str(exc)
            if accepts_league:
                message = message.replace("Stored:", "Or pass a full key with --league. Stored:", 1)
            console.print(f"[red]{message}[/red]")
            raise typer.Exit(code=1) from exc
    else:
        want = league.strip().lower()
        configured = {
            "yahoo": (config.configured_yahoo_key(), "FFB_YAHOO_LEAGUE_KEY"),
            "sleeper": (config.configured_sleeper_key(), "FFB_SLEEPER_LEAGUE_ID"),
        }
        configured_key, setting = configured.get(want, (None, None))
        if want in keys:
            selected = want
        elif configured_key is not None and configured_key not in keys:
            store.close()
            console.print(
                f"[red]The league in {setting} is not stored for {season}.[/red] "
                f"Pass a full key with --league. Stored: {', '.join(keys)}."
            )
            raise typer.Exit(code=1)
        elif configured_key is not None:
            selected = configured_key
        else:
            matches = [key for key in keys if key.split(":", 1)[0] == want]
            if len(matches) != 1:
                store.close()
                if not matches:
                    console.print(
                        f"[red]No {want!r} league stored for {season}.[/red] "
                        f"Stored: {', '.join(keys)}."
                    )
                else:
                    console.print(
                        f"[red]Several {want!r} leagues stored for {season}; name one.[/red] "
                        f"Stored: {', '.join(matches)}."
                    )
                raise typer.Exit(code=1)
            selected = matches[0]
    return selected


def _league_snapshot_cache() -> SnapshotCache:
    root = paths.snapshot_dir()
    for note in migrate_flat_yahoo_snapshots(root):
        console.print(f"[yellow]Yahoo snapshot migration left files untouched: {note}.[/yellow]")
    return SnapshotCache(root)


@app.command()
def lineup(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    week: int | None = typer.Option(
        None, "--week", help="Weekly projection slice. Defaults to stored current week."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Replace an existing sit/start snapshot, or write one for a past week.",
    ),
    publish: bool = typer.Option(
        False, "--publish", help="POST the rendered report to the tracker command center."
    ),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
    model: str | None = typer.Option(
        None,
        "--model",
        help="raw or calibrated. Omit to use calibrated only when the promotion gate passes.",
    ),
) -> None:
    """Compare the user team's stored lineup to optimal weekly starters."""
    if week is not None and week < 1:
        raise typer.BadParameter("week must be a positive integer")
    if model is not None and model not in LINEUP_MODELS:
        raise typer.BadParameter("model must be raw or calibrated")
    store = _open_store()
    league_key = _select_league(store, season, league)
    context = store.league_context(season, league_key)
    if context is None:
        store.close()
        _no_league_state(season)
        raise typer.Exit(code=1)
    chosen_week = context["current_week"] if week is None else week
    teams = store.league_teams(season, league_key)
    user_teams = [team for team in teams if team["is_user_team"]]
    if len(user_teams) != 1:
        store.close()
        console.print(
            "[red]Sit/start needs exactly one team marked is_user_team in league state.[/red]"
        )
        raise typer.Exit(code=1)
    user = user_teams[0]
    store.refresh_league_roster_identities(season, chosen_week, league_key)
    league_roster_rows = store.league_roster_rows(season, week=chosen_week, league_key=league_key)
    if league_key.startswith("sleeper:"):
        league_roster_rows = _sleeper_lineup_rows(
            store, league_roster_rows, league_key, chosen_week
        )
    roster_rows = [row for row in league_roster_rows if row["team_key"] == user["team_key"]]
    scope = config.projection_scope(chosen_week)
    active_sources = [
        source for source in _SOURCE_COLUMNS if store.has_season(season, source, scope)
    ]
    if not active_sources:
        store.close()
        console.print(
            f"[red]No weekly projection sources for {season} week {chosen_week}. "
            f"Run: ffb season sync {season} --week {chosen_week}[/red]"
        )
        raise typer.Exit(code=1)
    league_ctx = load_league_context(store, season, league_key)
    consensus = consensus_rows(
        store,
        season=season,
        week=chosen_week,
        sources=active_sources,
        cfg=league_ctx.scoring,
    )
    status = _service(store).status(season, league_key)
    current_week = context["current_week"]
    apply_injuries = chosen_week == current_week
    injuries = store.injury_rows(season) if apply_injuries else []
    store.close()
    _warn_source_states(status, include_adp=False, wanted={"injuries"})
    if not apply_injuries:
        console.print(
            f"[yellow]Injury flags omitted for week {chosen_week}; "
            f"Sleeper status is current-week only (week {current_week}).[/yellow]"
        )
    if not roster_rows:
        console.print(
            f"[yellow]No roster players for {user['name']} in week {chosen_week}.[/yellow]"
        )
        raise typer.Exit(code=1)
    unmatched = [row for row in roster_rows if not row["matched"]]
    if unmatched:
        # An unmatched id draws no projection, so it scores zero and is advised
        # to sit. Say so rather than letting it look like a real recommendation.
        console.print(
            f"[yellow]{len(unmatched)} roster player(s) did not match the crosswalk and "
            f"score zero: {', '.join(row['full_name'] for row in unmatched)}. "
            f"Run: ffb season sync {season}[/yellow]"
        )
    league_players = attach_injuries(attach_weekly_points(league_roster_rows, consensus), injuries)
    cache = _league_snapshot_cache()
    generated_at = snapshot_now()
    advice_key = lineup_snapshot_key(season, chosen_week, league_key)
    exists = cache.has(advice_key)
    post_hoc = chosen_week < current_week
    params_key = calibration_params_key(season, chosen_week, league_key)
    if post_hoc:
        params, warning = _read_existing_calibration(cache, params_key)
    else:
        params, warning = _load_or_fit_calibration(
            cache, season=season, week=chosen_week, league_key=league_key, params_key=params_key
        )
    if warning:
        console.print(f"[yellow]{warning}[/yellow]")
    annotated = annotate_players(league_players, params)
    gate_passed = False
    if model is None and params is not None:
        gate_passed = _promotion_gate_passed(season)
    chosen_model, model_warning = resolve_advice_model(
        model, params=params, gate_passed=gate_passed
    )
    if model_warning and model_warning != warning:
        console.print(f"[yellow]{model_warning}[/yellow]")
    players = apply_advice_points(
        [row for row in annotated if row["team_key"] == user["team_key"]], chosen_model
    )
    players = attach_kickoffs(players, _schedule_kickoffs(cache, season), chosen_week)
    # Kickoff locks model a live decision. A past week is reconstructed advice,
    # and against today's clock every game in it has already kicked off.
    lock_as_of = None if post_hoc else generated_at
    report = decorate_advice_report(
        compare_lineup(players, league_ctx.roster_slots, as_of=lock_as_of),
        players,
        chosen_model,
        as_of=lock_as_of,
    )
    if exists and not force:
        console.print(
            f"[dim]Sit/start snapshot already exists for week {chosen_week}; left unchanged. "
            f"Re-run with --force to replace it.[/dim]"
        )
    elif post_hoc and not force:
        console.print(
            f"[yellow]Week {chosen_week} is already past (current week {current_week}); "
            f"post-hoc advice is not snapshotted. Re-run with --force to write it anyway.[/yellow]"
        )
    else:
        if exists:
            console.print(f"[yellow]Replaced the week {chosen_week} sit/start snapshot.[/yellow]")
        if len(active_sources) < len(_SOURCE_COLUMNS):
            console.print(
                f"[yellow]Snapshot uses {len(active_sources)} projection source(s): "
                f"{', '.join(active_sources)}.[/yellow]"
            )
        advice = build_lineup_snapshot(
            season=season,
            week=chosen_week,
            generated_at=generated_at,
            team_key=user["team_key"],
            team_name=user["name"],
            roster_slots=league_ctx.roster_slots,
            players=players,
            report=report,
            model=chosen_model,
        )
        cache.put_json(advice_key, advice, mode=0o600)
        cache.put_json(
            lineup_history_key(season, chosen_week, generated_at, league_key),
            advice,
            mode=0o600,
        )
    if not post_hoc:
        # Every pre-game run is kept, even when the advice snapshot is left
        # unchanged, so retro history can see what the model believed and when.
        cache.put_json(
            prediction_ledger_key(season, chosen_week, generated_at, league_key),
            build_prediction_ledger(
                season=season,
                week=chosen_week,
                league_key=league_key,
                user_team_key=user["team_key"],
                generated_at=generated_at,
                scoring_weights=league_ctx.scoring.weights,
                projection_sources=_projection_snapshot_metadata(
                    cache, season, chosen_week, active_sources
                ),
                players=annotated,
                calibration=(
                    None
                    if params is None
                    else {"params_key": params_key, "sha256": params["sha256"]}
                ),
            ),
            mode=0o600,
        )
    _render_lineup(report, week=chosen_week, team_name=user["name"])
    _report_scoring_provenance(league_ctx)
    if publish:
        snapshot_generated_at = (
            cache.read_json(advice_key)["generated_at"] if cache.has(advice_key) else None
        )
        _publish_report(
            build_envelope(
                "lineup",
                season=season,
                week=chosen_week,
                generated_at=utc_now(),
                team_name=user["name"],
                context={
                    "league_synced_at": context["synced_at"],
                    "projection_sources": list(active_sources),
                    "snapshot_generated_at": snapshot_generated_at,
                },
                report=report,
            ),
            league_key=league_key,
        )


def _read_existing_calibration(
    cache: SnapshotCache, params_key: str
) -> tuple[dict | None, str | None]:
    """Read a params file already written for this week. Never fit or replace."""
    if not cache.has(params_key):
        return None, None
    try:
        return parse_calibration_params(cache.read_json(params_key)), None
    except (OSError, json.JSONDecodeError, ValueError):
        return None, RAW_CONSENSUS_WARNING


def _promotion_gate_passed(season: int) -> bool:
    """Re-run the pooled walk-forward gate. Thin history stays on raw."""
    return bool(_calibrate_backtest_report(season, None)["gate"]["passed"])


def _load_or_fit_calibration(
    cache: SnapshotCache,
    *,
    season: int,
    week: int,
    league_key: str,
    params_key: str,
) -> tuple[dict | None, str | None]:
    """Return this week's params, writing them once. A miss or bad file is raw.

    An existing file is never replaced, so a later refit cannot rewrite the
    model a ledger already recorded. Fit uses the same pre-kickoff roster rows
    the backtest fits, from weeks before ``week``.
    """
    if cache.has(params_key):
        try:
            return parse_calibration_params(cache.read_json(params_key)), None
        except (OSError, json.JSONDecodeError, ValueError):
            return None, RAW_CONSENSUS_WARNING
    try:
        params = fit_calibration(
            _calibration_training_facts(cache, season, week),
            season=season,
            week=week,
            league_key=league_key,
        )
        cache.put_json(params_key, params, mode=0o600)
    except (OSError, ValueError):
        return None, RAW_CONSENSUS_WARNING
    return params, None


def _calibration_training_facts(cache: SnapshotCache, season: int, week: int) -> list[dict]:
    """Pre-kickoff roster rows for every stored league, from weeks before ``week``.

    The same :func:`select_scoring_facts` call the backtest fits on, so the
    promotion gate checks the model ``ffb lineup`` writes.
    """
    facts: list[dict] = []
    grouped: dict[tuple[str, int], list[dict]] = {}
    for ledger in _read_ledgers(cache, season, None):
        if ledger["week"] >= week:
            continue
        grouped.setdefault((ledger["league_key"], ledger["week"]), []).append(ledger)
    for (league_key, fact_week), runs in grouped.items():
        bundle = _read_optional_actuals(cache, season, fact_week, league_key)
        if bundle is None:
            continue
        for ledger in runs:
            try:
                table = fact_table(ledger, bundle, None)
            except ValueError as exc:
                console.print(
                    f"[yellow]Skipping week {fact_week} {league_key} for calibration:[/yellow] "
                    f"{exc}"
                )
                continue
            facts.extend(table["facts"])
    prior_facts, prior_kickoffs, notes = _load_prior_inputs(cache, season)
    for note in notes:
        console.print(f"[yellow]{note}[/yellow]")
    grouped: dict[int, list[dict]] = {}
    for fact in facts:
        grouped.setdefault(int(fact["season"]), []).append(fact)
    for fact in prior_facts:
        grouped.setdefault(int(fact["season"]), []).append(fact)
    target_kickoffs = _schedule_kickoffs(cache, season)
    selected: list[dict] = []
    for year, rows in grouped.items():
        kickoffs = prior_kickoffs.get(year)
        if kickoffs is None:
            kickoffs = target_kickoffs if year == season else {}
        selected.extend(select_scoring_facts(rows, kickoffs))
    return selected


def _load_prior_inputs(
    cache: SnapshotCache, season: int
) -> tuple[list[dict], dict[int, dict[tuple[int, str], str]], list[str]]:
    """Prior facts from seasons before ``season``.

    The target season's own ledgers already cover rostered players. Mixing
    prior rows into that season would count the same player twice under
    different native ids. Kickoff maps stay per season. An empty map drops
    that season's rows.
    """
    years = seasons_with_stats(cache, before=season)
    if not years:
        return [], {}, []
    scoring = _prior_scoring_by_league()
    facts, notes = load_prior_facts(cache, seasons=years, scoring_by_league=scoring)
    kickoffs = {year: _schedule_kickoffs(cache, year) for year in years}
    if not any(key.startswith("sleeper:") for key in scoring):
        notes.append("Sleeper has no stored scoring rules; Sleeper priors were not built")
    return facts, kickoffs, notes


def _prior_scoring_by_league(store: Store | None = None) -> dict[str, config.ScoringConfig]:
    """Current scoring for each league. Sleeper is omitted until it is synced.

    Priors are scored with the league's present rules, including when the
    stat season is 2024 or 2025. Yahoo falls back to the configured weights.
    Sleeper never borrows those weights. A passed ``store`` stays open.
    """
    owned = store is None
    if store is None:
        store = _open_store()
    try:
        scoring: dict[str, config.ScoringConfig] = {}
        for year in (config.DEFAULT_SEASON, 2025, 2024):
            if store.league_context(year, config.default_yahoo_key()) is None:
                continue
            context = load_league_context(store, year, config.default_yahoo_key())
            if context.league_key == config.default_yahoo_key():
                scoring[config.default_yahoo_key()] = context.scoring
                break
        if config.default_yahoo_key() not in scoring:
            scoring[config.default_yahoo_key()] = config.LEAGUE_SCORING
        sleeper_key = config.configured_sleeper_key()
        for year in (config.DEFAULT_SEASON, 2025, 2024):
            keys = [key for key in store.league_keys(year) if key.startswith("sleeper:")]
            selected = sleeper_key or (keys[0] if len(keys) == 1 else None)
            if selected is None or selected not in keys:
                continue
            try:
                context = load_league_context(store, year, selected)
            except LeagueSettingsUnavailable:
                break
            scoring[selected] = context.scoring
            break
        return scoring
    finally:
        if owned:
            store.close()


def _existing_prior_scoring() -> dict[str, config.ScoringConfig]:
    """Stored league scoring without creating or rejecting the database.

    ``calibrate priors`` writes snapshots only, so the file is opened
    read-only: a missing file stays missing and a stale one is left as is.
    Both fall back to the configured Yahoo weights.
    """
    fallback = {config.default_yahoo_key(): config.LEAGUE_SCORING}
    path = paths.db_path()
    if not path.exists():
        console.print(
            "[yellow]No stored database; counting with the configured Yahoo scoring.[/yellow]"
        )
        return fallback
    store = Store(path, read_only=True)
    try:
        store.verify_schema()
    except SchemaMismatchError:
        console.print(
            "[yellow]Stored database is out of date; counting with the "
            "configured Yahoo scoring.[/yellow]"
        )
        return fallback
    else:
        return _prior_scoring_by_league(store)
    finally:
        store.close()


def _prior_grade_league(league: str | None) -> str:
    """Free-agent grading defaults to the configured Sleeper league."""
    token = "sleeper" if league is None else league.strip().lower()
    if token == "sleeper":
        key = config.configured_sleeper_key()
        if key is None:
            raise typer.BadParameter("set FFB_SLEEPER_LEAGUE_ID or pass a full Sleeper league key")
        return key
    if token == "yahoo":
        return config.default_yahoo_key()
    if ":" in token:
        return token
    raise typer.BadParameter("league must be yahoo, sleeper, or a full league key")


def _render_prior_counts(facts: list[dict], scoring: dict[str, config.ScoringConfig]) -> None:
    leagues = ", ".join(sorted(scoring))
    console.print(f"[yellow]Prior facts[/yellow] — {leagues}")
    if not facts:
        console.print("No prior facts were built.")
        return
    counts: dict[tuple[str, int, int], int] = {}
    labelled = 0
    for fact in facts:
        key = (str(fact["league_key"]), int(fact["season"]), int(fact["week"]))
        counts[key] = counts.get(key, 0) + 1
        if fact.get("actual_points") is not None:
            labelled += 1
    for key in sorted(counts):
        league_key, season, week = key
        console.print(f"{season} week {week} {league_key}: {counts[key]} facts")
    console.print(f"{len(facts)} facts, {labelled} with nflverse actuals")


def _render_waiver_grade(report: dict, *, season: int, week: int, league_key: str) -> None:
    rows = report["rows"]
    labelled = [row for row in rows if row["actual"] is not None]
    console.print(
        f"[yellow]{season} week {week} free-agent grade[/yellow] — {league_key} "
        f"({len(labelled)} labelled, {len(rows) - len(labelled)} without an actual)"
    )
    if report["missing"]:
        console.print(f"Unmatched candidates: {', '.join(report['missing'])}")
    if not report["by_position"]:
        console.print("No labelled free-agent rows.")
        return
    table = Table(title="Free-agent projection error")
    table.add_column("Pos")
    table.add_column("n", justify="right")
    table.add_column("MAE", justify="right")
    for row in report["by_position"]:
        table.add_row(row["position"], str(row["n"]), f"{row['mae']:.2f}")
    console.print(table)


def _read_optional_actuals(cache: SnapshotCache, season: int, week: int, league_key: str):
    key = actuals_snapshot_key(season, week, league_key)
    if not cache.has(key):
        return None
    try:
        return parse_actuals(cache.read_json(key), season=season)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        console.print(f"[yellow]Skipping actuals {key} for calibration:[/yellow] {exc}")
        return None


def _ledger_for_snapshot(cache: SnapshotCache, advice: dict, league_key: str):
    """Ledger from the same lineup run as the advice snapshot, else the latest earlier one."""
    ledgers = [
        ledger
        for ledger in _read_ledgers(cache, advice["season"], league_key)
        if ledger["week"] == advice["week"]
    ]
    exact = [ledger for ledger in ledgers if ledger["generated_at"] == advice["generated_at"]]
    if exact:
        return exact[-1]
    earlier = [ledger for ledger in ledgers if ledger["generated_at"] <= advice["generated_at"]]
    if not earlier:
        return None
    return max(earlier, key=lambda ledger: ledger["generated_at"])


def _projection_snapshot_metadata(
    cache: SnapshotCache, season: int, week: int, sources: list[str]
) -> dict[str, dict]:
    """Which raw weekly pulls fed a run, so a ledger can name its inputs."""
    key_for = {"sleeper": sleeper.snapshot_key, "espn": espn.snapshot_key}
    out: dict[str, dict] = {}
    for source in sources:
        key = key_for[source](season, week=week)
        metadata = cache.metadata(key)
        out[source] = {
            "key": key,
            "sha256": None if metadata is None else metadata.sha256,
            "modified_at": None if metadata is None else metadata.modified_at,
        }
    return out


@retro_app.command("run", hidden=True)
def retro(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    week: int | None = typer.Option(
        None, "--week", help="Week to score. Defaults to the actuals bundle or stored week."
    ),
    fixture: Path | None = typer.Option(  # noqa: B008
        None, "--fixture", help="WeeklyActualsBundle JSON. Stored under snapshots/actuals/."
    ),
    from_matchups: bool = typer.Option(
        False,
        "--from-matchups",
        help="Sleeper only: build a finished week's actuals from the cached /matchups "
        "snapshot. Needs --week. Does not fetch. "
        "`league sync --league sleeper --week N` writes that snapshot.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Replace already-locked weekly actuals with the fixture or cached matchups.",
    ),
    publish: bool = typer.Option(
        False, "--publish", help="POST the rendered report to the tracker command center."
    ),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
) -> None:
    """Compare a snapshotted sit/start run to ingested weekly actuals.

    Cross-week source accuracy, regret, and Questionable hit rate:
    ``ffb retro history SEASON``.
    """
    if week is not None and week < 1:
        raise typer.BadParameter("week must be a positive integer")
    if from_matchups and fixture is not None:
        raise typer.BadParameter("--from-matchups cannot be combined with --fixture")
    # One league for the whole command: the actuals snapshot, the sit/start
    # snapshot and the publish slot must all name the same one.
    store = _open_store()
    league_key = _select_league(store, season, league, required=False)
    stored_week = None
    stored_context = store.league_context(season, league_key) if league_key else None
    if stored_context is not None:
        stored_week = stored_context["current_week"]
    store.close()
    cache = _league_snapshot_cache()
    local_league = league_key
    bundle = None
    if fixture is not None:
        try:
            bundle = parse_actuals(json.loads(fixture.read_text()), season=season)
            fixture_league = _actuals_league(bundle)
        except (OSError, ValueError) as exc:
            console.print(f"[red]Invalid weekly actuals fixture:[/red] {exc}")
            raise typer.Exit(code=2) from exc
        chosen_week = week if week is not None else bundle.league["week"]
        if bundle.league["week"] != chosen_week:
            console.print(
                f"[red]Actuals week {bundle.league['week']} does not match requested "
                f"week {chosen_week}.[/red]"
            )
            raise typer.Exit(code=1)
        if league_key is not None and fixture_league != league_key:
            console.print(
                f"[red]Actuals fixture league {fixture_league} does not match the selected "
                f"league {league_key}.[/red]"
            )
            raise typer.Exit(code=1)
        local_league = fixture_league
        _lock_actuals_snapshot(
            cache,
            actuals_snapshot_key(season, chosen_week, local_league),
            bundle,
            force=force,
            season=season,
            week=chosen_week,
            source_label="fixture",
        )
    elif from_matchups:
        if league_key is None or not league_key.startswith("sleeper:"):
            raise typer.BadParameter("--from-matchups applies only to a stored Sleeper league")
        if week is None:
            # The stored week is the one still in play, never a finished one.
            raise typer.BadParameter("--from-matchups needs --week N for a finished week")
        chosen_week = week
        try:
            bundle = sleeper_league.actuals_from_cache(
                cache, league_id=league_key.split(":", 1)[1], season=season, week=chosen_week
            )
        except FileNotFoundError as exc:
            console.print(
                f"[red]Sleeper weekly actuals unavailable:[/red] {exc}. "
                f"Run: ffb league sync {season} --league sleeper --week {chosen_week}"
            )
            raise typer.Exit(code=1) from exc
        except (OSError, ValueError) as exc:
            console.print(f"[red]Sleeper weekly actuals unavailable:[/red] {exc}")
            raise typer.Exit(code=1) from exc
        if bundle is None:
            console.print(f"No Sleeper games in {season} week {chosen_week}; nothing to grade.")
            return
        _lock_actuals_snapshot(
            cache,
            actuals_snapshot_key(season, chosen_week, league_key),
            bundle,
            force=force,
            season=season,
            week=chosen_week,
            source_label="cached matchups",
        )
    else:
        chosen_week = week
        if chosen_week is None:
            if stored_week is None:
                console.print(
                    f"[red]No weekly actuals for {season}. Pass --fixture PATH or POST "
                    f"a WeeklyActualsBundle to /api/actuals.[/red]"
                )
                raise typer.Exit(code=1)
            chosen_week = stored_week
        if local_league is None:
            local_league = _local_yahoo_actuals_league(cache, season, chosen_week)
        if local_league is not None:
            bundle = _read_week_actuals(cache, season, chosen_week, local_league)
        if bundle is None:
            bundle = _pull_actuals_from_tracker(
                cache, season=season, week=chosen_week, league_key=league_key
            )
        local_league = _actuals_league(bundle)

    advice_key = lineup_snapshot_key(season, chosen_week, local_league)
    if not cache.has(advice_key):
        console.print(
            f"[red]No sit/start snapshot for {season} week {chosen_week}. "
            f"Run: ffb lineup {season} --week {chosen_week}[/red]"
        )
        raise typer.Exit(code=1)
    try:
        advice = parse_lineup_snapshot(cache.read_json(advice_key))
    except ValueError as exc:
        console.print(f"[red]Stored sit/start snapshot is invalid:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    try:
        report = retro_report(advice, bundle)
        shadow = shadow_report(advice, bundle, _ledger_for_snapshot(cache, advice, local_league))
    except ValueError as exc:
        console.print(f"[red]Weekly actuals do not match the sit/start snapshot:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    _render_retro(report)
    _render_shadow(shadow)
    if publish:
        if from_matchups:
            # Sleeper actuals exist only in the local cache; without this POST
            # the Worker has no actuals key for the week and GET answers 404.
            _publish_actuals(bundle, league_key)
        _publish_report(
            build_envelope(
                "retro",
                season=season,
                week=chosen_week,
                generated_at=utc_now(),
                team_name=report["team_name"],
                context={"actuals_synced_at": bundle.data["synced_at"]},
                report=report,
            ),
            league_key=league_key,
        )


@retro_app.command("history")
def retro_history(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
) -> None:
    """Cross-week source accuracy, sit/start regret, and Questionable hit rate."""
    report = _retro_history_report(season, league)
    _render_history(report)


@calibrate_app.command("backtest")
def calibrate_backtest(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    league: str | None = typer.Option(
        None,
        "--league",
        help="Per-league fit variant. Omit to pool every stored league, which is "
        "the promotion gate.",
    ),
) -> None:
    """Walk-forward raw vs calibrated sit/start, and whether the gate would pass.

    Week W is fit on earlier weeks only. ``ffb lineup`` follows this gate when
    ``--model`` is omitted; this command only prints it.
    """
    report = _calibrate_backtest_report(season, league)
    _render_backtest(report)


@calibrate_app.command("priors")
def calibrate_priors(
    season: list[int] | None = typer.Option(  # noqa: B008
        None,
        "--season",
        help="Season to snapshot. Repeat for more than one. Defaults to 2024 and 2025.",
    ),
    offline: bool = typer.Option(False, "--offline", help="Replay cached snapshots. Do not fetch."),
    refresh: bool = typer.Option(False, "--refresh", help="Fetch the prior snapshots again."),
) -> None:
    """Snapshot past-season projections and nflverse stats for calibration priors.

    Writes snapshots only. Does not touch DuckDB, Yahoo, or the tracker.
    ``ffb lineup`` and ``ffb calibrate backtest`` read the snapshots on the
    next run. Re-running without ``--refresh`` fetches only what is missing.
    """
    if offline and refresh:
        raise typer.BadParameter("--offline cannot be combined with --refresh")
    chosen = list(season or PRIOR_SEASONS)
    if not chosen or any(type(year) is not int or year < 1 for year in chosen):
        raise typer.BadParameter("season must be a positive integer")
    if offline:
        policy = SnapshotPolicy.OFFLINE
    elif refresh:
        policy = SnapshotPolicy.REFRESH
    else:
        policy = SnapshotPolicy.MISSING_ONLY
    cache = SnapshotCache(paths.snapshot_dir())
    notes = sync_priors(cache, chosen, policy=policy)
    for note in notes:
        console.print(f"[red]{note}[/red]")
    scoring = _existing_prior_scoring()
    facts, load_notes = load_prior_facts(cache, seasons=chosen, scoring_by_league=scoring)
    for note in load_notes:
        console.print(f"[yellow]{note}[/yellow]")
    _render_prior_counts(facts, scoring)
    if notes:
        raise typer.Exit(code=1)


@calibrate_app.command("waivers")
def calibrate_waivers(
    season: int = typer.Argument(..., help="Season whose prior facts to grade."),
    week: int = typer.Option(..., "--week", help="NFL week to grade."),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
) -> None:
    """Grade free agents from backfilled priors. Sleeper leagues only.

    League matchup actuals omit players who were not rostered. This reads the
    prior fact table for the week, after the same kickoff selection as
    calibration, and reports projected versus nflverse actual points.
    """
    if week < 1:
        raise typer.BadParameter("week must be a positive integer")
    league_key = _prior_grade_league(league)
    if not league_key.startswith("sleeper:"):
        console.print(
            f"[yellow]Free-agent grading covers Sleeper leagues only; {league_key} free agents "
            f"are not available without Yahoo API access.[/yellow]"
        )
        raise typer.Exit(code=1)
    cache = SnapshotCache(paths.snapshot_dir())
    scoring = _prior_scoring_by_league()
    if league_key not in scoring:
        console.print(
            f"[red]{league_key} has no stored scoring rules, so its priors were not scored. "
            f"Run: ffb league sync {season} --league sleeper[/red]"
        )
        raise typer.Exit(code=1)
    facts, notes = load_prior_facts(
        cache,
        seasons=[season],
        scoring_by_league={league_key: scoring[league_key]},
        weeks=(week,),
    )
    for note in notes:
        console.print(f"[yellow]{note}[/yellow]")
    selected = select_scoring_facts(facts, _schedule_kickoffs(cache, season))
    report = grade_free_agents(selected)
    _render_waiver_grade(report, season=season, week=week, league_key=league_key)
    if not report["rows"] and notes:
        raise typer.Exit(code=1)


def _calibrate_backtest_report(season: int, league: str | None) -> dict:
    """Load every league's ledgers unless ``--league`` selects the per-league variant."""
    selected = None if league is None else _history_league_filter(season, league)
    cache = _league_snapshot_cache()
    ledgers = _read_ledgers(cache, season, selected)
    facts: list[dict] = []
    roster_slots: dict[tuple[str, int], dict[str, int]] = {}
    grouped: dict[tuple[str, int], list[dict]] = {}
    for ledger in ledgers:
        grouped.setdefault((ledger["league_key"], ledger["week"]), []).append(ledger)
    kickoffs = _schedule_kickoffs(cache, season)
    for (league_key, week), runs in grouped.items():
        bundle = _read_optional_actuals(cache, season, week, league_key)
        advices = _read_lineup_history(cache, season, league_key, week)
        for ledger in runs:
            advice = paired_advice(advices, ledger["generated_at"])
            try:
                table = fact_table(ledger, bundle, advice)
            except ValueError as exc:
                console.print(
                    f"[yellow]Skipping week {week} {league_key} for backtest:[/yellow] {exc}"
                )
                continue
            facts.extend(table["facts"])
        advice = _roster_advice(advices, runs)
        if advice is not None:
            roster_slots[(league_key, week)] = dict(advice["roster_slots"])
    fit_league = selected
    if selected is not None and ":" not in selected:
        keys = sorted({fact["league_key"] for fact in facts})
        if len(keys) == 1:
            fit_league = keys[0]
    prior_facts, prior_kickoffs, notes = _load_prior_inputs(cache, season)
    for note in notes:
        console.print(f"[yellow]{note}[/yellow]")
    facts.extend(prior_facts)
    prior_kickoffs.setdefault(season, kickoffs)
    return walk_forward_backtest(
        facts,
        season=season,
        roster_slots=roster_slots,
        league_key=fit_league,
        pooled=selected is None,
        kickoffs=kickoffs,
        kickoffs_by_season=prior_kickoffs,
    )


def _render_backtest(report: dict) -> None:
    """Print the walk-forward comparison and the promotion gate. Nothing is written."""
    scope = "pooled"
    if not report["pooled"]:
        scope = f"per-league {report['league_key']}"
    leagues = ", ".join(report["leagues"])
    suffix = f" — {leagues}" if leagues else ""
    prior_rows = report.get("prior_rows") or 0
    if prior_rows:
        suffix = f"{suffix} — {prior_rows} prior rows in the fit"
    console.print(f"[yellow]{report['season']} calibration backtest[/yellow] — {scope}{suffix}")
    for note in report.get("notes") or []:
        console.print(f"[yellow]{note}[/yellow]")
    if not report["weeks"]:
        console.print("No scored weeks.")
    for row in report["weeks"]:
        fit = ",".join(str(week) for week in row["fit_weeks"])
        raw = _maybe(row["regret_raw"])
        calibrated = _maybe(row["regret_calibrated"])
        console.print(f"Week {row['week']} fit={fit} regret raw {raw} calibrated {calibrated}")
    metrics = report["metrics"]
    regret = metrics["regret"]
    console.print(
        f"Regret mean raw {_maybe(regret['raw'])} calibrated {_maybe(regret['calibrated'])}"
    )
    _print_accuracy("Decision accuracy", metrics["decision_accuracy"])
    _print_brier("Brier decisions", metrics["brier"]["decisions"])
    _print_brier("Brier league slots", metrics["brier"]["league"])
    bootstrap = report["bootstrap"]
    _print_interval("Bootstrap regret Δ", bootstrap["regret_delta"])
    _print_interval("Bootstrap Brier Δ", bootstrap["brier_delta"])
    if metrics["model_position"]:
        table = Table(title="Position MAE")
        table.add_column("Pos")
        table.add_column("n", justify="right")
        table.add_column("Raw", justify="right")
        table.add_column("Calibrated", justify="right")
        table.add_column("Δ", justify="right")
        for row in metrics["model_position"]:
            delta = row["mae_calibrated"] - row["mae_raw"]
            table.add_row(
                row["position"],
                str(row["n"]),
                f"{row['mae_raw']:.4f}",
                f"{row['mae_calibrated']:.4f}",
                f"{delta:+.4f}",
            )
        console.print(table)
    spearman = metrics["spearman"]
    console.print(
        "Spearman raw "
        f"{_maybe(spearman['raw'])} calibrated {_maybe(spearman['calibrated'])} "
        f"({spearman['n_groups']} groups)"
    )
    gate = report["gate"]
    if gate["passed"]:
        console.print("[green]GATE PASS[/green]")
        return
    console.print("[red]GATE FAIL[/red]")
    for reason in gate["reasons"]:
        console.print(f"- {reason}")


def _print_accuracy(label: str, accuracy: dict) -> None:
    for name in ("raw", "calibrated"):
        row = accuracy[name]
        weighted = "—" if row["weighted_hit_rate"] is None else f"{row['weighted_hit_rate']:.0%}"
        rate = "—" if row["hit_rate"] is None else f"{row['hit_rate']:.0%}"
        console.print(f"{label} {name} {row['hits']}/{row['n']} ({rate}) weighted {weighted}")


def _print_brier(label: str, scores: dict) -> None:
    raw = scores["raw"]
    calibrated = scores["calibrated"]
    console.print(
        f"{label} raw {_maybe(raw['brier'])} (n={raw['n']}) "
        f"calibrated {_maybe(calibrated['brier'])} (n={calibrated['n']})"
    )


def _print_interval(label: str, interval: dict | None) -> None:
    if interval is None:
        console.print(f"{label} —")
        return
    console.print(
        f"{label} mean {interval['mean']:.4f} [{interval['low']:.4f}, {interval['high']:.4f}]"
    )


def _maybe(value: object) -> str:
    return "—" if value is None else f"{value:.4f}"


def _retro_history_report(season: int, league: str | None) -> dict:
    """Load league-scoped ledgers and actuals, then score each week's roster run."""
    selected = _history_league_filter(season, league)
    cache = _league_snapshot_cache()
    ledgers = _read_ledgers(cache, season, selected)
    if not ledgers:
        which = selected or "every stored league"
        console.print(f"[red]No prediction ledgers for {season} ({which}).[/red]")
        raise typer.Exit(code=1)
    facts: list[dict] = []
    roster_slots: dict[tuple[str, int], dict[str, int]] = {}
    grouped: dict[tuple[str, int], list[dict]] = {}
    for ledger in ledgers:
        grouped.setdefault((ledger["league_key"], ledger["week"]), []).append(ledger)
    kickoffs = _schedule_kickoffs(cache, season)
    for (league_key, week), runs in grouped.items():
        bundle = _read_week_actuals(cache, season, week, league_key)
        advices = _read_lineup_history(cache, season, league_key, week)
        for ledger in runs:
            advice = paired_advice(advices, ledger["generated_at"])
            try:
                table = fact_table(ledger, bundle, advice)
            except ValueError as exc:
                console.print(
                    f"[red]Week {week} {league_key} ledger does not match actuals:[/red] {exc}"
                )
                raise typer.Exit(code=1) from exc
            facts.extend(table["facts"])
        advice = _roster_advice(advices, runs)
        if advice is not None:
            roster_slots[(league_key, week)] = dict(advice["roster_slots"])
    return history_report(facts, season=season, roster_slots=roster_slots, kickoffs=kickoffs)


def _history_league_filter(season: int, league: str | None) -> str | None:
    """Resolve ``--league`` when the store knows it; otherwise keep the raw token.

    A season with no stored league still grades snapshots. ``yahoo`` and
    ``sleeper`` then match the ledger key's provider, and a full key matches
    exactly.
    """
    store = _open_store()
    closed = False
    try:
        if league is not None and not store.league_keys(season):
            return league.strip()
        return _select_league(store, season, league, required=False)
    except typer.Exit:
        closed = True
        raise
    finally:
        if not closed:
            store.close()


def _league_selected(league_key: str, selected: str | None) -> bool:
    if selected is None:
        return True
    if league_key == selected:
        return True
    return ":" not in selected and league_key.split(":", 1)[0] == selected


def _read_ledgers(cache: SnapshotCache, season: int, selected: str | None) -> list[dict]:
    root = cache.root / "predlog"
    if not root.is_dir():
        return []
    ledgers = []
    for path in sorted(root.glob("*/*/*.json")):
        key = path.relative_to(cache.root).with_suffix("").as_posix()
        try:
            ledger = parse_prediction_ledger(cache.read_json(key))
            if path.parent.parent.name + "/" != league_snapshot_segment(ledger["league_key"]):
                raise ValueError("prediction ledger does not match its league directory")
        except (OSError, ValueError) as exc:
            console.print(f"[yellow]Skipping prediction ledger {key}:[/yellow] {exc}")
            continue
        if ledger["season"] != season or not _league_selected(ledger["league_key"], selected):
            continue
        ledgers.append(ledger)
    return ledgers


def _actuals_league(bundle) -> str:
    league = config.namespaced_league_key(bundle.data["source"], bundle.league["league_key"])
    league_snapshot_segment(league)
    return league


def _parse_partitioned_actuals(payload: object, season: int, week: int, league_key: str | None):
    bundle = parse_actuals(payload, season=season)
    owner = _actuals_league(bundle)
    if bundle.league["week"] != week or (league_key is not None and owner != league_key):
        raise ValueError("actuals do not match the requested league and week")
    return bundle


def _local_yahoo_actuals_league(cache: SnapshotCache, season: int, week: int) -> str | None:
    """A snapshot-only recap can use the sole local Yahoo scoreboard for its week."""
    candidates = list((cache.root / "actuals").glob(f"yahoo_*/{season}_week{week}.json"))
    if len(candidates) > 1:
        console.print(
            "[red]Several Yahoo actuals snapshots for this week. Pass --fixture PATH.[/red]"
        )
        raise typer.Exit(code=1)
    return candidates[0].parent.name.replace("_", ":", 1) if candidates else None


def _read_week_actuals(cache: SnapshotCache, season: int, week: int, league_key: str):
    key = actuals_snapshot_key(season, week, league_key)
    if not cache.has(key):
        return None
    try:
        return _parse_partitioned_actuals(cache.read_json(key), season, week, league_key)
    except ValueError as exc:
        console.print(f"[red]Stored weekly actuals are invalid:[/red] {exc}")
        raise typer.Exit(code=1) from exc


def _read_lineup_history(
    cache: SnapshotCache, season: int, league_key: str, week: int
) -> list[dict]:
    """Versioned sit/start snapshots for one league-week, oldest first."""
    root = cache.root / "lineup"
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.rglob("*.json")):
        key = path.relative_to(cache.root).with_suffix("").as_posix()
        if _lineup_league_key(key) != league_key:
            continue
        try:
            advice = parse_lineup_snapshot(cache.read_json(key))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            console.print(f"[yellow]Skipping sit/start snapshot {key}:[/yellow] {exc}")
            continue
        if advice["season"] == season and advice["week"] == week:
            found.append(advice)
    found.sort(key=lambda advice: advice["generated_at"])
    return found


def _lineup_league_key(key: str) -> str | None:
    """League named by a partitioned weekly or versioned lineup path."""
    parts = key.split("/")
    if parts[:2] == ["lineup", "history"] and len(parts) == 5:
        segment = parts[2]
    elif parts[0] == "lineup" and len(parts) == 3 and parts[1] != "history":
        segment = parts[1]
    else:
        return None
    return segment.replace("_", ":", 1)


def _roster_advice(advices: list[dict], runs: list[dict]) -> dict | None:
    """Advice whose timestamp is the newest ledger run, or nothing."""
    stamp = roster_generated_at([run["generated_at"] for run in runs])
    if stamp is None:
        return None
    return paired_advice(advices, stamp)


def _sleeper_lineup_rows(store: Store, rows: list[dict], league_key: str, week: int) -> list[dict]:
    """Limit Sleeper lineup rows to the week-N matchup roster.

    The stored roster is current ownership, including an add that takes effect
    later. The cached ``/matchups/{week}`` ``players`` list is who is rostered
    for that week. A missing snapshot keeps the stored rows and says so.
    """
    league_id = league_key.split(":", 1)[1]
    cache = SnapshotCache(paths.snapshot_dir())
    key = sleeper_league.matchups_snapshot_key(league_id, week)
    if not cache.has(key):
        console.print(
            f"[yellow]No Sleeper matchup snapshot for week {week}; lineup is using the "
            f"current roster, which can include a later-week add. "
            f"Run: ffb league sync --league sleeper[/yellow]"
        )
        return rows
    league_snap = sleeper_league.snapshot_key(league_id, "league")
    roster_positions: list[str] = []
    if cache.has(league_snap):
        raw = cache.read_json(league_snap)
        if isinstance(raw, dict) and isinstance(raw.get("roster_positions"), list):
            roster_positions = [slot for slot in raw["roster_positions"] if isinstance(slot, str)]
    return sleeper_league.roster_rows_for_week(
        rows,
        cache.read_json(key),
        league_id=league_id,
        week=week,
        roster_positions=roster_positions,
        players_by_id=sleeper_league._cached_players(cache),
        store=store,
    )


def _schedule_kickoffs(cache: SnapshotCache, season: int) -> dict[tuple[int, str], str]:
    """Team kickoffs from the nflverse schedule snapshot. Empty when untimed."""
    key = schedule.snapshot_key(season)
    if not cache.has(key):
        return {}
    try:
        raw = cache.read_json(key)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        console.print(f"[yellow]Skipping schedule kickoffs:[/yellow] {exc}")
        return {}
    return schedule.team_kickoffs(schedule.parse_games(raw, season))


def _tracker_client() -> httpx.Client:
    return httpx.Client()


class _TrackerLeagueSource:
    """LeagueSource that pulls the Worker's last accepted bundle (``--from-tracker``)."""

    def __init__(self, cfg: TrackerConfig, provider: str):
        self.cfg = cfg
        self.provider = provider

    def fetch(self, season: int, *, refresh: bool = False):
        del refresh
        key = (
            config.configured_yahoo_key()
            if self.provider == "yahoo"
            else config.configured_sleeper_key()
        )
        if self.provider == "sleeper" and key is None:
            raise ValueError("set FFB_SLEEPER_LEAGUE_ID to select the tracker bundle")
        if (
            self.provider == "yahoo"
            and key is None
            and os.environ.get("FFB_YAHOO_LEAGUE_KEY", "").strip()
        ):
            raise ValueError("FFB_YAHOO_LEAGUE_KEY must be a Yahoo game and league key")
        with _tracker_client() as client:
            payload = fetch_league_bundle(client, self.cfg, key)
        if payload is None:
            raise ValueError(
                "tracker has no league bundle; POST a LeagueBundle to /api/league/bundle first"
            )
        bundle = parse_bundle(payload, season=season)
        bundle_key = config.namespaced_league_key(
            bundle.data["source"], bundle.league["league_key"]
        )
        if not bundle_key.startswith(f"{self.provider}:") or (
            key is not None and key != bundle_key
        ):
            raise ValueError("Tracker bundle does not match the selected league")
        return bundle


def _publish_report(envelope: dict, league_key: str | None = None) -> None:
    """POST one closed envelope after the report printed; failures exit 1, never log the key.

    ``league_key`` selects the Worker KV slot; omitting it means the default
    league, which is what the pre-rekey keys held.
    """
    kind = envelope["kind"]
    try:
        cfg = TrackerConfig.from_env()
    except TrackerConfigError as exc:
        console.print(f"[red]Publish skipped:[/red] {exc}.")
        raise typer.Exit(code=1) from exc
    try:
        with _tracker_client() as client:
            summary = publish_inseason(client, cfg, envelope, league_key)
    except TrackerPublishError as exc:
        console.print(f"[red]Tracker rejected the {kind} report:[/red] {exc.error} — {exc.message}")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        console.print(f"[red]Tracker publish failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    week = summary.get("week", envelope["week"]) if isinstance(summary, dict) else envelope["week"]
    console.print(f"[green]Published {kind} week {week} to the tracker.[/green]")


def _publish_actuals(bundle, league_key: str) -> None:
    """POST the locked weekly actuals to the league's slot; failures exit 1."""
    try:
        cfg = TrackerConfig.from_env()
    except TrackerConfigError as exc:
        console.print(f"[red]Publish skipped:[/red] {exc}.")
        raise typer.Exit(code=1) from exc
    try:
        with _tracker_client() as client:
            publish_actuals(client, cfg, bundle.data, league_key)
    except TrackerPublishError as exc:
        console.print(f"[red]Tracker rejected the actuals:[/red] {exc.error} — {exc.message}")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPError as exc:
        console.print(f"[red]Actuals publish failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Published actuals week {bundle.league['week']} to the tracker.[/green]")


def _lock_actuals_snapshot(
    cache: SnapshotCache,
    key: str,
    bundle,
    *,
    force: bool,
    season: int,
    week: int,
    source_label: str,
) -> None:
    """Write a validated bundle, refusing to replace a different locked snapshot.

    ``synced_at`` records when the scores were read, not the scores, so a
    re-read of the same week (a re-synced matchups cache) is not a difference.
    """
    if cache.has(key) and not force:
        stored = cache.read_json(key)
        if _without_synced_at(stored) != _without_synced_at(bundle.data):
            console.print(
                f"[red]Weekly actuals for {season} week {week} are already locked "
                f"and differ from the {source_label}.[/red] Re-run with --force to replace them."
            )
            raise typer.Exit(code=1)
        return
    if cache.has(key):
        console.print(f"[yellow]Replaced the week {week} actuals snapshot.[/yellow]")
    cache.put_json(key, bundle.data, mode=0o600)


def _without_synced_at(data: object) -> object:
    if not isinstance(data, dict):
        return data
    return {key: value for key, value in data.items() if key != "synced_at"}


def _load_free_agents(
    season: int, league_key: str, *, from_tracker: bool, fixture: Path | None, publish: bool
):
    """Yahoo's free-agent pool from a fixture, the Worker, or the last snapshot.

    Yahoo exposes no pool the CLI can fetch, so the Grok bot scrapes it and POSTs
    it to the Worker. A fixture or tracker pull is validated and then snapshotted;
    with neither flag the last snapshot is reused, and its age is reported. Under
    ``--publish`` a pool too old to publish is refused before it can replace the
    snapshot; a local run only warns.
    """
    cache = _league_snapshot_cache()
    key = free_agents_snapshot_key(season, league_key)
    if fixture is not None:
        try:
            bundle = parse_free_agents(
                json.loads(fixture.read_text()), season=season, league_key=league_key
            )
        except (OSError, ValueError) as exc:
            console.print(f"[red]Invalid free-agents fixture:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    elif from_tracker:
        bundle = _pull_free_agents_from_tracker(season=season, league_key=league_key)
    else:
        if not cache.has(key):
            console.print(
                f"[red]No free-agent pool for {league_key}.[/red] Have the Grok bot POST a "
                f"FreeAgentsBundle to /api/free-agents, then pass --from-tracker, or pass "
                f"--fixture PATH."
            )
            raise typer.Exit(code=1)
        try:
            bundle = parse_free_agents(cache.read_json(key), season=season, league_key=league_key)
        except ValueError as exc:
            console.print(f"[red]Stored free-agent pool is invalid:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    _check_pool_age(bundle, publish=publish)
    if fixture is not None or from_tracker:
        cache.put_json(key, bundle.data, mode=0o600)
    console.print(
        f"[dim]Free-agent pool: {len(bundle.players)} players, "
        f"scraped {bundle.data['synced_at']}.[/dim]"
    )
    return bundle


def _check_pool_age(bundle, *, publish: bool) -> None:
    """Refuse to publish a pool older than ``POOL_MAX_AGE``; warn on a local run."""
    if pool_age(bundle, now=datetime.now(UTC)) <= POOL_MAX_AGE:
        return
    stale = (
        f"Free-agent pool scraped {bundle.data['synced_at']} is older than "
        f"{POOL_MAX_AGE.days} days and may list players who are no longer available."
    )
    if publish:
        console.print(
            f"[red]{stale}[/red] Have the Grok bot re-scrape Yahoo and POST a new "
            f"pool to /api/free-agents first, then rerun with --from-tracker --publish."
        )
        raise typer.Exit(code=1)
    console.print(f"[yellow]{stale}[/yellow]")


def _pull_free_agents_from_tracker(*, season: int, league_key: str):
    """Fetch the Worker's stored pool and validate it; the caller snapshots it."""
    try:
        cfg = TrackerConfig.from_env()
    except TrackerConfigError as exc:
        console.print(f"[red]Cannot pull the free-agent pool:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    try:
        with _tracker_client() as client:
            payload = fetch_free_agents(client, cfg, season, league_key)
    except httpx.HTTPError as exc:
        console.print(f"[red]Tracker fetch failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    if payload is None:
        console.print(
            f"[red]Tracker has no free-agent pool for {league_key}.[/red] "
            f"POST a FreeAgentsBundle to /api/free-agents or pass --fixture PATH."
        )
        raise typer.Exit(code=1)
    try:
        bundle = parse_free_agents(payload, season=season, league_key=league_key)
    except ValueError as exc:
        console.print(f"[red]Tracker returned an invalid free-agent pool:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    return bundle


def _pull_actuals_from_tracker(
    cache: SnapshotCache, *, season: int, week: int, league_key: str | None = None
):
    """Fetch the Worker's stored bundle, validate it, then snapshot it locally."""
    try:
        cfg = TrackerConfig.from_env()
    except TrackerConfigError as exc:
        console.print(
            f"[red]No weekly actuals for {season} week {week}.[/red] Pass --fixture PATH, "
            f"or {exc} after POSTing a WeeklyActualsBundle to /api/actuals."
        )
        raise typer.Exit(code=1) from exc
    try:
        with _tracker_client() as client:
            payload = fetch_actuals(client, cfg, season, week, league_key)
    except httpx.HTTPError as exc:
        console.print(f"[red]Tracker fetch failed:[/red] {type(exc).__name__}")
        raise typer.Exit(code=1) from exc
    if payload is None:
        console.print(
            f"[red]Tracker has no weekly actuals for {season} week {week}.[/red] "
            f"POST a WeeklyActualsBundle to /api/actuals or pass --fixture PATH."
        )
        raise typer.Exit(code=1)
    try:
        bundle = _parse_partitioned_actuals(payload, season, week, league_key)
    except ValueError as exc:
        console.print(f"[red]Tracker returned invalid weekly actuals:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    cache.put_json(
        actuals_snapshot_key(season, week, _actuals_league(bundle)), bundle.data, mode=0o600
    )
    console.print(f"[dim]Pulled week {week} actuals from the tracker and snapshotted them.[/dim]")
    return bundle


@app.command()
def ros(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Projection season."),
    pos: str = typer.Option(
        None, "-p", "--position", help="Filter by position (e.g. RB). Omit for all."
    ),
    limit: int = typer.Option(30, "--limit", help="Max ROS rows to show."),
    playoff_weeks: str | None = typer.Option(
        None,
        "--playoff-weeks",
        help="Comma-separated playoff weeks (default: 15,16,17).",
    ),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="POST the full all-position report to the tracker command center.",
    ),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
) -> None:
    """Print rest-of-season consensus, playoff slate, and bye planning."""
    if publish and pos:
        raise typer.BadParameter("--publish stores the all-position report; drop -p/--position")
    try:
        weeks = ros_mod.parse_playoff_weeks(playoff_weeks)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    store = _open_store()
    active_sources = [
        source for source in _SOURCE_COLUMNS if store.has_season(season, source, "season")
    ]
    if not active_sources:
        store.close()
        console.print(f"[red]No projection sources are available for {season}.[/red]")
        raise typer.Exit(code=1)
    league_key = _select_league(store, season, league, required=False)
    _warn_source_states(_service(store).status(season, league_key), include_adp=False)
    games = store.schedule_game_rows(season)
    if not games:
        console.print(
            f"[yellow]Warning: schedule games are missing for {season}; "
            f"playoff slates will be empty. Run `ffb season sync {season} "
            f"--source schedule`.[/yellow]"
        )
    league_ctx = load_league_context(store, season, league_key)
    consensus = consensus_rows(
        store,
        season=season,
        position=None,
        sources=active_sources,
        cfg=league_ctx.scoring,
    )
    byes = store.team_bye_rows(season)
    roster: list[dict] = []
    team_name: str | None = None
    context = store.league_context(season, league_key) if league_key else None
    if context is not None:
        user_teams = [
            team for team in store.league_teams(season, league_key) if team["is_user_team"]
        ]
        if len(user_teams) == 1:
            team_name = user_teams[0]["name"]
            store.refresh_league_roster_identities(season, context["current_week"], league_key)
            roster = [
                row
                for row in store.league_roster_rows(
                    season, week=context["current_week"], league_key=league_key
                )
                if row["team_key"] == user_teams[0]["team_key"]
            ]
    store.close()
    if publish and context is None:
        console.print(
            f"[red]--publish needs the stored current week. Run: ffb league sync "
            f"{season} --from-tracker (or --fixture PATH).[/red]"
        )
        raise typer.Exit(code=1)
    report = ros_mod.ros_report(
        consensus,
        byes=byes,
        games=games,
        playoff_weeks=weeks,
        roster=roster or None,
        position=pos,
        current_week=None if context is None else context["current_week"],
    )
    if not report["players"]:
        scope = f"position {pos}" if pos else "any position"
        console.print(f"[yellow]No rest-of-season projections for {season} ({scope}).[/yellow]")
        raise typer.Exit(code=0)
    _render_ros(report, season=season, pos=pos, limit=limit)
    _report_scoring_provenance(league_ctx)
    if publish:
        assert context is not None
        _publish_report(
            build_envelope(
                "ros",
                season=season,
                week=context["current_week"],
                generated_at=utc_now(),
                team_name=team_name,
                context={
                    "projection_sources": list(active_sources),
                    "playoff_weeks_requested": list(weeks),
                },
                report={**report, "playoff_weeks": list(report["playoff_weeks"])},
            ),
            league_key=league_key,
        )


@app.command()
def waivers(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    limit: int = typer.Option(15, "--limit", help="Max waiver targets to show."),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="POST the full report to the tracker command center.",
    ),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
    from_tracker: bool = typer.Option(
        False,
        "--from-tracker",
        help="Yahoo only: pull the free-agent pool the Grok bot POSTed to the Worker.",
    ),
    fixture: Path | None = typer.Option(  # noqa: B008
        None, "--fixture", help="Yahoo only: FreeAgentsBundle JSON. Stored under snapshots/."
    ),
) -> None:
    """Rank unrostered players by ROS gain over the user's weakest starters."""
    store = _open_store()
    league_key = _select_league(store, season, league)
    assert league_key is not None
    is_sleeper = league_key.startswith("sleeper:")
    if is_sleeper and (from_tracker or fixture is not None):
        store.close()
        console.print(
            "[red]--from-tracker and --fixture apply to Yahoo leagues; "
            "Sleeper free agents come from the league sync.[/red]"
        )
        raise typer.Exit(code=1)
    if from_tracker and fixture is not None:
        store.close()
        console.print("[red]Pass --from-tracker or --fixture, not both.[/red]")
        raise typer.Exit(code=1)
    pool_bundle = None
    if not is_sleeper:
        try:
            pool_bundle = _load_free_agents(
                season, league_key, from_tracker=from_tracker, fixture=fixture, publish=publish
            )
        except typer.Exit:
            store.close()
            raise
    context = store.league_context(season, league_key)
    if context is None:
        store.close()
        _no_league_state(season)
        raise typer.Exit(code=1)
    current_week = context["current_week"]
    teams = store.league_teams(season, league_key)
    user_teams = [team for team in teams if team["is_user_team"]]
    if len(user_teams) != 1:
        store.close()
        console.print(
            "[red]Waiver targets need exactly one team marked is_user_team in league state.[/red]"
        )
        raise typer.Exit(code=1)
    user = user_teams[0]
    active_sources = [
        source for source in _SOURCE_COLUMNS if store.has_season(season, source, "season")
    ]
    if not active_sources:
        store.close()
        console.print(f"[red]No projection sources are available for {season}.[/red]")
        raise typer.Exit(code=1)
    store.refresh_league_roster_identities(season, current_week, league_key)
    all_roster = store.league_roster_rows(season, week=current_week, league_key=league_key)
    league_ctx = load_league_context(store, season, league_key)
    consensus = consensus_rows(
        store,
        season=season,
        position=None,
        sources=active_sources,
        cfg=league_ctx.scoring,
    )
    status = _service(store).status(season, league_key)
    injuries = store.injury_rows(season)
    free_agent_keys: set[str] | None = None
    if pool_bundle is None:
        eligibility = sleeper_league.cached_free_agent_eligibility(
            store, SnapshotCache(paths.snapshot_dir())
        )
    else:
        eligibility, unmatched_free_agents = resolve_free_agents(store, pool_bundle)
        free_agent_keys = set(eligibility)
        if unmatched_free_agents:
            console.print(
                f"[yellow]{len(unmatched_free_agents)} free agent(s) did not match the "
                f"crosswalk and cannot be ranked: {', '.join(unmatched_free_agents)}. "
                f"Run: ffb season sync {season}[/yellow]"
            )
    store.close()
    _warn_source_states(status, include_adp=False, wanted={"injuries"})
    rostered_keys = {key for row in all_roster if (key := projection_key(row)) is not None}
    unmatched = [
        row.get("full_name") or row.get("name") or str(row.get("native_id"))
        for row in all_roster
        if projection_key(row) is None
    ]
    if unmatched:
        console.print(
            f"[yellow]{len(unmatched)} rostered player(s) in the league did not match the "
            f"crosswalk and may be listed as free agents: {', '.join(sorted(unmatched))}. "
            f"Run: ffb season sync {season}[/yellow]"
        )
    report = waivers_mod.waiver_report(
        consensus,
        roster=[row for row in all_roster if row["team_key"] == user["team_key"]],
        rostered_keys=rostered_keys,
        roster_slots=league_ctx.roster_slots,
        injuries=injuries,
        unmatched_rostered=unmatched,
        eligibility=eligibility,
        free_agent_keys=free_agent_keys,
    )
    _render_waivers(report, season=season, week=current_week, limit=limit)
    _report_scoring_provenance(league_ctx)
    if publish:
        _publish_report(
            build_envelope(
                "waivers",
                season=season,
                week=current_week,
                generated_at=utc_now(),
                team_name=user["name"],
                context={
                    "league_synced_at": context["synced_at"],
                    "projection_sources": list(active_sources),
                },
                report=report,
            ),
            league_key=league_key,
        )


@app.command()
def digest(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="League season."),
    week: int | None = typer.Option(
        None, "--week", help="Digest week label. Defaults to stored current week."
    ),
    publish: bool = typer.Option(
        False, "--publish", help="POST the rendered report to the tracker command center."
    ),
    league: str | None = typer.Option(None, "--league", help=LEAGUE_OPTION_HELP),
) -> None:
    """Injury and headline context for the user roster and unrostered mentions."""
    if week is not None and week < 1:
        raise typer.BadParameter("week must be a positive integer")
    store = _open_store()
    selected = _select_league(store, season, league, required=False)
    context = store.league_context(season, selected) if selected else None
    chosen_week = week
    team_name = None
    roster_rows: list[dict] = []
    league_keys: set[str] = set()
    owners: list[dict] = []
    if context is not None:
        chosen_week = context["current_week"] if week is None else week
        store.refresh_league_roster_identities(season, chosen_week, selected)
        teams = store.league_teams(season, selected)
        user_teams = [team for team in teams if team["is_user_team"]]
        all_roster = store.league_roster_rows(season, week=chosen_week, league_key=selected)
        league_keys = {row["player_key"] for row in all_roster if row.get("matched")}
        owners = digest_mod.league_owners(all_roster, teams)
        if len(user_teams) == 1:
            team_name = user_teams[0]["name"]
            roster_rows = [
                row for row in all_roster if row["team_key"] == user_teams[0]["team_key"]
            ]
    elif week is None:
        store.close()
        _no_league_state(season)
        raise typer.Exit(code=1)
    status = _service(store).status(season, selected)
    injuries = store.injury_rows(season)
    headlines = store.headline_rows(season)
    mentions = store.headline_mention_rows(season)
    store.close()
    _warn_source_states(status, include_adp=False, wanted={"news", "injuries"})
    players = attach_injuries(
        [_digest_player(row) for row in roster_rows if row.get("matched")],
        injuries,
    )
    report = digest_mod.build_digest(
        roster=players,
        headlines=headlines,
        mentions=mentions,
        league_keys=league_keys,
        week=chosen_week,
        team_name=team_name,
    )
    report["watch"] = attach_injuries(report["watch"], injuries)
    _apply_digest_llm(report, digest_mod.headline_owners(report, mentions, owners))
    _render_digest(report)
    if publish:
        assert chosen_week is not None
        ready = sorted(
            source["name"]
            for source in status["sources"]
            if source["name"] in ("news", "injuries")
            and source["row_count"]
            and source["state"] in ("ready", "untracked")
        )
        _publish_report(
            build_envelope(
                "digest",
                season=season,
                week=chosen_week,
                generated_at=utc_now(),
                team_name=team_name,
                context={"sources": ready},
                report=report,
            ),
            league_key=selected,
        )


@app.command()
def rankings(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Projection season."),
    pos: str = typer.Option(
        None, "-p", "--position", help="Filter by position (e.g. RB). Omit for all."
    ),
    limit: int = typer.Option(30, "--limit", help="Max rows to show."),
    show_sources: bool = typer.Option(
        False, "--show-sources", help="Show per-source + consensus columns."
    ),
) -> None:
    """Print rankings from persisted projections without ingesting."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    store = _open_store()
    active_sources = [
        source for source in _SOURCE_COLUMNS if store.has_season(season, source, "season")
    ]
    if not active_sources:
        store.close()
        console.print(f"[red]No projection sources are available for {season}.[/red]")
        raise typer.Exit(code=1)
    league_key = _select_league(store, season, None, required=False, accepts_league=False)
    _warn_source_states(_service(store).status(season, league_key), include_adp=False)
    league = load_league_context(store, season, league_key)
    rows = consensus_rows(
        store,
        season=season,
        position=pos,
        sources=active_sources,
        cfg=league.scoring,
    )
    store.close()

    if not rows:
        scope = f"position {pos}" if pos else "any position"
        console.print(f"[yellow]No projections for {season} ({scope}).[/yellow]")
        raise typer.Exit(code=0)

    rows = rows[:limit]
    _render(rows, season=season, pos=pos, sources=show_sources)
    _report_unmatched(rows)
    _report_scoring_provenance(league)


def _validate_player_pool(player_pool: str) -> str:
    if player_pool not in board_mod.PLAYER_POOLS:
        raise typer.BadParameter(f"unsupported player pool: {player_pool}")
    return player_pool


def _load_board(season: int, player_pool: str = "draftable") -> tuple[list[dict], object, dict]:
    store = _open_store()
    active_sources = [
        source for source in _SOURCE_COLUMNS if store.has_season(season, source, "season")
    ]
    if not active_sources:
        store.close()
        console.print(f"[red]No projection sources are available for {season}.[/red]")
        raise typer.Exit(code=1)
    league_key = _select_league(store, season, None, required=False, accepts_league=False)
    status = _service(store).status(season, league_key)
    _warn_source_states(status, include_adp=True)
    league = load_league_context(store, season, league_key)
    consensus = consensus_rows(
        store,
        season=season,
        position=None,
        sources=active_sources,
        cfg=league.scoring,
    )
    adp = store.adp_rows(season)
    byes = store.team_bye_rows(season)
    injuries = store.injury_rows(season)
    store.close()
    _report_player_pool(
        board_mod.pool_counts(consensus, adp, roster_slots=league.roster_slots), player_pool
    )
    return (
        board_mod.board_rows(
            consensus,
            adp,
            byes=byes,
            injuries=injuries,
            roster_slots=league.roster_slots,
            num_teams=league.num_teams,
            player_pool=player_pool,
        ),
        league,
        status,
    )


def _report_player_pool(counts: dict[str, int], player_pool: str) -> None:
    """Show how many rankable rows the selected pool keeps, and how many it drops.

    A source that stops reporting activity degrades the default ``draftable``
    pool silently otherwise: the board just gets smaller.
    """
    selected = counts[player_pool]
    excluded = counts["all"] - selected
    summary = f"Player pool {player_pool}: {selected} of {counts['all']} rankable player(s)"
    if excluded:
        summary += f" ({excluded} excluded as not draftable)"
    style = "yellow" if not selected else "dim"
    console.print(f"[{style}]{summary}.[/{style}]")


@board_app.command("show")
def board_show(
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Projection season."),
    pos: str = typer.Option(None, "-p", "--position", help="Filter terminal rows."),
    limit: int = typer.Option(50, "--limit", help="Max rows to show."),
    player_pool: str = typer.Option(
        "draftable", "--player-pool", help="Player pool: draftable or all."
    ),
) -> None:
    """Show a board computed only from persisted season data."""
    board, league, _ = _load_board(season, _validate_player_pool(player_pool))
    if not board:
        console.print(f"[yellow]No board rows for {season}.[/yellow]")
        return
    shown = [r for r in board if pos is None or (r["pos"] or "").upper() == pos.upper()]
    _render_board(shown[:limit], season=season, pos=pos)
    _report_board_unmatched(shown[:limit])
    _report_scoring_provenance(league)


@board_app.command("export")
def board_export(  # noqa: B008
    season: int = typer.Argument(config.DEFAULT_SEASON, help="Projection season."),
    formats: list[str] | None = typer.Option(  # noqa: B008
        None, "--format", help="json, csv, or markdown; repeatable (default: all)."
    ),
    output_dir: Path | None = typer.Option(  # noqa: B008
        None, "--output-dir", help="Export directory."
    ),
    player_pool: str = typer.Option(
        "draftable", "--player-pool", help="Player pool: draftable or all."
    ),
) -> None:
    """Export the selected persisted board in one or more formats."""
    board, league, _ = _load_board(season, _validate_player_pool(player_pool))
    if not board:
        console.print(
            f"[red]No {player_pool} board rows for {season}; refusing to write an empty "
            f"export.[/red] Re-sync the projection sources, or use --player-pool all to "
            f"inspect the unfiltered pool."
        )
        raise typer.Exit(code=1)
    selected = formats or ["json", "csv", "markdown"]
    invalid = sorted(set(selected) - {"json", "csv", "markdown"})
    if invalid:
        raise typer.BadParameter(f"unsupported format(s): {', '.join(invalid)}")
    _export_board(
        board,
        season=season,
        out_dir=output_dir or paths.export_dir(),
        league=league,
        formats=list(dict.fromkeys(selected)),
    )


def _export_board(
    board: list[dict], *, season: int, out_dir: Path, league: object, formats: list[str]
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    written: list[Path] = []
    if "markdown" in formats:
        path = out_dir / "cheatsheet.md"
        path.write_text(board_mod.to_markdown(board, season=season))
        written.append(path)
    if "csv" in formats:
        path = out_dir / "cheatsheet.csv"
        path.write_text(board_mod.to_csv(board))
        written.append(path)
    if "json" in formats:
        doc = board_mod.to_board_json(
            board,
            season=season,
            num_teams=league.num_teams,
            roster_slots=league.roster_slots,
            generated_at=generated_at,
            scoring=league.scoring_provenance,
        )
        path = out_dir / "board.json"
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False))
        written.append(path)
    console.print("[green]Wrote[/green] " + ", ".join(str(path) for path in written))


def _warn_source_states(status: dict, *, include_adp: bool, wanted: set[str] | None = None) -> None:
    if wanted is None:
        wanted = {"crosswalk", "sleeper", "espn"}
        if include_adp:
            # The board consumes ADP and schedule byes; warn when either is off.
            wanted.update(("ffc", "schedule", "injuries"))
    for source in status["sources"]:
        if source["name"] not in wanted:
            continue
        if source.get("stale"):
            if source["name"] == "ffc":
                console.print(
                    "[yellow]Warning: ffc ADP was synced for a different league size; "
                    f"run `ffb season sync {status['season']} --source ffc`.[/yellow]"
                )
            elif source["name"] == "injuries":
                console.print(
                    f"[yellow]Warning: injuries has stale identity resolution; run "
                    f"`ffb season sync {status['season']} --source injuries`.[/yellow]"
                )
            elif source["name"] == "news":
                console.print(
                    f"[yellow]Warning: news has stale identity resolution; run "
                    f"`ffb season sync {status['season']} --source news`.[/yellow]"
                )
            else:
                console.print(
                    f"[yellow]Warning: {source['name']} has stale identity resolution; "
                    f"run `ffb season sync {status['season']} --rebuild`.[/yellow]"
                )
        if source["state"] == "ready":
            continue
        retained = (
            f"; using retained data from {source['last_success_at']}"
            if source["row_count"] and source["last_success_at"]
            else ""
        )
        error = f": {source['error']}" if source["error"] else ""
        console.print(
            f"[yellow]Warning: {source['name']} is {source['state']}{error}{retained}.[/yellow]"
        )


def _render_ros(report: dict, *, season: int, pos: str | None, limit: int) -> None:
    """Print ROS consensus, team playoff strength, and optional bye plan."""
    weeks = ",".join(str(week) for week in report["playoff_weeks"])
    title = f"{season} rest-of-season strategy" + (f" — {pos.upper()}" if pos else "")
    console.print(f"[yellow]{title}[/yellow] — playoff weeks {weeks}")
    table = Table(title=f"{season} ROS rankings")
    table.add_column("Rank", justify="right", style="cyan")
    table.add_column("Player")
    table.add_column("Pos", justify="center")
    table.add_column("Team", justify="center")
    table.add_column("Bye", justify="center", style="dim")
    table.add_column("ROS", justify="right", style="green")
    table.add_column("Playoff")
    table.add_column("Diff", justify="right")
    for row in report["players"][:limit]:
        table.add_row(
            str(row["rank"]),
            row["name"],
            row["position"] or "—",
            row["team"] or "—",
            _cell(row["bye"]),
            _num(row["ros"]),
            row["playoff"] or "—",
            _cell(row["playoff_difficulty"]),
        )
    console.print(table)
    if report["teams"]:
        strength = Table(title="Playoff schedule strength")
        strength.add_column("Diff", justify="right", style="cyan")
        strength.add_column("Team", justify="center")
        strength.add_column("Games", justify="right")
        strength.add_column("Opp DEF", justify="right")
        strength.add_column("Slate")
        for row in report["teams"]:
            strength.add_row(
                _cell(row["difficulty"]),
                row["team"],
                str(row["games"]),
                _num(row["avg_opp_def"]),
                row["matchups"] or "—",
            )
        console.print(strength)
    if report["bye_plan"]:
        console.print("[yellow]Bye-week plan[/yellow]")
        for group in report["bye_plan"]:
            names = ", ".join(_bye_plan_player_label(player) for player in group["players"])
            thin = (
                f" — thin {', '.join(group['thin_positions'])}" if group["thin_positions"] else ""
            )
            console.print(f"Week {group['bye']}: {names}{thin}")
    if not report["usage_available"]:
        console.print("[dim]Usage trends are not ingested; stash/buy-low flags omitted.[/dim]")


def _render_waivers(report: dict, *, season: int, week: int, limit: int) -> None:
    """Print waiver targets and the starters they are measured against."""
    console.print(
        f"[yellow]{season} week {week} waiver targets[/yellow] — "
        f"{report['free_agents']} free agents scored on rest-of-season consensus"
    )
    if report["candidates"]:
        table = Table(title="Waiver targets")
        table.add_column("Rank", justify="right", style="cyan")
        table.add_column("Player")
        table.add_column("Pos", justify="center")
        table.add_column("Team", justify="center")
        table.add_column("ROS", justify="right", style="green")
        table.add_column("Replaces")
        table.add_column("Gain", justify="right", style="green")
        for row in report["candidates"][:limit]:
            name = row["name"] + (f" ({row['injury']})" if row["injury"] else "")
            replaces = row["replaces"] or "empty"
            table.add_row(
                str(row["rank"]),
                name,
                row["position"] or "—",
                row["team"] or "—",
                _num(row["ros"]),
                f"{replaces} ({row['replaces_slot']}, {_num(row['replaces_ros'])})",
                f"+{row['gain']:.1f}",
            )
        console.print(table)
    else:
        console.print("No free agent beats a current starter on rest-of-season value.")
    starters = Table(title="Starters, weakest first")
    starters.add_column("Slot", justify="center", style="cyan")
    starters.add_column("Player")
    starters.add_column("ROS", justify="right")
    for row in report["starters"]:
        starters.add_row(row["slot"], row["name"] or "empty", _num(row["ros"]))
    console.print(starters)
    if not report["trending_available"]:
        console.print("[dim]Sleeper trending adds are not ingested; no trending boost.[/dim]")


def _bye_plan_player_label(player: dict) -> str:
    """Show IR/IL/BN for non-starters instead of collapsing every reserve to BN."""
    position = player.get("position") or "—"
    if player.get("starter"):
        return f"{player['name']} ({position})"
    slot = player.get("selected_position") or "BN"
    return f"{player['name']} ({position}, {slot})"


def _digest_player(row: dict) -> dict:
    """Map a stored roster row into the digest's player shape (no points)."""
    return {
        "player_key": row["player_key"],
        "full_name": row.get("full_name") or row.get("name"),
        "position": row.get("position") or row.get("primary_position"),
        "team": row.get("team") or row.get("nfl_team"),
        "selected_position": row.get("selected_position"),
        "matched": row.get("matched"),
    }


def _apply_digest_llm(report: dict, owners: HeadlineOwners) -> None:
    """Fill Haiku flags and Sonnet narrative when an API key is present.

    ``owners`` labels every player a headline names with who rosters them, so
    the narrative never files a rival's player under the user's team.
    """
    key = api_key_from_env()
    if key is None:
        report["llm"]["error"] = "LLM skipped (no ANTHROPIC_API_KEY / FFB_ANTHROPIC_API_KEY)."
        return
    try:
        flags = digest_mod.parse_haiku_flags(
            complete_claude(
                model=HAIKU_MODEL,
                system=haiku_system_prompt(),
                user=haiku_user_prompt(report, owners),
                api_key=key,
            )
        )
        report["roster"] = digest_mod.apply_flags(report["roster"], flags)
        report["watch"] = digest_mod.apply_flags(report["watch"], flags)
        report["llm"]["haiku"] = True
        report["narrative"] = digest_mod.parse_sonnet_narrative(
            complete_claude(
                model=SONNET_MODEL,
                system=sonnet_system_prompt(),
                user=sonnet_user_prompt(report, owners),
                api_key=key,
            )
        )
        report["llm"]["sonnet"] = bool(report["narrative"])
    except (httpx.HTTPError, ValueError) as exc:
        # ValueError covers a non-JSON body (json.JSONDecodeError) and any
        # malformed payload; the digest must still print headlines and labels.
        report["llm"]["error"] = f"LLM request failed: {exc}"


def _digest_player_label(player: dict) -> str:
    badge = player.get("flag") or injury_badge(player)
    slot = player.get("selected_position")
    bits = [player.get("full_name") or "—"]
    if player.get("position"):
        bits.append(str(player["position"]))
    if player.get("team"):
        bits.append(str(player["team"]))
    if slot:
        bits.append(str(slot))
    if badge:
        bits.append(str(badge))
    return "  ".join(bits)


def _render_digest(report: dict) -> None:
    """Print roster/watch headlines and optional narrative. No point totals."""
    week = report.get("week")
    title = f"Week {week} news digest" if week is not None else "News digest"
    team = report.get("team_name")
    console.print(f"[yellow]{title}[/yellow]" + (f" — {team}" if team else ""))
    if report.get("injury_as_of"):
        console.print(f"Injuries as of {report['injury_as_of']}")
    if report.get("news_as_of"):
        console.print(f"Headlines as of {report['news_as_of']}")
    if report["llm"].get("error"):
        console.print(f"[yellow]{report['llm']['error']}[/yellow]")
    if report.get("roster"):
        console.print("[bold]Roster[/bold]")
        for player in report["roster"]:
            console.print(_digest_player_label(player))
            if player.get("note"):
                console.print(f"  {player['note']}")
            for headline in player.get("headlines") or []:
                console.print(f"  - {headline['headline']}")
    if report.get("watch"):
        console.print("[bold]Watch[/bold] (unrostered mentions, not a waiver ranking)")
        for player in report["watch"]:
            console.print(_digest_player_label(player))
            if player.get("note"):
                console.print(f"  {player['note']}")
            for headline in player.get("headlines") or []:
                console.print(f"  - {headline['headline']}")
    if report.get("other_headlines"):
        console.print("[bold]Other headlines[/bold]")
        for headline in report["other_headlines"]:
            console.print(f"  - {headline['headline']}")
    if report.get("narrative"):
        label = f"Week {week} brief" if week is not None else "Brief"
        console.print(f"[bold]{label}[/bold]")
        console.print(report["narrative"])


def _render_lineup(report: dict, *, week: int, team_name: str) -> None:
    """Print current vs optimal starters, sit/start swaps, and close calls."""
    model = report.get("model") or "raw"
    console.print(f"[yellow]Week {week} sit/start[/yellow] ({model}) — {team_name}")
    console.print(
        f"Current {report['current_total']:.1f}   "
        f"Optimal {report['optimal_total']:.1f}   "
        f"Δ {report['delta']:+.1f}"
    )
    if report.get("injury_as_of"):
        console.print(f"Injuries as of {report['injury_as_of']}")
    table = Table(title=f"Week {week} lineup")
    table.add_column("Slot", justify="center")
    table.add_column("Current")
    table.add_column("Pts", justify="right", style="green")
    table.add_column("Optimal")
    table.add_column("Pts", justify="right", style="green")
    for pair in report["aligned"]:
        left = pair["current"]
        right = pair["optimal"]
        table.add_row(
            pair["slot"],
            _lineup_name(left) if left else "—",
            _num(left["points"]) if left else "—",
            _lineup_name(right) if right else "—",
            _num(right["points"]) if right else "—",
        )
    console.print(table)
    if report["start"] or report["sit"] or report["undecidable"]:
        for row in report["start"]:
            console.print(
                f"[green]Start[/green] {_lineup_name(row)} ({row['slot']}, {_num(row['points'])})"
            )
        for row in report["sit"]:
            console.print(
                f"[red]Sit[/red] {_lineup_name(row)} "
                f"({row['selected_position']}, {_num(row['points'])})"
            )
        for row in report["undecidable"]:
            console.print(
                f"[yellow]Undecidable[/yellow] {row['name']} ({row['slot']}; no weekly projection)"
            )
    else:
        console.print("[green]Stored lineup matches the weekly optimum.[/green]")
    for row in report["close_calls"]:
        if row.get("p_win") is not None:
            console.print(
                f"[yellow]Close[/yellow] start {row['versus']} over {row['name']}: "
                f"{row['p_win']:.0%}"
            )
            continue
        console.print(
            f"[yellow]Close[/yellow] {row['name']} {_num(row['points'])} vs "
            f"{row['versus']} ({row['slot']}, Δ {row['delta']:.1f})"
        )
    if report["missing_projections"]:
        names = ", ".join(row["name"] for row in report["missing_projections"][:8])
        more = "…" if len(report["missing_projections"]) > 8 else ""
        console.print(
            f"[yellow]⚠ {len(report['missing_projections'])} rostered player(s) "
            f"have no weekly projection: {names}{more}[/yellow]"
        )


def _row_ids(rows: list[dict]) -> set[str]:
    return {str(row.get("native_id") or "") for row in rows}


def _hindsight_matches_advice(report: dict) -> bool:
    if "hindsight_start" not in report or "hindsight_sit" not in report:
        return False
    return _row_ids(report.get("hindsight_start") or []) == _row_ids(
        report["start_misses"]
    ) and _row_ids(report.get("hindsight_sit") or []) == _row_ids(report["sit_misses"])


def _render_retro(report: dict) -> None:
    """Print recommended vs started actuals, sit/start hits, and source accuracy."""
    week = report["week"]
    console.print(f"[yellow]Week {week} retro[/yellow] — {report['team_name']}")
    console.print(
        f"Recommended {report['recommended_total']:.1f}   "
        f"Started {report['started_total']:.1f}   "
        f"Δ {report['delta']:+.1f}"
    )
    if "hindsight_total" in report:
        console.print(
            f"Hindsight {report['hindsight_total']:.1f}   "
            f"Started {report['hindsight_started_total']:.1f}   "
            f"Δ {report['hindsight_delta']:+.1f}"
        )
    matchup = report.get("matchup")
    if matchup:
        console.print(f"Scoreboard {matchup['user_points']:.1f}–{matchup['opponent_points']:.1f}")
    advice_swaps = (
        report["start_hits"] or report["start_misses"] or report["sit_hits"] or report["sit_misses"]
    )
    hindsight_start = report.get("hindsight_start") or []
    hindsight_sit = report.get("hindsight_sit") or []
    hindsight_swaps = hindsight_start or hindsight_sit
    if advice_swaps:
        for row in report["start_hits"]:
            console.print(
                f"[green]Start hit[/green] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
        for row in report["start_misses"]:
            console.print(
                f"[red]Start miss[/red] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
        for row in report["sit_hits"]:
            console.print(
                f"[green]Sit hit[/green] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
        for row in report["sit_misses"]:
            console.print(
                f"[red]Sit miss[/red] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
    elif not hindsight_swaps:
        console.print("[green]No sit/start swaps in the advice snapshot.[/green]")
    advice_ids = _row_ids(report["start_misses"]) | _row_ids(report["sit_misses"])
    for row in hindsight_start:
        if _row_ids([row]) <= advice_ids:
            continue
        console.print(
            f"[red]Hindsight start[/red] {row['name']} "
            f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
        )
    for row in hindsight_sit:
        if _row_ids([row]) <= advice_ids:
            continue
        console.print(
            f"[red]Hindsight sit[/red] {row['name']} "
            f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
        )
    if hindsight_swaps and _hindsight_matches_advice(report):
        console.print("[green]Advice matched hindsight.[/green]")
    if report["source_accuracy"]:
        table = Table(title=f"Week {week} source accuracy")
        table.add_column("Source")
        table.add_column("n", justify="right")
        table.add_column("MAE", justify="right")
        table.add_column("Bias", justify="right")
        for row in report["source_accuracy"]:
            table.add_row(
                row["source"],
                str(row["n"]),
                f"{row['mae']:.1f}",
                f"{row['bias']:+.1f}",
            )
        console.print(table)
    if report["missing_actuals"]:
        names = ", ".join(row["name"] for row in report["missing_actuals"][:8])
        more = "…" if len(report["missing_actuals"]) > 8 else ""
        console.print(
            f"[yellow]⚠ {len(report['missing_actuals'])} rostered player(s) "
            f"have no weekly actuals: {names}{more}[/yellow]"
        )


def _render_shadow(shadow: dict) -> None:
    """Print the calibrated lineup retro would have graded. Not part of the publish."""
    if shadow.get("warning"):
        console.print(f"[yellow]{shadow['warning']}[/yellow]")
    console.print(
        f"Shadow {shadow['model']} {shadow['recommended_total']:.1f}   "
        f"Started {shadow['started_total']:.1f}   "
        f"Δ {shadow['delta']:+.1f}"
    )
    if shadow["matches_advice"]:
        console.print("[green]Shadow matches the advice snapshot.[/green]")
    else:
        for row in shadow["start"]:
            console.print(
                f"[yellow]Shadow start[/yellow] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
        for row in shadow["sit"]:
            console.print(
                f"[yellow]Shadow sit[/yellow] {row['name']} "
                f"(actual {_num(row['actual'])}, proj {_num(row['projected'])})"
            )
    for row in shadow.get("close_calls") or []:
        console.print(
            f"Close call (1.5) {row['name']} vs {row['versus']} {row['slot']} ({row['delta']:.1f})"
        )
    for row in shadow.get("probability_close_calls") or []:
        console.print(
            f"Close call (p) {row['name']} vs {row['versus']} {row['slot']} "
            f"({row['p_win']:.0%} to be right, gap {row['delta']:.1f})"
        )


def _render_history(report: dict) -> None:
    """Print cross-week accuracy, regret, and Questionable decision hit rate."""
    leagues = ", ".join(report["leagues"]) or "no leagues"
    console.print(f"[yellow]{report['season']} retro history[/yellow] — {leagues}")
    for note in report.get("notes") or []:
        console.print(f"[yellow]{note}[/yellow]")
    accuracy = report["source_position_accuracy"]
    if accuracy:
        table = Table(title="Source × position")
        table.add_column("Source")
        table.add_column("Pos")
        table.add_column("n", justify="right")
        table.add_column("MAE", justify="right")
        table.add_column("Bias", justify="right")
        table.add_column("n ex-DNP", justify="right")
        table.add_column("MAE ex-DNP", justify="right")
        table.add_column("Bias ex-DNP", justify="right")
        for row in accuracy:
            table.add_row(
                row["source"],
                row["position"] or "—",
                str(row["n"]),
                f"{row['mae']:.2f}",
                f"{row['bias']:+.2f}",
                str(row["n_without_dnp"]),
                "—" if row["mae_without_dnp"] is None else f"{row['mae_without_dnp']:.2f}",
                "—" if row["bias_without_dnp"] is None else f"{row['bias_without_dnp']:+.2f}",
            )
        console.print(table)
    else:
        console.print("[yellow]No joined projections to score.[/yellow]")
    _print_hit_rate("Questionable starts", report["q_player_hit_rate"])
    _print_hit_rate("Decisions", report["decision_accuracy"])
    if report["regret_trend"]:
        table = Table(title="Regret")
        table.add_column("League")
        table.add_column("Week", justify="right")
        table.add_column("As of")
        table.add_column("Recommended", justify="right")
        table.add_column("Hindsight", justify="right")
        table.add_column("Regret", justify="right")
        for row in report["regret_trend"]:
            table.add_row(
                row["league_key"],
                str(row["week"]),
                row["generated_at"],
                f"{row['recommended_total']:.1f}",
                f"{row['hindsight_total']:.1f}",
                f"{row['regret']:+.1f}",
            )
        console.print(table)
    elif not report["weeks_without_actuals"] and not report.get("notes"):
        console.print("[yellow]No sit/start snapshot to score regret against.[/yellow]")
    if report["weeks_without_actuals"]:
        weeks = ", ".join(
            f"{row['league_key']} week {row['week']}" for row in report["weeks_without_actuals"]
        )
        console.print(f"[yellow]No actuals snapshot: {weeks}.[/yellow]")
    missing = report["missing_actuals"]
    if missing:
        console.print(f"[yellow]⚠ {len(missing)} ledger player(s) have no weekly actuals.[/yellow]")


def _print_hit_rate(label: str, rate: dict) -> None:
    console.print(
        f"{label} {_format_rate(rate, '')}; without DNP {_format_rate(rate, '_without_dnp')}"
    )


def _format_rate(rate: dict, suffix: str) -> str:
    hits = rate[f"hits{suffix}"]
    count = rate[f"n{suffix}"]
    hit_rate = rate[f"hit_rate{suffix}"]
    if hit_rate is None:
        return f"{hits}/{count}"
    return f"{hits}/{count} ({hit_rate:.0%})"


def _render_board(rows: list[dict], *, season: int, pos: str | None) -> None:
    title = f"{season} cheat sheet" + (f" — {pos.upper()}" if pos else "")
    table = Table(title=title)
    table.add_column("Rank", justify="right", style="cyan")
    table.add_column("Tier", justify="center")
    table.add_column("Player")
    table.add_column("Pos", justify="center")
    table.add_column("Team", justify="center")
    table.add_column("Bye", justify="center", style="dim")
    table.add_column("Proj", justify="right", style="green")
    table.add_column("VORP", justify="right", style="green")
    table.add_column("ADP", justify="right")
    # "+/−" = adp_rank − rank (positive = market drafts them later than we value).
    table.add_column("+/−", justify="right")

    for row in rows:
        table.add_row(
            str(row["rank"]),
            _cell(row["tier"]),
            row["name"],
            row["pos"] or "—",
            row["team"] or "—",
            _cell(row["bye"]),
            _num(row["points"]),
            _num(row["vorp"]),
            _num(row["adp"]),
            _value_delta(row),
        )
    console.print(table)


def _cell(value: object) -> str:
    return "—" if value is None else str(value)


def _num(value: object) -> str:
    return "—" if value is None else f"{value:.1f}"


def _lineup_name(row: dict) -> str:
    name = row["name"]
    badge = injury_badge(row)
    return f"{name} ({badge})" if badge else name


def _value_delta(row: dict) -> str:
    """``adp_rank − rank``: positive means the market drafts them later than we
    value them (a value pick); ``—`` when either rank is missing."""
    if row["adp_rank"] is None:
        return "—"
    delta = row["adp_rank"] - row["rank"]
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta}"


def _report_board_unmatched(rows: list[dict]) -> None:
    """Surface unresolved identities among the shown board players."""
    misses = [r for r in rows if not r["matched"]]
    if not misses:
        return
    names = ", ".join(r["name"] for r in misses[:8])
    more = "…" if len(misses) > 8 else ""
    console.print(
        f"[yellow]⚠ {len(misses)} shown player(s) unmatched to crosswalk "
        f"(source-only): {names}{more}[/yellow]"
    )


def _render(rows: list[dict], *, season: int, pos: str | None, sources: bool) -> None:
    title = f"{season} rankings" + (f" — {pos.upper()}" if pos else "")
    table = Table(title=title)
    table.add_column("Rank", justify="right", style="cyan")
    table.add_column("Player")
    table.add_column("Pos", justify="center")
    table.add_column("Team", justify="center")
    if sources:
        for source in _SOURCE_COLUMNS:
            table.add_column(source.capitalize(), justify="right")
        table.add_column("Consensus", justify="right", style="green")
        table.add_column("n", justify="right", style="dim")
    else:
        table.add_column("Proj (League)", justify="right", style="green")

    for row in rows:
        cells = [str(row["rank"]), row["full_name"], row["position"], row["team"] or "—"]
        if sources:
            for source in _SOURCE_COLUMNS:
                pts = row["source_points"].get(source)
                cells.append(f"{pts:.1f}" if pts is not None else "—")
            cells.append(f"{row['consensus']:.1f}")
            cells.append(str(row["n"]))
        else:
            cells.append(f"{row['consensus']:.1f}")
        table.add_row(*cells)
    console.print(table)


def _report_scoring_provenance(league: object) -> None:
    """Name the league whose rules scored this, and any rule we do not model."""
    provenance = league.scoring_provenance
    if provenance.startswith("configured-"):
        console.print("[dim]Scored with configured Yahoo league settings.[/dim]")
    elif provenance.startswith("partial-"):
        console.print(
            f"[yellow]Scored with {getattr(league, 'league_key', provenance)}'s own "
            "settings, which the pipeline models only in part.[/yellow]"
        )
    else:
        console.print("[yellow]Scored with mock fixture league settings.[/yellow]")
    unmodeled = getattr(league, "unmodeled_scoring", ())
    if unmodeled:
        console.print(
            f"[yellow]⚠ Not modeled (no projection source emits these stats): "
            f"{', '.join(unmodeled)}.[/yellow]"
        )


def _report_unmatched(rows: list[dict]) -> None:
    """Surface unresolved identities among shown players (never silently drop)."""
    misses = [r for r in rows if not r["matched"]]
    if not misses:
        return
    names = ", ".join(r["full_name"] for r in misses[:8])
    more = "…" if len(misses) > 8 else ""
    console.print(
        f"[yellow]⚠ {len(misses)} shown player(s) unmatched to crosswalk "
        f"(source-only): {names}{more}[/yellow]"
    )


if __name__ == "__main__":
    app()
