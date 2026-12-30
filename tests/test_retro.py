"""Weekly retro: sit/start advice vs locked actuals."""

import pytest

from ffb.lineup import attach_weekly_points, compare_lineup
from ffb.retro import (
    actuals_snapshot_key,
    build_lineup_snapshot,
    lineup_snapshot_key,
    parse_lineup_snapshot,
    retro_report,
)


def _player(**changes):
    row = {
        "native_id": "1",
        "native_player_key": "1.p.1",
        "full_name": "Player",
        "nfl_team": "BAL",
        "primary_position": "RB",
        "eligible_positions": ["RB", "W/R/T"],
        "selected_position": "BN",
        "player_key": "yahoo:1",
        "matched": False,
    }
    row.update(changes)
    return row


def _consensus(player_key, points, source_points=None, n=None):
    sources = source_points or {"sleeper": points}
    return {
        "player_key": player_key,
        "full_name": "Consensus",
        "position": "RB",
        "team": "BAL",
        "matched": True,
        "consensus": points,
        "n": n if n is not None else len(sources),
        "source_points": sources,
    }


def _advice():
    players = attach_weekly_points(
        [
            _player(
                native_id="55501",
                native_player_key="1.p.55501",
                full_name="Slow Back",
                primary_position="RB",
                selected_position="RB",
                player_key="rb-low",
                matched=True,
            ),
            _player(
                native_id="29279",
                native_player_key="1.p.29279",
                full_name="Derrick Henry",
                selected_position="BN",
                player_key="12626",
                matched=True,
            ),
        ],
        [
            _consensus("rb-low", 4.0, {"sleeper": 5.0, "espn": 3.0}),
            _consensus("12626", 18.0, {"sleeper": 19.0, "espn": 17.0}),
        ],
    )
    report = compare_lineup(players, {"RB": 1, "BN": 2})
    return build_lineup_snapshot(
        season=2024,
        week=1,
        generated_at="2026-09-13T13:00:00Z",
        team_key="1.l.sit.t.1",
        team_name="Alex's Team",
        roster_slots={"RB": 1, "BN": 2},
        players=players,
        report=report,
    )


def _actuals(*, henry_slot="BN", henry_points=24.0, slow_slot="RB", slow_points=2.0):
    return {
        "schema_version": 1,
        "source": "fixture",
        "synced_at": "2026-09-16T16:00:00Z",
        "league": {
            "league_id": "sit-1",
            "league_key": "1.l.sit",
            "name": "Sit Start Mock",
            "season": 2024,
            "week": 1,
            "num_teams": 2,
        },
        "matchups": [
            {
                "matchup_id": "1",
                "week": 1,
                "teams": [
                    {"team_key": "1.l.sit.t.1", "points": henry_points + slow_points},
                    {"team_key": "1.l.sit.t.2", "points": 10.0},
                ],
            }
        ],
        "players": [
            {
                "native_id": "55501",
                "native_player_key": "1.p.55501",
                "name": "Slow Back",
                "team_key": "1.l.sit.t.1",
                "selected_position": slow_slot,
                "points": slow_points,
            },
            {
                "native_id": "29279",
                "native_player_key": "1.p.29279",
                "name": "Derrick Henry",
                "team_key": "1.l.sit.t.1",
                "selected_position": henry_slot,
                "points": henry_points,
            },
            {
                "native_id": "99901",
                "native_player_key": "1.p.99901",
                "name": "Rival Receiver",
                "team_key": "1.l.sit.t.2",
                "selected_position": "WR",
                "points": 10.0,
            },
        ],
    }


def test_snapshot_keys_are_week_scoped():
    from ffb.config import SLEEPER_LEAGUE_KEY, YAHOO_LEAGUE_KEY

    yahoo_folder = YAHOO_LEAGUE_KEY.replace(":", "_")
    assert lineup_snapshot_key(2024, 1) == f"lineup/{yahoo_folder}/2024_week1"
    assert lineup_snapshot_key(2026, 6, YAHOO_LEAGUE_KEY) == f"lineup/{yahoo_folder}/2026_week6"
    assert lineup_snapshot_key(2026, 6, SLEEPER_LEAGUE_KEY) == (
        "lineup/sleeper_1000000000000000042/2026_week6"
    )
    assert actuals_snapshot_key(2026, 12) == f"actuals/{yahoo_folder}/2026_week12"


