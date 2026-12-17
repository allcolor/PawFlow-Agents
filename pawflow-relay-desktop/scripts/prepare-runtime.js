const fs = require('fs');
const path = require('path');

const desktopRoot = path.resolve(__dirname, '..');
const repoRootArg = process.argv.find(arg => arg.startsWith('--repo-root='));
const repoRoot = repoRootArg
  ? path.resolve(repoRootArg.slice('--repo-root='.length))
  : path.resolve(desktopRoot, '..');
const runtimeRoot = path.join(desktopRoot, 'runtime');

const toolFiles = [
  'pawflow_relay_launcher.py',
  'fs_actions.py',
  'fs_archive.py',
  '_fs_paths.py',
  '_fs_read.py',
  '_fs_grep.py',
  '_fs_edit.py',
  'fs_exec.py',
  'fs_screen.py',
  'fs_mcp.py',
  'fs_common.py',
  'fs_http.py',
  'audio_capture.py',
  'screen_actions.py',
  'screen_actions_cua.py',
];

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true });
}

function copyFile(src, dest) {
  if (!fs.existsSync(src)) {
    throw new Error(`Required runtime file missing: ${src}`);
  }
  ensureDir(path.dirname(dest));
  fs.copyFileSync(src, dest);
}

function copyDir(src, dest) {
  if (!fs.existsSync(src)) {
    throw new Error(`Required runtime directory missing: ${src}`);
  }
  fs.cpSync(src, dest, {
    recursive: true,
    force: true,
    filter: entry => {
      const base = path.basename(entry);
      if (base === '__pycache__' || base === '.pytest_cache' || base === 'graphify-out') return false;
      if (base.endsWith('.pyc') || base.endsWith('.pyo')) return false;
      return true;
    },
  });
}

fs.rmSync(runtimeRoot, { recursive: true, force: true });
ensureDir(runtimeRoot);

for (const file of toolFiles) {
  copyFile(path.join(repoRoot, 'tools', file), path.join(runtimeRoot, 'tools', file));
}

copyFile(
  path.join(repoRoot, 'docker', 'pawflow_sdk', 'pawflow.py'),
  path.join(runtimeRoot, 'docker', 'pawflow_sdk', 'pawflow.py'),
);
copyFile(
  path.join(repoRoot, 'config', 'relay_image_catalog.json'),
  path.join(runtimeRoot, 'config', 'relay_image_catalog.json'),
);
copyFile(
  path.join(repoRoot, 'scripts', 'generate-relay-image.py'),
  path.join(runtimeRoot, 'scripts', 'generate-relay-image.py'),
);
copyDir(path.join(repoRoot, 'pawflow_relay'), path.join(runtimeRoot, 'pawflow_relay'));
// Build context of the CLI image (pawflow-claude-code) that PawFlow runs on
// this host for services with cli_execution_relay ("Build CLI Image").
copyDir(path.join(repoRoot, 'docker', 'claude-code'), path.join(runtimeRoot, 'docker', 'claude-code'));
copyDir(path.join(repoRoot, 'pawflow_cli'), path.join(runtimeRoot, 'pawflow_cli'));
// Mounted at /opt/pawflow/graphify for the relay-side project graph build.
copyDir(path.join(repoRoot, 'core', 'graphify'), path.join(runtimeRoot, 'core', 'graphify'));

// voxl (remote-desktop streamer) is built separately with cargo and handed in
// by path. Local builds may leave the variable unset; a set variable pointing
// nowhere is an error so release builds never ship without it.
const voxlBinary = (process.env.PAWFLOW_VOXL_BINARY || '').trim();
if (voxlBinary) {
  if (!fs.existsSync(voxlBinary) || !fs.statSync(voxlBinary).isFile()) {
    throw new Error(`PAWFLOW_VOXL_BINARY does not exist: ${voxlBinary}`);
  }
  const voxlDest = path.join(runtimeRoot, 'bin', process.platform === 'win32' ? 'voxl.exe' : 'voxl');
  copyFile(voxlBinary, voxlDest);
  if (process.platform !== 'win32') fs.chmodSync(voxlDest, 0o755);
  console.log(`Bundled voxl at ${voxlDest}`);
} else {
  console.log('PAWFLOW_VOXL_BINARY is not set; runtime prepared without voxl.');
}

console.log(`Prepared PawFlow Relay Desktop runtime at ${runtimeRoot}`);
