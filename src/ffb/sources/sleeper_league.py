"""Sleeper league adapter: unauthed fetch + pure raw -> sit/start mapping.

League and user identities come from the operator environment. The mapper
shares the LeagueBundle contract with the other league sources.

Endpoints (no auth)::

    GET https://api.sleeper.app/v1/league/{league_id}
    GET https://api.sleeper.app/v1/league/{league_id}/rosters
    GET https://api.sleeper.app/v1/league/{league_id}/users
    GET https://api.sleeper.app/v1/state/nfl

``native_id`` / ``native_player_key`` on mapped roster rows hold Sleeper
native ids. They are not Yahoo identities and must be resolved with
``resolve_batch("sleeper")``, never ``yahoo_id``.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from ffb import config, identity
from ffb.actuals import WeeklyActualsBundle, parse_actuals
from ffb.league import LeagueBundle, parse_bundle
from ffb.sources import sleeper_players
from ffb.sources.sleeper import USER_AGENT

log = logging.getLogger(__name__)

BASE_URL = "https://api.sleeper.app/v1"
_NON_STARTING_SLOTS = frozenset({"BN", "IR", "IL", "TAXI"})
_UNSUPPORTED_SLOTS = frozenset(
    {"SUPER_FLEX", "Q/W/R/T", "REC_FLEX", "IDP", "DL", "LB", "DB", "IDP_FLEX"}
)
_SLOT_MAP = {"FLEX": "W/R/T"}


class SleeperLeagueError(Exception):
    """Missing env config or an unusable Sleeper league payload."""


# --- thin fetch --------------------------------------------------------------


def _get(client: httpx.Client, path: str) -> Any:
    url = f"{BASE_URL}{path}"
    log.info("api request provider=sleeper method=GET")
    response = client.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=30.0,
    )
    log.info("api response provider=sleeper status=%s", response.status_code)
    response.raise_for_status()
    return response.json()


def fetch_league(client: httpx.Client, league_id: str) -> Any:
    return _get(client, f"/league/{league_id}")


def fetch_rosters(client: httpx.Client, league_id: str) -> Any:
    return _get(client, f"/league/{league_id}/rosters")


def fetch_users(client: httpx.Client, league_id: str) -> Any:
    return _get(client, f"/league/{league_id}/users")


def fetch_state(client: httpx.Client) -> Any:
    return _get(client, "/state/nfl")


def fetch_matchups(client: httpx.Client, league_id: str, week: int) -> Any:
    """One entry per roster for a completed week, carrying that week's starters."""
    return _get(client, f"/league/{league_id}/matchups/{week}")


def snapshot_key(league_id: str, resource: str) -> str:
    return f"sleeper/league_{league_id}_{resource}"


def matchups_snapshot_key(league_id: str, week: int) -> str:
    """Week-scoped, so unlike /rosters this snapshot really is a cache.

    A past week's matchups never change, so replaying one serves the same
    starters the live endpoint would.
    """
    return f"sleeper/league_{league_id}_matchups_week{week}"


def state_snapshot_key() -> str:
    return "sleeper/state_nfl"


# --- pure raw -> sit/start mapping -------------------------------------------


def sleeper_league_key(league_id: str) -> str:
    return f"sleeper:{league_id}"


def map_slot(position: str) -> str:
    """Map a Sleeper roster slot onto the labels ``compare_lineup`` already knows."""
    if position in _UNSUPPORTED_SLOTS:
        raise ValueError(f"unsupported Sleeper roster slot {position!r}")
    return _SLOT_MAP.get(position, position)


def collapse_roster_positions(positions: list[str]) -> list[dict[str, Any]]:
    """Count unique slots after FLEX → W/R/T. Reject SUPER_FLEX / IDP."""
    counts: dict[str, int] = {}
    order: list[str] = []
    for raw in positions:
        if not isinstance(raw, str) or not raw:
            raise ValueError("roster_positions must be nonempty strings")
        slot = map_slot(raw)
        if slot not in counts:
            order.append(slot)
            counts[slot] = 0
        counts[slot] += 1
    return [
        {"position": slot, "count": counts[slot], "is_starting": slot not in _NON_STARTING_SLOTS}
        for slot in order
    ]


