// Drives pawflow-relay-desktop/src/main.js as on Windows, with a stubbed
// Electron and a stubbed child_process.spawn, to check the WSL docker fallback:
// while no engine answers, both CLIs are tried; once WSL docker reaches one,
// later calls skip the Windows CLI and the fallback is logged only once.
// Run by tests/test_relay_desktop_docker_fallback.py; prints OK on success.
'use strict';

const assert = require('assert');
const childProcess = require('child_process');
const EventEmitter = require('events');
const fs = require('fs');
const Module = require('module');
const os = require('os');
const path = require('path');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-desktop-docker-'));
const userData = path.join(tmp, 'userData');
fs.mkdirSync(userData, { recursive: true });
process.env.PAWFLOW_RELAY_RUNTIME_ROOT = path.join(tmp, 'runtime');
delete process.env.PAWFLOW_RELAY_DOCKER;
delete process.env.PAWFLOW_RELAY_WSL_DISTRO;
Object.defineProperty(process, 'platform', { value: 'win32' });

const PIPE_ERROR = 'error during connect: open //./pipe/dockerDesktopLinuxEngine: '
  + 'The system cannot find the file specified.';
const WSL_DAEMON_DOWN = 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock.';
let wslEngineUp = false;
const dockerCalls = [];

function fakeProc() {
  const proc = new EventEmitter();
  proc.stdout = new EventEmitter();
  proc.stderr = new EventEmitter();
  proc.exitCode = null;
  proc.kill = () => {};
  return proc;
}
function finish(proc, code, stdout, stderr) {
  setImmediate(() => {
    if (stdout) proc.stdout.emit('data', Buffer.from(stdout));
    if (stderr) proc.stderr.emit('data', Buffer.from(stderr));
    proc.exitCode = code;
    proc.emit('exit', code);
    proc.emit('close', code);
  });
}
childProcess.spawn = (command, args) => {
  const proc = fakeProc();
  if (command === 'docker') {
    dockerCalls.push(['docker', ...args]);
    finish(proc, 1, '', PIPE_ERROR);
  } else if (command === 'wsl.exe') {
    dockerCalls.push(['wsl.exe', ...args]);
    if (wslEngineUp) finish(proc, 0, '2026-12-01T00:00:00Z\n', '');
    else finish(proc, 1, '', WSL_DAEMON_DOWN);
  } else {
    // The relay client (status, startup reconnect): an empty state.
    finish(proc, 0, JSON.stringify({ servers: [], workspaces: [], physicals: [] }), '');
  }
  return proc;
};

const handlers = {};
const logs = [];
class FakeWindow extends EventEmitter {
  constructor(options) {
    super();
    this.options = options;
    this.webContents = {
      send: (channel, payload) => { if (channel === 'relay-log') logs.push(payload.text); },
      isDestroyed: () => false,
    };
  }
  loadFile() {}
  isDestroyed() { return false; }
  show() {}
  focus() {}
  hide() {}
  static getAllWindows() { return []; }
}
const electron = {
  app: {
    isPackaged: true,
    commandLine: { appendSwitch() {} },
    disableHardwareAcceleration() {},
    getPath: name => (name === 'home' ? tmp : userData),
    getAppPath: () => tmp,
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    on() {},
    quit() {},
    setLoginItemSettings() {},
  },
  BrowserWindow: FakeWindow,
  ipcMain: { handle: (channel, fn) => { handlers[channel] = fn; } },
  dialog: {},
  Menu: { buildFromTemplate: template => template },
  Tray: class { setToolTip() {} on() {} setContextMenu() {} },
  nativeImage: {
    createFromPath: () => ({ isEmpty: () => true }),
    createFromDataURL: () => ({}),
  },
};
const originalLoad = Module._load;
Module._load = function load(request, ...rest) {
  if (request === 'electron') return electron;
  return originalLoad.call(this, request, ...rest);
};

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i += 1) await new Promise(resolve => setImmediate(resolve));
};
const fallbackLogs = () => logs.filter(text => text.includes('trying WSL docker')).length;
const commands = () => dockerCalls.map(call => call[0]);

require(path.resolve(__dirname, '..', 'pawflow-relay-desktop', 'src', 'main.js'));

(async () => {
  await flush();
  const status = handlers['relay:cli-image-status'];

  // No engine anywhere: nothing is remembered, both CLIs are tried each time.
  assert.strictEqual((await status()).present, false);
  assert.strictEqual((await status()).present, false);
  assert.deepStrictEqual(commands(), ['docker', 'wsl.exe', 'docker', 'wsl.exe']);
  assert.deepStrictEqual(dockerCalls[1].slice(1, 4), ['--', 'docker', 'image']);

  // WSL docker reaches an engine: from then on the Windows CLI is skipped.
  wslEngineUp = true;
  dockerCalls.length = 0;
  logs.length = 0;
  assert.strictEqual((await status()).present, true);
  assert.deepStrictEqual(commands(), ['docker', 'wsl.exe']);
  for (let i = 0; i < 3; i += 1) assert.strictEqual((await status()).present, true);
  assert.deepStrictEqual(commands(), ['docker', 'wsl.exe', 'wsl.exe', 'wsl.exe', 'wsl.exe']);
  assert.strictEqual(fallbackLogs(), 1);

  fs.rmSync(tmp, { recursive: true, force: true });
  process.stdout.write('OK\n');
  process.exit(0);
})().catch(err => {
  process.stderr.write(`${err.stack || err}\n`);
  process.exit(1);
});
