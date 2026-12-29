"""The yahoo-league-bundle skill's builder rejects partial or misassembled captures."""

import hashlib
import importlib.util
import json
from collections import Counter
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".agents"
    / "skills"
    / "yahoo-league-bundle"
    / "scripts"
    / "build_bundle.py"
)
_spec = importlib.util.spec_from_file_location("yahoo_build_bundle", SCRIPT)
bb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bb)

POSITIONS = "QB, WR, RB, TE, W/T, W/R/T, W/R/T, DEF, BN, BN, BN, BN, BN, BN, BN"
# Page order (statTable0 then statTable1), not Settings order.
RENDERED = ["QB", "RB", "WR", "TE", "W/T", "W/R/T", "W/R/T", *["BN"] * 6, "DEF", "BN"]
PRIMARY = {"W/T": "WR", "W/R/T": "RB", "BN": "WR"}


def _capture():
    rosters, slots = {}, {}
    for team in range(1, 11):
        slots[str(team)] = list(RENDERED)
        rosters[str(team)] = [
            f"{slot}|{100000 + team if slot == 'DEF' else team * 100 + i}|KC|"
            f"{PRIMARY.get(slot, slot)}|Player {team}-{i}"
            for i, slot in enumerate(RENDERED)
        ]
    return {
        "league_id": "999999",
        "game_keys": ["470"],
        "league_name": "Harbor League",
        "week": 3,
        "roster_positions": POSITIONS,
        "scoring": [[s, label, "1"] for s, label in [*bb.STAT_MAP, *bb.UNMAPPED]],
        "teams": [
            [str(i), "Harbor Hawks" if i == 9 else f"Team {i}", f"mgr{i}"] for i in range(1, 11)
        ],
        "rosters": rosters,
        "slots": slots,
    }


def _build(capture):
    return bb.build(capture, season=2026, user_team="Harbor Hawks", expect_teams=10)


def _players(bundle):
    return sum(len(r["players"]) for r in bundle["rosters"])


def test_full_capture_builds():
    assert _players(_build(_capture())) == 150


@pytest.mark.parametrize(
    "label",
    [
        "Passing Yards(Yahoo Default: 25 yards per point)",
        "Passing Yards (Yahoo Default: 25 yards per point)",
        "Passing Yards Yahoo Default",
    ],
)
def test_yahoo_default_suffix_is_stripped_from_scoring_labels(label):
    capture = _capture()
    row = next(r for r in capture["scoring"] if r[1] == "Passing Yards")
    row[1:] = [label, "20 yards per point"]
    rules = _build(capture)["settings"]["scoring_rules"]
    pass_yd = next(r for r in rules if r["stat_key"] == "pass_yd")
    assert pass_yd == {
        "stat_key": "pass_yd",
        "points": 0.05,
        "provider_stat_id": "4",
        "provider_name": "Passing Yards",
    }


def test_noisy_defense_lines_resolve_by_yahoo_id():
    """A WR-shaped Rams line stays LAR. Chargers stay LAC, not a guessed city."""
    capture = _capture()
    rows = capture["rosters"]["9"]
    benches = [i for i, row in enumerate(rows) if row.startswith("BN|")]
    rows[benches[0]] = "BN|100014||WR|Rams"
    rows[benches[1]] = "BN|100024|Los Angeles|WR|Los Angeles"
    players = {
        player["native_id"]: player
        for roster in _build(capture)["rosters"]
        for player in roster["players"]
    }
    assert players["100014"]["name"] == "Rams"
    assert players["100014"]["nfl_team"] == "LAR"
    assert players["100014"]["primary_position"] == "DEF"
    assert players["100014"]["eligible_positions"] == ["DEF"]
    assert players["100024"]["name"] == "Los Angeles"
    assert players["100024"]["nfl_team"] == "LAC"
    assert players["100024"]["primary_position"] == "DEF"


def test_empty_rendered_slots_are_not_players():
    capture = _capture()
    # "(Empty)" TE and bench slots still render their slot labels.
    capture["rosters"]["2"] = [
        row for row in capture["rosters"]["2"] if row.split("|")[0] not in {"TE", "BN"}
    ]
    assert _players(_build(capture)) == 150 - 8


