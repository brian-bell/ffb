"""Pure Sleeper league mappers: slots, scoring, user team, DEF, starter zip."""

import json
import pathlib
from pathlib import Path

import pytest

from ffb import config
from ffb.league_context import roster_slot_counts
from ffb.sources import sleeper_league as sl

FIXTURES = Path(__file__).parent / "fixtures" / "sleeper"
USER_ID = "1000000000000000007"
SYNCED_AT = "2026-09-17T12:00:00Z"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _state(**overrides):
    kwargs = {
        "league": _load("league.json"),
        "rosters": _load("rosters.json"),
        "users": _load("users.json"),
        "state": _load("state_nfl.json"),
        "user_id": USER_ID,
        "season": 2026,
        "synced_at": SYNCED_AT,
        "players_by_id": _load("players.json"),
    }
    return sl.map_state(**(kwargs | overrides))


def test_flex_slots_collapse_to_two_wrt():
    slots = sl.collapse_roster_positions(_load("league.json")["roster_positions"])
    by_pos = {slot["position"]: slot for slot in slots}
    assert "FLEX" not in by_pos
    assert by_pos["W/R/T"] == {"position": "W/R/T", "count": 2, "is_starting": True}
    assert by_pos["RB"]["count"] == 2
    assert by_pos["BN"] == {"position": "BN", "count": 5, "is_starting": False}
    assert roster_slot_counts(slots)["W/R/T"] == 2


def test_super_flex_and_idp_slots_fail_loud():
    with pytest.raises(ValueError, match="unsupported Sleeper roster slot"):
        sl.collapse_roster_positions(["QB", "SUPER_FLEX"])
    with pytest.raises(ValueError, match="unsupported Sleeper roster slot"):
        sl.map_slot("LB")


def test_full_ppr_scoring_map_never_falls_back_to_yahoo():
    scoring = sl.parse_scoring_settings(_load("league.json")["scoring_settings"])
    weights = scoring["scoring"].weights
    assert weights["rec"] == 1.0
    assert weights["pass_yd"] == 0.04
    assert weights["pass_int"] == -1.0
    assert weights["fum_lost"] == -2.0
    assert weights["fgm_50p"] == 5.0
    assert weights["def_fum_td"] == 6.0
    assert weights["pass_int_td"] == 6.0
    assert weights["def_ret_td"] == 6.0
    assert weights["pts_allow_35p"] == -4.0
    assert weights is not config.LEAGUE_SCORING.weights
    assert scoring["scoring"] is not config.LEAGUE_SCORING
    assert weights["rec"] != config.LEAGUE_SCORING.weights["rec"]
    assert "pass_int" not in config.LEAGUE_SCORING.weights


def test_zero_value_sleeper_settings_are_ignored():
    scoring = sl.parse_scoring_settings({"rec": 1.0, "fum": 0.0, "pts_allow_21_27": 0.0})
    assert "fum" not in scoring["weights"]
    assert "pts_allow_21_27" not in scoring["weights"]


def test_forced_fumble_and_sixty_plus_fg_are_modeled():
    parsed = sl.parse_scoring_settings(
        {"rec": 1.0, "ff": 1.0, "def_st_ff": 1.0, "fgm_60p": 6.0, "fgmiss": -1.0}
    )
    assert parsed["weights"]["ff"] == 1.0
    assert parsed["weights"]["fgm_60p"] == 6.0
    assert parsed["weights"]["fgmiss"] == -1.0
    assert parsed["unmapped_scoring_rules"] == []
    by_key = {rule["stat_key"]: rule for rule in parsed["scoring_rules"]}
    assert by_key["ff"]["provider_name"] in {"ff", "def_st_ff"}


def test_st_only_forced_fumbles_stay_unmodeled():
    parsed = sl.parse_scoring_settings({"rec": 1.0, "st_ff": 1.0, "st_fum_rec": 1.0})
    assert parsed["weights"] == {"rec": 1.0}
    assert {rule["provider_name"] for rule in parsed["unmapped_scoring_rules"]} == {
        "st_ff",
        "st_fum_rec",
    }


