"""Application service for explicit season-data synchronization and inspection."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ffb import config
from ffb.ingest import (
    ensure_adp_ingested,
    ensure_crosswalk,
    ensure_espn_ingested,
    ensure_ingested,
    ensure_injuries_ingested,
    ensure_news_ingested,
    ensure_schedule_ingested,
)
from ffb.league_context import load_league_context
from ffb.snapshot import SnapshotCache, SnapshotPolicy
from ffb.sources import crosswalk, espn, espn_news, ffc, schedule, sleeper, sleeper_players
from ffb.store import LeagueSelectionUnavailable, Store

log = logging.getLogger(__name__)

# News is in the default set so Wednesday ``season sync --week W --refresh``
# (OpsBot) actually fetches headlines. A bare sync that skipped news left
# digest at 0 rows even though both ESPN feeds were healthy.
DEFAULT_SOURCES = ("sleeper", "espn", "ffc", "schedule", "injuries", "news")
# Reserved for sources that must not block ``complete`` until first synced.
OPTIONAL_SOURCES: tuple[str, ...] = ()
SYNCABLE_SOURCES = (*DEFAULT_SOURCES, *OPTIONAL_SOURCES)
ALL_SOURCES = ("crosswalk", *SYNCABLE_SOURCES)
SOURCE_KIND = {
    "crosswalk": "identity",
    "sleeper": "projections",
    "espn": "projections",
    "ffc": "adp",
    "schedule": "schedule",
    "injuries": "injuries",
    "news": "news",
}


@dataclass(frozen=True)
class SyncResult:
    source: str
    state: str
    rows: int
    matched: int
    error: str | None = None


def expand_sources(selectors: list[str] | None) -> list[str]:
    selected = selectors or ["default"]
    if "all" in selected and len(selected) > 1:
        raise ValueError("'all' cannot be combined with other source selectors")
    expansion = {
        "default": DEFAULT_SOURCES,
        "all": SYNCABLE_SOURCES,
        "projections": ("sleeper", "espn"),
        "adp": ("ffc",),
        "sleeper": ("sleeper",),
        "espn": ("espn",),
        "ffc": ("ffc",),
        "schedule": ("schedule",),
        "injuries": ("injuries",),
        "news": ("news",),
    }
    output: list[str] = []
    for selector in selected:
        try:
            sources = expansion[selector]
        except KeyError as exc:
            raise ValueError(f"unknown source selector: {selector}") from exc
        for source in sources:
            if source not in output:
                output.append(source)
    return output


class SeasonDataService:
    """Small service boundary hiding source orchestration and state persistence."""

    def __init__(
        self,
        store: Store,
        cache: SnapshotCache,
        *,
        fetchers: dict[str, Callable[[], Any]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.store = store
        self.cache = cache
        self.fetchers = fetchers or {}
        self.clock = clock or (lambda: datetime.now(UTC))

    def sync(
        self,
        season: int,
        *,
        selectors: list[str] | None = None,
        policy: SnapshotPolicy = SnapshotPolicy.MISSING_ONLY,
        rebuild: bool = False,
        week: int | None = None,
    ) -> list[SyncResult]:
        if week is not None:
            config.projection_scope(week)
        sources = ["crosswalk", *expand_sources(selectors)]
        teams = (
            load_league_context(self.store, season).num_teams
            if "ffc" in sources
            else config.LEAGUE_NUM_TEAMS
        )
        log.info(
            "sync start season=%s sources=%s policy=%s rebuild=%s week=%s",
            season,
            ",".join(sources),
            policy,
            rebuild,
            week,
        )
        results = [
            self._sync_one(season, source, policy=policy, rebuild=rebuild, teams=teams)
            for source in sources
        ]
        if week is not None:
            for source in sources:
                if source in ("sleeper", "espn"):
                    results.append(
                        self._sync_weekly(season, source, week, policy=policy, rebuild=rebuild)
                    )
        return results

    def _sync_one(
        self, season: int, source: str, *, policy: SnapshotPolicy, rebuild: bool, teams: int
    ) -> SyncResult:
        attempted_at = self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")
        refresh = policy is SnapshotPolicy.REFRESH
        snapshot_key = {
            "crosswalk": crosswalk.snapshot_key(),
            "sleeper": sleeper.snapshot_key(season),
            "espn": espn.snapshot_key(season),
            "ffc": ffc.snapshot_key(season, teams=teams),
            "schedule": schedule.snapshot_key(season),
            "injuries": sleeper_players.snapshot_key(),
            "news": espn_news.snapshot_key(),
        }[source]
        force_rebuild = rebuild or not self.cache.has(snapshot_key)
        log.info(
            "source start source=%s snapshot=%s policy=%s rebuild=%s",
            source,
            snapshot_key,
            policy,
            force_rebuild,
        )
        try:
            if source == "crosswalk":
                ensure_crosswalk(
                    self.store,
                    self.cache,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    fetch=self.fetchers.get(source),
                )
            elif source == "sleeper":
                ensure_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    fetch=self.fetchers.get(source),
                )
            elif source == "espn":
                ensure_espn_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    fetch=self.fetchers.get(source),
                )
            elif source == "schedule":
                ensure_schedule_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    fetch=self.fetchers.get(source),
                )
            elif source == "injuries":
                ensure_injuries_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    now=self.clock().astimezone(UTC),
                    fetch=self.fetchers.get(source),
                )
            elif source == "news":
                ensure_news_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    fetch=self.fetchers.get(source),
                    fetch_rss=self.fetchers.get("news_rss"),
                )
            else:
                ensure_adp_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    teams=teams,
                    fetch=self.fetchers.get(source),
                )
            rows, matched = self.store.source_counts(season, source)
            metadata = self.cache.metadata(snapshot_key)
            self.store.upsert_season_source_state(
                {
                    "season": season,
                    "source": source,
                    "latest_attempt_status": "ready",
                    "last_attempt_at": attempted_at,
                    "last_success_at": attempted_at,
                    "row_count": rows,
                    "match_count": matched,
                    "snapshot_key": metadata.key if metadata else snapshot_key,
                    "snapshot_modified_at": metadata.modified_at if metadata else None,
                    "snapshot_sha256": metadata.sha256 if metadata else None,
                    "latest_error": None,
                }
            )
            log.info("source ready source=%s rows=%s matched=%s", source, rows, matched)
            return SyncResult(source, "ready", rows, matched)
        except Exception as exc:  # noqa: BLE001 - aggregate every requested source
            previous = self._tracked(source, season)
            rows, matched = self.store.source_counts(season, source)
            metadata = self.cache.metadata(snapshot_key)
            self.store.upsert_season_source_state(
                {
                    "season": season,
                    "source": source,
                    "latest_attempt_status": "failed",
                    "last_attempt_at": attempted_at,
                    "last_success_at": previous.get("last_success_at") if previous else None,
                    "row_count": rows,
                    "match_count": matched,
                    "snapshot_key": previous.get("snapshot_key")
                    if previous
                    else metadata.key
                    if metadata
                    else None,
                    "snapshot_modified_at": previous.get("snapshot_modified_at")
                    if previous
                    else metadata.modified_at
                    if metadata
                    else None,
                    "snapshot_sha256": previous.get("snapshot_sha256")
                    if previous
                    else metadata.sha256
                    if metadata
                    else None,
                    "latest_error": str(exc),
                }
            )
            log.info(
                "source failed source=%s rows=%s matched=%s error=%s",
                source,
                rows,
                matched,
                exc,
            )
            return SyncResult(source, "failed", rows, matched, str(exc))

    def _sync_weekly(
        self,
        season: int,
        source: str,
        week: int,
        *,
        policy: SnapshotPolicy,
        rebuild: bool,
    ) -> SyncResult:
        """Ingest one weekly projection slice without rewriting season source state."""
        refresh = policy is SnapshotPolicy.REFRESH
        snapshot_key = (
            sleeper.snapshot_key(season, week=week)
            if source == "sleeper"
            else espn.snapshot_key(season, week=week)
        )
        force_rebuild = rebuild or not self.cache.has(snapshot_key)
        label = f"{source} week {week}"
        log.info(
            "source start source=%s snapshot=%s policy=%s rebuild=%s week=%s",
            label,
            snapshot_key,
            policy,
            force_rebuild,
            week,
        )
        try:
            if source == "sleeper":
                ensure_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    week=week,
                    fetch=self.fetchers.get("sleeper_week"),
                )
            else:
                ensure_espn_ingested(
                    self.store,
                    self.cache,
                    season,
                    refresh=refresh,
                    policy=policy,
                    rebuild=force_rebuild,
                    week=week,
                    fetch=self.fetchers.get("espn_week"),
                )
            rows, matched = self.store.source_counts(
                season, source, scope=config.projection_scope(week)
            )
            log.info("source ready source=%s rows=%s matched=%s", label, rows, matched)
            return SyncResult(label, "ready", rows, matched)
        except Exception as exc:  # noqa: BLE001 - aggregate every requested source
            rows, matched = self.store.source_counts(
                season, source, scope=config.projection_scope(week)
            )
            log.info(
                "source failed source=%s rows=%s matched=%s error=%s",
                label,
                rows,
                matched,
                exc,
            )
            return SyncResult(label, "failed", rows, matched, str(exc))

    def _tracked(self, source: str, season: int) -> dict[str, Any] | None:
        rows = self.store.season_source_state(season, source)
        return rows[0] if rows else None

    def status(self, season: int, league_key: str | None = None) -> dict[str, Any]:
        tracked = {row["source"]: row for row in self.store.season_source_state(season)}
        try:
            stored_league = self.store.league_context(season, league_key)
            league_state = "ready" if stored_league else "missing"
            teams = stored_league["num_teams"] if stored_league else config.LEAGUE_NUM_TEAMS
        except LeagueSelectionUnavailable:
            stored_league = None
            league_state = "ambiguous"
            teams = None
        sources = []
        for source in ALL_SOURCES:
            row_count, match_count = self.store.source_counts(season, source)
            row = tracked.get(source)
            state = (
                row["latest_attempt_status"] if row else ("untracked" if row_count else "missing")
            )
            stale = (
                (
                    source in ("sleeper", "espn")
                    and bool(row_count)
                    and self.store.has_stale_resolution(season, source)
                )
                or (
                    source == "ffc"
                    and bool(row_count)
                    and bool(row)
                    and teams is not None
                    and row.get("snapshot_key") != ffc.snapshot_key(season, teams=teams)
                )
                or (
                    source == "injuries"
                    and bool(row_count)
                    and self.store.has_stale_injury_resolution(season)
                )
                or (
                    source == "news"
                    and bool(row_count)
                    and self.store.has_stale_news_resolution(season)
                )
            )
            sources.append(
                {
                    "name": source,
                    "kind": SOURCE_KIND[source],
                    "state": state,
                    "row_count": row_count,
                    "match_count": match_count,
                    "unmatched_count": row_count - match_count,
                    "stale": stale,
                    "last_attempt_at": row.get("last_attempt_at") if row else None,
                    "last_success_at": row.get("last_success_at") if row else None,
                    "snapshot": {
                        "key": row.get("snapshot_key"),
                        "modified_at": row.get("snapshot_modified_at"),
                        "sha256": row.get("snapshot_sha256"),
                    }
                    if row and row.get("snapshot_key")
                    else None,
                    "error": row.get("latest_error") if row else None,
                }
            )
        return {
            "version": 1,
            "season": season,
            "complete": all(
                source["state"] == "ready" and not source["stale"]
                for source in sources
                if source["name"] not in OPTIONAL_SOURCES or source["state"] != "missing"
            ),
            "sources": sources,
            "league": {
                "state": league_state,
                "source": stored_league["source"] if stored_league else None,
                "synced_at": stored_league["synced_at"] if stored_league else None,
            },
        }

    def unmatched(self, season: int, source: str | None = None) -> list[dict[str, Any]]:
        if source is not None and source not in SYNCABLE_SOURCES:
            raise ValueError(f"unknown unmatched source: {source}")
        return self.store.unmatched_rows(season, source)