def _empty_qb_full_bench(capture, team="4"):
    # 2026 week 7: Maple Meteors started no QB. Yahoo renders the "(Empty)" QB
    # row plus an eighth BN row, so all 15 players still fit on the roster.
    capture["slots"][team] = [*RENDERED[:13], "BN", "DEF", "BN"]
    rows = [r for r in capture["rosters"][team] if not r.startswith("QB|")]
    capture["rosters"][team] = [*rows, f"BN|{int(team) * 100 + 99}|BUF|QB|Bench QB {team}"]


def test_empty_starting_slot_with_full_bench_builds():
    capture = _capture()
    _empty_qb_full_bench(capture)
    bundle = _build(capture)
    roster = next(r for r in bundle["rosters"] if r["team_key"].endswith(".t.4"))
    slots = Counter(p["selected_position"] for p in roster["players"])
    assert len(roster["players"]) == 15
    assert slots["QB"] == 0
    assert slots["BN"] == 8
    assert {"position": "BN", "count": 7, "is_starting": False} in bundle["settings"][
        "roster_slots"
    ]


def _truncate(capture, rows):
    capture["slots"]["4"] = capture["slots"]["4"][:rows]
    capture["rosters"]["4"] = capture["rosters"]["4"][:rows]


def _extra_slot(capture):
    capture["slots"]["3"].append("IR")


def _extra_bench_without_empty_start(capture):
    capture["slots"]["6"].append("BN")


def _two_extra_bench_for_one_empty_start(capture):
    _empty_qb_full_bench(capture, "7")
    capture["slots"]["7"].append("BN")


def _unrendered_player(capture):
    capture["rosters"]["5"][0] = capture["rosters"]["5"][0].replace("QB|", "TE|", 1)


def _no_slots(capture):
    del capture["slots"]


def _all_slots_empty(capture):
    capture["rosters"]["4"] = []


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda c: _truncate(c, 9), r"Team 4: rendered roster slots .*\(missing"),
        (lambda c: _truncate(c, 13), r"Team 4: rendered roster slots .*\(missing \{'DEF': 1"),
        (_extra_slot, r"Team 3: .* extra \{'IR': 1\}"),
        (_extra_bench_without_empty_start, r"Team 6: .* extra \{'BN': 1\}, empty starting slots 0"),
        (
            _two_extra_bench_for_one_empty_start,
            r"Team 7: .* extra \{'BN': 2\}, empty starting slots 1",
        ),
        (_unrendered_player, r"Team 5: players in unrendered slots \{'TE': 1\}"),
        (_no_slots, "re-run the current capture.js"),
        (_all_slots_empty, "Team 4: captured 0 players"),
    ],
    ids=[
        "truncated-9-of-15",
        "second-table-missing",
        "extra-slot",
        "extra-bench-no-empty-start",
        "extra-bench-exceeds-empty-starts",
        "unrendered-player",
        "legacy-capture",
        "empty-roster",
    ],
)
def test_partial_or_inconsistent_captures_are_rejected(mutate, message):
    capture = _capture()
    mutate(capture)
    with pytest.raises(bb.CaptureError, match=message):
        _build(capture)