def parse_scoring_settings(raw: Any) -> dict[str, Any]:
    """Map Sleeper scoring_settings to weights.

    Fail loud on unsupported settings. Settings the league scores but that no
    projection source emits are returned as ``unmapped_scoring_rules`` so they
    are reported as not modeled rather than absorbed as zero-effect weights.
    """
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Sleeper scoring_settings must be a nonempty object")
    weights: dict[str, float] = {}
    rules: list[dict[str, Any]] = []
    unmapped: list[dict[str, Any]] = []
    for provider_key, raw_points in raw.items():
        if not isinstance(provider_key, str) or not provider_key:
            raise ValueError("scoring_settings keys must be nonempty strings")
        try:
            points = float(raw_points)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"scoring_settings.{provider_key} must be numeric") from exc
        if not points:
            continue
        if provider_key in config.SLEEPER_UNMODELED_STATS:
            # The league really scores this, but no projection source emits the
            # stat, so accepting it as a mapped rule would absorb it silently at
            # zero. Report it as not modeled instead.
            unmapped.append(
                {
                    "points": points,
                    "provider_stat_id": provider_key,
                    "provider_name": provider_key,
                }
            )
            continue
        mapped = config.SLEEPER_STAT_ALIASES.get(provider_key)
        if mapped is None and provider_key in config.SLEEPER_SCORED_STATS:
            mapped = (provider_key,)
        if mapped is None:
            raise ValueError(
                f"unsupported Sleeper scoring setting {provider_key!r}={points}; "
                "refusing to fall back to Yahoo LEAGUE_SCORING"
            )
        for stat_key in mapped:
            existing = weights.get(stat_key)
            if existing is not None and existing != points:
                raise ValueError(
                    f"Sleeper scoring maps {provider_key!r} to {stat_key}={points} "
                    f"but that key is already {existing}"
                )
            if existing is None:
                weights[stat_key] = points
                rules.append(
                    {
                        "stat_key": stat_key,
                        "points": points,
                        "provider_stat_id": (
                            provider_key if len(mapped) == 1 else f"{provider_key}.{stat_key}"
                        ),
                        "provider_name": provider_key,
                    }
                )
    if not weights:
        raise ValueError("Sleeper scoring_settings produced no nonzero mapped rules")
    return {
        "scoring_rules": rules,
        "unmapped_scoring_rules": unmapped,
        "weights": weights,
        "scoring": config.ScoringConfig(dict(weights)),
    }