def test_unsupported_bonus_fails_loud():
    with pytest.raises(ValueError, match="unsupported Sleeper scoring setting 'bonus_rec_te'"):
        sl.parse_scoring_settings({"rec": 1.0, "bonus_rec_te": 0.5})


def test_empty_or_unmapped_scoring_is_rejected():
    with pytest.raises(ValueError, match="nonempty"):
        sl.parse_scoring_settings({})
    with pytest.raises(ValueError, match="no nonzero"):
        sl.parse_scoring_settings({"fum": 0.0})


def test_is_user_team_is_unique_for_verified_user_id():
    state = _state()
    user_teams = [team for team in state.teams if team["is_user_team"]]
    assert len(user_teams) == 1
    assert user_teams[0]["team_id"] == "6"
    assert user_teams[0]["name"] == "Iron City Owls"
    assert user_teams[0]["team_key"] == f"{config.SLEEPER_LEAGUE_KEY}.t.6"
    assert sum(team["is_user_team"] for team in state.teams) == 1


def test_wrong_user_id_fails_uniqueness():
    with pytest.raises(ValueError, match="exactly one roster"):
        sl.map_state(
            league=_load("league.json"),
            rosters=_load("rosters.json"),
            users=_load("users.json"),
            state=_load("state_nfl.json"),
            user_id="000",
            season=2026,
            synced_at=SYNCED_AT,
            players_by_id=_load("players.json"),
        )


def test_two_rosters_for_the_same_user_fail_uniqueness():
    rosters = _load("rosters.json")
    rosters[1]["owner_id"] = USER_ID
    with pytest.raises(ValueError, match="exactly one roster"):
        sl.map_state(
            league=_load("league.json"),
            rosters=rosters,
            users=_load("users.json"),
            state=_load("state_nfl.json"),
            user_id=USER_ID,
            season=2026,
            synced_at=SYNCED_AT,
            players_by_id=_load("players.json"),
        )


def test_named_defenses_canonicalize_without_team_codes():
    """OpsBot unmatched Broncos: Sleeper name/id must resolve like SF → SFO."""
    broncos = sl._parse_player(
        "DEN",
        {
            "first_name": "Denver",
            "last_name": "Broncos",
            "position": "DEF",
            "team": None,
        },
        selected_position="DEF",
    )
    assert broncos["nfl_team"] == "DEN"
    named = sl._parse_player(
        "not-a-code",
        {
            "first_name": "Denver",
            "last_name": "Broncos",
            "position": "D/ST",
            "team": None,
        },
        selected_position="DEF",
    )
    assert named["nfl_team"] == "DEN"
    assert named["primary_position"] == "DEF"

    class _Store:
        def resolve_batch(self, source, native_ids):
            return {}

    [row] = sl.resolve_sleeper_roster_rows(_Store(), [broncos])
    assert row["player_key"] == "def:DEN"
    assert row["matched"] is True


def test_sf_defense_id_canonicalizes_to_def_sfo():
    roster = sl.parse_roster(
        _load("rosters.json")[0],
        roster_positions=_load("league.json")["roster_positions"],
        week=2,
        league_id=config.SLEEPER_LEAGUE_ID,
        players_by_id=_load("players.json"),
    )
    defense = next(player for player in roster["players"] if player["native_id"] == "SF")
    assert defense["primary_position"] == "DEF"
    assert defense["nfl_team"] == "SFO"
    assert defense["selected_position"] == "DEF"
    # Team-code id without a players-map row still canonicalizes.
    bare = sl._parse_player("SF", None, selected_position="DEF")
    assert bare["nfl_team"] == "SFO"
    assert bare["primary_position"] == "DEF"


