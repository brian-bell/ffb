"""Closed WeeklyActualsBundle v1 contract."""

import copy
import json
from pathlib import Path

import pytest

from ffb.actuals import parse_actuals

FIXTURE = Path(__file__).parent / "fixtures" / "weekly_actuals_minimal.json"


def _bundle(**changes):
    data = json.loads(FIXTURE.read_text())
    data.update(changes)
    return data


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema_version": 3}, "schema_version"),
        ({"source": "grok"}, "source"),
        ({"extra": "typo"}, "unknown"),
        ({"matchups": []}, "matchups"),
    ],
)
def test_actuals_rejects_closed_schema_and_incomplete_scoreboard(change, message):
    with pytest.raises(ValueError, match=message):
        parse_actuals(_bundle(**change), season=2024)


def test_actuals_accepts_a_sleeper_source():
    bundle = parse_actuals(_bundle(source="sleeper"), season=2024)
    assert bundle.data["source"] == "sleeper"


def test_actuals_accepts_the_committed_minimal_fixture():
    bundle = parse_actuals(json.loads(FIXTURE.read_text()), season=2024)
    assert bundle.league["week"] == 1
    assert bundle.league["season"] == 2024
    assert len(bundle.matchups) == 1
    assert len(bundle.players) == 7


def test_actuals_rejects_season_mismatch():
    with pytest.raises(ValueError, match="season"):
        parse_actuals(_bundle(), season=2026)


def test_actuals_rejects_non_utc_timestamp():
    data = _bundle()
    data["synced_at"] = "2026-09-16T16:00:00-04:00"
    with pytest.raises(ValueError, match="UTC"):
        parse_actuals(data, season=2024)


def test_actuals_rejects_matchup_week_mismatch():
    data = _bundle()
    data["matchups"][0]["week"] = 2
    with pytest.raises(ValueError, match="week"):
        parse_actuals(data, season=2024)


def test_actuals_rejects_duplicate_player_ids():
    data = _bundle()
    data["players"].append(copy.deepcopy(data["players"][0]))
    with pytest.raises(ValueError, match="native player IDs"):
        parse_actuals(data, season=2024)


def test_actuals_rejects_player_team_outside_scoreboard():
    data = _bundle()
    data["players"][0]["team_key"] = "1.l.sit.t.9"
    with pytest.raises(ValueError, match="team"):
        parse_actuals(data, season=2024)


def test_actuals_rejects_odd_team_count():
    data = _bundle()
    data["league"]["num_teams"] = 3
    with pytest.raises(ValueError, match="even"):
        parse_actuals(data, season=2024)


def test_actuals_rejects_non_finite_points():
    data = _bundle()
    data["players"][0]["points"] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        parse_actuals(data, season=2024)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["league"].__setitem__("league_id", ""),
        lambda data: data["league"].__setitem__("name", ""),
        lambda data: data["matchups"][0].__setitem__("matchup_id", ""),
        lambda data: data["matchups"][0]["teams"][0].__setitem__("team_key", ""),
        lambda data: data["players"][0].__setitem__("native_id", ""),
        lambda data: data["players"][0].__setitem__("native_player_key", ""),
        lambda data: data["players"][0].__setitem__("name", ""),
        lambda data: data["players"][0].__setitem__("selected_position", ""),
    ],
)
def test_actuals_rejects_empty_strings_like_the_worker(mutate):
    data = _bundle()
    mutate(data)
    with pytest.raises(ValueError, match="string"):
        parse_actuals(data, season=2024)


@pytest.mark.parametrize(
    "value",
    [
        "2026-09-16T16:00:00-00:00",
        "2026-09-16 16:00:00Z",
        "2026-09-16T16:00:00",
        "2026-09-16T16:00:00+0000",
    ],
)
def test_actuals_timestamp_matches_worker_strictness(value):
    """The Worker accepts only `...T..Z` or `...+00:00`; Python must agree."""
    data = _bundle()
    data["synced_at"] = value
    with pytest.raises(ValueError, match="UTC"):
        parse_actuals(data, season=2024)


@pytest.mark.parametrize("value", ["2026-09-16T16:00:00Z", "2026-09-16T16:00:00.250+00:00"])
def test_actuals_accepts_worker_shaped_timestamps(value):
    data = _bundle()
    data["synced_at"] = value
    parse_actuals(data, season=2024)


