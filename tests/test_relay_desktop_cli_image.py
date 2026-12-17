"""Relay Desktop builds the CLI image (pawflow-claude-code) on its host."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "pawflow-relay-desktop"


def _main():
    return (DESKTOP / "src" / "main.js").read_text(encoding="utf-8")


def test_runtime_carries_the_cli_image_build_context():
    script = (DESKTOP / "scripts" / "prepare-runtime.js").read_text(encoding="utf-8")
    assert "copyDir(path.join(repoRoot, 'docker', 'claude-code')" in script
    assert "graphify-out" in script


def test_desktop_resolves_the_same_npm_clis_as_build_sh():
    build_sh = (ROOT / "docker" / "claude-code" / "build.sh").read_text(encoding="utf-8")
    expected = set(re.findall(r'"(\S+) ([A-Z_]+_VERSION)"', build_sh))
    desktop = set(re.findall(r"\['([^']+)', '([A-Z_]+_VERSION)'\]", _main()))
    assert expected and desktop == expected
    assert "resolve_native_versions.cjs" in _main()


def test_desktop_exposes_cli_image_build_and_status():
    main = _main()
    preload = (DESKTOP / "src" / "preload.js").read_text(encoding="utf-8")
    renderer = (DESKTOP / "src" / "renderer.js").read_text(encoding="utf-8")
    assert "const CLI_IMAGE = 'pawflow-claude-code:latest'" in main
    assert "ipcMain.handle('relay:build-cli-image'" in main
    assert "ipcMain.handle('relay:cli-image-status'" in main
    assert "buildCliImage: () => ipcRenderer.invoke('relay:build-cli-image')" in preload
    assert "cliImageStatus: () => ipcRenderer.invoke('relay:cli-image-status')" in preload
    assert "homeBuildCliImage" in renderer
    # One build at a time: a second click is refused, never queued twice.
    assert "A CLI image build is already running" in main


def test_desktop_sources_parse():
    for name in ("src/main.js", "src/preload.js", "src/renderer.js",
                 "scripts/prepare-runtime.js"):
        subprocess.run(["node", "--check", str(DESKTOP / name)], check=True,
                       timeout=60)


def test_missing_image_on_a_relay_says_how_to_build_it():
    from types import SimpleNamespace
    from core.cli_runtime import RelayDockerBackend
    relay = SimpleNamespace(
        is_connected=lambda: True,
        cli_runtime=lambda argv, **kw: {
            "stdout": "", "returncode": 125,
            "stderr": "Unable to find image 'pawflow-claude-code:latest' locally\n"
                      "docker: Error response from daemon: pull access denied"})
    backend = RelayDockerBackend(relay, relay_id="laptop", server_id="srv1",
                                 mount_roots=())
    result = backend.run(["run", "--label", "org.pawflow.spawned=1", "--label",
                          "org.pawflow.server-id=srv1",
                          "pawflow-claude-code:latest"])
    assert "Build CLI Image" in result.stderr and "'laptop'" in result.stderr
