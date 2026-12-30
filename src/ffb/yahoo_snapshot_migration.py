"""One-way upgrade of pre-partition local Yahoo snapshots."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path

from ffb import config
from ffb.actuals import parse_actuals
from ffb.calibration import parse_calibration_params
from ffb.free_agents import parse_free_agents
from ffb.predlog import parse_prediction_ledger
from ffb.retro import league_snapshot_segment, parse_lineup_snapshot, snapshot_stamp

_WEEK = re.compile(r"([0-9]{4})_week([1-9][0-9]*)")
_SEASON = re.compile(r"([0-9]{4})")
_YAHOO_KEY = r"[0-9]+\.l\.[0-9]+"
_FAMILIES = (
    ("lineup", False),
    ("lineup/history", True),
    ("actuals", False),
    ("predlog", True),
    ("calibration", False),
    ("free_agents", False),
)


def migrate_flat_yahoo_snapshots(root: Path) -> list[str]:
    """Move only proven owners; leave any unresolved originals in place for retry."""
    notes = []
    try:
        if next(_flat_files(root), None) is None:
            return notes
        fd = os.open(
            root / ".yahoo-snapshot-migration.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        with os.fdopen(fd, "rb") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise OSError("migration lock is not a regular file")
            fcntl.flock(lock, fcntl.LOCK_EX)
            for family, tail, period in _flat_files(root):
                base = root / family
                source = base / tail
                season, *weeks = map(int, period.groups())
                label = f"{family}/{period[0]}"
                try:
                    if not stat.S_ISREG(source.lstat().st_mode):
                        raise ValueError("not a regular snapshot")
                    payload = json.loads(source.read_text())
                    league = _owner(family, payload, season, weeks[0] if weeks else None, tail)
                    dest = base / league_snapshot_segment(league) / tail
                    _move(base, source, dest)
                except (ValueError, RecursionError):
                    notes.append(f"{label}: cannot verify Yahoo ownership")
                except FileExistsError:
                    notes.append(f"{label}: league snapshot already exists")
                except OSError:
                    notes.append(f"{label}: could not finish moving the snapshot")
    except OSError:
        notes.append("could not read or lock the snapshot directory")
    return notes


def _flat_files(root: Path) -> Iterator[tuple[str, Path, re.Match[str]]]:
    for family, versioned in _FAMILIES:
        base = root / family
        if base.is_symlink() or (family == "lineup/history" and base.parent.is_symlink()):
            continue
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            period_re = _SEASON if family == "free_agents" else _WEEK
            if versioned:
                period = period_re.fullmatch(entry.name)
                if period and not entry.is_symlink() and entry.is_dir():
                    for snapshot in sorted(entry.glob("*.json")):
                        yield family, snapshot.relative_to(base), period
            elif entry.suffix == ".json" and (period := period_re.fullmatch(entry.stem)):
                yield family, entry.relative_to(base), period


def _owner(family: str, payload: object, season: int, week: int | None, tail: Path) -> str:
    if family == "actuals":
        bundle = parse_actuals(payload, season=season)
        record = bundle.league
        league = config.namespaced_league_key(bundle.data["source"], record["league_key"])
    elif family == "free_agents":
        bundle = parse_free_agents(payload, season=season)
        record = bundle.league
        league = config.namespaced_league_key(bundle.data["source"], record["league_key"])
    elif family.startswith("lineup"):
        record = parse_lineup_snapshot(payload)
        match = re.fullmatch(rf"(?:yahoo:)?({_YAHOO_KEY})\.t\.[0-9]+", record["team_key"])
        league = f"yahoo:{match[1]}" if match else ""
    else:
        parse = parse_prediction_ledger if family == "predlog" else parse_calibration_params
        record = parse(payload)
        league = record["league_key"]
    if not re.fullmatch(rf"yahoo:{_YAHOO_KEY}", league):
        raise ValueError("not a Yahoo league key")
    if record["season"] != season or (week is not None and record["week"] != week):
        raise ValueError("snapshot date does not match its legacy path")
    if len(tail.parts) == 2 and tail.stem != snapshot_stamp(record["generated_at"]):
        raise ValueError("run timestamp does not match its legacy path")
    return league


def _move(base: Path, source: Path, dest: Path) -> None:
    parent = base
    for part in dest.parent.relative_to(base).parts:
        parent = parent / part
        parent.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise FileExistsError
    try:
        # No replacement window: link first, then unlink only when the destination
        # is durable. If interrupted, the same inode proves the first step finished.
        os.link(source, dest, follow_symlinks=False)
    except FileExistsError:
        if not os.path.samestat(source.lstat(), dest.lstat()):
            raise
    while parent != base:
        _sync_dir(parent)
        parent = parent.parent
    _sync_dir(base)
    source.unlink()
    _sync_dir(source.parent)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