def _v1_actuals():
    """A schema-v1 actuals payload: pre-cutover identity spelling."""
    data = _bundle()
    data["schema_version"] = 1
    for player in data["players"]:
        player["yahoo_player_id"] = player.pop("native_id")
        player["yahoo_player_key"] = player.pop("native_player_key")
    return data


def test_parse_actuals_upgrades_schema_v1_identity_fields():
    """v1 actuals at rest in KV or a snapshot still read, normalized to v2."""
    bundle = parse_actuals(_v1_actuals(), season=2024)
    assert bundle.data["schema_version"] == 2
    assert bundle.players
    for player in bundle.players:
        assert "yahoo_player_id" not in player
        assert player["native_id"] and player["native_player_key"]


def test_parse_actuals_rejects_a_payload_mixing_v1_and_v2_identity_fields():
    data = _v1_actuals()
    data["players"][0]["native_id"] = "collide"
    with pytest.raises(ValueError, match="mix schema-v1 and schema-v2"):
        parse_actuals(data, season=2024)


def _sleeper_bye_bundle():
    """Four-team Sleeper week: one pairing and two bye teams with player rows."""
    return {
        "schema_version": 2,
        "source": "sleeper",
        "synced_at": "2026-12-16T16:00:00Z",
        "league": {
            "league_id": "1000000000000000042",
            "league_key": "sleeper:1000000000000000042",
            "name": "Harbor After Hours",
            "season": 2026,
            "week": 15,
            "num_teams": 4,
        },
        "matchups": [
            {
                "matchup_id": "1",
                "week": 15,
                "teams": [
                    {"team_key": "sleeper:1000000000000000042.t.6", "points": 132.88},
                    {"team_key": "sleeper:1000000000000000042.t.11", "points": 111.6},
                ],
            }
        ],
        "players": [
            {
                "native_id": "r6",
                "native_player_key": "sleeper:r6",
                "name": "Paired Starter",
                "team_key": "sleeper:1000000000000000042.t.6",
                "selected_position": "QB",
                "points": 20.0,
            },
            {
                "native_id": "r11",
                "native_player_key": "sleeper:r11",
                "name": "Paired Opponent",
                "team_key": "sleeper:1000000000000000042.t.11",
                "selected_position": "QB",
                "points": 18.0,
            },
            {
                "native_id": "r1",
                "native_player_key": "sleeper:r1",
                "name": "Bye Starter",
                "team_key": "sleeper:1000000000000000042.t.1",
                "selected_position": "QB",
                "points": 10.0,
            },
            {
                "native_id": "r7",
                "native_player_key": "sleeper:r7",
                "name": "Other Bye",
                "team_key": "sleeper:1000000000000000042.t.7",
                "selected_position": "QB",
                "points": 12.0,
            },
        ],
    }


def test_actuals_accepts_a_sleeper_bye_week_bundle():
    bundle = parse_actuals(_sleeper_bye_bundle(), season=2026)
    assert len(bundle.matchups) == 1
    assert {row["team_key"] for row in bundle.players} == {
        "sleeper:1000000000000000042.t.6",
        "sleeper:1000000000000000042.t.11",
        "sleeper:1000000000000000042.t.1",
        "sleeper:1000000000000000042.t.7",
    }


@pytest.mark.parametrize("source", ["yahoo", "fixture"])
def test_actuals_accepts_yahoo_or_fixture_bundle_with_unpaired_teams(source):
    data = _sleeper_bye_bundle()
    data["source"] = source
    bundle = parse_actuals(data, season=2026)
    assert bundle.data["source"] == source
    assert len(bundle.matchups) == 1