def test_lineup_snapshot_is_closed_and_round_trips():
    snapshot = parse_lineup_snapshot(_advice())
    assert snapshot["kind"] == "lineup_recommendation"
    assert snapshot["schema_version"] == 2
    assert snapshot["model"] == "raw"
    assert snapshot["team_key"] == "1.l.sit.t.1"
    henry = next(row for row in snapshot["players"] if row["native_id"] == "29279")
    assert henry["source_points"] == {"sleeper": 19.0, "espn": 17.0}
    assert henry["points"] == 18.0
    assert henry["sd"] is None
    assert henry["p_start"] is None


def _v1_payload(snapshot):
    payload = {key: value for key, value in snapshot.items() if key != "model"}
    payload["schema_version"] = 1
    payload["players"] = [
        {key: value for key, value in player.items() if key not in {"sd", "p_start"}}
        for player in snapshot["players"]
    ]
    return payload


def test_v1_lineup_snapshot_upgrades_to_v2_and_still_grades():
    v1 = _v1_payload(_advice())
    parsed = parse_lineup_snapshot(v1)
    assert parsed["schema_version"] == 2
    assert parsed["model"] == "raw"
    henry = next(row for row in parsed["players"] if row["native_id"] == "29279")
    assert henry["sd"] is None
    assert henry["p_start"] is None
    assert henry["points"] == 18.0
    retro = retro_report(v1, _actuals())
    assert retro["recommended_total"] == 24.0
    assert [row["name"] for row in retro["start_misses"]] == ["Derrick Henry"]


def test_v2_lineup_snapshot_keeps_model_and_per_row_fields():
    players = attach_weekly_points(
        [
            _player(
                native_id="29279",
                native_player_key="1.p.29279",
                full_name="Derrick Henry",
                selected_position="BN",
                player_key="12626",
                matched=True,
            )
        ],
        [_consensus("12626", 18.0, {"sleeper": 19.0, "espn": 17.0})],
    )
    players[0]["sd"] = 2.5
    players[0]["p_start"] = 0.71
    snapshot = parse_lineup_snapshot(
        build_lineup_snapshot(
            season=2024,
            week=1,
            generated_at="2026-09-13T13:00:00Z",
            team_key="1.l.sit.t.1",
            team_name="Alex's Team",
            roster_slots={"RB": 1, "BN": 2},
            players=players,
            report=compare_lineup(players, {"RB": 1, "BN": 2}),
            model="calibrated",
        )
    )
    assert snapshot["model"] == "calibrated"
    assert snapshot["schema_version"] == 2
    henry = snapshot["players"][0]
    assert henry["sd"] == 2.5
    assert henry["p_start"] == 0.71


def test_lineup_snapshot_rejects_unknown_schema_and_extra_keys():
    v1 = _v1_payload(_advice())
    with pytest.raises(ValueError, match="schema_version"):
        parse_lineup_snapshot({**v1, "schema_version": 3})
    v2 = parse_lineup_snapshot(_advice())
    with pytest.raises(ValueError, match="unknown or missing"):
        parse_lineup_snapshot({**v2, "extra": 1})
    with pytest.raises(ValueError, match="model"):
        parse_lineup_snapshot({**v2, "model": "shadow"})


def test_attach_weekly_points_copies_source_points():
    players = attach_weekly_points(
        [_player(native_id="29279", player_key="12626", matched=True)],
        [_consensus("12626", 18.0, {"sleeper": 19.0, "espn": 17.0})],
    )
    assert players[0]["source_points"] == {"sleeper": 19.0, "espn": 17.0}


def test_retro_uses_locked_actuals_not_advice_time_lineup():
    retro = retro_report(_advice(), _actuals(henry_slot="RB", slow_slot="BN"))
    assert retro["recommended_total"] == 24.0
    assert retro["started_total"] == 24.0
    assert retro["delta"] == 0.0
    assert [row["name"] for row in retro["start_hits"]] == ["Derrick Henry"]
    assert [row["name"] for row in retro["sit_hits"]] == ["Slow Back"]
    assert retro["start_misses"] == []
    assert retro["sit_misses"] == []