def test_starter_zip_assigns_flex_and_bench():
    roster = sl.parse_roster(
        _load("rosters.json")[0],
        roster_positions=_load("league.json")["roster_positions"],
        week=2,
        league_id=config.SLEEPER_LEAGUE_ID,
        players_by_id=_load("players.json"),
    )
    by_id = {player["native_id"]: player for player in roster["players"]}
    assert by_id["slow"]["selected_position"] == "RB"
    assert by_id["7564"]["selected_position"] == "WR"
    assert by_id["flex"]["selected_position"] == "W/R/T"
    assert by_id["flex2"]["selected_position"] == "W/R/T"
    assert by_id["3198"]["selected_position"] == "BN"
    assert by_id["3198"]["native_player_key"] == "sleeper:3198"
    assert roster["week"] == 2
    assert roster["team_key"] == f"{config.SLEEPER_LEAGUE_KEY}.t.6"


def test_taxi_slots_nonzero_fails_loud():
    league = _load("league.json")
    league["settings"]["taxi_slots"] = 2
    with pytest.raises(ValueError, match="taxi_slots"):
        sl.map_state(
            league=league,
            rosters=_load("rosters.json"),
            users=_load("users.json"),
            state=_load("state_nfl.json"),
            user_id=USER_ID,
            season=2026,
            synced_at=SYNCED_AT,
            players_by_id=_load("players.json"),
        )


def test_taxi_players_fail_loud():
    raw = _load("rosters.json")[0]
    raw["taxi"] = ["3198"]
    with pytest.raises(ValueError, match="taxi players are unsupported"):
        sl.parse_roster(
            raw,
            roster_positions=_load("league.json")["roster_positions"],
            week=2,
            league_id=config.SLEEPER_LEAGUE_ID,
            players_by_id=_load("players.json"),
        )


def test_reserve_player_is_ir_not_bench():
    raw = _load("rosters.json")[0]
    raw["reserve"] = ["3198"]
    roster = sl.parse_roster(
        raw,
        roster_positions=_load("league.json")["roster_positions"],
        week=2,
        league_id=config.SLEEPER_LEAGUE_ID,
        players_by_id=_load("players.json"),
    )
    henry = next(player for player in roster["players"] if player["native_id"] == "3198")
    assert henry["selected_position"] == "IR"


def test_starter_length_mismatch_fails():
    raw = _load("rosters.json")[0]
    raw["starters"] = raw["starters"][:-1]
    with pytest.raises(ValueError, match="starters length"):
        sl.parse_roster(
            raw,
            roster_positions=_load("league.json")["roster_positions"],
            week=2,
            league_id=config.SLEEPER_LEAGUE_ID,
            players_by_id=_load("players.json"),
        )


def test_mapped_state_is_a_league_bundle_keyed_by_sleeper_league_and_nfl_state_week():
    bundle = _state()
    assert bundle.data["source"] == "sleeper"
    assert bundle.data["schema_version"] == 2
    assert bundle.league["league_key"] == config.SLEEPER_LEAGUE_KEY
    assert bundle.league["league_id"] == config.SLEEPER_LEAGUE_ID
    assert bundle.league["name"] == "Harbor After Hours"
    assert bundle.league["current_week"] == 2
    assert bundle.league["num_teams"] == 2
    provider = bundle.settings["provider_settings"]
    assert provider["playoff_week_start"] == 15
    assert provider["taxi_slots"] == 0
    assert provider["max_keepers"] == 1
    slots = roster_slot_counts(bundle.settings["roster_slots"])
    assert slots["W/R/T"] == 2
    assert slots["BN"] == 5
    # Settings the league scores that no projection source emits are
    # reported as not modeled, never absorbed as zero-effect weights.
    unmapped = {rule["provider_name"] for rule in bundle.settings["unmapped_scoring_rules"]}
    assert unmapped == {
        "st_ff",
        "st_fum_rec",
        "def_st_fum_rec",
    }
    mapped = {rule["stat_key"] for rule in bundle.settings["scoring_rules"]}
    assert unmapped.isdisjoint(mapped)
    assert mapped >= {"ff", "fgm_60p", "fgmiss"}
    assert "def_st_ff" not in mapped
    ff_rule = next(rule for rule in bundle.settings["scoring_rules"] if rule["stat_key"] == "ff")
    assert ff_rule["points"] == 1.0


