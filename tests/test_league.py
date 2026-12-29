"""LeagueBundle contract and stored-state behavior."""

import copy
import json
from pathlib import Path

import pytest

from ffb import config
from ffb.league import parse_bundle

FIXTURE = Path(__file__).parent / "fixtures" / "yahoo_league_minimal.json"


def _bundle(**changes):
    data = json.loads(FIXTURE.read_text())
    data.update(changes)
    return data


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema_version": 3}, "schema_version"),
        ({"extra": "typo"}, "unknown"),
        ({"rosters": []}, "every team"),
    ],
)
def test_bundle_rejects_closed_schema_and_missing_current_week_coverage(change, message):
    with pytest.raises(ValueError, match=message):
        parse_bundle(_bundle(**change), season=2024)


def test_bundle_rejects_roster_for_a_different_week():
    data = _bundle()
    data["rosters"][0]["week"] = 2
    with pytest.raises(ValueError, match="current_week"):
        parse_bundle(data, season=2024)


def test_replace_league_state_keeps_earlier_rosters_and_resolves_yahoo_ids(store, crosswalk_rows):
    store.upsert_crosswalk(crosswalk_rows)
    data = _bundle()
    data["rosters"][0]["players"] = [
        {
            "native_id": "29279",
            "native_player_key": "1.p.29279",
            "name": "Derrick Henry",
            "nfl_team": "BAL",
            "primary_position": "RB",
            "eligible_positions": ["RB"],
            "selected_position": "RB",
        },
        {
            "native_id": "missing",
            "native_player_key": "1.p.missing",
            "name": "Unknown",
            "nfl_team": None,
            "primary_position": "WR",
            "eligible_positions": ["WR"],
            "selected_position": "BN",
        },
    ]
    assert store.replace_league_state(parse_bundle(data, season=2024)) == {
        "teams": 1,
        "players": 2,
        "matched": 1,
        "unmatched": 1,
    }
    rows = store.league_roster_rows(2024)
    assert {(row["player_key"], row["matched"]) for row in rows} == {
        ("12626", True),
        ("yahoo:missing", False),
    }

    store.conn.execute(
        "INSERT INTO league_rosters VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            2024,
            "yahoo:1.l.mock-1",
            0,
            "1.l.mock-1.t.1",
            "old",
            "1.p.old",
            "Old",
            None,
            "QB",
            "[]",
            "QB",
            "yahoo:old",
            False,
        ],
    )
    changed = copy.deepcopy(data)
    changed["rosters"][0]["players"] = []
    store.replace_league_state(parse_bundle(changed, season=2024))
    assert store.league_roster_rows(2024) == []
    assert len(store.league_roster_rows(2024, week=0)) == 1