def test_retro_scores_ignored_sit_start_advice_with_actual_points():
    retro = retro_report(_advice(), _actuals())
    assert retro["recommended_total"] == 24.0
    assert retro["started_total"] == 2.0
    assert retro["delta"] == 22.0
    assert retro["advice_lineup_total"] == 2.0
    assert [row["name"] for row in retro["start_misses"]] == ["Derrick Henry"]
    assert [row["name"] for row in retro["sit_misses"]] == ["Slow Back"]
    assert retro["matchup"]["user_points"] == 26.0
    assert retro["matchup"]["opponent_points"] == 10.0


def test_retro_reports_per_source_accuracy():
    retro = retro_report(_advice(), _actuals())
    by_source = {row["source"]: row for row in retro["source_accuracy"]}
    assert by_source["sleeper"]["n"] == 2
    assert by_source["sleeper"]["mae"] == 4.0  # (|19-24| + |5-2|) / 2
    assert by_source["sleeper"]["bias"] == -1.0  # (19-24 + 5-2) / 2
    assert by_source["espn"]["n"] == 2
    assert by_source["espn"]["mae"] == 4.0
    assert by_source["espn"]["bias"] == -3.0


def test_retro_lists_players_missing_actuals():
    actuals = _actuals()
    actuals["players"] = [row for row in actuals["players"] if row["native_id"] != "29279"]
    retro = retro_report(_advice(), actuals)
    assert [row["name"] for row in retro["missing_actuals"]] == ["Derrick Henry"]
    assert retro["recommended_total"] == 0.0


def test_retro_rejects_actuals_that_omit_the_snapshot_team():
    actuals = _actuals()
    actuals["matchups"][0]["teams"] = [
        {"team_key": "1.l.other.t.1", "points": 10.0},
        {"team_key": "1.l.other.t.2", "points": 8.0},
    ]
    for row in actuals["players"]:
        row["team_key"] = "1.l.other.t.1"
    with pytest.raises(ValueError, match="team_key"):
        retro_report(_advice(), actuals)


def test_retro_does_not_treat_advice_as_started_when_team_has_no_player_rows():
    actuals = _actuals()
    for row in actuals["players"]:
        if row["team_key"] == "1.l.sit.t.1":
            row["team_key"] = "1.l.sit.t.2"
    retro = retro_report(_advice(), actuals)
    assert retro["started_total"] == 0.0
    assert retro["recommended_total"] == 24.0
    assert retro["start_misses"][0]["name"] == "Derrick Henry"


def test_retro_validates_dict_actuals_like_a_bundle():
    broken = _actuals()
    del broken["synced_at"]
    with pytest.raises(ValueError, match="unknown or missing"):
        retro_report(_advice(), broken)


def test_retro_rejects_dict_actuals_for_another_season():
    other = _actuals()
    other["league"]["season"] = 2023
    with pytest.raises(ValueError, match="season"):
        retro_report(_advice(), other)


def _snapshot(roster_rows, consensus_rows, roster_slots):
    players = attach_weekly_points(roster_rows, consensus_rows)
    report = compare_lineup(players, roster_slots)
    return build_lineup_snapshot(
        season=2024,
        week=1,
        generated_at="2026-09-13T13:00:00Z",
        team_key="1.l.sit.t.1",
        team_name="Alex's Team",
        roster_slots=roster_slots,
        players=players,
        report=report,
    )


def _bundle(players):
    user_points = sum(row["points"] for row in players if row["team_key"] == "1.l.sit.t.1")
    return {
        "schema_version": 1,
        "source": "fixture",
        "synced_at": "2026-09-16T16:00:00Z",
        "league": {
            "league_id": "sit-1",
            "league_key": "1.l.sit",
            "name": "Sit Start Mock",
            "season": 2024,
            "week": 1,
            "num_teams": 2,
        },
        "matchups": [
            {
                "matchup_id": "1",
                "week": 1,
                "teams": [
                    {"team_key": "1.l.sit.t.1", "points": user_points},
                    {"team_key": "1.l.sit.t.2", "points": 10.0},
                ],
            }
        ],
        "players": players
        + [
            {
                "native_id": "99901",
                "native_player_key": "1.p.99901",
                "name": "Rival Receiver",
                "team_key": "1.l.sit.t.2",
                "selected_position": "WR",
                "points": 10.0,
            }
        ],
    }


