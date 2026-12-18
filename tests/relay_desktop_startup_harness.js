// Drives pawflow-relay-desktop/src/main.js with a stubbed Electron and a
// stubbed child_process.spawn to check the startup behaviour: reconnect on
// launch, backoff reconnect after an unexpected exit, Connect/Disconnect
// deciding what comes back, and the Linux autostart entry.
// Run by tests/test_relay_desktop_startup.py; prints OK on success.
'use strict';

const assert = require('assert');
const childProcess = require('child_process');
const EventEmitter = require('events');
const fs = require('fs');
const Module = require('module');
const os = require('os');
const path = require('path');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-desktop-startup-'));
const userData = path.join(tmp, 'userData');
fs.mkdirSync(userData, { recursive: true });
process.env.XDG_CONFIG_HOME = path.join(tmp, 'xdg');
process.env.PAWFLOW_RELAY_RUNTIME_ROOT = path.join(tmp, 'runtime');
const settingsPath = path.join(userData, 'desktop-settings.json');
fs.writeFileSync(settingsPath, JSON.stringify({ connectedRelays: ['A', 'Gone'] }));

// Timers: retries are fired by hand, never by waiting.
const timers = [];
global.setTimeout = (fn, delay) => {
  const timer = { fn, delay, cleared: false };
  timers.push(timer);
  return timer;
};
global.clearTimeout = timer => { if (timer) timer.cleared = true; };
const pendingRetries = () => timers.filter(t => !t.cleared && !t.fired && t.delay >= 5000);
function fire(timer) {
  timer.fired = true;
  timer.fn();
}

// Child processes.
const relayProcs = [];
const jsonCalls = [];
const status = { servers: [], workspaces: [], physicals: [{ name: 'A', running: false, cleanup_pending: false, workspaces: [] }] };
function fakeProc() {
  const proc = new EventEmitter();
  proc.stdout = new EventEmitter();
  proc.stderr = new EventEmitter();
  proc.exitCode = null;
  proc.signalCode = null;
  proc.exit = code => {
    proc.exitCode = code;
    proc.emit('exit', code);
    proc.emit('close', code);
  };
  proc.kill = signal => {
    proc.signalCode = signal;
    setImmediate(() => { proc.emit('exit', null); proc.emit('close', null); });
  };
  return proc;
}
childProcess.spawn = (command, args) => {
  const proc = fakeProc();
  if (args.includes('--json')) {
    const call = args.slice(args.indexOf('--json') + 1);
    jsonCalls.push(call);
    const body = call[0] === 'status' ? status : {};
    setImmediate(() => {
      proc.stdout.emit('data', Buffer.from(JSON.stringify(body)));
      proc.exit(0);
    });
  } else {
    proc.relayName = args[args.indexOf('start') + 1];
    relayProcs.push(proc);
  }
  return proc;
};