def test_refresh_league_roster_identities_heals_yahoo_fallback_after_late_crosswalk(
    store, crosswalk_rows
):
    data = _bundle()
    data["rosters"][0]["players"] = [
        {
            "native_id": "29279",
            "native_player_key": "1.p.29279",
            "name": "Derrick Henry",
            "nfl_team": "BAL",
            "primary_position": "RB",
            "eligible_positions": ["RB"],
            "selected_position": "RB",
        }
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    stuck = store.league_roster_rows(2024)[0]
    assert stuck["player_key"] == "yahoo:29279"
    assert stuck["matched"] is False

    store.upsert_crosswalk(crosswalk_rows)
    assert store.refresh_league_roster_identities(2024) == 1

    healed = store.league_roster_rows(2024)[0]
    assert healed["player_key"] == "12626"
    assert healed["matched"] is True
    assert healed["full_name"] == "Derrick Henry"
    assert store.refresh_league_roster_identities(2024) == 0


def _v1_bundle():
    """A schema-v1 bundle: one roster carries the pre-cutover identity spelling."""
    data = json.loads(
        (Path(__file__).parent / "fixtures" / "yahoo_lineup_sitstart.json").read_text()
    )
    data["schema_version"] = 1
    for roster in data["rosters"]:
        for player in roster["players"]:
            player["yahoo_player_id"] = player.pop("native_id")
            player["yahoo_player_key"] = player.pop("native_player_key")
    return data


def test_parse_bundle_upgrades_schema_v1_identity_fields():
    """v1 bundles at rest in KV still read, normalized to the v2 spelling."""
    bundle = parse_bundle(_v1_bundle(), season=2024)
    assert bundle.data["schema_version"] == 2
    players = [p for roster in bundle.rosters for p in roster["players"]]
    assert players
    for player in players:
        assert "yahoo_player_id" not in player
        assert player["native_id"] and player["native_player_key"]


def test_parse_bundle_rejects_a_bundle_mixing_v1_and_v2_identity_fields():
    data = _v1_bundle()
    data["rosters"][0]["players"][0]["native_id"] = "collide"
    with pytest.raises(ValueError, match="mixes schema-v1 and schema-v2"):
        parse_bundle(data, season=2024)


def _stored(store, *, league_key, source, name, synced_at, season=2024):
    """Persist a minimal league so selection can be exercised across providers."""
    data = _bundle()
    data["source"] = source
    data["synced_at"] = synced_at
    data["league"] = data["league"] | {"league_key": league_key, "name": name}
    store.replace_league_state(parse_bundle(data, season=season))


def test_resolve_league_key_requires_config_for_ambiguous_season(store):
    """a more recent sync does not decide which league is scored."""
    _stored(
        store,
        league_key="1.l.older",
        source="fixture",
        name="Older",
        synced_at="2026-09-01T00:00:00Z",
    )
    assert store.resolve_league_key(2024) == "yahoo:1.l.older"

    _stored(
        store,
        league_key="1.l.newer",
        source="fixture",
        name="Newer",
        synced_at="2026-09-10T00:00:00Z",
    )
    assert store.league_keys(2024) == ["yahoo:1.l.newer", "yahoo:1.l.older"]
    with pytest.raises(ValueError, match="FFB_YAHOO_LEAGUE_KEY"):
        store.resolve_league_key(2024)
    assert store.resolve_league_key(2024, "yahoo:1.l.older") == "yahoo:1.l.older"


def test_replace_league_state_scopes_to_one_league(store, monkeypatch):
    """Syncing one league must not delete another league's state for the season."""
    _stored(
        store,
        league_key="470.l.999999",
        source="yahoo",
        name="Yahoo",
        synced_at="2026-09-01T00:00:00Z",
    )
    _stored(
        store,
        league_key="1000000000000000042",
        source="sleeper",
        name="Sleeper",
        synced_at="2026-09-10T00:00:00Z",
    )
    assert store.league_keys(2024) == [
        "sleeper:1000000000000000042",
        "yahoo:470.l.999999",
    ]
    with pytest.raises(ValueError, match="FFB_YAHOO_LEAGUE_KEY"):
        store.resolve_league_key(2024)
    monkeypatch.setenv("FFB_YAHOO_LEAGUE_KEY", "470.l.999998")
    with pytest.raises(ValueError, match="FFB_YAHOO_LEAGUE_KEY") as exc:
        store.resolve_league_key(2024)
    assert "999998" not in str(exc.value)
    monkeypatch.setenv("FFB_YAHOO_LEAGUE_KEY", config.YAHOO_LEAGUE_KEY)
    assert store.resolve_league_key(2024) == config.YAHOO_LEAGUE_KEY
    assert store.league_context(2024, config.YAHOO_LEAGUE_KEY)["name"] == "Yahoo"
    assert store.league_context(2024, config.SLEEPER_LEAGUE_KEY)["name"] == "Sleeper"

    # Re-syncing Yahoo replaces only Yahoo.
    _stored(
        store,
        league_key="470.l.999999",
        source="yahoo",
        name="Yahoo Again",
        synced_at="2026-09-12T00:00:00Z",
    )
    assert store.league_context(2024, config.YAHOO_LEAGUE_KEY)["name"] == "Yahoo Again"
    assert store.league_context(2024, config.SLEEPER_LEAGUE_KEY)["name"] == "Sleeper"


def test_backfilling_a_past_week_does_not_move_the_league_clock_backwards(store):
    """A backfill pins its bundle to a past week; the league's week must not follow."""
    data = _bundle()
    data["league"] = data["league"] | {"current_week": 5}
    for roster in data["rosters"]:
        roster["week"] = 5
    store.replace_league_state(parse_bundle(data, season=2024))
    assert store.league_context(2024)["current_week"] == 5

    past = _bundle()
    past["league"] = past["league"] | {"current_week": 2}
    for roster in past["rosters"]:
        roster["week"] = 2
    store.replace_league_state(parse_bundle(past, season=2024))
    assert store.league_context(2024)["current_week"] == 5


def test_refresh_keeps_and_heals_named_defenses(store, crosswalk_rows):
    """Rams/Ravens/Broncos must stay def:<team> after the lineup re-resolve."""
    store.upsert_crosswalk(crosswalk_rows)
    data = _bundle()
    data["rosters"][0]["players"] = [
        {
            "native_id": "100014",
            "native_player_key": "461.p.100014",
            "name": "Rams",
            "nfl_team": "Rams",
            "primary_position": "DEF",
            "eligible_positions": ["DEF"],
            "selected_position": "DEF",
        },
        {
            "native_id": "100008",
            "native_player_key": "461.p.100008",
            "name": "Ravens",
            "nfl_team": None,
            "primary_position": "D/ST",
            "eligible_positions": ["DEF"],
            "selected_position": "DEF",
        },
        {
            "native_id": "DEN",
            "native_player_key": "sleeper:DEN",
            "name": "Denver Broncos",
            "nfl_team": "Denver Broncos",
            "primary_position": "DEF",
            "eligible_positions": ["DEF"],
            "selected_position": "DEF",
        },
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    by_name = {row["full_name"]: row for row in store.league_roster_rows(2024)}
    assert by_name["Rams"]["player_key"] == "def:LAR"
    assert by_name["Ravens"]["player_key"] == "def:BAL"
    assert by_name["Denver Broncos"]["player_key"] == "def:DEN"
    assert all(row["matched"] is True for row in by_name.values())

    # A previous refresh that only used the crosswalk left DEFs unmatched.
    store.conn.execute(
        "UPDATE league_rosters SET player_key = ?, matched = FALSE WHERE native_id = ?",
        ["yahoo:100014", "100014"],
    )
    assert store.refresh_league_roster_identities(2024) == 1
    healed = {row["full_name"]: row for row in store.league_roster_rows(2024)}
    assert healed["Rams"]["player_key"] == "def:LAR"
    assert healed["Rams"]["matched"] is True
    assert store.refresh_league_roster_identities(2024) == 0


def test_noisy_yahoo_defense_ids_resolve_and_refresh(store, crosswalk_rows):
    """A WR-shaped Rams row is still def:LAR. Los Angeles is not guessed as one."""
    store.upsert_crosswalk(crosswalk_rows)
    data = _bundle()
    data["rosters"][0]["players"] = [
        {
            "native_id": "100014",
            "native_player_key": "470.p.100014",
            "name": "Rams",
            "nfl_team": None,
            "primary_position": "WR",
            "eligible_positions": ["WR"],
            "selected_position": "BN",
        },
        {
            "native_id": "100024",
            "native_player_key": "470.p.100024",
            "name": "Los Angeles",
            "nfl_team": None,
            "primary_position": "WR",
            "eligible_positions": ["WR"],
            "selected_position": "BN",
        },
        {
            "native_id": "100033",
            "native_player_key": "470.p.100033",
            "name": "Ravens",
            "nfl_team": "BAL",
            "primary_position": "DEF",
            "eligible_positions": ["DEF"],
            "selected_position": "DEF",
        },
        {
            "native_id": "42424",
            "native_player_key": "470.p.42424",
            "name": "Los Angeles",
            "nfl_team": None,
            "primary_position": "WR",
            "eligible_positions": ["WR"],
            "selected_position": "BN",
        },
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    by_id = {row["native_id"]: row for row in store.league_roster_rows(2024)}
    assert by_id["100014"]["player_key"] == "def:LAR"
    assert by_id["100014"]["matched"] is True
    assert by_id["100014"]["primary_position"] == "DEF"
    assert by_id["100014"]["nfl_team"] == "LAR"
    assert by_id["100014"]["eligible_positions"] == ["DEF"]
    assert by_id["100024"]["player_key"] == "def:LAC"
    assert by_id["100024"]["matched"] is True
    assert by_id["100024"]["full_name"] == "Los Angeles"
    assert by_id["100033"]["player_key"] == "def:BAL"
    assert by_id["42424"]["player_key"] == "yahoo:42424"
    assert by_id["42424"]["matched"] is False
    assert by_id["42424"]["primary_position"] == "WR"

    store.conn.execute(
        """
        UPDATE league_rosters
        SET player_key = ?, matched = FALSE, nfl_team = NULL, primary_position = 'WR',
            eligible_positions_json = '["WR"]'
        WHERE native_id = ?
        """,
        ["yahoo:100014", "100014"],
    )
    assert store.refresh_league_roster_identities(2024) == 1
    healed = {row["native_id"]: row for row in store.league_roster_rows(2024)}
    assert healed["100014"]["player_key"] == "def:LAR"
    assert healed["100014"]["matched"] is True
    assert healed["100014"]["primary_position"] == "DEF"
    assert healed["100014"]["nfl_team"] == "LAR"
    assert healed["100014"]["eligible_positions"] == ["DEF"]
    assert healed["100024"]["player_key"] == "def:LAC"
    assert store.refresh_league_roster_identities(2024) == 0


def test_sleeper_roster_does_not_treat_yahoo_defense_ids_as_defenses(store, crosswalk_rows):
    """Sleeper native ids are not Yahoo D/ST ids, even when the number collides."""
    store.upsert_crosswalk(crosswalk_rows)
    data = _bundle()
    data["source"] = "sleeper"
    data["league"] = data["league"] | {"league_id": "sleeper-1", "league_key": "sleeper-1"}
    data["teams"][0]["team_key"] = "sleeper-1.t.1"
    data["rosters"][0]["team_key"] = "sleeper-1.t.1"
    data["rosters"][0]["players"] = [
        {
            "native_id": "100014",
            "native_player_key": "sleeper:100014",
            "name": "Not A Defense",
            "nfl_team": "LAR",
            "primary_position": "WR",
            "eligible_positions": ["WR"],
            "selected_position": "BN",
        }
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    [row] = store.league_roster_rows(2024, league_key="sleeper:sleeper-1")
    assert row["player_key"] == "sleeper:100014"
    assert row["matched"] is False
    assert row["primary_position"] == "WR"


def test_stored_defenses_keep_their_canonical_key(store, crosswalk_rows):
    """A D/ST has its own identity; storing it unmatched mislabels a player that scores."""
    store.upsert_crosswalk(crosswalk_rows)
    data = _bundle()
    data["rosters"][0]["players"] = [
        {
            "native_id": "SF",
            "native_player_key": "sleeper:SF",
            "name": "49ers",
            "nfl_team": "SFO",
            "primary_position": "DEF",
            "eligible_positions": ["DEF"],
            "selected_position": "DEF",
        }
    ]
    store.replace_league_state(parse_bundle(data, season=2024))
    [row] = store.league_roster_rows(2024)
    assert row["player_key"] == "def:SFO"
    # matched matters: the reader warns that unmatched rows "score zero", which
    # would be false for a defense that lineup.projection_key resolves anyway.
    assert row["matched"] is True
    assert row["primary_position"] == "DEF"


def test_first_sync_backfill_keeps_the_live_week_as_current(store):
    """A backfill must not make a past week the league's current week."""
    data = _bundle()
    data["league"] = data["league"] | {"current_week": 2}
    for roster in data["rosters"]:
        roster["week"] = 2
    # The provider reported the live week alongside the backfilled one.
    data["settings"] = data["settings"] | {
        "provider_settings": {**data["settings"]["provider_settings"], "nfl_week": 7}
    }
    store.replace_league_state(parse_bundle(data, season=2024))
    assert store.league_context(2024)["current_week"] == 7