def _actual_row(native_id, name, selected_position, points):
    return {
        "native_id": native_id,
        "native_player_key": f"1.p.{native_id}",
        "name": name,
        "team_key": "1.l.sit.t.1",
        "selected_position": selected_position,
        "points": points,
    }


def test_retro_hindsight_surfaces_flex_that_advice_agreed_with():
    snapshot = _snapshot(
        [
            _player(
                native_id="40904",
                native_player_key="1.p.40904",
                full_name="Rico Dowdle",
                primary_position="RB",
                selected_position="W/R/T",
                player_key="dowdle",
                matched=True,
            ),
            _player(
                native_id="40393",
                native_player_key="1.p.40393",
                full_name="Malik Washington",
                primary_position="WR",
                eligible_positions=["WR", "W/T", "W/R/T"],
                selected_position="BN",
                player_key="washington",
                matched=True,
            ),
        ],
        [_consensus("dowdle", 12.0), _consensus("washington", 8.0)],
        {"W/R/T": 1, "BN": 2},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("40904", "Rico Dowdle", "W/R/T", 3.1),
                _actual_row("40393", "Malik Washington", "BN", 16.8),
            ]
        ),
    )
    assert retro["start_misses"] == []
    assert retro["sit_misses"] == []
    assert retro["delta"] == 0.0
    assert [row["name"] for row in retro["hindsight_start"]] == ["Malik Washington"]
    assert [row["name"] for row in retro["hindsight_sit"]] == ["Rico Dowdle"]
    assert retro["hindsight_delta"] > retro["delta"]
    assert retro["hindsight_total"] == 16.8
    assert retro["started_total"] == 3.1
    assert retro["hindsight_delta"] == 13.7


def test_retro_hindsight_keeps_advice_def_miss_without_changing_recommended_total():
    snapshot = _snapshot(
        [
            _player(
                native_id="100001",
                native_player_key="1.p.100001",
                full_name="Bad Def",
                primary_position="DEF",
                eligible_positions=["DEF"],
                selected_position="DEF",
                player_key="def:bad",
                matched=True,
            ),
            _player(
                native_id="100002",
                native_player_key="1.p.100002",
                full_name="Good Def",
                primary_position="DEF",
                eligible_positions=["DEF"],
                selected_position="BN",
                player_key="def:good",
                matched=True,
            ),
        ],
        [_consensus("def:bad", 8.0), _consensus("def:good", 12.0)],
        {"DEF": 1, "BN": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("100001", "Bad Def", "DEF", 4.0),
                _actual_row("100002", "Good Def", "BN", 10.0),
            ]
        ),
    )
    assert retro["recommended_total"] == 10.0
    assert [row["name"] for row in retro["start_misses"]] == ["Good Def"]
    assert [row["name"] for row in retro["sit_misses"]] == ["Bad Def"]
    assert [row["name"] for row in retro["hindsight_start"]] == ["Good Def"]
    assert [row["name"] for row in retro["hindsight_sit"]] == ["Bad Def"]
    assert retro["hindsight_total"] == 10.0
    assert retro["delta"] == 6.0


def test_retro_hindsight_excludes_ir_and_il_actuals():
    snapshot = _snapshot(
        [
            _player(
                native_id="55501",
                native_player_key="1.p.55501",
                full_name="Slow Back",
                primary_position="RB",
                selected_position="RB",
                player_key="rb-low",
                matched=True,
            ),
            _player(
                native_id="29279",
                native_player_key="1.p.29279",
                full_name="Derrick Henry",
                selected_position="BN",
                player_key="12626",
                matched=True,
            ),
            _player(
                native_id="il-1",
                native_player_key="1.p.il-1",
                full_name="IL Back",
                primary_position="RB",
                selected_position="IL",
                player_key="il-back",
                matched=True,
            ),
        ],
        [
            _consensus("rb-low", 8.0),
            _consensus("12626", 6.0),
            _consensus("il-back", 4.0),
        ],
        {"RB": 1, "BN": 2, "IL": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("55501", "Slow Back", "RB", 5.0),
                _actual_row("29279", "Derrick Henry", "IR", 30.0),
                _actual_row("il-1", "IL Back", "IL", 40.0),
            ]
        ),
    )
    names = {row["name"] for row in retro["hindsight_start"] + retro["hindsight_sit"]}
    assert "Derrick Henry" not in names
    assert "IL Back" not in names
    assert retro["hindsight_start"] == []
    assert retro["started_total"] == 5.0
    assert retro["hindsight_total"] == 5.0


