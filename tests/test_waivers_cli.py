"""``ffb waivers``: Sleeper free agents vs the weakest starters, rendered and published.

Yahoo pools are covered in ``test_waivers_yahoo_cli``.
"""

import json

from ffb.cli import app
from ffb.snapshot import SnapshotCache
from ffb.sources import crosswalk, schedule
from ffb.store import Store

from .cli_plain import PlainCliRunner
from .test_publish_cli import ENVELOPE_KEYS, _capture, _tracker
from .test_sleeper_lineup_cli import SYNC, _seed_store, _weekly_row

runner = PlainCliRunner()
WAIVERS = ["waivers", "2026", "--league", "sleeper"]


def _season(*args, **kwargs):
    return _weekly_row(*args, **kwargs, scope="season")


def _waiver_env(tmp_path):
    env = _seed_store(tmp_path)
    store = Store(env["FFB_DB_PATH"])
    store.upsert_projections(
        [
            _season("12626", "Derrick Henry", "RB", "BAL", "3198", {"rush_yd": 1500.0}),
            _season("rb-low", "Slow Back", "RB", "KCC", "slow", {"rush_yd": 200.0}),
            _season("rb-ok", "Okay Runner", "RB", "CHI", "rb-ok", {"rush_yd": 600.0}),
            _season("13971", "Ja'Marr Chase", "WR", "CIN", "7564", {"rec": 90.0, "rec_yd": 1200.0}),
            _season("wr-flex", "Flex Filler", "WR", "CHI", "flex", {"rec": 30.0, "rec_yd": 300.0}),
            _season("wr-ok", "Okay Receiver", "WR", "DAL", "wr-ok", {"rec": 40.0, "rec_yd": 400.0}),
            _season("wr-deep", "Deep Bench", "WR", "NYJ", "flex2", {"rec": 10.0, "rec_yd": 100.0}),
            _season("te-ok", "Okay Tightend", "TE", "DET", "te-ok", {"rec": 30.0, "rec_yd": 300.0}),
            _season("qb-test", "Test Quarterback", "QB", "PIT", "qb-test", {"pass_td": 20.0}),
            _season("10976", "Justin Tucker", "K", "BAL", "1264", {"xpm": 30.0}),
            _season("def:SFO", "49ers", "DEF", "SFO", "SF", {"sack": 30.0}),
            _season("fa-rb", "Waiver Back", "RB", "ATL", "fa-rb", {"rush_yd": 900.0}),
            _season("fa-wr", "Waiver Dud", "WR", "ATL", "fa-wr", {"rec": 1.0, "rec_yd": 5.0}),
        ]
    )
    store.close()
    result = runner.invoke(app, SYNC, env=env)
    assert result.exit_code == 0, result.output
    return env


def test_waivers_lists_free_agents_that_beat_a_weakest_starter(tmp_path):
    env = _waiver_env(tmp_path)
    result = runner.invoke(app, WAIVERS, env=env)
    assert result.exit_code == 0, result.output
    assert "Waiver Back" in result.output
    assert "Deep Bench" in result.output  # the flex starter he would replace
    assert "Waiver Dud" not in result.output
    assert "Derrick Henry" not in result.output.split("Starters, weakest first")[0]


def test_waivers_refuses_pool_flags_on_a_sleeper_league(tmp_path):
    env = _waiver_env(tmp_path)
    for flag in (["--from-tracker"], ["--fixture", "pool.json"]):
        result = runner.invoke(app, [*WAIVERS, *flag], env=env)
        assert result.exit_code == 1
        assert "apply to Yahoo leagues" in result.output


