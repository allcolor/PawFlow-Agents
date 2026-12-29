const { app, BrowserWindow, ipcMain, dialog, Menu, Tray, nativeImage } = require('electron');
const fs = require('fs');
const https = require('https');
const path = require('path');
const { spawn } = require('child_process');

if (process.platform === 'win32') {
  app.disableHardwareAcceleration();
  app.commandLine.appendSwitch('disable-gpu-sandbox');
  app.commandLine.appendSwitch('use-angle', 'swiftshader');
  app.commandLine.appendSwitch('enable-unsafe-swiftshader');
}

const runningRelays = new Map();
const startingRelays = new Map();
const relayRetries = new Map();
let mainWindow = null;
let tray = null;
let isQuitting = false;
let shutdownComplete = false;
let shutdownPromise = null;
let desktopSettings = null;
// Launched by the OS at login: stay in the tray instead of opening the window.
const startHidden = process.argv.includes('--hidden');
const RELAY_RETRY_BASE_MS = 5000;
const RELAY_RETRY_MAX_MS = 60000;

function pythonCommand() {
  return process.env.PAWFLOW_RELAY_PYTHON || process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

function relayBinaryName() {
  return process.platform === 'win32' ? 'pawflow-relay.exe' : 'pawflow-relay';
}

function appRoot() {
  return path.resolve(__dirname, '..');
}

function repoRoot() {
  if (app.isPackaged) return runtimeRoot();
  return path.resolve(__dirname, '..', '..');
}

function runtimeRoot() {
  if (process.env.PAWFLOW_RELAY_RUNTIME_ROOT) return process.env.PAWFLOW_RELAY_RUNTIME_ROOT;
  if (app.isPackaged) return path.join(process.resourcesPath, 'runtime');
  const localRuntime = path.join(appRoot(), 'runtime');
  return localRuntime;
}

function relayBinaryPath() {
  const candidates = [];
  if (process.env.PAWFLOW_RELAY_BIN) candidates.push(process.env.PAWFLOW_RELAY_BIN);
  candidates.push(path.join(runtimeRoot(), 'bin', relayBinaryName()));
  return firstExistingPath(candidates);
}

function relayClientCommand(extraArgs = []) {
  const binary = relayBinaryPath();
  if (binary) {
    return {
      command: binary,
      args: extraArgs,
      cwd: runtimeRoot(),
      env: pythonEnv(),
      description: binary,
    };
  }
  return {
    command: pythonCommand(),
    args: ['-m', 'pawflow_relay', ...extraArgs],
    cwd: repoRoot(),
    env: pythonEnv(),
    description: `${pythonCommand()} -m pawflow_relay`,
  };
}

function pythonRoots() {
  const roots = [runtimeRoot(), repoRoot()];
  return Array.from(new Set(roots));
}

function pythonEnv() {
  const env = { ...process.env };
  const roots = pythonRoots();
  env.PAWFLOW_RELAY_RUNTIME_ROOT = runtimeRoot();
  env.PYTHONPATH = env.PYTHONPATH
    ? `${roots.join(path.delimiter)}${path.delimiter}${env.PYTHONPATH}`
    : roots.join(path.delimiter);
  return env;
}

function runRelayClientJson(args = [], stdinInput = null) {
  return new Promise((resolve, reject) => {
    const relay = relayClientCommand(['--json', ...args]);
    const proc = spawn(relay.command, relay.args, {
      cwd: relay.cwd,
      env: relay.env,
      // When a passphrase is supplied it is piped via stdin (never argv).
      stdio: [stdinInput != null ? 'pipe' : 'ignore', 'pipe', 'pipe'],
    });
    if (stdinInput != null) {
      proc.stdin.write(String(stdinInput).replace(/\r?\n/g, '') + '\n');
      proc.stdin.end();
    }
    let stdout = '';
    let stderr = '';
    proc.stdout.on('data', chunk => { stdout += chunk.toString(); });
    proc.stderr.on('data', chunk => { stderr += chunk.toString(); });
    proc.on('error', reject);
    proc.on('close', code => {
      if (code !== 0) {
        reject(new Error((stderr || stdout || `${relay.description} exited ${code}`).trim()));
        return;
      }
      try {
        resolve(stdout.trim() ? JSON.parse(stdout) : null);
      } catch (err) {
        reject(new Error(`Invalid JSON from ${relay.description}: ${err.message}\n${stdout}`));
      }
    });
  });
}

// A pipe hands over chunks, not lines: several lines in one chunk, or a line
// cut across two. The log prefixes each entry with its source, so a chunk
// logged as-is left every line after its first without the relay name. Feed
// the log whole lines, one entry each; flush() logs a last unterminated line.
function lineLogSink(name) {
  let pending = '';
  const sink = chunk => {
    pending += chunk.toString();
    const lines = pending.split('\n');
    pending = lines.pop();
    for (const line of lines) appendLog(name, `${line.replace(/\r$/, '')}\n`);
  };
  sink.flush = () => {
    if (pending) appendLog(name, `${pending.replace(/\r$/, '')}\n`);
    pending = '';
  };
  return sink;
}

function runCommand(command, args = [], options = {}) {
  return new Promise((resolve, reject) => {
    const proc = spawn(command, args, {
      cwd: options.cwd || repoRoot(),
      env: { ...process.env, ...(options.env || {}) },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    const logName = options.logName || '';
    const outLog = logName ? lineLogSink(logName) : null;
    const errLog = logName ? lineLogSink(logName) : null;
    proc.stdout.on('data', chunk => {
      const text = chunk.toString();
      stdout += text;
      if (outLog) outLog(text);
    });
    proc.stderr.on('data', chunk => {
      const text = chunk.toString();
      stderr += text;
      if (errLog) errLog(text);
    });
    proc.on('error', reject);
    proc.on('close', code => {
      if (outLog) outLog.flush();
      if (errLog) errLog.flush();
      if (code === 0) {
        resolve(stdout);
      } else {
        reject(new Error((stderr || stdout || `${command} exited ${code}`).trim()));
      }
    });
  });
}

function firstExistingPath(candidates) {
  return candidates.find(candidate => fs.existsSync(candidate));
}

function dockerCommand() {
  return process.env.PAWFLOW_RELAY_DOCKER || 'docker';
}

function wslBaseArgs() {
  const distro = process.env.PAWFLOW_RELAY_WSL_DISTRO || '';
  return distro ? ['-d', distro, '--'] : ['--'];
}

function dockerConnectError(message) {
  const text = String(message || '').toLowerCase();
  return (
    text.includes('dockerdesktoplinuxengine')
    || text.includes('npipe:')
    || text.includes('pipe/docker_engine')
    || text.includes('cannot connect to the docker daemon')
    || text.includes('failed to connect to the docker api')
    || text.includes('the system cannot find the file specified')
    || text.includes('enoent')
  );
}

async function runWslCommand(args, options = {}) {
  return runCommand('wsl.exe', [...wslBaseArgs(), ...args], options);
}

async function wslPath(winPath) {
  if (process.platform !== 'win32') return winPath;
  return (await runWslCommand(['wslpath', '-a', winPath])).trim();
}

// Docker Desktop reachable only through WSL: once `wsl.exe docker` has reached
// an engine after the Windows CLI could not, later calls go straight to WSL for
// the rest of the session. Retrying the Windows CLI first on every call spawned
// a doomed docker.exe and logged the fallback twice per UI refresh.
let dockerViaWsl = false;

async function runDockerWithFallback(args, options, wslDockerArgs) {
  if (process.env.PAWFLOW_RELAY_DOCKER) {
    return runCommand(dockerCommand(), args, options);
  }
  const viaWsl = async () => {
    try {
      const out = await runWslCommand(['docker', ...(await wslDockerArgs())], options);
      dockerViaWsl = true;
      return out;
    } catch (err) {
      // The engine answered (a missing image, a failed build): WSL is the one.
      if (!dockerConnectError(err.message)) dockerViaWsl = true;
      throw err;
    }
  };
  if (dockerViaWsl) return viaWsl();
  try {
    return await runCommand('docker', args, options);
  } catch (err) {
    if (process.platform !== 'win32' || !dockerConnectError(err.message)) {
      throw err;
    }
    appendLog('docker', '[docker] Windows Docker unavailable; trying WSL docker\n');
    return viaWsl();
  }
}

async function runDocker(args, options = {}) {
  return runDockerWithFallback(args, options, async () => args);
}

async function runDockerBuild(imageName, contextDir, options = {}, extraArgs = []) {
  return runDockerWithFallback(
    ['build', ...extraArgs, '-t', imageName, contextDir],
    options,
    async () => ['build', ...extraArgs, '-t', imageName, await wslPath(contextDir)],
  );
}

// -- CLI image (pawflow-claude-code) ------------------------------------------
// PawFlow starts its CLI provider containers on this host for LLM services that
// name this relay in cli_execution_relay (docs/RELAY_CLI_EXECUTION_PLAN.md).
// The image is not published: it is built here, the way
// docker/claude-code/build.sh builds it (same pinned-version build args).
const CLI_IMAGE = 'pawflow-claude-code:latest';
const CLI_RESOLVER_IMAGE = 'node:22-slim';
const CLI_NPM_PACKAGES = [
  ['@anthropic-ai/claude-code', 'CLAUDE_CODE_VERSION'],
  ['@openai/codex', 'CODEX_VERSION'],
  ['@google/gemini-cli', 'GEMINI_VERSION'],
  ['opencode-ai', 'OPENCODE_VERSION'],
  ['@earendil-works/pi-coding-agent', 'PI_VERSION'],
];
let cliImageBuild = null;

function cliImageContextPath() {
  const found = firstExistingPath([
    path.join(runtimeRoot(), 'docker', 'claude-code'),
    path.join(repoRoot(), 'docker', 'claude-code'),
  ]);
  if (!found || !fs.existsSync(path.join(found, 'Dockerfile'))) {
    throw new Error('CLI image build context not found (docker/claude-code)');
  }
  return found;
}

async function cliImageStatus() {
  try {
    const created = await runDocker(['image', 'inspect', '--format', '{{.Created}}', CLI_IMAGE]);
    return { image: CLI_IMAGE, present: true, created: created.trim(), building: !!cliImageBuild };
  } catch (err) {
    return { image: CLI_IMAGE, present: false, building: !!cliImageBuild };
  }
}

async function resolveCliImageArgs(contextDir) {
  const log = { logName: 'cli-image-build' };
  const args = [];
  for (const [pkg, arg] of CLI_NPM_PACKAGES) {
    let version = '';
    try {
      const out = await runDocker(['run', '--rm', CLI_RESOLVER_IMAGE, 'npm', 'view', pkg, 'version'], log);
      version = out.trim().split('\n').pop().trim();
    } catch (err) {
      appendLog('cli-image-build', `[warning] ${pkg}: ${err.message}\n`);
    }
    if (!/^[0-9A-Za-z.+-]+$/.test(version)) {
      appendLog('cli-image-build', `[warning] could not resolve ${pkg}; using latest\n`);
      version = 'latest';
    } else {
      appendLog('cli-image-build', `Resolved ${pkg} -> ${version}\n`);
    }
    args.push('--build-arg', `${arg}=${version}`);
  }
  // Native CLI releases (Cursor, Grok, JCode, Hermes): resolved by the same
  // script build.sh runs; a failed lookup stops the build.
  const script = fs.readFileSync(path.join(contextDir, 'resolve_native_versions.cjs'), 'utf8');
  const out = await runDocker(['run', '--rm', CLI_RESOLVER_IMAGE, 'node', '-e', script], log);
  const lines = out.split('\n').map(line => line.trim()).filter(Boolean);
  if (!lines.length) throw new Error('Native CLI release lookup returned nothing');
  for (const line of lines) {
    const match = line.match(/^([A-Z0-9_]+) ([0-9A-Za-z._+-]+)$/);
    if (!match) throw new Error(`Unexpected native CLI release line: ${line}`);
    args.push('--build-arg', `${match[1]}=${match[2]}`);
  }
  return args;
}

async function buildCliImage() {
  if (cliImageBuild) throw new Error('A CLI image build is already running');
  cliImageBuild = (async () => {
    const contextDir = cliImageContextPath();
    appendLog('cli-image-build', `Resolving CLI versions for ${CLI_IMAGE}\n`);
    const buildArgs = await resolveCliImageArgs(contextDir);
    appendLog('cli-image-build', `Building Docker image ${CLI_IMAGE}\n`);
    await runDockerBuild(CLI_IMAGE, contextDir, { logName: 'cli-image-build' }, buildArgs);
    appendLog('cli-image-build', `Built ${CLI_IMAGE}\n`);
    return { ok: true, image: CLI_IMAGE };
  })();
  try {
    return await cliImageBuild;
  } finally {
    cliImageBuild = null;
  }
}

function relayImageCatalogPath() {
  const found = firstExistingPath([
    path.join(runtimeRoot(), 'config', 'relay_image_catalog.json'),
    path.join(repoRoot(), 'config', 'relay_image_catalog.json'),
  ]);
  if (!found) throw new Error('Relay image catalog not found');
  return found;
}

function relayImageGeneratorPath() {
  const found = firstExistingPath([
    path.join(runtimeRoot(), 'scripts', 'generate-relay-image.py'),
    path.join(repoRoot(), 'scripts', 'generate-relay-image.py'),
  ]);
  if (!found) throw new Error('Relay image generator not found');
  return found;
}

function loadRelayImageCatalog() {
  return JSON.parse(fs.readFileSync(relayImageCatalogPath(), 'utf8'));
}

// Only images that can actually serve as a PawFlow relay belong in the
// docker-image picker. Listing every local image (alpine, hello-world, a
// stale prealpha tag, ...) made the combo look broken and let the user
// download images that are not relay images at all.
const PAWFLOW_RELAY_IMAGE_REPOS = new Set([
  'ghcr.io/allcolor/pawflow-relay-dev',
  'ghcr.io/allcolor/pawflow-relay-minimal',
  'pawflow-relay-dev',
  'pawflow-relay-minimal',
]);

// The officially released relay images, as published to GHCR by the
// docker-publish workflow (tag = config/relay_image_catalog.json
// relay_image_version, e.g. 2026.07.16).
const REMOTE_RELAY_IMAGE_REPOS = [
  'ghcr.io/allcolor/pawflow-relay-dev',
  'ghcr.io/allcolor/pawflow-relay-minimal',
];

const _REMOTE_TAGS_CACHE_TTL_MS = 5 * 60 * 1000;
let _remoteTagsCache = { at: 0, tags: [] };

function httpsGetJson(url, headers = {}) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers }, res => {
      let data = '';
      res.on('data', chunk => { data += chunk; });
      res.on('end', () => {
        if (res.statusCode !== 200) {
          reject(new Error(`HTTP ${res.statusCode} for ${url}`));
          return;
        }
        try { resolve(JSON.parse(data)); }
        catch (err) { reject(err); }
      });
    });
    req.setTimeout(8000, () => req.destroy(new Error('GHCR request timed out')));
    req.on('error', reject);
  });
}