def test_retro_hindsight_skips_swap_when_actuals_are_missing():
    snapshot = _snapshot(
        [
            _player(
                native_id="55501",
                native_player_key="1.p.55501",
                full_name="Slow Back",
                primary_position="RB",
                selected_position="RB",
                player_key="rb-low",
                matched=True,
            ),
            _player(
                native_id="29279",
                native_player_key="1.p.29279",
                full_name="Derrick Henry",
                selected_position="BN",
                player_key="12626",
                matched=True,
            ),
        ],
        [_consensus("rb-low", 12.0), _consensus("12626", 10.0)],
        {"RB": 1, "BN": 2},
    )
    actuals = _bundle([_actual_row("55501", "Slow Back", "RB", 2.0)])
    retro = retro_report(snapshot, actuals)
    assert retro["start_misses"] == []
    assert retro["hindsight_start"] == []
    assert retro["hindsight_sit"] == []
    assert [row["name"] for row in retro["missing_actuals"]] == ["Derrick Henry"]
    assert retro["hindsight_total"] == 2.0
    assert retro["hindsight_delta"] == 0.0


def test_retro_hindsight_ranks_on_unrounded_actual_points():
    snapshot = _snapshot(
        [
            _player(
                native_id="starter",
                native_player_key="1.p.starter",
                full_name="Starter Back",
                primary_position="RB",
                selected_position="RB",
                player_key="starter",
                matched=True,
            ),
            _player(
                native_id="bench",
                native_player_key="1.p.bench",
                full_name="Bench Back",
                primary_position="RB",
                selected_position="BN",
                player_key="bench",
                matched=True,
            ),
        ],
        [_consensus("starter", 11.0), _consensus("bench", 9.0)],
        {"RB": 1, "BN": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("starter", "Starter Back", "RB", 10.0),
                _actual_row("bench", "Bench Back", "BN", 10.04),
            ]
        ),
    )
    assert [row["name"] for row in retro["hindsight_start"]] == ["Bench Back"]
    assert [row["name"] for row in retro["hindsight_sit"]] == ["Starter Back"]
    assert retro["hindsight_total"] == 10.04
    assert retro["started_total"] == 10.0
    assert retro["hindsight_delta"] == 0.04


def test_retro_hindsight_tied_actuals_prefer_the_started_player():
    snapshot = _snapshot(
        [
            _player(
                native_id="starter",
                native_player_key="1.p.starter",
                full_name="Starter Back",
                primary_position="RB",
                selected_position="RB",
                player_key="starter",
                matched=True,
            ),
            _player(
                native_id="bench",
                native_player_key="1.p.bench",
                full_name="Bench Back",
                primary_position="RB",
                selected_position="BN",
                player_key="bench",
                matched=True,
            ),
        ],
        [_consensus("starter", 11.0), _consensus("bench", 9.0)],
        {"RB": 1, "BN": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("starter", "Starter Back", "RB", 10.0),
                _actual_row("bench", "Bench Back", "BN", 10.0),
            ]
        ),
    )
    assert retro["hindsight_start"] == []
    assert retro["hindsight_sit"] == []
    assert retro["hindsight_total"] == 10.0
    assert retro["started_total"] == 10.0


def test_retro_hindsight_rb_cannot_steal_wt_from_te_or_wr():
    snapshot = _snapshot(
        [
            _player(
                native_id="te-1",
                native_player_key="1.p.te-1",
                full_name="Started TE",
                nfl_team="DET",
                primary_position="TE",
                eligible_positions=["TE", "W/T", "W/R/T"],
                selected_position="TE",
                player_key="te-1",
                matched=True,
            ),
            _player(
                native_id="wr-1",
                native_player_key="1.p.wr-1",
                full_name="Started WR",
                primary_position="WR",
                eligible_positions=["WR", "W/T", "W/R/T"],
                selected_position="W/T",
                player_key="wr-1",
                matched=True,
            ),
            _player(
                native_id="rb-1",
                native_player_key="1.p.rb-1",
                full_name="Bench RB",
                primary_position="RB",
                selected_position="BN",
                player_key="rb-1",
                matched=True,
            ),
        ],
        [_consensus("te-1", 8.0), _consensus("wr-1", 9.0), _consensus("rb-1", 4.0)],
        {"TE": 1, "W/T": 1, "BN": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("te-1", "Started TE", "TE", 5.0),
                _actual_row("wr-1", "Started WR", "W/T", 6.0),
                _actual_row("rb-1", "Bench RB", "BN", 20.0),
            ]
        ),
    )
    assert retro["start_misses"] == []
    assert [row["name"] for row in retro["hindsight_start"]] == []
    assert [row["name"] for row in retro["hindsight_sit"]] == []
    assert retro["hindsight_total"] == 11.0
    assert retro["started_total"] == 11.0