def parse_nfl_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Sleeper NFL state must be an object")
    try:
        week = raw["week"]
        season = raw.get("season") or raw.get("league_season")
        return {
            "week": week if type(week) is int else int(week),
            "season": season if type(season) is int else int(season),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Sleeper NFL state is missing week/season: {exc}") from exc


def parse_league_meta(raw: Any, *, current_week: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Sleeper league must be an object")
    try:
        league_id = _str(raw["league_id"], "league.league_id")
        season = raw["season"]
        return {
            "league_id": league_id,
            "league_key": sleeper_league_key(league_id),
            "name": _str(raw["name"], "league.name"),
            "season": season if type(season) is int else int(season),
            "current_week": int(current_week),
            "num_teams": _int(
                raw.get("total_rosters") or raw.get("settings", {}).get("num_teams"),
                "league.total_rosters",
            ),
            "roster_positions": list(raw["roster_positions"]),
            "scoring_settings": raw["scoring_settings"],
            "settings": raw.get("settings") if isinstance(raw.get("settings"), dict) else {},
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Sleeper league metadata is unusable: {exc}") from exc


def parse_users(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValueError("Sleeper users must be a list")
    users: dict[str, dict[str, Any]] = {}
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"malformed Sleeper user [{i}]")
        user_id = _str(item.get("user_id"), f"users[{i}].user_id")
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        team_name = metadata.get("team_name")
        display = item.get("display_name") or item.get("username") or user_id
        users[user_id] = {
            "user_id": user_id,
            "username": item.get("username") if isinstance(item.get("username"), str) else None,
            "display_name": display if isinstance(display, str) and display else user_id,
            "team_name": team_name if isinstance(team_name, str) and team_name else None,
        }
    return users


def parse_teams(
    rosters: Any,
    users: Mapping[str, dict[str, Any]],
    *,
    user_id: str,
    league_id: str,
) -> list[dict[str, Any]]:
    if not isinstance(rosters, list):
        raise ValueError("Sleeper rosters must be a list")
    wanted = _str(user_id, "user_id")
    teams: list[dict[str, Any]] = []
    for i, roster in enumerate(rosters):
        if not isinstance(roster, dict):
            raise ValueError(f"malformed Sleeper roster [{i}]")
        roster_id = _str(roster.get("roster_id"), f"rosters[{i}].roster_id")
        owner_id = _optional_str(roster.get("owner_id"))
        user = users.get(owner_id or "")
        name = (
            (user or {}).get("team_name")
            or (user or {}).get("display_name")
            or f"Roster {roster_id}"
        )
        manager = (user or {}).get("display_name") or (user or {}).get("username")
        teams.append(
            {
                "team_id": roster_id,
                "team_key": f"{sleeper_league_key(league_id)}.t.{roster_id}",
                "name": name,
                "managers": [manager] if manager else [],
                "is_user_team": owner_id == wanted,
            }
        )
    return teams


def starting_slots(roster_positions: list[str]) -> list[str]:
    return [
        map_slot(slot) for slot in roster_positions if map_slot(slot) not in _NON_STARTING_SLOTS
    ]


def matchup_as_roster(matchup: Any) -> dict[str, Any]:
    """Adapt one /matchups entry to the /rosters shape ``parse_roster`` expects.

    A matchup carries the starters as they stood for that week, which is the
    whole point: /rosters is current state and cannot answer "who did I start in
    week 2". It has no reserve or taxi list, so those are empty — an IR player
    that week simply appears as a bench player.
    """
    if not isinstance(matchup, dict):
        raise ValueError("Sleeper matchup must be an object")
    if "roster_id" not in matchup:
        raise ValueError("Sleeper matchup is missing roster_id")
    return {
        "roster_id": matchup.get("roster_id"),
        "players": matchup.get("players") or [],
        "starters": matchup.get("starters") or [],
        "reserve": [],
        "taxi": None,
    }


def parse_roster(
    roster: Any,
    *,
    roster_positions: list[str],
    week: int,
    league_id: str,
    players_by_id: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(roster, dict):
        raise ValueError("Sleeper roster must be an object")
    roster_id = _str(roster.get("roster_id"), "roster.roster_id")
    starters = roster.get("starters") or []
    if not isinstance(starters, list):
        raise ValueError("roster.starters must be a list")
    player_ids = roster.get("players") or []
    if not isinstance(player_ids, list):
        raise ValueError("roster.players must be a list")
    reserve = roster.get("reserve") or []
    if reserve is None:
        reserve = []
    if not isinstance(reserve, list):
        raise ValueError("roster.reserve must be a list")
    taxi = roster.get("taxi")
    if taxi:
        raise ValueError("Sleeper taxi players are unsupported; they would be treated as BN")
    slots = starting_slots(roster_positions)
    if len(starters) != len(slots):
        raise ValueError(
            f"roster starters length {len(starters)} does not match "
            f"{len(slots)} starting roster_positions"
        )
    selected: dict[str, str] = {}
    for pid, slot in zip(starters, slots, strict=True):
        if _vacant_starter(pid):
            continue
        selected[_str(pid, "starter")] = slot
    reserved = {_str(pid, "reserve") for pid in reserve if not _vacant_starter(pid)}
    lookup = players_by_id or {}
    players: list[dict[str, Any]] = []
    for raw_id in player_ids:
        pid = _str(raw_id, "player_id")
        if pid in selected:
            chosen = selected[pid]
        elif pid in reserved:
            chosen = "IR"
        else:
            chosen = "BN"
        players.append(_parse_player(pid, lookup.get(pid), selected_position=chosen))
    return {
        "team_key": f"{sleeper_league_key(league_id)}.t.{roster_id}",
        "week": int(week),
        "players": players,
    }


def _parse_player(player_id: str, raw: Any, *, selected_position: str) -> dict[str, Any]:
    meta = raw if isinstance(raw, dict) else {}
    first = meta.get("first_name") if isinstance(meta.get("first_name"), str) else ""
    last = meta.get("last_name") if isinstance(meta.get("last_name"), str) else ""
    name = f"{first} {last}".strip() or player_id
    raw_position = meta.get("position")
    raw_team = meta.get("team")
    team_from_id = identity.canonical_team(player_id)
    if identity.is_defense_position(raw_position):
        position = "DEF"
    elif team_from_id and not (
        isinstance(raw_position, str) and raw_position in config.FANTASY_POSITIONS
    ):
        position = "DEF"
    elif isinstance(raw_position, str) and raw_position:
        position = "K" if raw_position == "PK" else raw_position
    else:
        # Crosswalk resolution fills this later; do not guess a skill position.
        position = "UNK"
    team_code = raw_team if isinstance(raw_team, str) and raw_team else player_id
    if position == "DEF":
        defense = identity.defense_identity("DEF", team_code, player_id, name)
        if defense is None:
            raise ValueError(f"Sleeper DEF {player_id} does not canonicalize")
        nfl_team = defense[1]
    else:
        nfl_team = identity.canonical_team(team_code) or (
            team_code.strip().upper() if isinstance(team_code, str) and team_code.strip() else None
        )
    return {
        # Provider-neutral identity: the Sleeper native id, never a Yahoo id.
        "native_id": player_id,
        "native_player_key": f"sleeper:{player_id}",
        "name": name,
        "nfl_team": nfl_team,
        "primary_position": position,
        "eligible_positions": _eligible(position, meta.get("fantasy_positions")),
        "selected_position": selected_position,
    }


def _eligible(position: str, fantasy_positions: object = None) -> list[str]:
    """Slots this player can fill, including any second position Sleeper reports.

    Sleeper's ``fantasy_positions`` is the provider's own eligibility list, so a
    QB/TE is eligible at TE as well as QB. Only entries that normalize to a
    position we model are admitted; anything else (IDP, taxi labels) is ignored
    rather than turned into a slot no league has.
    """
    slots = identity.slot_eligibility(position)
    if isinstance(fantasy_positions, list):
        for raw in fantasy_positions:
            if not isinstance(raw, str):
                continue
            extra = "K" if raw.strip().upper() == "PK" else raw.strip().upper()
            if extra not in config.FANTASY_POSITIONS or extra == position:
                continue
            for slot in identity.slot_eligibility(extra):
                if slot not in slots:
                    slots.append(slot)
    return slots


def free_agent_eligibility(store: Any, players_by_id: dict[str, Any]) -> dict[str, list[str]]:
    """Canonical key → Sleeper slot eligibility for players listed at two positions.

    A waiver pool built from consensus rows knows only each player's crosswalk
    position, so a QB/TE would be measured against QB alone. Only players whose
    ``fantasy_positions`` add a modeled slot are returned, and only when the
    Sleeper id resolves to a unique crosswalk row; anything else is never guessed.
    """
    multi: dict[str, tuple[str, list[str]]] = {}
    for player_id, raw in players_by_id.items():
        meta = raw if isinstance(raw, dict) else {}
        raw_position = meta.get("position")
        if not isinstance(raw_position, str):
            continue
        position = "K" if raw_position == "PK" else raw_position
        if position not in config.FANTASY_POSITIONS:
            continue
        slots = _eligible(position, meta.get("fantasy_positions"))
        if slots != identity.slot_eligibility(position):
            multi[str(player_id)] = (position, slots)
    if not multi:
        return {}
    lookup = store.resolve_batch("sleeper", list(multi))
    eligibility: dict[str, list[str]] = {}
    for player_id, hit in lookup.items():
        position, slots = multi[player_id]
        eligibility[hit["player_key"]] = identity.merge_eligibility(
            hit.get("position") or position, position, slots
        )
    return eligibility


def cached_free_agent_eligibility(store: Any, cache: Any) -> dict[str, list[str]]:
    """``free_agent_eligibility`` over the cached ``/players/nfl`` map, or ``{}``."""
    players = _cached_players(cache)
    return free_agent_eligibility(store, players) if players else {}


def resolve_sleeper_roster_rows(store: Any, players: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach canonical keys via ``resolve_batch("sleeper")``. DEF uses ``def:<team>``."""
    native_ids = [player["native_id"] for player in players]
    lookup = store.resolve_batch("sleeper", native_ids)
    rows: list[dict[str, Any]] = []
    for player in players:
        native_id = player["native_id"]
        defense = identity.defense_identity(
            player.get("primary_position"),
            player.get("nfl_team"),
            player.get("name"),
            player.get("full_name"),
            native_id,
        )
        if defense is not None:
            player_key, team = defense
            rows.append(
                {
                    **player,
                    "player_key": player_key,
                    "matched": True,
                    "full_name": player["name"],
                    "position": "DEF",
                    "team": team,
                    "nfl_team": team,
                    "primary_position": "DEF",
                    "eligible_positions": _eligible("DEF"),
                }
            )
            continue
        hit = lookup.get(native_id)
        if hit is not None:
            xw_pos = hit["position"] if hit["position"] in config.FANTASY_POSITIONS else None
            if xw_pos is None and hit["position"] == "PK":
                xw_pos = "K"
            position = xw_pos or player["primary_position"]
            rows.append(
                {
                    **player,
                    "player_key": hit["player_key"],
                    "matched": True,
                    "full_name": hit["full_name"] or player["name"],
                    "position": position,
                    "team": hit["team"] or player["nfl_team"],
                    "nfl_team": hit["team"] or player["nfl_team"],
                    "primary_position": position,
                    "eligible_positions": identity.merge_eligibility(
                        position, player.get("primary_position"), player.get("eligible_positions")
                    ),
                }
            )
        else:
            position = player["primary_position"]
            rows.append(
                {
                    **player,
                    "player_key": f"sleeper:{native_id}",
                    "matched": False,
                    "full_name": player["name"],
                    "position": position,
                    "team": player["nfl_team"],
                    "eligible_positions": identity.merge_eligibility(
                        position, player.get("primary_position"), player.get("eligible_positions")
                    ),
                }
            )
    return rows


def matchup_player_ids(matchup: Any) -> list[str]:
    """Player ids rostered for this matchup week, in payload order.

    ``/matchups/{week}.players`` is who Sleeper has already resolved onto that
    week's roster. ``/rosters`` is current ownership and also includes an add
    whose transaction has not taken effect yet. The transaction ``leg`` is the
    week the move was filed, not the week it becomes usable, so it is the wrong
    filter: a Saturday add during week 8 is leg 8 even when the player is absent
    from that week's matchup.
    """
    if not isinstance(matchup, dict):
        raise ValueError("Sleeper matchup must be an object")
    players = matchup.get("players") or []
    if not isinstance(players, list):
        raise ValueError("matchup.players must be a list")
    ids: list[str] = []
    seen: set[str] = set()
    for raw in players:
        if _vacant_starter(raw):
            continue
        pid = _str(raw, "player_id")
        if pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


def validate_week_matchups(
    matchups: Any, *, roster_positions: list[str]
) -> dict[str, dict[str, Any]]:
    """Check a ``/matchups/{week}`` payload the way lineup will read it.

    Returns the entries by roster id. Raises ``ValueError`` on any shape
    ``roster_rows_for_week`` would refuse, so a sync can reject the payload
    before it replaces the cached snapshot. An empty list is valid. When
    Sleeper explicitly reports no pairings, a null lineup carries no slot data.
    """
    if not isinstance(matchups, list):
        raise ValueError("Sleeper matchups must be a list")
    unpaired_week = all(
        isinstance(row, dict) and "matchup_id" in row and row["matchup_id"] is None
        for row in matchups
    )
    by_roster: dict[str, dict[str, Any]] = {}
    for i, matchup in enumerate(matchups):
        if not isinstance(matchup, dict) or "roster_id" not in matchup:
            raise ValueError(f"Sleeper matchup [{i}] must be an object with roster_id")
        by_roster[_str(matchup["roster_id"], f"matchups[{i}].roster_id")] = matchup
        matchup_player_ids(matchup)
        if unpaired_week and "starters" in matchup and matchup["starters"] is None:
            continue
        _matchup_starter_slots(matchup, roster_positions)
    return by_roster


def roster_rows_for_week(
    rows: list[dict[str, Any]],
    matchups: Any,
    *,
    league_id: str,
    week: int,
    roster_positions: list[str],
    players_by_id: Mapping[str, Any] | None = None,
    store: Any = None,
) -> list[dict[str, Any]]:
    """Roster rows lineup advice may use for one Sleeper week.

    Membership is the matchup ``players`` list. An id only on the stored
    ``/rosters`` rows is a later-week add and is dropped. An id on the matchup
    but missing from those rows is a drop or trade that has not taken effect;
    it is resolved and kept. Stored ``selected_position`` is left as synced.
    A player who exists only on the matchup takes their starter slot from that
    payload, or BN. An IR/IL label on a stored row is preserved because
    matchups have no reserve list.
    """
    by_roster = validate_week_matchups(matchups, roster_positions=roster_positions)

    prefix = f"{sleeper_league_key(league_id)}.t."
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    passthrough: list[dict[str, Any]] = []
    for row in rows:
        team_key = str(row.get("team_key") or "")
        if not team_key.startswith(prefix):
            passthrough.append(row)
            continue
        roster_id = team_key[len(prefix) :]
        if roster_id not in grouped:
            grouped[roster_id] = []
            order.append(roster_id)
        grouped[roster_id].append(row)
    for roster_id in by_roster:
        if roster_id not in grouped:
            grouped[roster_id] = []
            order.append(roster_id)

    rebuilt: list[dict[str, Any]] = []
    for roster_id in order:
        matchup = by_roster.get(roster_id)
        team_rows = grouped[roster_id]
        if matchup is None:
            rebuilt.extend(team_rows)
            continue
        rebuilt.extend(
            _rows_on_matchup(
                team_rows,
                matchup,
                team_key=f"{prefix}{roster_id}",
                week=week,
                roster_positions=roster_positions,
                players_by_id=players_by_id,
                store=store,
            )
        )
    return passthrough + rebuilt


def _rows_on_matchup(
    team_rows: list[dict[str, Any]],
    matchup: dict[str, Any],
    *,
    team_key: str,
    week: int,
    roster_positions: list[str],
    players_by_id: Mapping[str, Any] | None,
    store: Any,
) -> list[dict[str, Any]]:
    eligible = matchup_player_ids(matchup)
    eligible_set = set(eligible)
    # Validation already checked whether this week can omit starter slots.
    starter_slots = (
        {} if matchup.get("starters") is None else _matchup_starter_slots(matchup, roster_positions)
    )
    kept = [row for row in team_rows if str(row.get("native_id")) in eligible_set]
    seen = {str(row.get("native_id")) for row in kept}
    missing: list[dict[str, Any]] = []
    lookup = players_by_id or {}
    for pid in eligible:
        if pid in seen:
            continue
        missing.append(
            _parse_player(
                pid,
                lookup.get(pid),
                selected_position=starter_slots.get(pid, "BN"),
            )
        )
    if not missing:
        return kept
    if store is None:
        raise ValueError("store is required to resolve matchup players missing from the roster")
    resolved = resolve_sleeper_roster_rows(store, missing)
    for player in resolved:
        kept.append(_stored_roster_row(player, team_key=team_key, week=week))
    return kept


def _matchup_starter_slots(matchup: dict[str, Any], roster_positions: list[str]) -> dict[str, str]:
    """Map a non-vacant matchup starter id to its roster slot.

    Without ``roster_positions`` the zip is unknowable; callers then treat a
    matchup-only player as BN rather than guessing a slot.
    """
    starters = matchup.get("starters") or []
    if not isinstance(starters, list):
        raise ValueError("matchup.starters must be a list")
    if not roster_positions:
        return {}
    slots = starting_slots(roster_positions)
    if len(starters) != len(slots):
        raise ValueError(
            f"matchup starters length {len(starters)} does not match "
            f"{len(slots)} starting roster_positions"
        )
    mapped: dict[str, str] = {}
    for pid, slot in zip(starters, slots, strict=True):
        if _vacant_starter(pid):
            continue
        mapped[_str(pid, "starter")] = slot
    return mapped


def _stored_roster_row(player: dict[str, Any], *, team_key: str, week: int) -> dict[str, Any]:
    """Shape a resolved Sleeper player like a ``league_rosters`` row."""
    position = player.get("primary_position") or player.get("position")
    team = player.get("nfl_team") if player.get("nfl_team") is not None else player.get("team")
    return {
        **player,
        "team_key": team_key,
        "week": week,
        "full_name": player.get("full_name") or player.get("name") or "",
        "primary_position": position,
        "nfl_team": team,
        "position": position,
        "team": team,
    }


def actuals_from_matchups(
    *,
    league: Any,
    matchups: Any,
    week: int,
    season: int,
    synced_at: str,
    players_by_id: Mapping[str, Any] | None = None,
) -> WeeklyActualsBundle:
    """Map one week's Sleeper ``/matchups`` payload to a ``WeeklyActualsBundle``.

    Does not fetch. ``points`` on each entry is the team's league total, unless
    ``custom_points`` is set, in which case that override is what the league
    counted. ``players_points`` is each rostered player's score; a missing map
    is a refusal, not a zero scoreboard. Starters zip with ``roster_positions``
    the same way ``parse_roster`` does, so the slots line up with a sit/start
    snapshot from that week. ``/matchups`` has no reserve list, so an IR player
    is labeled BN. An explicit null ``matchup_id`` is a playoff bye: those
    teams keep their player rows and are omitted from ``matchups``. A missing
    ``matchup_id`` key is refused.
    """
    if type(week) is not int or week <= 0:
        raise ValueError("week must be a positive integer")
    meta = parse_league_meta(league, current_week=week)
    if meta["season"] != season:
        raise ValueError(
            f"requested season {season} does not match Sleeper league season {meta['season']}"
        )
    if not isinstance(matchups, list) or not matchups:
        raise ValueError("Sleeper matchups must be a nonempty list")
    if len(matchups) != meta["num_teams"]:
        raise ValueError(
            f"Sleeper matchups cover {len(matchups)} rosters, league has {meta['num_teams']}"
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    player_rows: list[dict[str, Any]] = []
    seen_rosters: set[str] = set()
    for i, entry in enumerate(matchups):
        if not isinstance(entry, dict):
            raise ValueError(f"Sleeper matchup [{i}] must be an object")
        if "matchup_id" not in entry:
            raise ValueError(f"Sleeper matchup [{i}] is missing matchup_id")
        raw_id = entry["matchup_id"]
        bye = raw_id is None
        matchup_id = None
        if not bye:
            matchup_id = (
                str(raw_id) if type(raw_id) is int else _str(raw_id, f"matchups[{i}].matchup_id")
            )
        raw_player_points = entry.get("players_points")
        if not isinstance(raw_player_points, dict):
            raise ValueError(
                f"Sleeper matchup [{i}] has no players_points object; "
                "refusing to invent a zero scoreboard"
            )
        parsed = parse_roster(
            matchup_as_roster(entry),
            roster_positions=meta["roster_positions"],
            week=week,
            league_id=meta["league_id"],
            players_by_id=players_by_id,
        )
        team_key = parsed["team_key"]
        if team_key in seen_rosters:
            raise ValueError(f"Sleeper matchup [{i}] duplicates roster {team_key}")
        seen_rosters.add(team_key)
        points = _team_points(entry, i)
        if not bye:
            if matchup_id not in grouped:
                order.append(matchup_id)
                grouped[matchup_id] = []
            grouped[matchup_id].append({"team_key": team_key, "points": points})
        for player in parsed["players"]:
            pid = player["native_id"]
            player_rows.append(
                {
                    "native_id": pid,
                    "native_player_key": player["native_player_key"],
                    "name": player["name"],
                    "team_key": team_key,
                    "selected_position": player["selected_position"],
                    "points": _player_points(raw_player_points, pid),
                }
            )

    matchup_rows = []
    for matchup_id in order:
        teams = grouped[matchup_id]
        if len(teams) != 2:
            raise ValueError(
                f"Sleeper matchup_id {matchup_id} pairs {len(teams)} teams; expected 2"
            )
        matchup_rows.append({"matchup_id": matchup_id, "week": week, "teams": teams})

    payload = {
        "schema_version": 2,
        "source": "sleeper",
        "synced_at": synced_at,
        "league": {
            "league_id": meta["league_id"],
            "league_key": meta["league_key"],
            "name": meta["name"],
            "season": meta["season"],
            "week": week,
            "num_teams": meta["num_teams"],
        },
        "matchups": matchup_rows,
        "players": player_rows,
    }
    return parse_actuals(payload, season=season)


def actuals_from_cache(
    cache: Any, *, league_id: str, season: int, week: int
) -> WeeklyActualsBundle:
    """Build a finished week's actuals from the snapshots ``fetch(week=)`` wrote.

    Does not fetch. A past week's matchups are cached because they do not
    change; the week still in play is refused, since its points are still
    moving and a locked partial scoreboard would grade retro on it. The live
    week comes from the NFL state snapshot that the same sync refreshed.
    """
    league_key = snapshot_key(league_id, "league")
    matchups_key = matchups_snapshot_key(league_id, week)
    state_key = state_snapshot_key()
    missing = [key for key in (league_key, matchups_key, state_key) if not cache.has(key)]
    if missing:
        raise FileNotFoundError("missing Sleeper snapshot(s): " + ", ".join(missing))
    nfl = parse_nfl_state(cache.read_json(state_key))
    if (season, week) >= (nfl["season"], nfl["week"]):
        raise ValueError(
            f"{season} week {week} is not over (Sleeper is on {nfl['season']} week "
            f"{nfl['week']}); its points are still moving"
        )
    bundle = actuals_from_matchups(
        league=cache.read_json(league_key),
        matchups=cache.read_json(matchups_key),
        week=week,
        season=season,
        synced_at=_snapshot_synced_at(cache, [matchups_key]),
        players_by_id=_cached_players(cache),
    )
    if bundle.league["league_key"] != sleeper_league_key(league_id):
        raise ValueError(
            f"cached Sleeper league {bundle.league['league_key']} does not match "
            f"requested league {sleeper_league_key(league_id)}"
        )
    return bundle


def _cached_players(cache: Any) -> dict[str, Any] | None:
    """The cached ``/players/nfl`` map, if a season sync wrote one."""
    key = sleeper_players.snapshot_key()
    if not cache.has(key):
        return None
    cached = cache.read_json(key)
    return cached if isinstance(cached, dict) else None


def _snapshot_synced_at(cache: Any, keys: list[str]) -> str:
    """The oldest of these snapshots' mtimes, or ``now`` when none exist."""
    stamps = [meta.modified_at for meta in map(cache.metadata, keys) if meta is not None]
    return min(stamps) if stamps else datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _team_points(entry: dict[str, Any], index: int) -> float:
    """League total: a commissioner override when present, otherwise ``points``."""
    custom = entry.get("custom_points")
    if custom is not None:
        return _number(custom, f"matchups[{index}].custom_points")
    if "points" not in entry:
        raise ValueError(f"Sleeper matchup [{index}] is missing points")
    return _number(entry.get("points"), f"matchups[{index}].points")


def _player_points(raw: Mapping[str, Any], player_id: str) -> float:
    if player_id not in raw or raw[player_id] is None:
        return 0.0
    return _number(raw[player_id], f"players_points[{player_id}]")


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _week_rosters(rosters: Any, matchups: Any) -> list[Any]:
    """Current-state rosters, or one adapted roster per matchup for a past week."""
    if matchups is None:
        return list(rosters) if isinstance(rosters, list) else rosters
    if not isinstance(matchups, list) or not matchups:
        raise ValueError("Sleeper matchups must be a nonempty list")
    return [matchup_as_roster(matchup) for matchup in matchups]


def map_state(
    *,
    league: Any,
    rosters: Any,
    users: Any,
    state: Any,
    user_id: str,
    season: int,
    synced_at: str,
    players_by_id: Mapping[str, Any] | None = None,
    week: int | None = None,
    matchups: Any = None,
) -> LeagueBundle:
    """Pure raw responses -> the provider-neutral ``LeagueBundle`` contract.

    Shape, uniqueness, and season/week cross-checks belong to ``parse_bundle``;
    only Sleeper-specific rules (slot support, taxi, user-team uniqueness, and
    fail-loud scoring) are enforced here.
    """
    nfl = parse_nfl_state(state)
    # A backfill pins the bundle to the requested week; the bundle contract
    # requires every roster's week to equal league.current_week, so a past week
    # is what this bundle is "current" for. The store keys rosters by their own
    # week column and will not move the league's clock backwards.
    bundle_week = nfl["week"] if week is None else week
    meta = parse_league_meta(league, current_week=bundle_week)
    if nfl["season"] != meta["season"]:
        # state/nfl is snapshotted globally while league pulls are league-scoped,
        # so a stale replay could graft another season's week onto this bundle.
        raise ValueError(
            f"Sleeper NFL state season {nfl['season']} does not match league season "
            f"{meta['season']}; refusing to take week {nfl['week']} from it"
        )
    slots = collapse_roster_positions(meta["roster_positions"])
    scoring = parse_scoring_settings(meta["scoring_settings"])
    user_map = parse_users(users)
    teams = parse_teams(rosters, user_map, user_id=user_id, league_id=meta["league_id"])
    if sum(team["is_user_team"] for team in teams) != 1:
        raise ValueError(
            f"Sleeper user_id {user_id} must own exactly one roster (is_user_team uniqueness)"
        )
    settings = meta["settings"]
    taxi_slots = settings.get("taxi_slots")
    if taxi_slots not in (None, 0):
        raise ValueError(
            f"Sleeper taxi_slots={taxi_slots!r} is unsupported "
            "(taxi players would be treated as BN)"
        )
    payload = {
        "schema_version": 2,
        "source": "sleeper",
        "synced_at": synced_at,
        "league": {
            "league_id": meta["league_id"],
            "league_key": meta["league_key"],
            "name": meta["name"],
            "season": meta["season"],
            "current_week": meta["current_week"],
            "num_teams": meta["num_teams"],
        },
        "settings": {
            "roster_slots": slots,
            "scoring_rules": scoring["scoring_rules"],
            # Settings this league scores that no projection source emits.
            # Reported, never silently absorbed; an unsupported setting still
            # fails the mapper outright. See parse_scoring_settings.
            "unmapped_scoring_rules": scoring["unmapped_scoring_rules"],
            "provider_settings": {
                **{
                    key: settings[key]
                    for key in ("playoff_week_start", "reserve_slots", "taxi_slots", "max_keepers")
                    if key in settings
                },
                # The league's live week. Equal to current_week on a normal sync,
                # but on a backfill current_week is the week being backfilled, and
                # this is the only record of where the league actually is.
                "nfl_week": nfl["week"],
            },
        },
        "teams": teams,
        # A backfill reads that week's starters from /matchups; a current-week
        # sync reads them from /rosters, which is current state only.
        "rosters": [
            parse_roster(
                roster,
                roster_positions=meta["roster_positions"],
                week=meta["current_week"],
                league_id=meta["league_id"],
                players_by_id=players_by_id,
            )
            for roster in _week_rosters(rosters, matchups)
        ],
    }
    return parse_bundle(payload, season=season)


# --- live source -------------------------------------------------------------


class SleeperLeagueSource:
    """Live source that never writes ``league_*``."""

    def __init__(
        self,
        league_id: str,
        user_id: str,
        cache: Any,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.league_id = league_id
        self.user_id = user_id
        self.cache = cache
        self.transport = transport

    def fetch(
        self,
        season: int,
        *,
        offline: bool = False,
        players_by_id: Mapping[str, Any] | None = None,
        week: int | None = None,
    ) -> LeagueBundle:
        """Pull live league state, or replay the last snapshots when ``offline``.

        Rosters and the NFL week are current-state endpoints whose snapshot keys
        carry no week, so a cached replay silently serves last week's starters
        and week number. Sit/start therefore refetches every run by default;
        snapshots exist for ``--offline`` and for post-mortem, not as a cache.

        ``week`` backfills a past week from ``/matchups``, which carries the
        starters as they stood then. /rosters cannot answer that question at
        all, so without it a week that was never synced live is unrecoverable.

        A current-week sync also caches ``/matchups/{nfl_week}`` but still
        stores ``/rosters``. That snapshot is who is rostered for the week in
        progress; lineup advice reads it so a later-week add on ``/rosters``
        is not recommended. The current week's matchup changes as rosters do,
        so it is refetched rather than treated as a permanent cache.
        """
        from ffb.snapshot import SnapshotPolicy

        policy = SnapshotPolicy.OFFLINE if offline else SnapshotPolicy.REFRESH
        staged: dict[str, Any] = {}
        cached_keys: list[str] = []
        with httpx.Client(transport=self.transport) as client:

            def pull(key: str, fetch_fn: Callable[[], Any]) -> Any:
                if policy is SnapshotPolicy.OFFLINE:
                    cached_keys.append(key)
                    return self.cache.get_json(key, fetch_fn, policy=policy)
                data = fetch_fn()
                staged[key] = data
                return data

            league = pull(
                snapshot_key(self.league_id, "league"),
                lambda: fetch_league(client, self.league_id),
            )
            rosters = pull(
                snapshot_key(self.league_id, "rosters"),
                lambda: fetch_rosters(client, self.league_id),
            )
            users = pull(
                snapshot_key(self.league_id, "users"),
                lambda: fetch_users(client, self.league_id),
            )
            state = pull(state_snapshot_key(), lambda: fetch_state(client))
            # The advice week is the requested backfill, or the live NFL leg.
            # Always snapshot that week's matchups. Only a backfill replaces
            # the stored roster with them; a current-week sync keeps /rosters
            # for waivers and ROS, and lineup filters with the snapshot.
            matchup_week = week if week is not None else parse_nfl_state(state)["week"]
            matchup_payload = pull(
                matchups_snapshot_key(self.league_id, matchup_week),
                lambda wk=matchup_week: fetch_matchups(client, self.league_id, wk),
            )
            matchups = None if week is None else matchup_payload
        lookup = players_by_id if players_by_id is not None else _cached_players(self.cache)
        mapped = map_state(
            league=league,
            rosters=rosters,
            users=users,
            state=state,
            user_id=self.user_id,
            season=season,
            synced_at=self._synced_at(cached_keys),
            players_by_id=lookup,
            week=week,
            matchups=matchups,
        )
        if week is None:
            # A current-week sync does not map these matchups, but lineup reads
            # the snapshot on every run. Refuse a bad payload before it lands.
            positions = league.get("roster_positions") if isinstance(league, dict) else None
            if not isinstance(positions, list):
                positions = []
            validate_week_matchups(
                matchup_payload,
                roster_positions=[slot for slot in positions if isinstance(slot, str)],
            )
        for key, data in staged.items():
            self.cache.put_json(key, data)
        return mapped

    def _synced_at(self, cached_keys: list[str]) -> str:
        """Age of the state behind this bundle.

        A run is either wholly live or wholly replayed, so this is ``now`` for a
        live pull and the oldest replayed snapshot's mtime under ``--offline``.
        """
        return _snapshot_synced_at(self.cache, cached_keys)


def league_source_from_env(
    cache: Any, environ: Mapping[str, str] = os.environ
) -> SleeperLeagueSource:
    league_id = environ.get("FFB_SLEEPER_LEAGUE_ID")
    user_id = environ.get("FFB_SLEEPER_USER_ID")
    missing = [
        name
        for name, value in (
            ("FFB_SLEEPER_LEAGUE_ID", league_id),
            ("FFB_SLEEPER_USER_ID", user_id),
        )
        if not value
    ]
    if missing:
        raise SleeperLeagueError(
            "missing Sleeper league configuration: set " + " and ".join(missing)
        )
    return SleeperLeagueSource(league_id=league_id, user_id=user_id, cache=cache)


def _str(value: Any, name: str) -> str:
    if isinstance(value, str) and value:
        return value
    if type(value) is int:
        return str(value)
    raise ValueError(f"{name} must be a nonempty string")


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value:
        return value
    if type(value) is int:
        return str(value)
    raise ValueError("owner_id must be a nonempty string")


def _int(value: Any, name: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise ValueError(f"{name} must be an integer")


def _vacant_starter(value: Any) -> bool:
    return value in (None, "", 0, "0")
