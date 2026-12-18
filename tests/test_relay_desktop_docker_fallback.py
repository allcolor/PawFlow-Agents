"""Relay Desktop: the WSL docker fallback is remembered once WSL reaches an engine."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_wsl_docker_fallback_is_remembered():
    result = subprocess.run(
        ["node", str(ROOT / "tests" / "relay_desktop_docker_harness.js")],
        check=False, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"