def test_retro_hindsight_ignores_players_dropped_to_another_team():
    snapshot = _snapshot(
        [
            _player(
                native_id="1001",
                native_player_key="1.p.1001",
                full_name="Kept RB",
                selected_position="RB",
                player_key="kept",
                matched=True,
            ),
            _player(
                native_id="1002",
                native_player_key="1.p.1002",
                full_name="Dropped RB",
                selected_position="BN",
                player_key="dropped",
                matched=True,
            ),
        ],
        [_consensus("kept", 10.0), _consensus("dropped", 8.0)],
        {"RB": 1, "BN": 1},
    )
    rival = _actual_row("1002", "Dropped RB", "RB", 30.0)
    rival["team_key"] = "1.l.sit.t.2"
    retro = retro_report(snapshot, _bundle([_actual_row("1001", "Kept RB", "RB", 5.0), rival]))
    assert retro["hindsight_start"] == []
    assert retro["hindsight_sit"] == []
    assert retro["hindsight_total"] == 5.0
    assert retro["hindsight_delta"] == 0.0
    assert retro["missing_actuals"] == []


def test_retro_hindsight_lets_player_activated_from_ir_start():
    snapshot = _snapshot(
        [
            _player(
                native_id="s1",
                native_player_key="1.p.s1",
                full_name="Starter RB",
                selected_position="RB",
                player_key="s1",
                matched=True,
            ),
            _player(
                native_id="b1",
                native_player_key="1.p.b1",
                full_name="Bench RB",
                selected_position="BN",
                player_key="b1",
                matched=True,
            ),
            _player(
                native_id="ir1",
                native_player_key="1.p.ir1",
                full_name="IR RB",
                selected_position="IR",
                player_key="ir1",
                matched=True,
            ),
        ],
        [_consensus("s1", 8.0), _consensus("b1", 10.0), _consensus("ir1", 12.0)],
        {"RB": 2, "BN": 1, "IR": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("s1", "Starter RB", "RB", 5.0),
                _actual_row("b1", "Bench RB", "BN", 5.0),
                _actual_row("ir1", "IR RB", "RB", 25.0),
            ]
        ),
    )
    assert retro["started_total"] == 30.0
    assert retro["hindsight_total"] == 30.0
    assert retro["hindsight_delta"] == 0.0
    assert retro["hindsight_sit"] == []


def test_retro_hindsight_honours_yahoo_eligibility_from_the_snapshot():
    snapshot = _snapshot(
        [
            _player(
                native_id="rb1",
                native_player_key="1.p.rb1",
                full_name="RB One",
                eligible_positions=["RB"],
                selected_position="RB",
                player_key="rb1",
                matched=True,
            ),
            _player(
                native_id="dual",
                native_player_key="1.p.dual",
                full_name="Dual RB",
                eligible_positions=["RB", "WR"],
                selected_position="WR",
                player_key="dual",
                matched=True,
            ),
        ],
        [_consensus("rb1", 12.0), _consensus("dual", 9.0)],
        {"RB": 1, "WR": 1},
    )
    assert snapshot["players"][1]["eligible_positions"] == ["RB", "WR"]
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("rb1", "RB One", "RB", 15.0),
                _actual_row("dual", "Dual RB", "WR", 12.0),
            ]
        ),
    )
    assert retro["hindsight_total"] == 27.0
    assert retro["hindsight_delta"] == 0.0
    assert retro["hindsight_sit"] == []