def test_nfl_state_from_another_season_is_rejected():
    """state/nfl is snapshotted globally, so a stale replay must not set the week."""
    state = _load("state_nfl.json") | {"season": 2025}
    with pytest.raises(ValueError, match="does not match league season"):
        _state(state=state)


def test_player_return_tds_are_not_scored_as_the_defense():
    """st_td is a player's own return TD; _normalize_stats keeps def_ret_td for DEF."""
    parsed = sl.parse_scoring_settings({"st_td": 6.0, "def_st_td": 6.0, "rec": 1.0})
    weights = parsed["weights"]
    assert weights["pr_td"] == 6.0
    assert weights["def_kr_td"] == 6.0
    assert weights["def_ret_td"] == 6.0


def test_player_and_defense_return_tds_can_score_differently():
    """They collapsed onto one key before, so unequal values failed to load at all."""
    weights = sl.parse_scoring_settings({"st_td": 6.0, "def_st_td": 4.0})["weights"]
    assert weights["pr_td"] == 6.0
    assert weights["def_ret_td"] == 4.0


def test_season_mismatch_is_rejected():
    with pytest.raises(ValueError, match="does not match"):
        sl.map_state(
            league=_load("league.json"),
            rosters=_load("rosters.json"),
            users=_load("users.json"),
            state=_load("state_nfl.json"),
            user_id=USER_ID,
            season=2024,
            synced_at=SYNCED_AT,
            players_by_id=_load("players.json"),
        )


def test_resolve_batch_uses_sleeper_ids_not_yahoo():
    class _Store:
        def resolve_batch(self, source, native_ids):
            assert source == "sleeper"
            assert "3198" in native_ids
            assert "29279" not in native_ids
            return {
                "3198": {
                    "player_key": "12626",
                    "full_name": "Derrick Henry",
                    "position": "RB",
                    "team": "BAL",
                }
            }

    roster = sl.parse_roster(
        _load("rosters.json")[0],
        roster_positions=_load("league.json")["roster_positions"],
        week=2,
        league_id=config.SLEEPER_LEAGUE_ID,
        players_by_id=_load("players.json"),
    )
    rows = sl.resolve_sleeper_roster_rows(_Store(), roster["players"])
    henry = next(row for row in rows if row["native_id"] == "3198")
    defense = next(row for row in rows if row["native_id"] == "SF")
    unknown = next(row for row in rows if row["native_id"] == "slow")
    assert henry["player_key"] == "12626"
    assert henry["matched"] is True
    assert defense["player_key"] == "def:SFO"
    assert defense["matched"] is True
    assert unknown["player_key"] == "sleeper:slow"
    assert unknown["matched"] is False


def test_resolve_recomputes_eligible_positions_from_final_position():
    """Stale Sleeper WR eligibility must not survive a crosswalk RB identity."""
    from ffb.lineup import can_fill

    player = sl._parse_player(
        "misfiled",
        {
            "first_name": "Misfiled",
            "last_name": "Back",
            "position": "WR",
            "team": "BAL",
        },
        selected_position="WR",
    )
    assert player["eligible_positions"] == ["WR", "W/R/T"]

    class _Store:
        def resolve_batch(self, source, native_ids):
            assert source == "sleeper"
            return {
                "misfiled": {
                    "player_key": "rb-xw",
                    "full_name": "Misfiled Back",
                    "position": "RB",
                    "team": "BAL",
                }
            }

    [row] = sl.resolve_sleeper_roster_rows(_Store(), [player])
    assert row["position"] == "RB"
    assert row["primary_position"] == "RB"
    assert row["eligible_positions"] == ["RB", "W/R/T"]
    assert can_fill(row, "RB") is True
    assert can_fill(row, "WR") is False
    assert can_fill(row, "W/R/T") is True


