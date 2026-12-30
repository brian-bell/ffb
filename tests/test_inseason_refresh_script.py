"""scripts/inseason-refresh.sh gates bundle-dependent steps on tracker freshness."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "inseason-refresh.sh"
SLEEPER_KEY = "sleeper:42"
YAHOO_KEY = "yahoo:470.l.999999"
STALE_EXIT = 3


def _refresh(
    tmp_path: Path,
    leagues: list[dict],
    *args: str,
    via_make: bool = False,
    fail_command: str = "",
    failure_output: str = "",
    yahoo_actuals: bool = False,
    inseason: dict | None = None,
    default_league: str | None = YAHOO_KEY,
    explicit_yahoo: str | None = None,
    uv_output: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run a copy of the script (or ``make refresh``) with fake curl and uv.

    The fake uv records the command, then returns the selected CLI failure.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / SCRIPT.name
    shutil.copy(SCRIPT, script)
    shutil.copy(REPO / "Makefile", tmp_path / "Makefile")
    (tmp_path / "state.json").write_text(json.dumps({"season": "2026", "week": 4}))
    (tmp_path / "leagues.json").write_text(
        json.dumps({"default_league": default_league, "leagues": leagues})
    )
    (tmp_path / "inseason.json").write_text(json.dumps(inseason or {"cards": {}}))
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        "for last; do :; done\n"
        'case "$last" in\n'
        f'  */state/nfl) cat "{tmp_path}/state.json" ;;\n'
        f'  */api/leagues) cat "{tmp_path}/leagues.json" ;;\n'
        f'  */api/inseason\\?*) cat "{tmp_path}/inseason.json" ;;\n'
        f"  */api/actuals\\?*) exit {0 if yahoo_actuals else 22} ;;\n"
        "  *) exit 22 ;;\n"
        "esac\n"
    )
    uv = bin_dir / "uv"
    uv.write_text(
        f'#!/usr/bin/env bash\nshift 3\necho "$*" >>"{tmp_path}/uv.log"\n'
        'if [ "$*" = "$FFB_TEST_FAIL" ]; then\n'
        '  printf "%s\\n" "$FFB_TEST_FAILURE_OUTPUT" >&2; exit 1\n'
        'fi\nprintf "%s\\n" "$FFB_TEST_UV_OUTPUT"\n'
    )
    for fake in (curl, uv):
        fake.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FFB_ENV_FILE": str(tmp_path / "missing.env"),
        "FFB_TRACKER_URL": "https://tracker.test",
        "FFB_TRACKER_API_KEY": "sekrit",
        "FFB_SLEEPER_LEAGUE_ID": "42",
        "FFB_SLEEPER_USER_ID": "7",
        "ANTHROPIC_API_KEY": "fictional-anthropic-token",
        "FFB_TEST_FAIL": fail_command,
        "FFB_TEST_FAILURE_OUTPUT": failure_output,
        "FFB_TEST_UV_OUTPUT": uv_output,
    }
    if explicit_yahoo is not None:
        env["FFB_YAHOO_LEAGUE_KEY"] = explicit_yahoo
    if via_make:
        command = ["make", "-s", "refresh", f"ARGS={' '.join(args)}"]
    else:
        command = ["bash", str(script), *args]
    return subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )


def _dry_run(tmp_path: Path, leagues: list[dict], *args: str) -> str:
    result = _refresh(tmp_path, leagues, "--dry-run", *args)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _ran(tmp_path: Path) -> list[str]:
    log = tmp_path / "uv.log"
    return log.read_text().splitlines() if log.exists() else []


def _league(key: str, synced_at: datetime, week: int = 4) -> dict:
    return {
        "league_key": key,
        "current_week": week,
        "synced_at": synced_at.isoformat().replace("+00:00", "Z"),
    }


def _fresh(key: str) -> dict:
    return _league(key, datetime.now(UTC))


SLEEPER_SYNC = "would run: ffb league sync 2026 --league sleeper"
YAHOO_COMMANDS = [
    "league sync 2026 --from-tracker",
    "ros 2026 --league yahoo --publish",
    "lineup 2026 --week 4 --league yahoo --force --publish",
    "digest 2026 --league yahoo --publish",
]
SLEEPER_COMMANDS = [
    "league sync 2026 --league sleeper",
    "ros 2026 --league sleeper --publish",
    "lineup 2026 --week 4 --league sleeper --force --publish",
    "digest 2026 --league sleeper --publish",
    "waivers 2026 --league sleeper --publish",
]
SYNC = "season sync 2026 --week 4 --refresh"
SUNDAY_SYNC = (
    "season sync 2026 --week 4 --source projections --source injuries --source news --refresh"
)
YAHOO_WAIVERS = "waivers 2026 --league yahoo --from-tracker --publish"
YAHOO_RETRO = "retro 2026 --week 3 --league yahoo --publish"
SLEEPER_BACKFILL = "league sync 2026 --league sleeper --week 3"
SLEEPER_RETRO = "retro 2026 --week 3 --league sleeper --from-matchups --publish"
RERUN = 'make refresh ARGS="--skip-sync --yahoo-only --week 4"'
STALE_BUNDLES = pytest.mark.parametrize(
    "stale",
    [
        [_league(YAHOO_KEY, datetime.now(UTC) - timedelta(days=1))],
        [_league(YAHOO_KEY, datetime.now(UTC), week=3)],
        [],
    ],
    ids=["yesterday", "last-week", "missing"],
)


@pytest.mark.parametrize(
    "leagues",
    [
        [_league(SLEEPER_KEY, datetime.now(UTC) - timedelta(days=2))],
        [_league(SLEEPER_KEY, datetime.now(UTC), week=3)],
        [],
    ],
    ids=["yesterday", "last-week", "missing"],
)
def test_a_stale_or_missing_sleeper_bundle_is_re_posted(tmp_path, leagues):
    out = _dry_run(tmp_path, leagues)
    assert f"{SLEEPER_SYNC} --push\n" in out


def test_a_fresh_sleeper_bundle_is_left_alone(tmp_path):
    out = _dry_run(tmp_path, [_fresh(SLEEPER_KEY)])
    assert "bundle Sleeper: week 4" in out
    assert f"{SLEEPER_SYNC}\n" in out
    assert "--push" not in out


@STALE_BUNDLES
def test_dry_run_reports_the_yahoo_steps_a_stale_bundle_would_skip(tmp_path, stale):
    out = _dry_run(tmp_path, [*stale, _fresh(SLEEPER_KEY)])
    for command in YAHOO_COMMANDS:
        assert f"would skip: ffb {command}\n" in out
        assert f"would run: ffb {command}" not in out
    assert "would run: ffb season sync 2026 --week 4 --refresh\n" in out
    assert "would run: ffb ros 2026 --league sleeper --publish\n" in out
    assert RERUN in out


@STALE_BUNDLES
def test_a_stale_yahoo_bundle_publishes_no_yahoo_cards(tmp_path, stale):
    result = _refresh(tmp_path, [*stale, _fresh(SLEEPER_KEY)])
    assert result.returncode == STALE_EXIT, result.stderr
    ran = _ran(tmp_path)
    assert not set(YAHOO_COMMANDS) & set(ran)
    assert "season sync 2026 --week 4 --refresh" in ran
    assert "digest 2026 --league sleeper --publish" in ran
    assert "waivers 2026 --league sleeper --publish" in ran
    assert result.stdout.rstrip().endswith(RERUN)


def test_make_refresh_reports_a_stale_yahoo_bundle_as_handled(tmp_path):
    # make cannot forward exit 3, so the target treats it as success and the
    # trailing next: line is the signal.
    result = _refresh(tmp_path, [_fresh(SLEEPER_KEY)], via_make=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip().endswith(RERUN)
    assert not set(YAHOO_COMMANDS) & set(_ran(tmp_path))


@pytest.mark.parametrize(
    "output",
    [
        "failed espn: upstream returned HTTP 503",
        "failed ffc: no usable rows\nfailed crosswalk: upstream returned HTTP 503",
        "Error: unable to open the season database",
    ],
)
def test_a_non_adp_season_failure_stops_publication(tmp_path, output):
    # FFB-32 finding 2: accept only an isolated ADP refresh failure.
    result = _refresh(
        tmp_path,
        [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)],
        via_make=True,
        fail_command=SYNC,
        failure_output=output,
    )
    assert result.returncode != 0
    assert "FAIL sync" in result.stdout
    assert _ran(tmp_path) == [SYNC]


def test_missing_adp_does_not_require_a_second_refresh(tmp_path):
    # FFB-32 finding 2: retain the other refreshed data and continue in this invocation.
    result = _refresh(
        tmp_path,
        [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)],
        fail_command=SYNC,
        failure_output=(
            "ready crosswalk: 29701 row(s), 29701 matched\n"
            "ready sleeper: 892 row(s), 891 matched\n"
            "ready espn: 813 row(s), 810 matched\n"
            "failed ffc: FFC returned no usable rows\n"
            "ready schedule: 272 row(s), 272 matched\n"
            "ready injuries: 422 row(s), 421 matched\n"
            "ready news: 50 row(s), 26 matched\n"
            "ready sleeper:week:4: 717 row(s), 712 matched\n"
            "ready espn:week:4: 458 row(s), 457 matched"
        ),
    )
    assert result.returncode == 0, result.stdout
    assert "WARN sync: ADP refresh failed" in result.stdout
    ran = _ran(tmp_path)
    assert ran.count(SYNC) == 1
    assert set(YAHOO_COMMANDS + SLEEPER_COMMANDS) <= set(ran)


@pytest.mark.parametrize(
    ("flags", "expected_yahoo", "expected_sleeper", "sync"),
    [
        ([], YAHOO_COMMANDS, SLEEPER_COMMANDS, SYNC),
        (
            ["--week-roll"],
            [YAHOO_COMMANDS[0], YAHOO_RETRO, *YAHOO_COMMANDS[1:], YAHOO_WAIVERS],
            [SLEEPER_COMMANDS[0], SLEEPER_BACKFILL, SLEEPER_RETRO, *SLEEPER_COMMANDS[1:]],
            SYNC,
        ),
        (["--sunday"], [*YAHOO_COMMANDS, YAHOO_WAIVERS], SLEEPER_COMMANDS, SUNDAY_SYNC),
    ],
    ids=["thu-sat", "wednesday", "sunday"],
)
def test_one_daily_command_runs_each_leagues_steps(
    tmp_path, flags, expected_yahoo, expected_sleeper, sync
):
    # FFB-32 finding 2 and the existing Yahoo pool-capture cadence.
    result = _refresh(
        tmp_path, [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)], *flags, yahoo_actuals=True
    )
    assert result.returncode == 0, result.stdout
    ran = _ran(tmp_path)
    assert ran[0] == sync
    assert [command for command in ran if command in expected_yahoo] == expected_yahoo
    assert [command for command in ran if command in expected_sleeper] == expected_sleeper
    assert len(ran) == 1 + len(expected_yahoo) + len(expected_sleeper)
    assert "dashboard Yahoo" in result.stdout
    assert "dashboard Sleeper" in result.stdout


@pytest.mark.parametrize(
    ("fail_command", "label", "still_runs", "blocked"),
    [
        (YAHOO_COMMANDS[0], "yahoo-league", SLEEPER_COMMANDS + [SLEEPER_RETRO], YAHOO_COMMANDS[1:]),
        (
            SLEEPER_COMMANDS[0],
            "sleeper-league",
            YAHOO_COMMANDS + [YAHOO_WAIVERS],
            SLEEPER_COMMANDS[1:],
        ),
        (SLEEPER_BACKFILL, "sleeper-backfill", YAHOO_COMMANDS + SLEEPER_COMMANDS, [SLEEPER_RETRO]),
        (YAHOO_WAIVERS, "yahoo-waivers", YAHOO_COMMANDS + SLEEPER_COMMANDS, []),
    ],
    ids=["yahoo-sync", "sleeper-sync", "sleeper-backfill", "yahoo-pool"],
)
def test_partial_failure_is_reported_without_blocking_independent_work(
    tmp_path, fail_command, label, still_runs, blocked
):
    # FFB-32 finding 2: one league's failure must not suppress the other's cards.
    result = _refresh(
        tmp_path,
        [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)],
        "--week-roll",
        fail_command=fail_command,
    )
    assert result.returncode == 1
    assert f"FAIL {label}:" in result.stdout
    ran = _ran(tmp_path)
    assert set(still_runs) <= set(ran)
    assert not set(blocked) & set(ran)


def test_allow_stale_keeps_publishing_from_a_stale_yahoo_bundle(tmp_path):
    result = _refresh(tmp_path, [_fresh(SLEEPER_KEY)], "--allow-stale")
    assert result.returncode == 0, result.stderr
    assert set(YAHOO_COMMANDS) <= set(_ran(tmp_path))


def test_yahoo_only_rerun_touches_nothing_but_yahoo(tmp_path):
    result = _refresh(
        tmp_path,
        [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)],
        "--skip-sync",
        "--yahoo-only",
        "--week-roll",
    )
    assert result.returncode == 0, result.stderr
    ran = _ran(tmp_path)
    assert ran == [*YAHOO_COMMANDS, YAHOO_WAIVERS]
    assert "dashboard Sleeper" not in result.stdout
    assert "dashboard Yahoo" in result.stdout


def test_a_dashboard_larger_than_one_argument_still_prints(tmp_path):
    # Linux caps a single argv/env string at 128 KiB; the view must not ride in one.
    envelope = {"week": 4, "generated_at": "2026-10-15T07:30:00Z", "note": "x" * 300_000}
    big = {"actuals_available": {"3": True}, "cards": {"lineup": {"envelope": envelope}}}
    result = _refresh(tmp_path, [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)], inseason=big)
    assert result.returncode == 0, result.stderr
    assert "dashboard Yahoo: actuals weeks ['3']" in result.stdout
    assert "lineup  week 4  generated 2026-10-15T07:30:00Z" in result.stdout


@pytest.mark.parametrize("explicit_yahoo", [None, "470.l.999998"])
def test_refresh_uses_explicit_or_discovered_yahoo_without_logging_key(tmp_path, explicit_yahoo):
    """choose the private Yahoo league without printing the directory key."""
    selected = "yahoo:470.l.999998"
    result = _refresh(
        tmp_path,
        [_fresh(selected), _fresh(SLEEPER_KEY)],
        "--skip-sync",
        default_league=selected if explicit_yahoo is None else YAHOO_KEY,
        explicit_yahoo=explicit_yahoo,
    )
    assert result.returncode == 0, result.stderr
    assert set(YAHOO_COMMANDS) <= set(_ran(tmp_path))
    assert selected not in result.stdout + result.stderr


def test_refresh_requires_a_yahoo_default_before_running_cli_steps(tmp_path):
    """a missing private default must not target a hardcoded league."""
    result = _refresh(tmp_path, [_fresh(SLEEPER_KEY)], default_league=None)
    assert result.returncode == 1
    assert "set FFB_YAHOO_LEAGUE_KEY" in result.stderr
    assert _ran(tmp_path) == []


@pytest.mark.parametrize("failure", [False, True])
def test_refresh_redacts_private_values_from_child_output(tmp_path, failure):
    # FFB-30 privacy requirements apply to errors as well as success summaries.
    values = (YAHOO_KEY, "470.l.999999", "sekrit", "https://tracker.test")
    output = f"Synced configured league {' '.join(values)}"
    result = _refresh(
        tmp_path,
        [_fresh(YAHOO_KEY), _fresh(SLEEPER_KEY)],
        "--skip-sync",
        "--yahoo-only",
        uv_output=output if not failure else "",
        fail_command=YAHOO_COMMANDS[0] if failure else "",
        failure_output=output if failure else "",
    )
    assert result.returncode == int(failure), result.stderr
    assert "Synced configured league [redacted] [redacted] [redacted] [redacted]" in result.stdout
    log = next((tmp_path / "data" / "refresh-logs").glob("*.log")).read_text()
    assert all(value not in result.stdout + log + result.stderr for value in values)


def test_week_roll_stale_recovery_keeps_the_day_flag(tmp_path):
    result = _refresh(tmp_path, [_fresh(SLEEPER_KEY)], "--week-roll", yahoo_actuals=True)
    assert result.returncode == STALE_EXIT
    assert not set([*YAHOO_COMMANDS, YAHOO_RETRO, YAHOO_WAIVERS]) & set(_ran(tmp_path))
    assert result.stdout.rstrip().endswith(
        'make refresh ARGS="--skip-sync --yahoo-only --week 4 --week-roll"'
    )


def test_hard_failure_is_not_masked_by_stale_yahoo_exit(tmp_path):
    result = _refresh(
        tmp_path,
        [_fresh(SLEEPER_KEY)],
        via_make=True,
        fail_command=SLEEPER_COMMANDS[0],
    )
    assert result.returncode != 0
    assert "FAIL sleeper-league:" in result.stdout
    assert result.stdout.rstrip().endswith(RERUN)