def test_retro_hindsight_compares_against_started_snapshot_players_only():
    snapshot = _snapshot(
        [
            _player(
                native_id="snap",
                native_player_key="1.p.snap",
                full_name="Snap RB",
                selected_position="RB",
                player_key="snap",
                matched=True,
            ),
        ],
        [_consensus("snap", 10.0)],
        {"RB": 1, "W/R/T": 1, "BN": 1},
    )
    retro = retro_report(
        snapshot,
        _bundle(
            [
                _actual_row("snap", "Snap RB", "RB", 5.0),
                _actual_row("999", "Waiver WR", "W/R/T", 25.0),
            ]
        ),
    )
    assert retro["started_total"] == 30.0
    assert retro["hindsight_started_total"] == 5.0
    assert retro["hindsight_total"] == 5.0
    assert retro["hindsight_delta"] == 0.0
    assert retro["hindsight_sit"] == []


def _sleeper_bye_week_actuals(*, user_on_bye: bool):
    prefix = "sleeper:1000000000000000042"
    user = f"{prefix}.t.6"
    opponent = f"{prefix}.t.11"
    bye_a = f"{prefix}.t.1"
    bye_b = f"{prefix}.t.7"
    if user_on_bye:
        paired = [
            {"team_key": bye_a, "points": 80.92},
            {"team_key": opponent, "points": 111.6},
        ]
    else:
        paired = [
            {"team_key": user, "points": 132.88},
            {"team_key": opponent, "points": 111.6},
        ]
    player_teams = {
        "55501": user,
        "29279": user,
        "99901": opponent,
        "10001": bye_a,
        "10007": bye_b,
    }
    return {
        "schema_version": 2,
        "source": "sleeper",
        "synced_at": "2026-12-16T16:00:00Z",
        "league": {
            "league_id": "1000000000000000042",
            "league_key": prefix,
            "name": "Harbor After Hours",
            "season": 2024,
            "week": 1,
            "num_teams": 4,
        },
        "matchups": [{"matchup_id": "1", "week": 1, "teams": paired}],
        "players": [
            {
                "native_id": "55501",
                "native_player_key": "sleeper:55501",
                "name": "Slow Back",
                "team_key": player_teams["55501"],
                "selected_position": "RB",
                "points": 2.0,
            },
            {
                "native_id": "29279",
                "native_player_key": "sleeper:29279",
                "name": "Derrick Henry",
                "team_key": player_teams["29279"],
                "selected_position": "BN",
                "points": 24.0,
            },
            {
                "native_id": "99901",
                "native_player_key": "sleeper:99901",
                "name": "Rival Receiver",
                "team_key": player_teams["99901"],
                "selected_position": "WR",
                "points": 10.0,
            },
            {
                "native_id": "10001",
                "native_player_key": "sleeper:10001",
                "name": "Bye Back",
                "team_key": player_teams["10001"],
                "selected_position": "RB",
                "points": 8.0,
            },
            {
                "native_id": "10007",
                "native_player_key": "sleeper:10007",
                "name": "Other Bye",
                "team_key": player_teams["10007"],
                "selected_position": "WR",
                "points": 9.0,
            },
        ],
    }


def test_retro_grades_a_paired_user_team_during_a_sleeper_bye_week():
    advice = _advice()
    advice["team_key"] = "sleeper:1000000000000000042.t.6"
    retro = retro_report(advice, _sleeper_bye_week_actuals(user_on_bye=False))
    assert retro["started_total"] == 2.0
    assert retro["matchup"]["user_team_key"] == "sleeper:1000000000000000042.t.6"
    assert retro["matchup"]["opponent_team_key"] == "sleeper:1000000000000000042.t.11"
    assert retro["matchup"]["user_points"] == 132.88
    assert retro["matchup"]["opponent_points"] == 111.6


def test_retro_grades_a_bye_user_team_with_no_opponent():
    advice = _advice()
    advice["team_key"] = "sleeper:1000000000000000042.t.6"
    retro = retro_report(advice, _sleeper_bye_week_actuals(user_on_bye=True))
    assert retro["started_total"] == 2.0
    assert retro["recommended_total"] == 24.0
    assert retro["matchup"] is None


