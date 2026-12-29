"""Historical kicker scoring for the Sleeper calibration priors."""

import json
from pathlib import Path

import nflreadpy
import polars as pl
import pytest

from ffb.config import ScoringConfig
from ffb.scoring import ppr_points
from ffb.sources.player_stats import fetch_player_stats, parse_actuals
from ffb.sources.sleeper_league import parse_scoring_settings

LEAGUE = Path(__file__).parent / "fixtures" / "sleeper" / "league.json"


@pytest.mark.parametrize(
    ("player", "points"),
    [
        pytest.param(
            {
                "player_id": "00-0037692",
                "player_display_name": "Brandon Aubrey",
                "team": "DAL",
                "week": 3,
                "fg_made_50_59": 1,
                "fg_made_60_": 1,
                "fg_missed": 0,
                "pat_made": 1,
                "pat_missed": 0,
            },
            12,
            id="Aubrey-2024-week-3-51-and-65-yards-plus-PAT",
        ),
        pytest.param(
            {
                "player_id": "00-0036162",
                "player_display_name": "Tyler Bass",
                "team": "BUF",
                "week": 6,
                "fg_made_20_29": 1,
                "fg_missed": 1,
                "pat_made": 2,
                "pat_missed": 1,
            },
            3,
            id="Bass-2024-week-6-22-yards-two-PATs-and-two-misses",
        ),
    ],
)
def test_kicker_priors_score_each_distance_band_and_missed_kick(monkeypatch, player, points):
    """ffb-o5u: Score two recorded nflverse player weeks using Sleeper's league rules."""
    stats = pl.DataFrame([{"season": 2024, "season_type": "REG", "position": "K", **player}])
    monkeypatch.setattr(nflreadpy, "load_player_stats", lambda **_: stats)
    monkeypatch.setattr(nflreadpy, "load_schedules", lambda **_: pl.DataFrame())
    scoring = parse_scoring_settings(json.loads(LEAGUE.read_text())["scoring_settings"])

    (actual,) = parse_actuals(fetch_player_stats(2024), 2024)

    assert ppr_points(actual["stats"], ScoringConfig(weights=scoring["weights"])) == points