def test_resolve_def_overwrites_stale_skill_eligibility():
    player = {
        "native_id": "SF",
        "native_player_key": "sleeper:SF",
        "name": "49ers",
        "nfl_team": "SFO",
        "primary_position": "DEF",
        "eligible_positions": ["WR", "W/R/T"],
        "selected_position": "DEF",
    }

    class _Store:
        def resolve_batch(self, source, native_ids):
            return {}

    [row] = sl.resolve_sleeper_roster_rows(_Store(), [player])
    assert row["player_key"] == "def:SFO"
    assert row["position"] == "DEF"
    assert row["eligible_positions"] == ["DEF"]


def test_multi_position_player_keeps_its_second_position_slot():
    """A QB/TE must be considered for the TE slot, not just QB."""
    from ffb.lineup import can_fill

    player = sl._parse_player(
        "dual",
        {
            "first_name": "Dual",
            "last_name": "Threat",
            "position": "QB",
            "team": "BAL",
            "fantasy_positions": ["QB", "TE"],
        },
        selected_position="QB",
    )
    assert player["eligible_positions"] == ["QB", "TE", "W/R/T"]
    assert can_fill(player, "QB") is True
    assert can_fill(player, "TE") is True
    assert can_fill(player, "W/R/T") is True


def test_unmodeled_fantasy_positions_are_ignored():
    """IDP and other labels must not become slots no league has."""
    player = sl._parse_player(
        "idp",
        {
            "first_name": "Line",
            "last_name": "Backer",
            "position": "RB",
            "team": "BAL",
            "fantasy_positions": ["RB", "LB", "DL", 7],
        },
        selected_position="RB",
    )
    assert player["eligible_positions"] == ["RB", "W/R/T"]


def test_stale_provider_primary_position_never_adds_its_own_slot():
    """The crosswalk position is authoritative; only extra positions survive."""
    from ffb import identity

    # Sleeper says WR, crosswalk says RB: RB's slots, and no WR.
    assert identity.merge_eligibility("RB", "WR", ["WR", "W/R/T"]) == ["RB", "W/R/T"]
    # Sleeper says QB/TE, crosswalk agrees on QB: the TE slot survives.
    assert identity.merge_eligibility("QB", "QB", ["QB", "TE", "W/R/T"]) == [
        "QB",
        "TE",
        "W/R/T",
    ]
    # A misfiled multi-position player keeps only the extra, not the stale primary.
    assert identity.merge_eligibility("RB", "WR", ["WR", "TE", "W/R/T"]) == [
        "RB",
        "W/R/T",
        "TE",
    ]