def _export(capture, tmp_path, *, calls=2, piece=900, tamper=None):
    """Write a parts file the way the JavaScript tool prints export-chunk.js."""
    text = json.dumps(capture, separators=(",", ":"), ensure_ascii=False)
    data = text.encode()
    pieces = [text[i : i + piece] for i in range(0, len(text), piece)]
    if tamper:
        pieces = tamper(pieces)
    per_call = -(-len(pieces) // calls)
    path = tmp_path / "capture.parts"
    path.write_text(
        "\n".join(
            json.dumps(pieces[i : i + per_call], indent=2, ensure_ascii=False)
            for i in range(0, len(pieces), per_call)
        )
        + "\n"
    )
    # capture.js reports a 16-character prefix of the SHA-256.
    return path, hashlib.sha256(data).hexdigest()[:16], len(data)


def _main(path, sha256, size, tmp_path, *, league_key="yahoo:470.l.999999"):
    out = tmp_path / "bundle.json"
    code = bb.main(
        [
            str(path),
            "--season=2026",
            "--user-team=Harbor Hawks",
            f"--league-key={league_key}",
            f"--out={out}",
            f"--expect-sha256={sha256}",
            f"--expect-bytes={size}",
        ]
    )
    return code, out


def test_reassembled_export_that_matches_capture_builds(tmp_path):
    capture = _capture()
    capture["teams"][0][1] = 'Zoë "Q" Team \\ 1'
    path, sha256, size = _export(capture, tmp_path)
    code, out = _main(path, sha256, size, tmp_path)
    assert code == 0
    assert json.loads(out.read_text())["teams"][0]["name"] == 'Zoë "Q" Team \\ 1'


def test_surrogate_pair_split_across_pieces_is_rejoined(tmp_path):
    # JavaScript slices UTF-16 code units, so a piece boundary can fall inside
    # an emoji; JSON then carries each half as a lone "\ud83e"-style escape.
    capture = _capture()
    capture["teams"][0][1] = "Team 🦃"
    text = json.dumps(capture, separators=(",", ":"), ensure_ascii=False)
    data = text.encode()
    utf16 = text.encode("utf-16-le", "surrogatepass")
    units = [utf16[i : i + 2] for i in range(0, len(utf16), 2)]
    cut = next(i for i, u in enumerate(units) if 0xD800 <= int.from_bytes(u, "little") < 0xDC00)
    pieces = [
        b"".join(units[: cut + 1]).decode("utf-16-le", "surrogatepass"),
        b"".join(units[cut + 1 :]).decode("utf-16-le", "surrogatepass"),
    ]
    path = tmp_path / "capture.parts"
    path.write_text(json.dumps(pieces, indent=2))
    code, out = _main(path, hashlib.sha256(data).hexdigest()[:16], len(data), tmp_path)
    assert code == 0
    assert json.loads(out.read_text())["teams"][0]["name"] == "Team 🦃"


def test_plain_capture_file_is_hash_checked_too(tmp_path):
    text = json.dumps(_capture())
    path = tmp_path / "capture.json"
    path.write_text(text + "\n")
    data = text.encode()
    sha256 = hashlib.sha256(data).hexdigest()[:16]
    assert _main(path, sha256, len(data), tmp_path)[0] == 0
    assert _main(path, sha256, len(data) + 1, tmp_path)[0] == 1


def _drop_char(pieces):
    pieces[3] = pieces[3][:100] + pieces[3][101:]
    return pieces


def _double_char(pieces):
    pieces[3] = pieces[3][:100] + pieces[3][100] + pieces[3][100:]
    return pieces


def _swap_pieces(pieces):
    pieces[2], pieces[3] = pieces[3], pieces[2]
    return pieces


@pytest.mark.parametrize(
    "tamper", [_drop_char, _double_char, _swap_pieces], ids=["dropped", "doubled", "swapped"]
)
def test_bad_reassembly_is_rejected(tmp_path, capsys, tamper):
    path, sha256, size = _export(_capture(), tmp_path, tamper=tamper)
    code, out = _main(path, sha256, size, tmp_path)
    assert code == 1
    assert "does not match what capture.js reported" in capsys.readouterr().err
    assert not out.exists()


def test_full_digest_is_accepted_but_a_short_prefix_is_not(tmp_path, capsys):
    capture = _capture()
    path, _, size = _export(capture, tmp_path)
    digest = hashlib.sha256(
        json.dumps(capture, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    assert _main(path, digest, size, tmp_path)[0] == 0
    assert _main(path, digest[:12], size, tmp_path)[0] == 1
    assert "16-64 hex characters" in capsys.readouterr().err


def test_hash_and_length_are_required(tmp_path):
    path, _, _ = _export(_capture(), tmp_path)
    with pytest.raises(SystemExit):
        bb.main([str(path), "--season=2026", f"--out={tmp_path / 'b.json'}"])


def test_builder_rejects_a_capture_for_a_different_configured_yahoo_league(tmp_path, capsys):
    """validated capture bytes cannot select a different private league."""
    path, digest, size = _export(_capture(), tmp_path)
    code, output = _main(path, digest, size, tmp_path, league_key="yahoo:470.l.999998")
    assert code == 1
    assert not output.exists()
    error = capsys.readouterr().err
    assert "does not match the configured Yahoo league" in error
    assert "999998" not in error