async function listRemoteRelayImageTags() {
  // GHCR requires a token even for public package metadata; the anonymous
  // registry-v2 token flow is the same one a plain `docker pull` uses.
  if (Date.now() - _remoteTagsCache.at < _REMOTE_TAGS_CACHE_TTL_MS) {
    return _remoteTagsCache.tags;
  }
  const tags = [];
  for (const repo of REMOTE_RELAY_IMAGE_REPOS) {
    try {
      const registryPath = repo.replace(/^ghcr\.io\//, '');
      const auth = await httpsGetJson(
        `https://ghcr.io/token?scope=repository:${registryPath}:pull`);
      const token = auth && auth.token;
      if (!token) continue;
      const data = await httpsGetJson(
        `https://ghcr.io/v2/${registryPath}/tags/list`,
        { Authorization: `Bearer ${token}` });
      const list = Array.isArray(data.tags) ? data.tags : [];
      list.sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));
      for (const tag of list) {
        tags.push({
          name: `${repo}:${tag}`, repository: repo, tag,
          id: '', size: '', remote: true,
        });
      }
    } catch (err) {
      appendLog('docker', `[docker] failed to list remote tags for ${repo}: ${err.message}\n`);
    }
  }
  _remoteTagsCache = { at: Date.now(), tags };
  return tags;
}