def test_stored_rosters_keep_multi_position_eligibility(store, crosswalk_rows):
    """The live path is the store, so the union has to survive replace_league_state."""
    from ffb.league import parse_bundle

    store.upsert_crosswalk(crosswalk_rows)
    data = json.loads(
        (pathlib.Path(__file__).parent / "fixtures" / "yahoo_league_minimal.json").read_text()
    )
    data["rosters"][0]["players"] = [
        {
            "native_id": "29279",
            "native_player_key": "1.p.29279",
            "name": "Derrick Henry",
            "nfl_team": "BAL",
            "primary_position": "RB",
            "eligible_positions": ["RB", "W/R/T", "TE"],
            "selected_position": "RB",
        }
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    [row] = store.league_roster_rows(2024)
    assert row["primary_position"] == "RB"
    assert "TE" in row["eligible_positions"]
    assert row["eligible_positions"][:2] == ["RB", "W/R/T"]


def test_matchups_become_a_sleeper_actuals_bundle():
    bundle = sl.actuals_from_matchups(
        league=_load("league.json"),
        matchups=_load("matchups_week2.json"),
        week=2,
        season=2026,
        synced_at=SYNCED_AT,
        players_by_id=_load("players.json"),
    )
    assert bundle.data["source"] == "sleeper"
    assert bundle.league["league_key"] == config.SLEEPER_LEAGUE_KEY
    assert bundle.league["week"] == 2
    assert bundle.league["num_teams"] == 2
    assert bundle.matchups == [
        {
            "matchup_id": "1",
            "week": 2,
            "teams": [
                {"team_key": f"{config.SLEEPER_LEAGUE_KEY}.t.6", "points": 101.5},
                {"team_key": f"{config.SLEEPER_LEAGUE_KEY}.t.1", "points": 88.0},
            ],
        }
    ]
    by_id = {player["native_id"]: player for player in bundle.players}
    assert by_id["3198"]["name"] == "Derrick Henry"
    assert by_id["3198"]["selected_position"] == "RB"
    assert by_id["3198"]["points"] == 24.0
    assert by_id["3198"]["native_player_key"] == "sleeper:3198"
    assert by_id["slow"]["selected_position"] == "BN"
    assert by_id["slow"]["points"] == 2.0
    assert by_id["SF"]["selected_position"] == "DEF"
    assert by_id["rival-wr"]["team_key"].endswith(".t.1")


def test_matchups_prefer_custom_points_when_the_commissioner_overrode_the_total():
    matchups = _load("matchups_week2.json")
    matchups[0]["custom_points"] = 99.5
    bundle = sl.actuals_from_matchups(
        league=_load("league.json"),
        matchups=matchups,
        week=2,
        season=2026,
        synced_at=SYNCED_AT,
        players_by_id=_load("players.json"),
    )
    user = bundle.matchups[0]["teams"][0]
    assert user["points"] == 99.5


def test_matchups_without_player_points_are_refused():
    matchups = _load("matchups_week2.json")
    del matchups[0]["players_points"]
    with pytest.raises(ValueError, match="players_points"):
        sl.actuals_from_matchups(
            league=_load("league.json"),
            matchups=matchups,
            week=2,
            season=2026,
            synced_at=SYNCED_AT,
        )


def test_unpaired_matchup_ids_are_refused():
    matchups = _load("matchups_week2.json")
    matchups[1]["matchup_id"] = 2
    with pytest.raises(ValueError, match="pairs 1"):
        sl.actuals_from_matchups(
            league=_load("league.json"),
            matchups=matchups,
            week=2,
            season=2026,
            synced_at=SYNCED_AT,
        )


def _twelve_team_league():
    league = _load("league.json")
    league["total_rosters"] = 12
    return league


def _week15_entry(roster_id, matchup_id, points, starter_id, bench_id, starter_pts, bench_pts):
    return {
        "roster_id": roster_id,
        "matchup_id": matchup_id,
        "points": points,
        "players": [starter_id, bench_id],
        "starters": [starter_id, "0", "0", "0", "0", "0", "0", "0", "0", "0"],
        "players_points": {starter_id: starter_pts, bench_id: bench_pts},
    }


def _week15_matchups():
    """Live Week 15 shape: four paired playoff games and four null-id byes."""
    rows = [
        (6, 1, 132.88, "r6-qb", "r6-bn", 20.0, 4.0),
        (11, 1, 111.6, "r11-qb", "r11-bn", 18.0, 3.0),
        (2, 2, 105.76, "r2-qb", "r2-bn", 16.0, 2.0),
        (4, 2, 130.68, "r4-qb", "r4-bn", 22.0, 5.0),
        (3, 4, 131.44, "r3-qb", "r3-bn", 21.0, 1.0),
        (9, 4, 120.38, "r9-qb", "r9-bn", 17.0, 6.0),
        (5, 5, 117.1, "r5-qb", "r5-bn", 15.0, 7.0),
        (12, 5, 103.4, "r12-qb", "r12-bn", 14.0, 8.0),
        (1, None, 80.92, "r1-qb", "r1-bn", 10.0, 0.5),
        (7, None, 115.44, "r7-qb", "r7-bn", 12.0, 1.5),
        (8, None, 130.18, "r8-qb", "r8-bn", 19.0, 2.5),
        (10, None, 150.54, "r10-qb", "r10-bn", 25.0, 3.5),
    ]
    return [_week15_entry(*row) for row in rows]


def _clear_bye_players(rows):
    rows[8]["players"] = []
    rows[8]["players_points"] = {}


def _map_week15(matchups=None, league=None):
    return sl.actuals_from_matchups(
        league=league or _twelve_team_league(),
        matchups=matchups if matchups is not None else _week15_matchups(),
        week=15,
        season=2026,
        synced_at=SYNCED_AT,
    )


def test_week15_byes_keep_player_rows_and_omit_fake_matchups():
    bundle = _map_week15()
    prefix = config.SLEEPER_LEAGUE_KEY
    assert bundle.matchups == [
        {
            "matchup_id": "1",
            "week": 15,
            "teams": [
                {"team_key": f"{prefix}.t.6", "points": 132.88},
                {"team_key": f"{prefix}.t.11", "points": 111.6},
            ],
        },
        {
            "matchup_id": "2",
            "week": 15,
            "teams": [
                {"team_key": f"{prefix}.t.2", "points": 105.76},
                {"team_key": f"{prefix}.t.4", "points": 130.68},
            ],
        },
        {
            "matchup_id": "4",
            "week": 15,
            "teams": [
                {"team_key": f"{prefix}.t.3", "points": 131.44},
                {"team_key": f"{prefix}.t.9", "points": 120.38},
            ],
        },
        {
            "matchup_id": "5",
            "week": 15,
            "teams": [
                {"team_key": f"{prefix}.t.5", "points": 117.1},
                {"team_key": f"{prefix}.t.12", "points": 103.4},
            ],
        },
    ]
    assert len(bundle.players) == 24
    by_id = {player["native_id"]: player for player in bundle.players}
    assert by_id["r6-qb"]["selected_position"] == "QB"
    assert by_id["r6-qb"]["points"] == 20.0
    assert by_id["r6-bn"]["selected_position"] == "BN"
    assert by_id["r6-bn"]["points"] == 4.0
    assert by_id["r1-qb"]["team_key"] == f"{prefix}.t.1"
    assert by_id["r1-qb"]["selected_position"] == "QB"
    assert by_id["r1-qb"]["points"] == 10.0
    assert by_id["r10-bn"]["team_key"] == f"{prefix}.t.10"
    assert by_id["r10-bn"]["selected_position"] == "BN"
    bye_keys = {f"{prefix}.t.{rid}" for rid in (1, 7, 8, 10)}
    paired_keys = {team["team_key"] for matchup in bundle.matchups for team in matchup["teams"]}
    assert paired_keys.isdisjoint(bye_keys)
    assert {player["team_key"] for player in bundle.players} == paired_keys | bye_keys


def test_playoff_bye_without_starters_keeps_player_scores():
    """FFB-32: a bye may have no starter slots even when other teams play."""
    matchups = _week15_matchups()
    matchups[8]["starters"] = None
    bundle = _map_week15(matchups)
    assert bundle is not None
    player = next(player for player in bundle.players if player["native_id"] == "r1-qb")
    assert (player["selected_position"], player["points"]) == ("BN", 10.0)


def test_integer_zero_is_a_matchup_id_not_a_bye():
    matchups = _load("matchups_week2.json")
    matchups[0]["matchup_id"] = 0
    matchups[1]["matchup_id"] = 0
    bundle = sl.actuals_from_matchups(
        league=_load("league.json"),
        matchups=matchups,
        week=2,
        season=2026,
        synced_at=SYNCED_AT,
    )
    assert bundle.matchups[0]["matchup_id"] == "0"
    assert len(bundle.matchups) == 1


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda rows: rows[0].__setitem__("matchup_id", ""), "matchup_id"),
        (lambda rows: rows[0].__setitem__("matchup_id", True), "matchup_id"),
        (lambda rows: rows[0].__setitem__("matchup_id", 1.5), "matchup_id"),
        (lambda rows: rows[0].__setitem__("matchup_id", 0), "pairs 1"),
        (lambda rows: rows[8].__setitem__("matchup_id", 1), "pairs 3"),
        (lambda rows: rows[1].__setitem__("matchup_id", None), "pairs 1"),
        (lambda rows: rows[0].pop("matchup_id"), "matchup_id"),
        (lambda rows: rows[0].pop("players_points"), "players_points"),
        (lambda rows: rows[8].pop("players_points"), "players_points"),
        (lambda rows: rows[0].pop("points"), "points"),
        (lambda rows: rows[8].pop("points"), "points"),
        (lambda rows: rows.__setitem__(0, "nope"), "object"),
        (lambda rows: rows.pop(), "rosters"),
        (lambda rows: rows[8].__setitem__("roster_id", 6), "roster"),
        (lambda rows: rows[9].__setitem__("roster_id", 1), "roster"),
        (_clear_bye_players, "team"),
    ],
)
def test_week15_matchups_refuse_malformed_payloads(mutate, match):
    matchups = _week15_matchups()
    mutate(matchups)
    with pytest.raises(ValueError, match=match):
        _map_week15(matchups)


