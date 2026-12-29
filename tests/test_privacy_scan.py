"""FFB-21: refuse private outputs without printing matched values."""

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
