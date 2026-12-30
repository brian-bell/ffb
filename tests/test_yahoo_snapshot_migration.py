"""FFB-32 finding 3: local upgrades preserve the recorded owner and original bytes."""

import json
import os
from pathlib import Path

import pytest

from ffb.calibration import fit_calibration
from ffb.snapshot import SnapshotCache
from ffb.yahoo_snapshot_migration import migrate_flat_yahoo_snapshots

from .test_backtest_cli import STAMP, _write_week

FIXTURES = Path(__file__).parent / "fixtures"
OWNER = "yahoo:470.l.999999"
OTHER = "yahoo:461.l.999999"
FLAT = "actuals/2026_week3"
DEST = "actuals/yahoo_470.l.999999/2026_week3"


def _path(root, key):
    return root / f"{key}.json"


def test_move_all_flat_families_once_preserving_payload_permissions_and_mtime(
    tmp_path, monkeypatch
):
    cache = SnapshotCache(tmp_path)
    _write_week(cache, OWNER, "yahoo", OWNER.split(":")[1], 3, 13.0, flat=True)
    stamp = STAMP.replace(":", "-")
    old_history = f"lineup/history/2026_week3/{stamp}"
    cache.put_json("lineup/2026_week3", cache.read_json(old_history), mode=0o600)
    fit = fit_calibration([], season=2026, week=3, league_key=OWNER)
    cache.put_json("calibration/2026_week3", fit, mode=0o600)
    pool = json.loads((FIXTURES / "free_agents_minimal.json").read_text())
    pool["league"].update(season=2026, league_key="470.l.999999", league_id="999999")
    cache.put_json("free_agents/2026", pool, mode=0o600)
    _write_week(cache, OTHER, "yahoo", OTHER.split(":")[1], 3, 30.0)
    other = {path: path.read_bytes() for path in tmp_path.rglob("*yahoo_461*/*") if path.is_file()}
    moves = {
        FLAT: DEST,
        "free_agents/2026": "free_agents/yahoo_470.l.999999/2026",
        "calibration/2026_week3": "calibration/yahoo_470.l.999999/2026_week3",
        "lineup/2026_week3": "lineup/yahoo_470.l.999999/2026_week3",
        old_history: f"lineup/history/yahoo_470.l.999999/2026_week3/{stamp}",
        f"predlog/2026_week3/{stamp}": f"predlog/yahoo_470.l.999999/2026_week3/{stamp}",
    }
    originals = {}
    for key in moves:
        path = _path(tmp_path, key)
        os.utime(path, ns=(1_791_623_000_000_000_000,) * 2)
        originals[key] = path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns

    monkeypatch.setenv("FFB_YAHOO_LEAGUE_KEY", OTHER)
    for _ in range(2):
        assert migrate_flat_yahoo_snapshots(tmp_path) == []
        for old, new in moves.items():
            assert not _path(tmp_path, old).exists()
            dest = _path(tmp_path, new)
            assert (dest.read_bytes(), dest.stat().st_mode, dest.stat().st_mtime_ns) == originals[
                old
            ]
        assert other and all(path.read_bytes() == contents for path, contents in other.items())


def test_unverifiable_lineup_is_left_unassigned_even_with_same_week_actuals(tmp_path, monkeypatch):
    cache = SnapshotCache(tmp_path)
    _write_week(cache, OWNER, "yahoo", OWNER.split(":")[1], 3, 13.0, flat=True)
    advice = cache.read_json(f"lineup/history/2026_week3/{STAMP.replace(':', '-')}")
    advice["team_key"] = "t.1"
    source = _path(tmp_path, "lineup/2026_week3")
    cache.put_json("lineup/2026_week3", advice, mode=0o600)
    before = source.read_bytes()
    monkeypatch.setenv("FFB_YAHOO_LEAGUE_KEY", OWNER)

    assert migrate_flat_yahoo_snapshots(tmp_path) == [
        "lineup/2026_week3: cannot verify Yahoo ownership"
    ]
    assert source.read_bytes() == before
    assert not _path(tmp_path, "lineup/yahoo_470.l.999999/2026_week3").exists()
    assert _path(tmp_path, DEST).is_file()


@pytest.mark.parametrize("collision", ["regular", "symlink"])
def test_collision_preserves_both_copies_until_destination_is_cleared(tmp_path, collision):
    cache = SnapshotCache(tmp_path)
    _write_week(cache, OWNER, "yahoo", OWNER.split(":")[1], 3, 13.0, flat=True)
    source, dest = _path(tmp_path, FLAT), _path(tmp_path, DEST)
    original = source.read_bytes()
    existing = cache.read_json(FLAT)
    existing["players"][0]["points"] = 15.0
    existing["matchups"][0]["teams"][0]["points"] = 15.0
    if collision == "symlink":
        cache.put_json("backup/actuals", existing, mode=0o600)
        dest.parent.mkdir(parents=True)
        dest.symlink_to(_path(tmp_path, "backup/actuals"))
    else:
        cache.put_json(DEST, existing, mode=0o600)
    prior = dest.read_bytes()

    for _ in range(2):
        assert migrate_flat_yahoo_snapshots(tmp_path) == [
            "actuals/2026_week3: league snapshot already exists"
        ]
        assert source.read_bytes() == original
        assert dest.read_bytes() == prior
        assert dest.is_symlink() == (collision == "symlink")
    dest.rename(dest.with_suffix(".backup"))
    assert migrate_flat_yahoo_snapshots(tmp_path) == []
    assert not source.exists()
    assert dest.read_bytes() == original
    assert dest.with_suffix(".backup").read_bytes() == prior


def test_resume_after_destination_was_linked_but_before_source_was_removed(tmp_path, monkeypatch):
    cache = SnapshotCache(tmp_path)
    _write_week(cache, OWNER, "yahoo", OWNER.split(":")[1], 3, 13.0, flat=True)
    source, dest = _path(tmp_path, FLAT), _path(tmp_path, DEST)
    before = source.read_bytes()
    real_unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == source:
            raise KeyboardInterrupt
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(Path, "unlink", interrupt)
        migrate_flat_yahoo_snapshots(tmp_path)

    assert source.samefile(dest)
    assert source.read_bytes() == before
    assert migrate_flat_yahoo_snapshots(tmp_path) == []
    assert not source.exists()
    assert dest.read_bytes() == before