class _CrosswalkStore:
    def __init__(self, rows):
        self.rows = rows
        self.asked = []

    def resolve_batch(self, source, native_ids):
        assert source == "sleeper"
        self.asked.extend(native_ids)
        return {nid: self.rows[nid] for nid in native_ids if nid in self.rows}


def test_free_agent_eligibility_keeps_only_multi_position_players_that_resolve():
    players = {
        "4381": {"position": "QB", "fantasy_positions": ["QB", "TE"]},
        "9001": {"position": "WR", "fantasy_positions": ["WR"]},
        "9002": {"position": "TE", "fantasy_positions": ["TE", "QB"]},
        "9003": {"position": "LB", "fantasy_positions": ["LB", "DL"]},
    }
    store = _CrosswalkStore(
        {"4381": {"player_key": "13136", "position": "QB", "full_name": "Taysom Hill"}}
    )
    eligibility = sl.free_agent_eligibility(store, players)
    # Single-position players never reach the crosswalk; an unresolved one is skipped.
    assert sorted(store.asked) == ["4381", "9002"]
    assert eligibility == {"13136": ["QB", "TE", "W/R/T"]}


def _roster_row(native_id, name, slot, team_key):
    return {
        "team_key": team_key,
        "native_id": native_id,
        "native_player_key": f"sleeper:{native_id}",
        "full_name": name,
        "nfl_team": "GB",
        "primary_position": "K",
        "eligible_positions": ["K"],
        "selected_position": slot,
        "player_key": native_id,
        "matched": True,
    }


