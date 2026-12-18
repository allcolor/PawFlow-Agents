# PawFlow Relay Desktop

Electron desktop manager for standalone PawFlow client relays.

PawCode and the VS Code extension are PawFlow clients only. This desktop app owns client-side relay lifecycle on a user machine:

- register PawFlow servers;
- login through the configured server/private gateway;
- define local workspace shares;
- start and stop relay processes;
- kill every in-flight relay call, or restart the relay completely;
- view relay logs.

## CLI Image for Relay-Hosted Agents

An LLM service can run its CLI agents (Claude Code, Codex, Gemini,
Antigravity, OpenCode, Cursor, Grok, hosted MCP agents) on this machine
instead of the PawFlow server (`cli_execution_relay`, see
`docs/RELAY_CLI_EXECUTION_PLAN.md`). Those containers use the local image
`pawflow-claude-code:latest`, which is never published: **Build CLI Image**
on the home panel builds it here. The app resolves the latest CLI versions in
a `node:22-slim` container, exactly like `docker/claude-code/build.sh`, then
runs `docker build` on the build context shipped in the runtime. The build
takes several minutes and needs network access; its output goes to the
`cli-image-build` log. The home panel shows whether the image is present;
rebuild it to pick up new CLI releases.

## Layout

The sidebar, the detail panel and the logs each scroll on their own, so a long
relay list or a long relay form never runs past the window. Two drag handles
resize the panes: the vertical bar right of the sidebar sets its width, the
bar above the logs sets their height. Sizes are kept between sessions
(renderer `localStorage`) and clamped when the window shrinks; double-click a
handle to restore its default size.

## Startup and Reconnect

Two switches on the home panel, saved in `<userData>/desktop-settings.json`:

- **Start at login** registers the app with the OS (Windows and macOS login
  items, an XDG autostart entry on Linux). It starts with `--hidden`, in the
  tray, without opening the window. Off by default.
- **Reconnect relays on launch** (on by default) connects again, when the app
  starts, every physical relay that was connected when it stopped: app quit,
  reboot or crash. The list follows the user's **Connect all** and
  **Disconnect all**; quitting the app or shutting the machine down keeps it.
  A relay that no longer exists is dropped from it.

A relay in that list that exits without a stop request (Docker not started yet
after a reboot, a network drop, a crash) is started again after 5 s, then 10,
20, 40 and 60 s at most between attempts; a run that lasted a minute resets the
delay. Disconnecting cancels a pending attempt. Only one instance of the app
runs per user: a second launch opens the existing window.

## Unblocking a Busy Relay

Two buttons sit with the other physical-relay actions:

- **Kill in-flight calls** stops the commands the relay is running right now.
  The app cannot signal the worker on Windows, so it drops a `kill_inflight`
  request file in the runtime root the worker shares with it; the worker polls
  that file once a second, terminates each registered process (SIGTERM to the
  process group, then SIGKILL) and writes the count to `kill_inflight.result`,
  which the button reports back.
- **Restart relay** stops the relay and starts it again, which removes and
  recreates its Docker container and reconnects every logical relay in the
  group. Use it when a call is stuck in a way a kill cannot reach.

## Run From Source

```bash
cd pawflow-relay-desktop
npm install
npm run prepare-runtime
npm start
```

On Windows, do not run `npm start` directly from a `\\wsl$\\...` UNC path:
`cmd.exe` cannot use UNC paths as its current directory, and npm package
scripts go through `cmd.exe`. Use the wrapper instead:

```powershell
.\start-windows.ps1 -Install
```

or, after dependencies are installed:

```powershell
.\start-windows.ps1
```

The wrapper uses WSL cleanup for broken UNC `node_modules` directories and
`cmd.exe pushd` to map the UNC path to a temporary drive letter before starting
Electron.

When Docker Desktop is available only through WSL, the app first tries the
Windows `docker` CLI and then falls back to `wsl.exe docker`. Once WSL docker
has reached an engine, the app uses it directly for the rest of the session and
logs the fallback only once (restart the app after starting Docker Desktop on
Windows to switch back). Set the distro explicitly when needed:

```powershell
$env:PAWFLOW_RELAY_WSL_DISTRO = "Ubuntu-24.04"
.\start-windows.ps1
```

## Portable Runtime

`npm run prepare-runtime` creates `pawflow-relay-desktop/runtime/` with the
Python relay package, PawCode login helpers, relay tool scripts, and PawFlow SDK
shim required by the Docker relay. For a copyable dev bundle, run:

```bash
npm run package:portable
```

This writes `dist/pawflow-relay-desktop/`. The preparation step also downloads
the platform FRP client used by Service Tunnels and verifies its official
SHA-256 digest before placing it in `runtime/bin/`. Copy that directory to a Windows-local
path, then run:

```powershell
.\start-windows.ps1 -Install
```

A copied desktop directory must contain:

```text
runtime/tools/
runtime/pawflow_relay/
runtime/pawflow_cli/
runtime/docker/pawflow_sdk/pawflow.py
runtime/bin/frpc[.exe]
```

The app calls the Python module from `runtime/` first, then falls back to the
repository root for source development. On Windows it starts `python` directly
instead of the `py.exe` launcher so the relay does not keep an extra launcher
process alive. Override the Python executable when needed:

```bash
PAWFLOW_RELAY_PYTHON=/path/to/python npm start
```

## Native Installers

Relay Desktop can be packaged as a user-facing app with an embedded relay
binary. The packaged app no longer requires Python to start relays or manage
local server/workspace profiles; it launches `runtime/bin/pawflow-relay` (or
`pawflow-relay.exe` on Windows) and falls back to `python -m pawflow_relay` only
for source development.

Install the dedicated build requirements, then create an installer for the host
platform. They include PyInstaller plus the PyAutoGUI/Pillow runtime used by the
default local screen backend; PyInstaller embeds them in the relay binary.

```bash
cd pawflow-relay-desktop
python -m pip install -r requirements-build.txt
npm install
npm run dist:linux   # AppImage + deb
npm run dist:win     # NSIS exe + zip, from Windows
npm run dist:mac     # dmg + zip, from macOS
```

On Windows, `electron-builder` extracts a `winCodeSign` helper archive that
contains symlinks. If extraction fails with `Cannot create symbolic link`, enable
Windows Developer Mode or run PowerShell as Administrator, clear the broken
cache, then rebuild:

```powershell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\electron-builder\Cache\winCodeSign" -ErrorAction SilentlyContinue
$env:CSC_IDENTITY_AUTO_DISCOVERY = "false"
npm run dist:win
```

`npm run dist` runs `prepare-runtime`, builds the relay executable into
`runtime/bin/`, then invokes `electron-builder`. Docker is still an external
runtime dependency; the app detects Docker availability and reports startup or
permission issues in the UI.

Release CI invokes the packaged Windows binary's `screen_status` child route
before uploading installers. The check imports the actual PyAutoGUI and Pillow
backends, so an installer cannot be published with a mode label that works while
screenshot or input actions fail because their modules were omitted.

## Shared State

Relay Desktop uses the same local state as the standalone CLI:

- Linux/macOS: `~/.pawflow/relay/`
- Windows: `%APPDATA%\\PawFlow\\relay\\`
- Override: `PAWFLOW_RELAY_HOME=/custom/path`

That means a server/workspace created with `pawflow-relay` appears in the desktop app, and vice versa.

## Current Scope

This is the first desktop management slice. It intentionally does not replace the webchat resource panel for server relays. Server relays remain a server/webchat resource concern; this app manages client relays on the user's machine.
