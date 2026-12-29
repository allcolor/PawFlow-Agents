"""Relay Desktop: start at login, reconnect relays after a restart or a drop."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "pawflow-relay-desktop" / "src"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_startup_reconnect_behaviour():
    result = subprocess.run(
        ["node", str(ROOT / "tests" / "relay_desktop_startup_harness.js")],
        check=False, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_startup_settings_are_exposed_to_the_home_panel():
    preload = (SRC / "preload.js").read_text(encoding="utf-8")
    renderer = (SRC / "renderer.js").read_text(encoding="utf-8")
    main = (SRC / "main.js").read_text(encoding="utf-8")
    assert "ipcRenderer.invoke('relay:startup-settings')" in preload
    assert "ipcRenderer.invoke('relay:set-startup-settings', input)" in preload
    assert 'id="startupLaunchAtLogin"' in renderer
    assert 'id="startupReconnect"' in renderer
    # A second launch must not race the first one for the same relays.
    assert "app.requestSingleInstanceLock()" in main


def test_window_log_entries_are_timestamped():
    renderer = (SRC / "renderer.js").read_text(encoding="utf-8")
    assert "new Date().toTimeString().slice(0, 8)" in renderer
    assert "document.createTextNode(`${time} [${name}] ${text}`)" in renderer