def test_week_roster_drops_a_later_add_and_keeps_a_player_still_on_the_matchup():
    """Bass is on /rosters only. Smack's drop has not taken effect, so he still starts."""
    league_id = _load("league.json")["league_id"]
    team_key = f"sleeper:{league_id}.t.6"
    stored = [
        _roster_row("bass", "Tyler Bass", "K", team_key),
        _roster_row("hurt", "Hurt Kicker", "IR", team_key),
    ]
    matchups = [
        {
            "roster_id": 6,
            "matchup_id": None,
            "players": ["smack", "hurt"],
            "starters": ["smack"],
        }
    ]
    store = _CrosswalkStore(
        {
            "smack": {
                "player_key": "k-smack",
                "position": "K",
                "team": "GB",
                "full_name": "Trey Smack",
            }
        }
    )
    rows = sl.roster_rows_for_week(
        stored,
        matchups,
        league_id=league_id,
        week=8,
        roster_positions=["K", "BN"],
        players_by_id={
            "smack": {"first_name": "Trey", "last_name": "Smack", "position": "K", "team": "GB"}
        },
        store=store,
    )
    by_id = {row["native_id"]: row for row in rows}

    assert "bass" not in by_id
    assert by_id["hurt"]["selected_position"] == "IR"
    assert by_id["smack"]["selected_position"] == "K"
    assert by_id["smack"]["full_name"] == "Trey Smack"
    assert by_id["smack"]["player_key"] == "k-smack"
    assert by_id["smack"]["team_key"] == team_key