function defaultRelayImageName() {
  const repo = process.env.PAWFLOW_RELAY_DEV_IMAGE_REPO || 'ghcr.io/allcolor/pawflow-relay-dev';
  // The official image is published under the catalog's relay_image_version
  // (e.g. 2026.07.16), never under "latest". Falling back to "latest" made
  // the default pull fail with "repository does not exist".
  let tag = process.env.PAWFLOW_RELAY_IMAGE_TAG || process.env.PAWFLOW_VERSION || '';
  if (!tag) {
    try { tag = String(loadRelayImageCatalog().relay_image_version || ''); }
    catch (_err) { tag = ''; }
  }
  if (!tag) tag = 'latest';
  return `${repo}:${tag}`;
}

async function listDockerImages() {
  try {
    const out = await runDocker([
      'images',
      '--format',
      '{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.Size}}',
    ]);
    const local = out.split('\n')
      .map(line => line.trim())
      .filter(Boolean)
      .map(line => {
        const [repository, tag, id, size] = line.split('\t');
        return { name: `${repository}:${tag}`, repository, tag, id, size };
      })
      .filter(image => image.repository && image.tag && image.repository !== '<none>' && image.tag !== '<none>')
      .filter(image => PAWFLOW_RELAY_IMAGE_REPOS.has(image.repository));
    // Merge the officially released relay images from GHCR so the picker
    // always shows every released relay image, pulled locally or not.
    // Local copies win over the remote placeholder (same name, real size).
    const remote = await listRemoteRelayImageTags();
    const byName = new Map();
    for (const image of local) byName.set(image.name, image);
    for (const image of remote) {
      if (!byName.has(image.name)) byName.set(image.name, image);
    }
    const images = Array.from(byName.values())
      .sort((a, b) => a.name.localeCompare(b.name));
    // The official catalog image is always offered first, even before it has
    // been pulled locally, so the default pick is a real, downloadable image.
    const official = defaultRelayImageName();
    if (!images.some(image => image.name === official)) {
      const split = official.lastIndexOf(':');
      images.unshift({
        name: official,
        repository: official.slice(0, split),
        tag: official.slice(split + 1),
        id: '', size: '', remote: true,
      });
    }
    return { images, error: '' };
  } catch (err) {
    const message = (err && err.message) ? err.message : String(err);
    appendLog('docker', `[docker] ${message}\n`);
    return { images: [], error: message };
  }
}