def _yahoo_bye_week_actuals(*, user_on_bye: bool):
    prefix = "470.l.999999"
    user = f"{prefix}.t.1"
    opponent = f"{prefix}.t.6"
    bye_a = f"{prefix}.t.9"
    bye_b = f"{prefix}.t.10"
    if user_on_bye:
        paired = [
            {"team_key": bye_a, "points": 80.92},
            {"team_key": opponent, "points": 111.6},
        ]
    else:
        paired = [
            {"team_key": user, "points": 132.88},
            {"team_key": opponent, "points": 111.6},
        ]
    extra_paired = [
        (f"{prefix}.t.2", f"{prefix}.t.3"),
        (f"{prefix}.t.4", f"{prefix}.t.5"),
        (f"{prefix}.t.7", f"{prefix}.t.8"),
    ]
    matchups = [{"matchup_id": "1", "week": 1, "teams": paired}]
    for index, (home, away) in enumerate(extra_paired, start=2):
        matchups.append(
            {
                "matchup_id": str(index),
                "week": 1,
                "teams": [
                    {"team_key": home, "points": 90.0},
                    {"team_key": away, "points": 85.0},
                ],
            }
        )
    player_teams = {
        "55501": user,
        "29279": user,
        "99901": opponent,
        "10001": bye_a,
        "10007": bye_b,
    }
    extra_players = []
    native = 20000
    for home, away in extra_paired:
        for team_key in (home, away):
            extra_players.append(
                {
                    "native_id": str(native),
                    "native_player_key": f"470.p.{native}",
                    "name": f"Roster {native}",
                    "team_key": team_key,
                    "selected_position": "BN",
                    "points": 1.0,
                }
            )
            native += 1
    return {
        "schema_version": 2,
        "source": "yahoo",
        "synced_at": "2026-12-23T16:00:00Z",
        "league": {
            "league_id": "999999",
            "league_key": prefix,
            "name": "Harbor League",
            "season": 2024,
            "week": 1,
            "num_teams": 10,
        },
        "matchups": matchups,
        "players": [
            {
                "native_id": "55501",
                "native_player_key": "470.p.55501",
                "name": "Slow Back",
                "team_key": player_teams["55501"],
                "selected_position": "RB",
                "points": 2.0,
            },
            {
                "native_id": "29279",
                "native_player_key": "470.p.29279",
                "name": "Derrick Henry",
                "team_key": player_teams["29279"],
                "selected_position": "BN",
                "points": 24.0,
            },
            {
                "native_id": "99901",
                "native_player_key": "470.p.99901",
                "name": "Rival Receiver",
                "team_key": player_teams["99901"],
                "selected_position": "WR",
                "points": 10.0,
            },
            {
                "native_id": "10001",
                "native_player_key": "470.p.10001",
                "name": "Bye Back",
                "team_key": player_teams["10001"],
                "selected_position": "RB",
                "points": 8.0,
            },
            {
                "native_id": "10007",
                "native_player_key": "470.p.10007",
                "name": "Other Bye",
                "team_key": player_teams["10007"],
                "selected_position": "WR",
                "points": 9.0,
            },
            *extra_players,
        ],
    }


def test_retro_grades_a_paired_user_team_during_a_yahoo_bye_week():
    advice = _advice()
    advice["team_key"] = "470.l.999999.t.1"
    retro = retro_report(advice, _yahoo_bye_week_actuals(user_on_bye=False))
    assert retro["started_total"] == 2.0
    assert retro["matchup"]["user_team_key"] == "470.l.999999.t.1"
    assert retro["matchup"]["opponent_team_key"] == "470.l.999999.t.6"
    assert retro["matchup"]["user_points"] == 132.88
    assert retro["matchup"]["opponent_points"] == 111.6


def test_retro_grades_a_yahoo_bye_user_team_with_no_opponent():
    advice = _advice()
    advice["team_key"] = "470.l.999999.t.1"
    retro = retro_report(advice, _yahoo_bye_week_actuals(user_on_bye=True))
    assert retro["started_total"] == 2.0
    assert retro["recommended_total"] == 24.0
    assert retro["matchup"] is None


def test_private_yahoo_setting_does_not_change_snapshot_paths(monkeypatch):
    """FFB-32 finding 3: changing the default does not relocate either league."""
    for raw_key in ("470.l.999998", "461.l.999999"):
        monkeypatch.setenv("FFB_YAHOO_LEAGUE_KEY", raw_key)
        assert lineup_snapshot_key(2026, 6, "yahoo:470.l.999998") == (
            "lineup/yahoo_470.l.999998/2026_week6"
        )
        assert actuals_snapshot_key(2026, 6, "yahoo:470.l.999998") == (
            "actuals/yahoo_470.l.999998/2026_week6"
        )
