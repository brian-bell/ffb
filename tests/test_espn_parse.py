"""Parsing raw ESPN player objects into normalized projection rows."""

import json
from pathlib import Path

import httpx
import pytest

from ffb.config import FANTASY_POSITIONS, LEAGUE_SCORING, ScoringConfig
from ffb.scoring import ppr_points
from ffb.sources.espn import fetch_projections, parse_projections, snapshot_key
from ffb.sources.sleeper_league import parse_scoring_settings

FIXTURE = Path(__file__).parent / "fixtures" / "espn_projections_sample.json"
WEEK_FIXTURE = Path(__file__).parent / "fixtures" / "espn_projections_week1_sample.json"


@pytest.fixture
def raw():
    return json.loads(FIXTURE.read_text())


def projection_player(*, active, pro_team_id):
    return {
        "id": 1,
        "fullName": "Activity Test Player",
        "active": active,
        "defaultPositionId": 2,
        "proTeamId": pro_team_id,
        "stats": [
            {
                "statSourceId": 1,
                "scoringPeriodId": 0,
                "stats": {"24": 100.0},
            }
        ],
    }


def test_parses_season_projection_and_translates_stats(raw):
    rows = parse_projections(raw, season=2024)
    henry = next(r for r in rows if r["native_id"] == "3043078")
    assert henry["full_name"] == "Derrick Henry"
    assert henry["position"] == "RB"
    assert henry["source"] == "espn"
    assert henry["scope"] == "season"
    assert henry["season"] == 2024
    # ESPN numeric stat ids translated to our keys.
    assert henry["stats"]["rush_yd"] == 1075.87
    assert henry["stats"]["rush_td"] == 11.58
    assert henry["stats"]["rec"] == 23.57
    assert henry["stats"]["fum_lost"] == 0.89


def test_marks_active_player_on_a_current_team_draftable():
    raw = [projection_player(active=True, pro_team_id=2)]

    assert parse_projections(raw, season=2026)[0]["draftable"] is True


def test_marks_inactive_player_with_a_stale_team_non_draftable():
    rows = parse_projections([projection_player(active=False, pro_team_id=2)], season=2026)

    assert rows[0]["draftable"] is False


@pytest.mark.parametrize("pro_team_id", [0, 99, None])
def test_marks_active_player_without_a_current_team_non_draftable(pro_team_id):
    rows = parse_projections([projection_player(active=True, pro_team_id=pro_team_id)], season=2026)

    assert rows[0]["draftable"] is False
    assert rows[0]["stats"]["rush_yd"] == 100.0


def test_unmapped_stat_ids_are_dropped(raw):
    henry = next(r for r in parse_projections(raw, season=2024) if r["native_id"] == "3043078")
    # id 58 (targets) is unmapped -> must not leak a numeric key into stats.
    assert "58" not in henry["stats"]
    assert all(isinstance(k, str) and not k.isdigit() for k in henry["stats"])


def test_translated_stats_score_sensibly(raw):
    # The whole point of translation: our PPR scores ESPN stats like Sleeper's.
    allen = next(r for r in parse_projections(raw, season=2024) if r["native_id"] == "3918298")
    assert 290 < ppr_points(allen["stats"]) < 330  # elite-QB range


def test_decodes_real_kicker_projection(raw):
    """ffb-ivw: Fractional distance bands still sum to the provider's total makes."""
    kicker = next(player for player in raw if player["id"] == 15683)
    provider_fg_total = kicker["stats"][0]["stats"]["83"]
    tucker = parse_projections([kicker], season=2024)[0]

    assert tucker["position"] == "K"
    assert tucker["stats"] == pytest.approx(
        {
            "fgm_50p": 4.222432766,
            "fgm_40_49": 7.461598239,
            "fgm_30_39": 16.46551991,
            "fgm_60p": 0.4,
            "fgmiss": 3.931863785,
            "xpm": 43.46817787,
        }
    )
    assert sum(value for key, value in tucker["stats"].items() if key.startswith("fgm_")) == (
        pytest.approx(provider_fg_total)
    )
    assert round(tucker["stats"]["xpm"]) == 43
    assert ppr_points(tucker["stats"], LEAGUE_SCORING) == 0.0


