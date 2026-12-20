"""Guard the release metadata and example configuration against drift."""
import json
import re
from pathlib import Path

from cbu import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_release_versions_match():
    frontend = ROOT / "frontend"
    package = json.loads((frontend / "package.json").read_text())
    lock = json.loads((frontend / "package-lock.json").read_text())
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == __version__
    assert re.search(r"const VERSION=['\"]([^'\"]+)['\"]", (frontend / "src/main.tsx").read_text())[1] == __version__
    assert re.search(r"^\s+image: container-backup-utilities:(\S+)", (ROOT / "compose.yaml").read_text(), re.M)[1] == __version__


def test_example_environment():
    values = dict(line.split("=", 1) for line in (ROOT / ".env.example").read_text().splitlines()
                  if line and not line.startswith("#"))
    assert values["CBU_BIND_IP"] == "0.0.0.0"
    assert values["CBU_ADMIN_PASSWORD"] == ""