function safeImageBuildName(imageName) {
  return imageName.replace(/[^a-zA-Z0-9_.-]+/g, '-').replace(/^-+|-+$/g, '') || 'relay-image';
}

function validateDockerImageName(imageName) {
  if (!imageName || !/^[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9._-]+)?$/.test(imageName)) {
    throw new Error('Docker image name must look like pawflow-relay-custom:latest');
  }
}

function normalizeRelayImageName(imageName) {
  return String(imageName || '').trim() || defaultRelayImageName();
}

async function buildRelayImage(input) {
  const imageName = normalizeRelayImageName(input.imageName);
  validateDockerImageName(imageName);
  const profile = String(input.profile || '');
  const features = Array.isArray(input.features) ? input.features.map(String).filter(Boolean) : [];
  const buildRoot = path.join(app.getPath('userData'), 'relay-image-builds');
  const outDir = path.join(buildRoot, safeImageBuildName(imageName));
  fs.rmSync(outDir, { recursive: true, force: true });
  fs.mkdirSync(buildRoot, { recursive: true });

  appendLog('image-build', `Generating relay image context for ${imageName}\n`);
  const generateArgs = [
    relayImageGeneratorPath(),
    '--catalog', relayImageCatalogPath(),
    '--profile', profile,
    '--out', outDir,
    '--image', imageName,
  ];
  for (const feature of features) {
    generateArgs.push('--feature', feature);
  }
  await runCommand(pythonCommand(), generateArgs, { cwd: repoRoot(), env: pythonEnv(), logName: 'image-build' });

  appendLog('image-build', `Building Docker image ${imageName}\n`);
  await runDockerBuild(imageName, outDir, { logName: 'image-build' });
  // No `docker builder prune`: it is daemon-wide, so building one relay image
  // would throw away every other project's build cache on the same machine.
  // BuildKit garbage-collects its own cache under the daemon's GC policy.
  fs.rmSync(outDir, { recursive: true, force: true });
  return { ok: true, image: imageName };
}

async function relayImageIds() {
  const out = await runDocker(['images', '--format', '{{.Repository}}\t{{.Tag}}\t{{.ID}}']);
  return out.split('\n')
    .map(line => line.trim().split('\t'))
    .filter(parts => parts.length === 3)
    .filter(([repo, tag]) => repo && tag && repo !== '<none>' && tag !== '<none>')
    .filter(([repo]) => repo === 'ghcr.io/allcolor/pawflow-relay-dev'
      || repo === 'ghcr.io/allcolor/pawflow-relay-minimal')
    .map(([, , id]) => id);
}

async function cleanupOldRelayImages(currentImage, oldIds) {
  const keep = new Set([currentImage, 'pawflow-relay-dev:latest']);
  appendLog('image-download', 'Cleaning older PawFlow relay image tags\n');
  const out = await runDocker(['images', '--format', '{{.Repository}}\t{{.Tag}}\t{{.ID}}']);
  for (const line of out.split('\n')) {
    const [repo, tag] = line.trim().split('\t');
    if (!repo || !tag || repo === '<none>' || tag === '<none>') continue;
    if (repo !== 'ghcr.io/allcolor/pawflow-relay-dev'
        && repo !== 'ghcr.io/allcolor/pawflow-relay-minimal') continue;
    const ref = `${repo}:${tag}`;
    if (keep.has(ref)) continue;
    appendLog('image-download', `Removing old image tag ${ref}\n`);
    try {
      await runDocker(['rmi', ref], { logName: 'image-download' });
    } catch (err) {
      appendLog('image-download', `[cleanup] ${err.message}\n`);
    }
  }
  const currentIds = new Set((await runDocker(['images', '--format', '{{.ID}}'])).split('\n').map(line => line.trim()).filter(Boolean));
  for (const id of Array.from(new Set(oldIds || []))) {
    if (!id || !currentIds.has(id)) continue;
    let hasTag = true;
    try {
      const tag = (await runDocker(['image', 'inspect', '-f', '{{index .RepoTags 0}}', id])).trim();
      hasTag = Boolean(tag && tag !== '<no value>' && !tag.startsWith('<none>'));
    } catch (_err) {
      hasTag = false;
    }
    if (hasTag) continue;
    appendLog('image-download', `Removing old untagged PawFlow relay image id ${id}\n`);
    try {
      await runDocker(['rmi', '-f', id], { logName: 'image-download' });
    } catch (err) {
      appendLog('image-download', `[cleanup] ${err.message}\n`);
    }
  }
  // No global `docker image prune`: the loop above already removed, by id, the
  // relay images this download untagged. A dangling sweep can therefore only
  // reach images that belong to somebody else's project on the same daemon.
}

async function downloadRelayImage(input = {}) {
  const imageName = normalizeRelayImageName(input.imageName);
  validateDockerImageName(imageName);
  const oldIds = await relayImageIds();
  appendLog('image-download', `Pulling Docker image ${imageName}\n`);
  // An image already present locally (e.g. the local pawflow-relay-dev:latest
  // tag created by a previous download) must not be re-pulled from a
  // registry: "pawflow-relay-dev:latest" is not on Docker Hub, so the pull
  // failed with "pull access denied" and looked like a broken download.
  try {
    await runDocker(['image', 'inspect', imageName], { logName: 'image-download' });
    appendLog('image-download', `Image ${imageName} already present locally; skipping pull\n`);
  } catch (_err) {
    await runDocker(['pull', imageName], { logName: 'image-download' });
  }
  if (imageName.startsWith('ghcr.io/allcolor/pawflow-relay-dev:')) {
    appendLog('image-download', `Tagging ${imageName} as pawflow-relay-dev:latest\n`);
    await runDocker(['tag', imageName, 'pawflow-relay-dev:latest'], { logName: 'image-download' });
  }
  await cleanupOldRelayImages(imageName, oldIds);
  return { ok: true, image: imageName };
}

const DESKTOP_LOG_MAX_BYTES = 5 * 1024 * 1024;
let desktopLogBytes = 0;

function desktopLogPath() {
  return path.join(app.getPath('userData'), 'logs', 'relay-desktop.log');
}