def test_actuals_rejects_sleeper_bye_week_missing_a_team():
    data = _sleeper_bye_bundle()
    data["players"] = [row for row in data["players"] if not row["team_key"].endswith(".t.7")]
    with pytest.raises(ValueError, match="team"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_sleeper_bye_week_with_an_extra_team():
    data = _sleeper_bye_bundle()
    data["players"].append(
        {
            "native_id": "extra",
            "native_player_key": "sleeper:extra",
            "name": "Unknown",
            "team_key": "sleeper:1000000000000000042.t.99",
            "selected_position": "BN",
            "points": 0.0,
        }
    )
    with pytest.raises(ValueError, match="team"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_sleeper_bundle_with_zero_matchups():
    data = _sleeper_bye_bundle()
    data["matchups"] = []
    with pytest.raises(ValueError, match="matchups"):
        parse_actuals(data, season=2026)


def _yahoo_week16_bundle():
    """Ten-team Yahoo playoff week: four pairings and two unpaired bye teams."""
    paired = [
        ("1", "470.l.999999.t.1", "470.l.999999.t.2", 116.9, 109.3),
        ("2", "470.l.999999.t.3", "470.l.999999.t.4", 101.2, 98.4),
        ("3", "470.l.999999.t.5", "470.l.999999.t.6", 120.0, 88.1),
        ("4", "470.l.999999.t.7", "470.l.999999.t.8", 95.5, 90.0),
    ]
    team_keys = [f"470.l.999999.t.{n}" for n in range(1, 11)]
    return {
        "schema_version": 2,
        "source": "yahoo",
        "synced_at": "2026-12-23T16:00:00Z",
        "league": {
            "league_id": "999999",
            "league_key": "470.l.999999",
            "name": "Harbor League",
            "season": 2026,
            "week": 16,
            "num_teams": 10,
        },
        "matchups": [
            {
                "matchup_id": matchup_id,
                "week": 16,
                "teams": [
                    {"team_key": home, "points": home_points},
                    {"team_key": away, "points": away_points},
                ],
            }
            for matchup_id, home, away, home_points, away_points in paired
        ],
        "players": [
            {
                "native_id": f"p{index}",
                "native_player_key": f"470.p.p{index}",
                "name": f"Player {index}",
                "team_key": team_key,
                "selected_position": "QB",
                "points": 10.0,
            }
            for index, team_key in enumerate(team_keys, start=1)
        ],
    }


def test_actuals_accepts_a_yahoo_week16_bye_bundle():
    bundle = parse_actuals(_yahoo_week16_bundle(), season=2026)
    paired = {team["team_key"] for matchup in bundle.matchups for team in matchup["teams"]}
    player_teams = {row["team_key"] for row in bundle.players}
    assert len(bundle.matchups) == 4
    assert len(paired) == 8
    assert player_teams == {f"470.l.999999.t.{n}" for n in range(1, 11)}
    assert len(paired | player_teams) == 10


def test_actuals_rejects_yahoo_bye_week_missing_a_team():
    data = _yahoo_week16_bundle()
    data["players"] = [row for row in data["players"] if row["team_key"] != "470.l.999999.t.10"]
    with pytest.raises(ValueError, match="team"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_yahoo_bye_week_with_an_extra_team():
    data = _yahoo_week16_bundle()
    data["players"].append(
        {
            "native_id": "extra",
            "native_player_key": "470.p.extra",
            "name": "Unknown",
            "team_key": "470.l.999999.t.99",
            "selected_position": "BN",
            "points": 0.0,
        }
    )
    with pytest.raises(ValueError, match="team"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_yahoo_duplicate_paired_team():
    data = _yahoo_week16_bundle()
    data["matchups"][1]["teams"][0]["team_key"] = "470.l.999999.t.1"
    with pytest.raises(ValueError, match="team_key"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_yahoo_bundle_with_zero_matchups():
    data = _yahoo_week16_bundle()
    data["matchups"] = []
    with pytest.raises(ValueError, match="matchups"):
        parse_actuals(data, season=2026)


def test_actuals_rejects_yahoo_bundle_with_too_many_matchups():
    data = _yahoo_week16_bundle()
    data["matchups"].append(
        {
            "matchup_id": "5",
            "week": 16,
            "teams": [
                {"team_key": "470.l.999999.t.9", "points": 80.0},
                {"team_key": "470.l.999999.t.10", "points": 70.0},
            ],
        }
    )
    data["matchups"].append(
        {
            "matchup_id": "6",
            "week": 16,
            "teams": [
                {"team_key": "470.l.999999.t.11", "points": 60.0},
                {"team_key": "470.l.999999.t.12", "points": 50.0},
            ],
        }
    )
    with pytest.raises(ValueError, match="matchups"):
        parse_actuals(data, season=2026)