def test_overlapping_espn_long_field_goals_score_once(raw):
    """ffb-ivw: The approved 55- and 60-yard example scores 5 + 6, not 5 + 5 + 6."""
    kicker = next(player for player in raw if player["id"] == 15683)
    kicker["stats"][0]["stats"] = {"74": 2, "201": 1}
    league = FIXTURE.parent / "sleeper" / "league.json"
    scoring = parse_scoring_settings(json.loads(league.read_text())["scoring_settings"])

    (row,) = parse_projections([kicker], season=2024)

    assert ppr_points(row["stats"], ScoringConfig(weights=scoring["weights"])) == 11


def test_decodes_and_normalizes_real_team_defense_projection(raw):
    defense = next(r for r in parse_projections(raw, season=2024) if r["native_id"] == "-16025")

    assert defense["position"] == "DEF"
    assert defense["team"] == "SFO"
    assert defense["stats"] == pytest.approx(
        {
            "pts_allow_0": 0.291929508,
            "pts_allow_1_6": 1.319214979,
            "pts_allow_7_13": 4.357664964,
            "pts_allow_14_20": 6.07689997,
            "pts_allow_21_27": 2.97036147,
            "pts_allow_28_34": 1.59156904,
            "pts_allow_35p": 0.392360068,
            "def_fum_td": 1.41976895,
            "int": 14.82473927,
            "fum_rec": 8.768537035,
            "blk_kick": 1.717854627,
            "safe": 0.214530562,
            "sack": 42.86403207,
            "def_ret_td": 0.551187564,
            "pass_int_td": 0.562739773,
            "ff": 8.25,
        }
    )
    assert ppr_points(defense["stats"], LEAGUE_SCORING) > 0


def test_does_not_assign_team_return_touchdowns_to_offensive_players():
    raw = [
        {
            "id": 1,
            "fullName": "Kick Returner",
            "defaultPositionId": 3,
            "proTeamId": 2,
            "stats": [
                {
                    "statSourceId": 1,
                    "scoringPeriodId": 0,
                    "stats": {"101": 1.0, "102": 2.0},
                }
            ],
        }
    ]

    assert parse_projections(raw, season=2026) == []


def test_ignores_actuals_keeps_projection(raw):
    henry = next(r for r in parse_projections(raw, season=2024) if r["native_id"] == "3043078")
    # The statSourceId=0 (actual) line has rush_yd 999; projection has 1075.87.
    assert henry["stats"]["rush_yd"] == 1075.87


def test_skips_players_without_season_projection(raw):
    rows = parse_projections(raw, season=2024)
    assert all(r["native_id"] != "999901" for r in rows)  # actual-only player


def test_skips_malformed_projection_without_stats(raw):
    rows = parse_projections(raw, season=2024)
    assert all(r["native_id"] != "999902" for r in rows)  # projection entry has no stats


def test_src_pts_is_none(raw):
    # ESPN's appliedTotal is 0 in this view; we compute points ourselves.
    henry = next(r for r in parse_projections(raw, season=2024) if r["native_id"] == "3043078")
    assert henry["src_pts_ppr"] is None


def test_excludes_scorable_idp_rows(raw):
    # Roquan Smith (LB) carries decodable stats (ints, sacks), but IDP positions
    # are outside the standard lineup; scorability alone must not keep a row.
    rows = parse_projections(raw, season=2024)
    assert all(r["native_id"] != "3915189" for r in rows)
    # No position=None row survives either — the old "Unknown section" leak.
    assert all(r["position"] in FANTASY_POSITIONS for r in rows)