// Relay Desktop used to keep its log in memory only: a failure that needed a
// look afterwards (a disconnect, a launcher that would not die) left nothing on
// disk to read. Append to a bounded file next to the app data as well.
function appendLogToFile(name, text) {
  try {
    const target = desktopLogPath();
    fs.mkdirSync(path.dirname(target), { recursive: true });
    if (desktopLogBytes > DESKTOP_LOG_MAX_BYTES) {
      desktopLogBytes = 0;
      // Keep the previous file: a relay retrying in a loop fills the new one
      // and would erase the cause of the failure being looked for.
      fs.renameSync(target, `${target}.1`);
    }
    const body = String(text);
    const line = `[${new Date().toISOString()}]${name ? ` [${name}]` : ''} ${body.endsWith('\n') ? body : `${body}\n`}`;
    fs.appendFileSync(target, line, 'utf8');
    desktopLogBytes += Buffer.byteLength(line);
  } catch (err) {
    console.error('Unable to append to the relay desktop log:', err);
  }
}

function appendLog(name, text) {
  appendLogToFile(name, text);
  const win = mainWindow || BrowserWindow.getAllWindows()[0];
  if (!win || win.isDestroyed()) return;
  const contents = win.webContents;
  if (!contents || contents.isDestroyed()) return;
  try {
    contents.send('relay-log', { name, text });
  } catch (err) {
    if (!String(err && err.message || err).includes('Render frame was disposed')) {
      console.error('Error sending relay log:', err);
    }
  }
}

function getRelayState() {
  return runRelayClientJson(['status']);
}

function runningPhysicalNames(state) {
  return new Set([
    ...runningRelays.keys(),
    ...(state.physicals || []).filter(physical => physical.running).map(physical => physical.name),
  ]);
}

function waitForProcessExit(proc, timeoutMs) {
  return new Promise(resolve => {
    if (!proc || proc.exitCode !== null || proc.signalCode !== null) {
      resolve(true);
      return;
    }
    let done = false;
    const finish = exited => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      proc.off('close', onClose);
      proc.off('exit', onClose);
      resolve(exited);
    };
    const onClose = () => finish(true);
    const timer = setTimeout(() => finish(false), timeoutMs);
    proc.once('close', onClose);
    proc.once('exit', onClose);
  });
}

function cleanupRelayRuntime(name) {
  return runRelayClientJson(['cleanup', name || '']);
}

// Explicit escape hatch for a relay whose local stop cannot complete because a
// server-side step fails: the runtime lock is released instead of being left
// for the user to delete by hand. Never chosen automatically: an incomplete
// cleanup must stay visible, and a launcher still running still fails the stop.
function forceCleanupRelayRuntime(name) {
  return runRelayClientJson(['cleanup', name || '', '--force']);
}

// The operator's kill lever. A relay busy with calls that no longer have a
// reason to run used to have no way out from the app, and the app cannot send
// the worker a signal on Windows: it leaves a request file in the runtime root
// the worker already shares with it, and the worker polls it once a second and
// writes back how many calls it killed (see pawflow_relay/worker.py).
async function killInflightCalls(name) {
  const requestPath = path.join(runtimeRoot(), 'kill_inflight');
  const resultPath = path.join(runtimeRoot(), 'kill_inflight.result');
  try {
    await fs.promises.rm(resultPath, { force: true });
  } catch (err) {
    appendLog(name, `[relay] kill result cleanup failed: ${err.message}\n`);
  }
  await fs.promises.writeFile(requestPath, `${name || ''}\n`, 'utf8');
  appendLog(name, '[relay] asked the relay to kill every in-flight call\n');
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 250));
    let text;
    try {
      text = await fs.promises.readFile(resultPath, 'utf8');
    } catch (err) {
      continue;
    }
    const killed = Number.parseInt(text.trim(), 10);
    const count = Number.isNaN(killed) ? 0 : killed;
    appendLog(name, `[relay] killed ${count} in-flight call(s)\n`);
    return { ok: true, killed: count };
  }
  throw new Error('The relay did not answer the kill request. Is it running?');
}

// Restart the relay completely: the ordinary stop removes its Docker container
// from the runtime, and starting again recreates it.
async function restartRelayRuntime(name) {
  await stopRelay(name);
  const started = await startRelay(name);
  appendLog(name, '[relay] restarted (Docker container recreated)\n');
  return { ok: true, restarted: true, ...started };
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow();
    return;
  }
  mainWindow.show();
  mainWindow.focus();
}