// Electron.
const handlers = {};
const appEvents = {};
let loginItem = null;
const logs = [];
class FakeWindow extends EventEmitter {
  constructor(options) {
    super();
    this.options = options;
    this.webContents = {
      send: (channel, payload) => { if (channel === 'relay-log') logs.push(`${payload.name}|${payload.text}`); },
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
let createdWindow = null;
const electron = {
  app: {
    isPackaged: true,
    commandLine: { appendSwitch() {} },
    disableHardwareAcceleration() {},
    getPath: name => (name === 'home' ? tmp : userData),
    getAppPath: () => tmp,
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    on: (event, fn) => { appEvents[event] = fn; },
    quit() {},
    setLoginItemSettings: settings => { loginItem = settings; },
  },
  BrowserWindow: class extends FakeWindow {
    constructor(options) { super(options); createdWindow = this; }
  },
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
const saved = () => JSON.parse(fs.readFileSync(settingsPath, 'utf8'));

process.argv.push('--hidden');
require(path.resolve(__dirname, '..', 'pawflow-relay-desktop', 'src', 'main.js'));

(async () => {
  await flush();
  // Started by the login item: the window stays hidden in the tray.
  assert.strictEqual(createdWindow.options.show, false);

  // Reconnect on launch: A starts again, a relay deleted meanwhile is dropped.
  assert.deepStrictEqual(relayProcs.map(p => p.relayName), ['A']);
  assert.deepStrictEqual(saved().connectedRelays, ['A']);
  assert.strictEqual(saved().reconnectOnLaunch, true);

  // An unexpected exit schedules a reconnect, with a growing delay.
  relayProcs[0].exit(1);
  await flush();
  assert.deepStrictEqual(pendingRetries().map(t => t.delay), [5000]);
  fire(pendingRetries()[0]);
  await flush();
  assert.strictEqual(relayProcs.length, 2);
  relayProcs[1].exit(1);
  await flush();
  assert.deepStrictEqual(pendingRetries().map(t => t.delay), [10000]);

  // Disconnect from the user: removed from the list, pending retry cancelled.
  await handlers['relay:stop'](null, 'A');
  await flush();
  assert.deepStrictEqual(saved().connectedRelays, []);
  assert.deepStrictEqual(pendingRetries(), []);

  // Connect from the user: back in the list; a stop requested by the app
  // itself (restart, quit) neither retries nor forgets the relay.
  await handlers['relay:start'](null, 'A');
  await flush();
  assert.deepStrictEqual(saved().connectedRelays, ['A']);
  assert.strictEqual(relayProcs.length, 3);
  await handlers['relay:restart'](null, 'A');
  await flush();
  assert.strictEqual(relayProcs.length, 4);
  assert.deepStrictEqual(pendingRetries(), []);
  assert.deepStrictEqual(saved().connectedRelays, ['A']);

  // Startup settings round-trip; on Linux the login item is an XDG autostart entry.
  const settings = await handlers['relay:set-startup-settings'](null, { launchAtLogin: true, reconnectOnLaunch: false });
  assert.strictEqual(settings.launchAtLogin, true);
  assert.strictEqual(settings.reconnectOnLaunch, false);
  assert.deepStrictEqual(await handlers['relay:startup-settings'](), settings);
  const autostart = path.join(process.env.XDG_CONFIG_HOME, 'autostart', 'pawflow-relay-desktop.desktop');
  if (process.platform === 'linux') {
    const entry = fs.readFileSync(autostart, 'utf8');
    assert.match(entry, /^Exec=".+" "--hidden"$/m);
    await handlers['relay:set-startup-settings'](null, { launchAtLogin: false });
    assert.strictEqual(fs.existsSync(autostart), false);
  } else {
    assert.deepStrictEqual(loginItem.args, ['--hidden']);
  }

  // Quitting stops the relay but keeps it in the list for the next launch.
  // Relay output comes in chunks, not lines: every line is its own log entry
  // (so each one carries the relay name), and a cut line is joined first.
  logs.length = 0;
  relayProcs[3].stdout.emit('data', Buffer.from('[Relay] one\r\n[Relay] tw'));
  relayProcs[3].stdout.emit('data', Buffer.from('o\n[Relay] tail'));
  assert.deepStrictEqual(logs, ['A|[Relay] one\n', 'A|[Relay] two\n']);

  appEvents['before-quit']({ preventDefault() {} });
  await flush();
  assert.ok(relayProcs[3].signalCode);
  // The unterminated last line is not lost when the process ends.
  assert.ok(logs.includes('A|[Relay] tail\n'), logs.join(''));
  assert.deepStrictEqual(saved().connectedRelays, ['A']);
  assert.deepStrictEqual(pendingRetries(), []);

  fs.rmSync(tmp, { recursive: true, force: true });
  process.stdout.write('OK\n');
  process.exit(0);
})().catch(err => {
  process.stderr.write(`${err.stack || err}\n`);
  process.exit(1);
});
