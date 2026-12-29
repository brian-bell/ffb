"""ESPN projections source: fetch raw player JSON and parse to normalized rows.

Endpoint (unofficial, no auth, spike-verified 2026-07-21)::

    GET https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/
        seasons/{season}/players?view=kona_player_info&scoringPeriodId={period}
    Header x-fantasy-filter: {"players": {"limit": N,
                              "sortPercOwned": {"sortAsc": false, "sortPriority": 1}}}

The response is a **bare top-level JSON list** of player objects (not wrapped in
``{"players": ...}``). Each player's projection is the ``stats[]`` entry
with ``statSourceId == 1`` and ``scoringPeriodId`` matching the fetch
(``0`` for season, the week number for weekly); its ``stats`` is a
``{numeric statId: value}`` map that ``config.ESPN_STAT_MAP`` translates into the
same stat keys Sleeper uses, so ``ppr_points`` scores both sources identically.
ESPN's ``appliedTotal`` is 0 in this view, so we compute points ourselves and
leave ``src_pts_ppr`` unset.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any
from urllib.parse import urlencode

import httpx

from ffb import config, identity

log = logging.getLogger(__name__)

BASE_URL = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"
USER_AGENT = "ffb/0.1 (personal use)"
# The endpoint returns the whole player universe (~2,900 in 2024, sorted by
# ownership). Keep the cap above that so we never silently drop the low-owned
# tail — otherwise a large --limit would miss players.
DEFAULT_LIMIT = 5000


def snapshot_key(season: int, week: int | None = None) -> str:
    if week is None:
        return f"espn/projections_{season}"
    return f"espn/projections_{season}_{config.projection_scope(week)}"


def fetch_projections(
    season: int, limit: int = DEFAULT_LIMIT, *, week: int | None = None
) -> list[dict[str, Any]]:
    """Fetch raw ESPN player rows for ``season`` or one week. Hits the network."""
    import json

    xff = {"players": {"limit": limit, "sortPercOwned": {"sortAsc": False, "sortPriority": 1}}}
    headers = {
        "x-fantasy-filter": json.dumps(xff),
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    url = f"{BASE_URL}/seasons/{season}/players"
    scoring_period = 0 if week is None else week
    params = {"view": "kona_player_info", "scoringPeriodId": scoring_period}
    log.info(
        "api request provider=espn method=GET url=%s params=%s",
        url,
        urlencode(params),
    )
    resp = httpx.get(
        url,
        params=params,
        headers=headers,
        timeout=60.0,
    )
    if not resp.is_success:
        log.info("api response provider=espn status=%s items=unavailable", resp.status_code)
    resp.raise_for_status()
    data = resp.json()
    item_count = len(data) if isinstance(data, list) else "unknown"
    log.info("api response provider=espn status=%s items=%s", resp.status_code, item_count)
    return data


def _projection_entry(player: dict[str, Any], scoring_period_id: int) -> dict[str, Any] | None:
    """Return the projection stat entry for a scoring period, or None."""
    for entry in player.get("stats") or []:
        if entry.get("statSourceId") == 1 and entry.get("scoringPeriodId") == scoring_period_id:
            return entry
    return None


def _translate_stats(espn_stats: dict[str, Any], position: str) -> dict[str, float]:
    """Map ESPN numeric stat ids to our stat keys; drop unmapped ids."""
    out: dict[str, float] = {}
    for raw_id, value in espn_stats.items():
        key = config.ESPN_STAT_MAP.get(int(raw_id))
        if key is not None and value is not None and (key != "def_ret_td" or position == "DEF"):
            out[key] = out.get(key, 0.0) + float(value)
    if "fgm_50p" in out and "fgm_60p" in out:
        # ESPN's 50+ total includes the 60+ band; Sleeper scores the bands separately.
        out["fgm_50p"] = max(0.0, out["fgm_50p"] - out["fgm_60p"])
    return out


def parse_projections(
    raw: list[dict[str, Any]],
    season: int,
    allowed_positions: Collection[str] | None = None,
    *,
    week: int | None = None,
) -> list[dict[str, Any]]:
    """Normalize raw ESPN player rows into records ready for ingest.

    Keeps only players with a projection for the requested scoring period
    (season: ``0``; weekly: the week number) carrying stats, whose position
    is in the standard lineup allowlist (``None`` -> ``config.FANTASY_POSITIONS``,
    resolved at call time); an unmapped ``defaultPositionId`` (``position=None``)
    is dropped too. An IDP league opts in by passing a superset (e.g.
    ``set(config.FANTASY_POSITIONS) | {"LB"}``) — there is deliberately no
    "disable filtering" sentinel.
    """
    if allowed_positions is None:
        allowed_positions = config.FANTASY_POSITIONS
    scoring_period = 0 if week is None else week
    scope = config.projection_scope(week)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    skipped_positions = 0
    for player in raw:
        try:
            native_id = player.get("id")
            proj = _projection_entry(player, scoring_period)
            if native_id is None or proj is None:
                continue
            # Position gate first: it excludes ~60% of the raw universe (IDP),
            # so skipping before stat translation avoids wasted decode work.
            position = config.ESPN_POSITION_MAP.get(player.get("defaultPositionId"))
            if position not in allowed_positions:
                skipped_positions += 1
                continue
            espn_stats = proj.get("stats")
            if not espn_stats:
                log.debug("skip ESPN row with no projection stats: %s", native_id)
                continue
            native_id = str(native_id)
            stats = _translate_stats(espn_stats, position)
            if not stats:
                # Nothing scorable decoded. Skip rather than emit a 0-point row,
                # which would incorrectly dilute a cross-source consensus.
                log.debug("skip ESPN row with no scorable stats: %s", native_id)
                continue
            if native_id in seen:
                continue
            seen.add(native_id)
            team = config.ESPN_PRO_TEAM_MAP.get(player.get("proTeamId"))

            rows.append(
                {
                    "native_id": native_id,
                    "full_name": player.get("fullName"),
                    "position": position,
                    "team": team,
                    "draftable": player.get("active") is True
                    and identity.canonical_team(team) is not None,
                    "season": season,
                    "source": "espn",
                    "scope": scope,
                    "stats": stats,
                    "src_pts_ppr": None,
                }
            )
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("skip malformed ESPN row %s: %s", player.get("id"), exc)
    if skipped_positions:
        log.debug("skipped %d ESPN rows outside position allowlist", skipped_positions)
    return rows