function loginServer(name) {
  return new Promise((resolve, reject) => {
    const relay = relayClientCommand(['server', 'login', name]);
    const proc = spawn(relay.command, relay.args, {
      cwd: relay.cwd,
      env: relay.env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let output = '';
    const outLog = lineLogSink(`server:${name}`);
    const errLog = lineLogSink(`server:${name}`);
    proc.stdout.on('data', chunk => {
      const text = chunk.toString();
      output += text;
      outLog(text);
    });
    proc.stderr.on('data', chunk => {
      const text = chunk.toString();
      output += text;
      errLog(text);
    });
    proc.on('error', reject);
    proc.on('close', code => {
      outLog.flush();
      errLog.flush();
      if (code === 0) {
        resolve({ ok: true, output });
      } else {
        reject(new Error(output || `Login failed with exit code ${code}`));
      }
    });
  });
}

function startRelay(name) {
  if (startingRelays.has(name)) return startingRelays.get(name);
  const operation = startRelayProcess(name).finally(() => startingRelays.delete(name));
  startingRelays.set(name, operation);
  return operation;
}

async function startRelayProcess(name) {
  const state = await getRelayState();
  if (!(state.physicals || []).some(physical => physical.name === name)) {
    throw new Error('Select a physical relay to connect its complete group.');
  }
  if (runningPhysicalNames(state).has(name)) {
    return { ok: true, alreadyRunning: true };
  }
  if (state.physicals.find(physical => physical.name === name).cleanup_pending) {
    await stopRelay(name);
  }
  const relay = relayClientCommand(['start', name]);
  const proc = spawn(relay.command, relay.args, {
    cwd: relay.cwd,
    env: relay.env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const entry = { proc, stopRequested: false, startedAt: Date.now() };
  runningRelays.set(name, entry);
  appendLog(name, `[relay] starting ${name}\n`);
  const outLog = lineLogSink(name);
  const errLog = lineLogSink(name);
  proc.stdout.on('data', outLog);
  proc.stderr.on('data', errLog);
  proc.on('error', err => appendLog(name, `[relay] error: ${err.message}\n`));
  proc.on('close', code => {
    outLog.flush();
    errLog.flush();
    if (runningRelays.get(name) === entry) {
      runningRelays.delete(name);
    }
    const suffix = entry.stopRequested ? ' after stop request' : '';
    appendLog(name, `[relay] exited with code ${code}${suffix}\n`);
    refreshTrayMenu();
    // A relay the user left connected comes back on its own: Docker not up yet
    // after a reboot, a network drop, a crash. A run that lasted resets the backoff.
    if (!entry.stopRequested && !isQuitting && isRelayWanted(name)) {
      scheduleRelayRetry(name, Date.now() - entry.startedAt >= RELAY_RETRY_MAX_MS);
    }
  });
  refreshTrayMenu();
  return { ok: true };
}

async function stopRelay(name) {
  cancelRelayRetry(name);
  const entry = runningRelays.get(name);
  const proc = entry && entry.proc;
  if (!proc) {
    const state = await getRelayState();
    const physical = (state.physicals || []).find(physical => physical.name === name);
    if (!physical) {
      throw new Error('Select a physical relay to disconnect its complete group.');
    }
    if (!runningPhysicalNames(state).has(name) && !physical.cleanup_pending) {
      return { ok: true, alreadyStopped: true };
    }
  }
  if (entry) entry.stopRequested = true;
  // Let the backend observe the runtime lock before the child removes it.
  try {
    const cleanup = await cleanupRelayRuntime(name);
    appendLog(name, `[relay] runtime cleanup: ${JSON.stringify(cleanup)}\n`);
  } catch (err) {
    appendLog(name, `[relay] runtime cleanup failed: ${err.message}\n`);
    refreshTrayMenu();
    throw err;
  }
  if (entry && proc && proc.exitCode === null && proc.signalCode === null) {
    appendLog(name, `[relay] stop requested\n`);
    try {
      proc.kill(process.platform === 'win32' ? 'SIGTERM' : 'SIGINT');
    } catch (err) {
      appendLog(name, `[relay] process stop failed: ${err.message}\n`);
    }
    const exited = await waitForProcessExit(proc, 5000);
    if (!exited) {
      appendLog(name, `[relay] process did not exit after SIGTERM; killing\n`);
      try {
        proc.kill('SIGKILL');
      } catch (err) {
        appendLog(name, `[relay] process kill failed: ${err.message}\n`);
      }
      if (!await waitForProcessExit(proc, 2000)) {
        refreshTrayMenu();
        throw new Error('Relay launcher did not exit after the stop request.');
      }
    }
    if (runningRelays.get(name) === entry) {
      runningRelays.delete(name);
    }
    // A launcher still starting during the first cleanup can leave a container.
    try {
      const cleanup = await cleanupRelayRuntime(name);
      appendLog(name, `[relay] runtime cleanup: ${JSON.stringify(cleanup)}\n`);
    } catch (err) {
      appendLog(name, `[relay] runtime cleanup failed: ${err.message}\n`);
      refreshTrayMenu();
      throw err;
    }
  }
  refreshTrayMenu();
  return { ok: true, alreadyStopped: false };
}

async function stopAllRelays() {
  if (shutdownPromise) return shutdownPromise;
  shutdownPromise = Promise.all(Array.from(runningRelays.keys()).map(name => stopRelay(name)));
  return shutdownPromise;
}

async function quitApp() {
  isQuitting = true;
  for (const name of Array.from(relayRetries.keys())) cancelRelayRetry(name);
  await stopAllRelays();
  shutdownComplete = true;
  app.quit();
}

// Startup behaviour, kept in <userData>/desktop-settings.json:
// - launchAtLogin: the OS starts the app (hidden, in the tray) at login;
// - reconnectOnLaunch: relays connected when the app or the machine went down
//   are connected again when the app starts;
// - connectedRelays: the relays the user connected and did not disconnect.
//   Quitting the app or shutting the machine down does not clear it.
function desktopSettingsPath() {
  return path.join(app.getPath('userData'), 'desktop-settings.json');
}

function loadDesktopSettings() {
  if (desktopSettings) return desktopSettings;
  let saved = {};
  try {
    saved = JSON.parse(fs.readFileSync(desktopSettingsPath(), 'utf8')) || {};
  } catch (err) {
    if (err.code !== 'ENOENT') appendLogToFile('startup', `[startup] unreadable settings, using defaults: ${err.message}`);
  }
  desktopSettings = {
    launchAtLogin: saved.launchAtLogin === true,
    reconnectOnLaunch: saved.reconnectOnLaunch !== false,
    connectedRelays: Array.isArray(saved.connectedRelays)
      ? saved.connectedRelays.filter(name => typeof name === 'string' && name) : [],
  };
  return desktopSettings;
}

function saveDesktopSettings() {
  const target = desktopSettingsPath();
  fs.mkdirSync(path.dirname(target), { recursive: true });
  const temp = `${target}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(loadDesktopSettings(), null, 2), 'utf8');
  fs.renameSync(temp, target);
}

function isRelayWanted(name) {
  return loadDesktopSettings().connectedRelays.includes(name);
}

function setRelayWanted(name, wanted) {
  const settings = loadDesktopSettings();
  const others = settings.connectedRelays.filter(item => item !== name);
  settings.connectedRelays = wanted ? [...others, name] : others;
  saveDesktopSettings();
}

function cancelRelayRetry(name) {
  const retry = relayRetries.get(name);
  if (retry && retry.timer) clearTimeout(retry.timer);
  relayRetries.delete(name);
}

function scheduleRelayRetry(name, resetBackoff = false) {
  if (isQuitting) return;
  const previous = relayRetries.get(name);
  if (previous && previous.timer) clearTimeout(previous.timer);
  const attempt = resetBackoff || !previous ? 0 : previous.attempt + 1;
  const delay = Math.min(RELAY_RETRY_MAX_MS, RELAY_RETRY_BASE_MS * 2 ** attempt);
  const retry = { attempt, timer: null };
  retry.timer = setTimeout(() => {
    retry.timer = null;
    startWantedRelay(name);
  }, delay);
  relayRetries.set(name, retry);
  appendLog(name, `[relay] reconnecting in ${Math.round(delay / 1000)}s\n`);
}

async function startWantedRelay(name) {
  if (isQuitting || !isRelayWanted(name)) return;
  try {
    const state = await getRelayState();
    if (!(state.physicals || []).some(physical => physical.name === name)) {
      appendLog(name, '[relay] no longer configured; removed from the reconnect list\n');
      setRelayWanted(name, false);
      return;
    }
    await startRelay(name);
  } catch (err) {
    appendLog(name, `[relay] reconnect failed: ${err.message}\n`);
    scheduleRelayRetry(name);
  }
}

// The user's Connect / Disconnect: they also decide what comes back at launch.
function connectRelay(name) {
  setRelayWanted(name, true);
  cancelRelayRetry(name);
  return startRelay(name);
}

function disconnectRelay(name) {
  setRelayWanted(name, false);
  return stopRelay(name);
}

function reconnectRelaysOnLaunch() {
  const settings = loadDesktopSettings();
  if (!settings.reconnectOnLaunch) return;
  for (const name of settings.connectedRelays) {
    appendLog(name, '[relay] reconnecting (was connected before the app stopped)\n');
    startWantedRelay(name);
  }
}

// Packaged: the app binary (the AppImage on Linux). From source: electron plus
// the app directory.
function launchCommand() {
  const executable = process.platform === 'linux' && process.env.APPIMAGE
    ? process.env.APPIMAGE : process.execPath;
  const args = app.isPackaged ? [] : [app.getAppPath()];
  return { executable, args: [...args, '--hidden'] };
}

function linuxAutostartPath() {
  const configHome = process.env.XDG_CONFIG_HOME || path.join(app.getPath('home'), '.config');
  return path.join(configHome, 'autostart', 'pawflow-relay-desktop.desktop');
}

// Electron's login items cover Windows and macOS; Linux uses an XDG autostart entry.
function applyLaunchAtLogin(enabled) {
  const command = launchCommand();
  if (process.platform !== 'linux') {
    app.setLoginItemSettings({ openAtLogin: enabled, path: command.executable, args: command.args });
    return;
  }
  const target = linuxAutostartPath();
  if (!enabled) {
    fs.rmSync(target, { force: true });
    return;
  }
  const quote = arg => `"${arg.replace(/(["`$\\])/g, '\\$1')}"`;
  // Desktop entry strings unescape backslashes once more, and % starts a field code.
  const exec = [command.executable, ...command.args].map(quote).join(' ')
    .replace(/\\/g, '\\\\').replace(/%/g, '%%');
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, [
    '[Desktop Entry]',
    'Type=Application',
    'Name=PawFlow Relay Desktop',
    `Exec=${exec}`,
    'X-GNOME-Autostart-enabled=true',
    '',
  ].join('\n'), 'utf8');
}

function startupSettings() {
  const settings = loadDesktopSettings();
  return {
    launchAtLogin: settings.launchAtLogin,
    reconnectOnLaunch: settings.reconnectOnLaunch,
    connectedRelays: [...settings.connectedRelays],
  };
}

function updateStartupSettings(input = {}) {
  const settings = loadDesktopSettings();
  if (typeof input.launchAtLogin === 'boolean') {
    applyLaunchAtLogin(input.launchAtLogin);
    settings.launchAtLogin = input.launchAtLogin;
  }
  if (typeof input.reconnectOnLaunch === 'boolean') settings.reconnectOnLaunch = input.reconnectOnLaunch;
  saveDesktopSettings();
  return startupSettings();
}

function trayIcon() {
  const iconPath = path.join(__dirname, 'assets', 'tray-icon.png');
  const image = nativeImage.createFromPath(iconPath);
  if (!image.isEmpty()) {
    return image.resize({ width: 16, height: 16 });
  }
  return nativeImage.createFromDataURL('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAANUlEQVR42mP8z8Dwn4ECwESJ5lEDRgYGBob/DAwM/5kYGBj+MzAwMGQANcS0cWQ8FAAAAABJRU5ErkJggg==');
}

async function refreshTrayMenu() {
  if (!tray) return;
  let state = { servers: [], workspaces: [] };
  try {
    state = await getRelayState();
  } catch (err) {
    appendLog('tray', `[tray] ${err.message}\n`);
  }
  const running = runningPhysicalNames(state);
  const serverItems = (state.servers || []).length
    ? (state.servers || []).map(server => {
        const status = server.logged_in ? ' (logged in)' : ' (login needed)';
        return {
          label: `${server.name}${status}`,
          submenu: [
            { label: 'Login', click: () => loginServer(server.name).then(refreshTrayMenu).catch(err => appendLog(`server:${server.name}`, `${err.message}\n`)) },
            { label: 'Open GUI', click: showMainWindow },
          ],
        };
      })
    : [{ label: 'No server configured', enabled: false }];
  const relayItems = (state.physicals || []).length
    ? (state.physicals || []).map(workspace => {
        const active = running.has(workspace.name);
        const status = active ? ' (running)' : workspace.cleanup_pending ? ' (cleanup needed)' : '';
        return {
          label: `${workspace.name}${status} · ${workspace.workspaces.length} logical`,
          submenu: [
            { label: 'Connect all', enabled: !active, click: () => connectRelay(workspace.name).catch(err => appendLog(workspace.name, `${err.message}\n`)) },
            { label: workspace.cleanup_pending ? 'Retry cleanup' : 'Disconnect all', enabled: active || workspace.cleanup_pending, click: () => disconnectRelay(workspace.name).catch(err => appendLog(workspace.name, `${err.message}\n`)) },
            { label: 'Force cleanup', visible: Boolean(workspace.cleanup_pending), click: () => forceCleanupRelayRuntime(workspace.name).then(result => appendLog(workspace.name, `[relay] forced cleanup: ${JSON.stringify(result)}\n`)).catch(err => appendLog(workspace.name, `[relay] force cleanup failed: ${err.message}\n`)) },
            { label: 'Open GUI', click: showMainWindow },
          ],
        };
      })
    : [{ label: 'No relay configured', enabled: false }];
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Open PawFlow Relay', click: showMainWindow },
    { type: 'separator' },
    { label: 'Relays', submenu: relayItems },
    { label: 'Servers', submenu: serverItems },
    { type: 'separator' },
    { label: 'Quit', click: () => quitApp().catch(err => {
      appendLog('tray', `[quit] ${err.message}\n`);
      shutdownComplete = true;
      app.quit();
    }) },
  ]));
}