def test_punter_and_unmapped_positions_excluded(raw):
    # Punters (defaultPositionId 7) have no map entry -> position None -> dropped
    # even when the row carries a decodable stat.
    rows = parse_projections(raw, season=2024)
    assert all(r["native_id"] != "15928" for r in rows)


def test_idp_opt_in_retains_row(raw):
    # The escape hatch for a future IDP league: widening the allowlist with a
    # superset keeps the IDP row, decoded with a real position label.
    rows = parse_projections(raw, season=2024, allowed_positions=set(FANTASY_POSITIONS) | {"LB"})
    roquan = next(r for r in rows if r["native_id"] == "3915189")
    assert roquan["position"] == "LB"
    assert roquan["stats"]["int"] == 0.68362502
    assert roquan["stats"]["sack"] == 1.890186109
    # The punter's position is still unmapped -> still excluded under the opt-in.
    assert all(r["native_id"] != "15928" for r in rows)


def test_snapshot_key_encodes_season_and_optional_week():
    assert snapshot_key(2026) == "espn/projections_2026"
    assert snapshot_key(2026, week=1) == "espn/projections_2026_week1"


def test_weekly_parse_selects_scoring_period_and_emits_week_scope():
    raw = json.loads(WEEK_FIXTURE.read_text())
    rows = parse_projections(raw, season=2024, week=1)
    henry = next(r for r in rows if r["native_id"] == "3043078")
    assert henry["scope"] == "week1"
    assert henry["stats"]["rush_yd"] == 72.0
    assert henry["stats"]["rush_td"] == 0.6
    assert all(r["scope"] == "week1" for r in rows)
    assert all(r["native_id"] != "4362628" for r in rows)
    assert all(r["native_id"] != "999901" for r in rows)
    assert all(r["native_id"] != "3915189" for r in rows)
    defense = next(r for r in rows if r["native_id"] == "-16025")
    assert defense["position"] == "DEF"
    assert defense["stats"]["sack"] == 2.5


def test_season_parse_ignores_weekly_scoring_period_entries():
    raw = json.loads(WEEK_FIXTURE.read_text())
    rows = parse_projections(raw, season=2024)
    henry = next(r for r in rows if r["native_id"] == "3043078")
    assert henry["scope"] == "season"
    assert henry["stats"]["rush_yd"] == 1075.87


def test_fetch_weekly_sets_scoring_period(monkeypatch):
    captured: dict[str, object] = {}

    def fake_get(url, *, params, headers, timeout):
        captured["url"] = url
        captured["params"] = params
        request = httpx.Request("GET", url, params=params, headers=headers)
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(httpx, "get", fake_get)
    fetch_projections(2026, week=1)
    assert captured["params"]["scoringPeriodId"] == 1
    assert captured["params"]["view"] == "kona_player_info"


def test_fetch_season_uses_scoring_period_zero(monkeypatch):
    captured: dict[str, object] = {}

    def fake_get(url, *, params, headers, timeout):
        captured["params"] = params
        request = httpx.Request("GET", url, params=params, headers=headers)
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(httpx, "get", fake_get)
    fetch_projections(2026)
    assert captured["params"]["scoringPeriodId"] == 0


def test_skips_rows_with_no_scorable_stats():
    # Rows carrying only attempts/aggregate totals still have nothing scorable.
    # They must be skipped, not emitted as 0-point source contributions.
    raw = [
        {
            "id": 15000,
            "fullName": "Some Kicker",
            "defaultPositionId": 5,  # K
            "stats": [{"statSourceId": 1, "scoringPeriodId": 0, "stats": {"75": 20.0, "87": 5.0}}],
        },
        {
            "id": 16000,
            "fullName": "Some D/ST",
            "defaultPositionId": 16,  # D/ST
            "stats": [
                {"statSourceId": 1, "scoringPeriodId": 0, "stats": {"100": 3.0, "120": 10.0}}
            ],
        },
    ]
    assert parse_projections(raw, season=2024) == []