def test_waivers_publish_posts_the_full_report_to_the_sleeper_slot(tmp_path, monkeypatch):
    env = _tracker(_waiver_env(tmp_path))
    posted = _capture(monkeypatch)
    result = runner.invoke(app, [*WAIVERS, "--limit", "1", "--publish"], env=env)
    assert result.exit_code == 0, result.output
    assert "Published waivers week 2" in result.output
    (call,) = posted
    assert "/api/inseason/waivers?league=sleeper%3A" in call["url"]
    envelope = call["body"]
    assert set(envelope) == ENVELOPE_KEYS
    assert envelope["kind"] == "waivers"
    assert envelope["week"] == 2
    assert envelope["team_name"] == "Iron City Owls"
    assert set(envelope["context"]) == {"league_synced_at", "projection_sources"}
    assert envelope["context"]["projection_sources"] == ["sleeper"]
    report = envelope["report"]
    assert report["candidates"][0]["name"] == "Waiver Back"
    assert report["candidates"][0]["replaces"] == "Deep Bench"
    assert report["trending_available"] is False


def test_named_reports_and_source_status_work_without_a_default(tmp_path):
    """Selecting a report league must also select the league for source checks.

    FFB-32 finding 3 removes the requirement to configure a default for explicit Yahoo reads.
    """
    from .test_lineup_cli import FIXTURE, XWALK

    env = _waiver_env(tmp_path)
    yahoo = tmp_path / "yahoo.json"
    payload = json.loads(FIXTURE.read_text().replace("1.l.sit", "470.l.999998"))
    payload["league"]["season"] = 2026
    yahoo.write_text(json.dumps(payload))
    synced = runner.invoke(app, ["league", "sync", "2026", "--fixture", str(yahoo)], env=env)
    assert synced.exit_code == 0, synced.output

    cache = SnapshotCache(tmp_path / "snapshots")
    cache.put_json(crosswalk.snapshot_key(), json.loads(XWALK.read_text()))
    games = json.loads((FIXTURE.parent / "schedule_sample.json").read_text())
    cache.put_json(
        schedule.snapshot_key(2026),
        [game | {"season": 2026} for game in games if isinstance(game, dict)],
    )
    result = runner.invoke(
        app, ["season", "sync", "2026", "--offline", "--source", "schedule"], env=env
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert "ready schedule:" in result.output

    configured = {**env, "FFB_YAHOO_LEAGUE_KEY": "470.l.999999"}
    for command in ("lineup", "ros", "waivers", "digest"):
        result = runner.invoke(app, [command, "2026", "--league", "sleeper"], env=env)
        assert result.exit_code == 0, (command, result.output, result.exception)
    for selection, options in (("yahoo:470.l.999998", configured), ("yahoo", env)):
        result = runner.invoke(app, ["ros", "2026", "--league", selection], env=options)
        assert result.exit_code == 0, (result.output, result.exception)
    for options in (env, configured):
        for command in (["rankings"], ["board", "export"]):
            result = runner.invoke(app, [*command, "2026"], env=options)
            assert result.exit_code == 1
            assert "FFB_YAHOO_LEAGUE_KEY" in result.output
            assert "yahoo:470.l.999998" in result.output
        result = runner.invoke(app, ["season", "status", "2026"], env=options)
        assert result.exit_code == 0, (result.output, result.exception)
        assert "FFB_YAHOO_LEAGUE_KEY" in result.output
        machine = runner.invoke(app, ["season", "status", "2026", "--json"], env=options)
        assert machine.exit_code == 0, (machine.output, machine.exception)
        status = json.loads(machine.output)
        assert status["league"]["state"] == "ambiguous"
        assert {source["name"]: source["state"] for source in status["sources"]}[
            "schedule"
        ] == "ready"

    for selection in ("yahoo", "yahoo:470.l.999998"):
        result = runner.invoke(app, ["lineup", "2026", "--league", selection], env=env)
        assert result.exit_code == 1
        assert "No weekly projection sources for 2026 week 1" in result.output
    assert not cache.has("lineup/yahoo_470.l.999998/2026_week1")
    result = runner.invoke(app, ["ros", "2026", "--league", "yahoo"], env=configured)
    assert result.exit_code == 1
    assert "yahoo:470.l.999998" in result.output
    assert "--league" in result.output
    assert "470.l.999999" not in result.output
