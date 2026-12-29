"""refuse private outputs without printing matched values."""

import subprocess
import sys
from pathlib import Path

SCANNER = Path(__file__).resolve().parents[1] / "scripts" / "check-privacy.py"


def test_generated_scan_rejects_a_private_directory(tmp_path):
    folder = tmp_path / "public" / "private"
    folder.mkdir(parents=True)
    (folder / "draft.json").write_text('{"draft": "Practice Draft"}')
    result = subprocess.run(
        [sys.executable, str(SCANNER), "public"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "public/private/draft.json: private-file"


def test_scan_reports_rules_without_printing_identifiers(tmp_path):
    private_id = "1122334455" + "667788990"
    yahoo_key = "470.l." + "999997"
    prose = tmp_path / "sample.md"
    for example in (
        f"sleeper:{private_id}.t.6",
        f"snapshots/lineup/sleeper_{private_id}/2026_week3.json",
        f"The account number is {private_id}.",
    ):
        prose.write_text(f"{example}\nYahoo key: {yahoo_key}\n")
        result = subprocess.run(
            [sys.executable, str(SCANNER), "sample.md"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert result.stderr.splitlines() == [
            "sample.md: provider-account-id",
            "sample.md: yahoo-league-key",
        ]
        assert private_id not in result.stdout + result.stderr
        assert yahoo_key not in result.stdout + result.stderr
    prose.write_text(
        "sleeper:1000000000000000042.t.6 and yahoo:470.l.999999. Fraction: 0.1234567890123456789"
    )
    result = subprocess.run(
        [sys.executable, str(SCANNER), "sample.md"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0


def test_scan_rejects_missing_or_empty_paths(tmp_path):
    (tmp_path / "empty").mkdir()
    for name in ("empty", "missing"):
        result = subprocess.run(
            [sys.executable, str(SCANNER), name], cwd=tmp_path, capture_output=True, text=True
        )
        assert result.returncode == 1
        assert "missing, empty or unreadable" in result.stderr


def test_scan_uses_relative_names_for_nested_drafts_outside_checkout(tmp_path):
    external = tmp_path / "release"
    draft = external / "drafts" / "2026" / "live.json"
    draft.parent.mkdir(parents=True)
    draft.write_text('{"draft": "Practice Draft"}')
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    result = subprocess.run(
        [sys.executable, str(SCANNER), str(external)], cwd=checkout, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "release/drafts/2026/live.json: private-file"
    assert str(tmp_path) not in result.stdout + result.stderr


def test_scan_redacts_other_high_signal_patterns(tmp_path):
    payloads = {
        "personal-path": "/" + "home" + "/test-operator/workspace",
        "contact-email": "league-manager" + "@" + "clubmail" + ".com",
        "worker-host": "demo-worker.workers." + "dev",
        "private-key": "-----BEGIN " + "PRIVATE KEY-----",
        "credential-token": "gh" + "p_" + "z" * 34,
        "yahoo-league-link": "fantasysports.yahoo.com/f1/" + "999997",
        "deploy-resource": '"database_id": "' + "9e70" * 8 + '"',
        "credential-assignment": "FFB_TRACKER_API_KEY=" + "key-text-" * 3,
    }
    (tmp_path / "probe.txt").write_text("\n".join(payloads.values()))
    result = subprocess.run(
        [sys.executable, str(SCANNER), "probe.txt"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert set(result.stderr.splitlines()) == {f"probe.txt: {rule}" for rule in payloads}
    assert all(value not in result.stdout + result.stderr for value in payloads.values())