function createTray() {
  if (tray) return;
  tray = new Tray(trayIcon());
  tray.setToolTip('PawFlow Relay Desktop');
  tray.on('click', showMainWindow);
  tray.on('right-click', refreshTrayMenu);
  refreshTrayMenu();
}

function createWindow({ show = true } = {}) {
  const win = new BrowserWindow({
    width: 1040,
    height: 720,
    minWidth: 860,
    minHeight: 560,
    show,
    title: 'PawFlow Relay Desktop',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow = win;
  win.on('close', event => {
    if (isQuitting) return;
    event.preventDefault();
    win.hide();
  });
  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null;
  });
  win.loadFile(path.join(__dirname, 'index.html'));
}

ipcMain.handle('relay:list', async () => getRelayState());

ipcMain.handle('relay:add-server', async (_event, input) => {
  const result = await runRelayClientJson([
    'server', 'add', input.name || '', input.url || '',
    '--gateway-key', input.gatewayKey || '',
  ]);
  refreshTrayMenu();
  return result;
});

ipcMain.handle('relay:delete-server', async (_event, name) => {
  const result = await runRelayClientJson(['server', 'delete', name || '']);
  refreshTrayMenu();
  return result;
});

ipcMain.handle('relay:login-server', async (_event, name) => {
  const result = await loginServer(name);
  refreshTrayMenu();
  return result;
});

ipcMain.handle('relay:save-physical', async (_event, input) => {
  const definition = JSON.stringify({
    physical_id: input.physicalId || undefined,
    server: input.server,
    docker_image: input.dockerImage || defaultRelayImageName(),
    workspaces: input.workspaces,
  });
  const args = ['physical', 'save', input.name || '', '--config-stdin'];
  await runRelayClientJson([...args, '--validate-only'], definition);
  const state = await getRelayState();
  const previous = (state.physicals || []).find(physical => input.physicalId
    ? physical.physical_id === input.physicalId : physical.name === input.name);
  const previousName = previous ? previous.name : input.name;
  const wasRunning = runningPhysicalNames(state).has(previousName);
  if (wasRunning || previous?.cleanup_pending) await stopRelay(previousName);
  let result;
  try {
    result = await runRelayClientJson(args, definition);
  } catch (err) {
    if (wasRunning) await startRelay(previousName);
    throw err;
  }
  if (wasRunning) await startRelay(input.name);
  if (previousName !== input.name && isRelayWanted(previousName)) {
    setRelayWanted(previousName, false);
    setRelayWanted(input.name, true);
  }
  refreshTrayMenu();
  return result;
});

ipcMain.handle('relay:delete-physical', async (_event, name) => {
  const state = await getRelayState();
  if (runningPhysicalNames(state).has(name) || state.physicals?.some(physical => physical.name === name && physical.cleanup_pending)) await stopRelay(name);
  const result = await runRelayClientJson(['physical', 'delete', name || '']);
  setRelayWanted(name, false);
  refreshTrayMenu();
  return result;
});

ipcMain.handle('relay:start', async (_event, name) => connectRelay(name));

ipcMain.handle('relay:stop', async (_event, name) => disconnectRelay(name));

ipcMain.handle('relay:startup-settings', async () => startupSettings());

ipcMain.handle('relay:set-startup-settings', async (_event, input) => updateStartupSettings(input || {}));
ipcMain.handle('relay:force-cleanup', async (_event, name) => forceCleanupRelayRuntime(name));

ipcMain.handle('relay:kill-inflight', async (_event, name) => killInflightCalls(name));

ipcMain.handle('relay:restart', async (_event, name) => restartRelayRuntime(name));

ipcMain.handle('relay:running', async () => {
  return Array.from(runningPhysicalNames(await getRelayState()));
});

ipcMain.handle('relay:select-directory', async (_event, currentPath) => {
  const result = await dialog.showOpenDialog({
    title: 'Select workspace directory',
    defaultPath: currentPath || undefined,
    properties: ['openDirectory', 'createDirectory'],
  });
  if (result.canceled || !result.filePaths.length) return '';
  return result.filePaths[0];
});

ipcMain.handle('relay:docker-images', async () => listDockerImages());

ipcMain.handle('relay:image-catalog', async () => loadRelayImageCatalog());

ipcMain.handle('relay:build-image', async (_event, input) => buildRelayImage(input || {}));

ipcMain.handle('relay:download-image', async (_event, input) => downloadRelayImage(input || {}));

ipcMain.handle('relay:cli-image-status', async () => cliImageStatus());

ipcMain.handle('relay:build-cli-image', async () => buildCliImage());

// Relay encryption keypair (phase 5). Provisioning surface mirroring the
// `pawflow-relay key ...` CLI; passphrases are piped via stdin, never argv.
ipcMain.handle('relay:key-status', async () => runRelayClientJson(['key', 'status']));
ipcMain.handle('relay:key-export-pubkey', async () => runRelayClientJson(['key', 'export-pubkey']));
ipcMain.handle('relay:key-init', async (_event, passphrase) =>
  runRelayClientJson(['key', 'init', '--passphrase-stdin'], passphrase));
ipcMain.handle('relay:key-rotate', async (_event, passphrase) =>
  runRelayClientJson(['key', 'rotate', '--passphrase-stdin'], passphrase));

// One instance per user: a second launch (login item plus a manual start)
// would race the first one for the same relays.
if (!app.requestSingleInstanceLock()) {
  shutdownComplete = true;
  app.quit();
} else {
  app.on('second-instance', showMainWindow);
  app.whenReady().then(() => {
    createWindow({ show: !startHidden });
    createTray();
    const settings = loadDesktopSettings();
    // Re-register so the login item follows the app if it was moved or updated.
    if (settings.launchAtLogin) {
      try {
        applyLaunchAtLogin(true);
      } catch (err) {
        appendLog('startup', `[startup] launch at login: ${err.message}\n`);
      }
    }
    reconnectRelaysOnLaunch();
  });
}

app.on('before-quit', event => {
  isQuitting = true;
  if (shutdownComplete) return;
  event.preventDefault();
  quitApp().catch(err => {
    appendLog('quit', `[quit] ${err.message}\n`);
    shutdownComplete = true;
    app.quit();
  });
});

app.on('window-all-closed', () => {
  // Keep the app alive in the tray until the user chooses Quit.
});

app.on('activate', showMainWindow);
