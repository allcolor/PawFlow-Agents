const state = {
  servers: [],
  workspaces: [],
  physicals: [],
  dockerImages: [],
  dockerError: '',
  imageCatalog: null,
  running: new Set(),
  selected: { type: 'home', name: '' },
};

const $ = selector => document.querySelector(selector);

function toast(message, isError = false) {
  const el = $('#toast');
  el.textContent = message;
  el.style.borderColor = isError ? '#bd3c50' : '#37527e';
  el.classList.add('visible');
  setTimeout(() => el.classList.remove('visible'), 3200);
}

// A relay logs two lines per command: without a cap the view grew to gigabytes
// over a week. relay-desktop.log keeps the longer history.
const MAX_LOG_ENTRIES = 2000;

function appendLog(name, text) {
  const logs = $('#logs');
  // Local time of display; relay-desktop.log keeps the full ISO timestamp.
  const time = new Date().toTimeString().slice(0, 8);
  logs.append(document.createTextNode(`${time} [${name}] ${text}`));
  while (logs.childNodes.length > MAX_LOG_ENTRIES) logs.firstChild.remove();
  logs.scrollTop = logs.scrollHeight;
}

function setSelected(type, name = '') {
  state.selected = { type, name };
  render();
}

async function refresh() {
  const data = await window.pawflowRelay.list();
  state.servers = data.servers || [];
  state.workspaces = data.workspaces || [];
  state.physicals = data.physicals || [];
  state.running = new Set(await window.pawflowRelay.running());
  try {
    const dockerState = await window.pawflowRelay.listDockerImages();
    if (Array.isArray(dockerState)) {
      state.dockerImages = dockerState;
      state.dockerError = '';
    } else {
      state.dockerImages = dockerState.images || [];
      state.dockerError = dockerState.error || '';
    }
  } catch (err) {
    state.dockerImages = [];
    state.dockerError = err.message || String(err);
    appendLog('docker', `[docker] ${state.dockerError}\n`);
  }
  try {
    state.imageCatalog = await window.pawflowRelay.relayImageCatalog();
  } catch (err) {
    appendLog('image-build', `[catalog] ${err.message}\n`);
  }
  try {
    state.cliImage = await window.pawflowRelay.cliImageStatus();
  } catch (err) {
    state.cliImage = null;
    appendLog('cli-image-build', `[status] ${err.message}\n`);
  }
  try {
    state.startup = await window.pawflowRelay.startupSettings();
  } catch (err) {
    state.startup = null;
    appendLog('startup', `[startup] ${err.message}\n`);
  }
  if (state.selected.name) {
    const exists = state.selected.type === 'server'
      ? state.servers.some(s => s.name === state.selected.name)
      : (state.selected.type === 'physical' ? state.physicals : state.workspaces)
        .some(item => item.name === state.selected.name);
    if (!exists) state.selected = { type: 'home', name: '' };
  }
  render();
}

function render() {
  renderTree();
  renderPanel();
}

function renderTree() {
  const serverRoot = $('#serverTree');
  const workspaceRoot = $('#workspaceTree');
  serverRoot.innerHTML = '';
  workspaceRoot.innerHTML = '';

  if (!state.servers.length) {
    serverRoot.innerHTML = '<div class="empty-tree">No server</div>';
  }
  for (const server of state.servers) {
    serverRoot.appendChild(treeItem({
      type: 'server',
      name: server.name,
      label: server.name,
      meta: server.logged_in ? 'logged in' : 'login needed',
      ok: Boolean(server.logged_in),
    }));
  }

  if (!state.physicals.length) {
    workspaceRoot.innerHTML = '<div class="empty-tree">No physical relay</div>';
  }
  for (const physical of state.physicals) {
    const running = state.running.has(physical.name);
    workspaceRoot.appendChild(treeItem({
      type: 'physical', name: physical.name, label: physical.name,
      meta: `${physical.workspaces.length} logical · ${running ? 'running' : physical.cleanup_pending ? 'cleanup needed' : 'stopped'}`,
      ok: running, run: running,
    }));
    for (const share of physical.workspaces) {
      const child = treeItem({
        type: 'workspace', name: share.name, label: share.relay_id,
        meta: '/workspace', ok: running,
      });
      child.classList.add('logical-relay');
      workspaceRoot.appendChild(child);
    }
  }
}

function treeItem(item) {
  const button = document.createElement('button');
  const selectedClass = isSelected(item.type, item.name) ? 'selected' : '';
  const runClass = item.run ? 'run' : '';
  button.className = `tree-item ${selectedClass}`;
  button.innerHTML = `
    <span class="dot ${runClass}"></span>
    <span class="name">${escapeHtml(item.label)}</span>
    <span class="meta">${escapeHtml(item.meta)}</span>
  `;
  button.addEventListener('click', () => setSelected(item.type, item.name));
  button.addEventListener('contextmenu', event => {
    event.preventDefault();
    showContextMenu(event.clientX, event.clientY, item.type, item.name);
  });
  return button;
}

function isSelected(type, name) {
  return state.selected.type === type && state.selected.name === name;
}

function renderPanel() {
  if (state.selected.type === 'physical') {
    const physical = state.physicals.find(item => item.name === state.selected.name);
    if (physical) return renderPhysicalPanel(physical);
  }
  if (state.selected.type === 'server') {
    const server = state.servers.find(s => s.name === state.selected.name);
    if (server) return renderServerPanel(server);
  }
  if (state.selected.type === 'workspace') {
    const share = state.workspaces.find(w => w.name === state.selected.name);
    if (share) return renderWorkspacePanel(share);
  }
  if (state.selected.type === 'new-server') return renderServerPanel(null);
  if (state.selected.type === 'new-workspace') return renderPhysicalPanel(null);
  if (state.selected.type === 'image-builder') return renderImageBuilderPanel();
  if (state.selected.type === 'relay-key') return renderRelayKeyPanel();
  renderHomePanel();
}

function renderHomePanel() {
  $('#panelTitle').textContent = 'Relay Manager';
  $('#panelSubtitle').textContent = 'Select a server or relay from the sidebar.';
  const cli = state.cliImage;
  const cliText = !cli ? 'Unknown (Docker unavailable?)'
    : cli.building ? 'Building...'
      : cli.present ? `Present (built ${String(cli.created || '').slice(0, 19).replace('T', ' ')})`
        : 'Missing';
  $('#detailPanel').innerHTML = `
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Standalone client relays</h2>
          <p>Servers hold PawFlow login details. Relays share local workspaces through a selected server.</p>
        </div>
      </div>
      <div class="info-list">
        <div class="info-row"><span>Servers</span><strong>${state.servers.length}</strong></div>
        <div class="info-row"><span>Physical relays</span><strong>${state.physicals.length}</strong></div>
        <div class="info-row"><span>Logical relays</span><strong>${state.workspaces.length}</strong></div>
        <div class="info-row"><span>Running</span><strong>${state.running.size}</strong></div>
        <div class="info-row" title="Image PawFlow uses for CLI agents of LLM services that run on this relay (cli_execution_relay)"><span>CLI image (pawflow-claude-code)</span><strong id="cliImageState">${escapeHtml(cliText)}</strong></div>
      </div>
      <h3 class="section-title">Startup</h3>
      <div class="toggle-grid">
        <label class="toggle" title="Start PawFlow Relay Desktop in the tray when you log in to this computer"><input id="startupLaunchAtLogin" type="checkbox" ${state.startup && state.startup.launchAtLogin ? 'checked' : ''} ${state.startup ? '' : 'disabled'}><span></span><strong>Start at login</strong></label>
        <label class="toggle" title="When the app starts, connect again the relays that were connected when it stopped (app quit, reboot, crash). A relay that drops is reconnected automatically."><input id="startupReconnect" type="checkbox" ${state.startup && state.startup.reconnectOnLaunch ? 'checked' : ''} ${state.startup ? '' : 'disabled'}><span></span><strong>Reconnect relays on launch</strong></label>
      </div>
      <div class="actions">
        <button id="homeAddServer">Add Server</button>
        <button id="homeAddWorkspace" class="secondary">Add Relay</button>
        <button id="homeBuildImage" class="secondary">Build Relay Image</button>
        <button id="homeBuildCliImage" class="secondary" ${cli && cli.building ? 'disabled' : ''}>${cli && cli.present ? 'Rebuild CLI Image' : 'Build CLI Image'}</button>
        <button id="homeRelayKey" class="secondary">Relay Encryption Key</button>
      </div>
    </div>
  `;
  $('#homeAddServer').addEventListener('click', () => setSelected('new-server'));
  $('#homeAddWorkspace').addEventListener('click', () => setSelected('new-workspace'));
  $('#homeBuildImage').addEventListener('click', () => setSelected('image-builder'));
  $('#homeBuildCliImage').addEventListener('click', buildCliImage);
  $('#homeRelayKey').addEventListener('click', () => setSelected('relay-key'));
  $('#startupLaunchAtLogin').addEventListener('change', event => saveStartupSetting('launchAtLogin', event.target));
  $('#startupReconnect').addEventListener('change', event => saveStartupSetting('reconnectOnLaunch', event.target));
}

async function saveStartupSetting(key, input) {
  input.disabled = true;
  try {
    state.startup = await window.pawflowRelay.setStartupSettings({ [key]: input.checked });
    toast('Startup setting saved');
  } catch (err) {
    input.checked = !input.checked;
    toast(err.message, true);
  } finally {
    input.disabled = false;
  }
}

async function buildCliImage() {
  const button = $('#homeBuildCliImage');
  if (button) {
    button.disabled = true;
    button.textContent = 'Building CLI image...';
  }
  const label = $('#cliImageState');
  if (label) label.textContent = 'Building... (several minutes, see the log)';
  try {
    const result = await window.pawflowRelay.buildCliImage();
    toast(`Built image ${result.image}`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    await refresh();
  }
}

function renderServerPanel(server) {
  const isNew = !server;
  $('#panelTitle').textContent = isNew ? 'Add Server' : server.name;
  $('#panelSubtitle').textContent = isNew ? 'Register a PawFlow server profile.' : server.url;
  const title = isNew ? 'New server' : 'Server settings';
  const help = isNew
    ? 'Add the PawFlow URL and optional private gateway key.'
    : 'Edit connection details, login, or remove this server profile.';
  const nameReadonly = isNew ? '' : 'readonly';
  const serverButtons = isNew ? '' : [
    '<button type="button" id="loginServerBtn" class="button secondary">Login / Status</button>',
    '<button type="button" id="deleteServerBtn" class="button danger">Delete Server</button>',
  ].join('');
  $('#detailPanel').innerHTML = `
    <form id="serverForm" class="card form-card">
      <div class="card-head">
        <div>
          <h2>${title}</h2>
          <p>${help}</p>
        </div>
      </div>
      <div class="form-grid">
        <label>Name<input name="name" value="${escapeAttr(server?.name || '')}" ${nameReadonly} required /></label>
        <label>URL<input name="url" value="${escapeAttr(server?.url || '')}" placeholder="https://pawflow.example:9090" required /></label>
        <label class="wide">Gateway key<input name="gatewayKey" type="password" value="" placeholder="${server?.has_gateway_key ? 'stored in OS vault; leave blank to keep' : 'optional'}" /></label>
      </div>
      ${serverInfo(server)}
      <div class="actions">
        <button class="button primary" type="submit">Save</button>
        <button class="button ghost" type="button" id="cancelServerBtn">Cancel</button>
        ${serverButtons}
      </div>
    </form>
  `;
  $('#serverForm').addEventListener('submit', saveServer);
  $('#cancelServerBtn')?.addEventListener('click', () => setSelected('home'));
  if (server) {
    $('#loginServerBtn')?.addEventListener('click', () => loginServer(server.name));
    $('#deleteServerBtn')?.addEventListener('click', () => deleteServer(server.name));
  }
}

function serverInfo(server) {
  if (!server) return '';
  const status = server.logged_in ? `Logged in as ${escapeHtml(server.username || '-')}` : 'Not logged in';
  const workspaceCount = state.workspaces.filter(w => w.server === server.name).length;
  return `
    <div class="info-list">
      <div class="info-row"><span>Status</span><strong>${status}</strong></div>
      <div class="info-row"><span>Relays</span><strong>${workspaceCount}</strong></div>
      <div class="info-row"><span>Updated</span><span>${escapeHtml(server.updated_at || '-')}</span></div>
    </div>
  `;
}

function renderWorkspacePanel(share) {
  $('#panelTitle').textContent = share.relay_id;
  $('#panelSubtitle').textContent = 'Logical relay · available to conversations';
  $('#detailPanel').innerHTML = `
    <div class="card"><h2>${escapeHtml(share.relay_id)}</h2>
      <p><code>/workspace</code> → ${escapeHtml(share.path)}</p>
      <p>Physical relay: <strong>${escapeHtml(share.physical_name)}</strong></p>
      <p>${share.mode === 'ro' ? 'Read-only' : 'Read/write'} · Exec ${share.allow_exec === false ? 'off' : 'on'}</p>
      ${workspaceInfo(share, state.running.has(share.physical_name))}
      <button id="configurePhysicalBtn">Configure physical relay</button>
    </div>`;
  $('#configurePhysicalBtn').addEventListener('click', () => setSelected('physical', share.physical_name));
}

function addLogicalRow(share = {}) {
  const row = document.createElement('fieldset');
  row.className = 'logical-config card';
  row.innerHTML = `
    <legend>Logical relay · /workspace</legend>
    <input name="relay_id" type="hidden" value="${escapeAttr(share.relay_id || '')}">
    <div class="form-grid">
      <label>Name in PawFlow<input name="name" value="${escapeAttr(share.name || '')}"
        ${share.relay_id ? 'readonly' : 'pattern="[A-Za-z0-9][A-Za-z0-9_.-]*"'} required></label>
      <label>Mode<select name="mode"><option value="rw">Read/write</option>
        <option value="ro" ${share.mode === 'ro' ? 'selected' : ''}>Read-only</option></select></label>
      <label class="wide">Directory<div class="path-picker">
        <input name="path" value="${escapeAttr(share.path || '')}" required>
        <button class="button secondary browse-logical" type="button">Browse</button>
      </div></label>
    </div>
    ${share.relay_id ? `<p class="field-note">Published name: ${escapeHtml(share.relay_id)}</p>` : ''}
    <div class="toggle-grid">
      <label class="toggle"><input name="allowExec" type="checkbox" ${share.allow_exec === false ? '' : 'checked'}><span></span><strong>Allow exec</strong></label>
      <label class="toggle"><input name="allowRemoteDesktop" type="checkbox" ${share.allow_remote_desktop === false ? '' : 'checked'}><span></span><strong>Allow remote desktop</strong></label>
      <label class="toggle"><input name="allowLocal" type="checkbox" ${share.allow_local ? 'checked' : ''}><span></span><strong>Allow local access</strong></label>
      <label class="toggle"><input name="allowServiceTunnels" type="checkbox" ${share.allow_service_tunnels ? 'checked' : ''}><span></span><strong>Allow service tunnels (FRP)</strong></label>
    </div>
    <button class="button danger remove-logical" type="button">Remove directory</button>`;
  row.querySelector('.browse-logical').addEventListener('click', async () => {
    const field = row.querySelector('[name="path"]');
    try {
      const selected = await window.pawflowRelay.selectDirectory(field.value);
      if (selected) field.value = selected;
    } catch (err) { toast(err.message, true); }
  });
  row.querySelector('.remove-logical').addEventListener('click', () => {
    if ($('#logicalRows').children.length === 1) {
      toast('A physical relay must contain at least one logical relay.', true);
      return;
    }
    row.remove();
  });
  $('#logicalRows').appendChild(row);
}

function renderPhysicalPanel(physical) {
  const running = physical ? state.running.has(physical.name) : false;
  $('#panelTitle').textContent = physical ? physical.name : 'Add Physical Relay';
  $('#panelSubtitle').textContent = 'One connection for all logical relays in this group.';
  const serverOptions = state.servers.map(server =>
    `<option value="${escapeAttr(server.name)}" ${server.name === physical?.server ? 'selected' : ''}>${escapeHtml(server.name)}</option>`).join('');
  $('#detailPanel').innerHTML = `
    <form id="workspaceForm" class="card form-card">
      <input name="physicalId" type="hidden" value="${escapeAttr(physical?.physical_id || '')}">
      <h2>Physical relay</h2>
      <div class="form-grid">
        <label>Name<input name="name" value="${escapeAttr(physical?.name || '')}" required></label>
        <label>Server<select name="server" required>${serverOptions}</select></label>
        <label class="wide">Docker image<div class="image-picker">
          <select name="dockerImage">${dockerImageOptions(physical?.docker_image || '')}</select>
          <button type="button" id="downloadImageBtn" class="button secondary">Download</button>
          <button type="button" id="buildImageBtn" class="button secondary">Build</button>
        </div></label>
      </div>
      ${state.dockerError ? `<p class="field-note error">Docker unavailable: ${escapeHtml(state.dockerError)}</p>` : ''}
      <p>Only the logical relays below can be linked to conversations. Each has its own <code>/workspace</code>.</p>
      <div id="logicalRows"></div>
      <button type="button" id="addLogicalBtn" class="button secondary">Add directory</button>
      <p class="field-note">Saving changes to a running physical relay restarts its Docker container and reconnects every logical relay in the group.</p>
      <div class="actions">
        <button type="submit" class="button primary">${running ? 'Save and restart all' : 'Save'}</button>
        <button type="button" id="cancelWorkspaceBtn" class="button ghost">Cancel</button>
        ${physical ? `<button type="button" id="startRelayBtn" class="button secondary" ${running ? 'disabled' : ''}>Connect all</button>
          <button type="button" id="stopRelayBtn" class="button secondary" ${running || physical.cleanup_pending ? '' : 'disabled'}>${physical.cleanup_pending ? 'Retry cleanup' : 'Disconnect all'}</button>
          ${physical.cleanup_pending ? '<button type="button" id="forceCleanupBtn" class="button secondary">Force cleanup</button>' : ''}
          <button type="button" id="killInflightBtn" class="button secondary" ${running ? '' : 'disabled'}>Kill in-flight calls</button>
          <button type="button" id="restartRelayBtn" class="button secondary">Restart relay</button>
          <button type="button" id="deleteRelayBtn" class="button danger">Delete physical relay</button>` : ''}
      </div>
    </form>`;
  for (const share of physical?.workspaces || [{}]) addLogicalRow(share);
  $('#workspaceForm').addEventListener('submit', saveWorkspace);
  $('#addLogicalBtn').addEventListener('click', () => addLogicalRow());
  $('#cancelWorkspaceBtn').addEventListener('click', () => setSelected('home'));
  $('#downloadImageBtn').addEventListener('click', downloadRelayImageFromWorkspace);
  $('#buildImageBtn').addEventListener('click', () => setSelected('image-builder'));
  if (physical) {
    $('#startRelayBtn').addEventListener('click', () => startRelay(physical.name));
    $('#stopRelayBtn').addEventListener('click', () => stopRelay(physical.name));
    const forceCleanupBtn = $('#forceCleanupBtn');
    if (forceCleanupBtn) forceCleanupBtn.addEventListener('click', () => forceCleanupRelay(physical.name));
    $('#killInflightBtn').addEventListener('click', () => killInflightCalls(physical.name));
    $('#restartRelayBtn').addEventListener('click', () => restartRelay(physical.name));
    $('#deleteRelayBtn').addEventListener('click', () => deleteWorkspace(physical.name));
  }
}

function workspaceInfo(share, running) {
  if (!share) return '';
  const status = running ? 'Running' : 'Stopped';
  return `
    <div class="info-list">
      <div class="info-row"><span>Status</span><strong>${status}</strong></div>
      <div class="info-row"><span>Relay ID</span><code>${escapeHtml(share.relay_id || '-')}</code></div>
      <div class="info-row"><span>Updated</span><span>${escapeHtml(share.updated_at || '-')}</span></div>
    </div>
  `;
}

function dockerImageOptions(current) {
  const seen = new Set(['']);
  const rows = ['<option value="">Default image</option>'];
  if (current) {
    seen.add(current);
    rows.push(`<option value="${escapeAttr(current)}" selected>${escapeHtml(current)}</option>`);
  }
  for (const image of state.dockerImages || []) {
    if (!image.name || seen.has(image.name)) continue;
    seen.add(image.name);
    const label = image.size ? `${image.name} (${image.size})`
      : image.remote ? `${image.name} (GitHub)` : image.name;
    rows.push(`<option value="${escapeAttr(image.name)}">${escapeHtml(label)}</option>`);
  }
  return rows.join('');
}

async function renderRelayKeyPanel() {
  $('#panelTitle').textContent = 'Relay Encryption Key';
  $('#panelSubtitle').textContent = 'The key that lets this relay auto-unlock encrypted conversations. It never leaves this machine.';
  $('#detailPanel').innerHTML = '<div class="card"><p>Loading key status...</p></div>';
  let status = { exists: false, key_id: '', pub_b64: '' };
  try {
    status = await window.pawflowRelay.keyStatus();
  } catch (err) {
    appendLog('relay-key', 'key status failed: ' + err.message + '\n');
  }
  const exists = status && status.exists;
  const kid = (status && status.key_id) || '';
  const pub = (status && status.pub_b64) || '';
  $('#detailPanel').innerHTML = `
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Relay encryption key</h2>
          <p>Generate once, then register the public key with your PawFlow server (it cannot read your private key). Optional — only used by conversations you choose to bind to this relay.</p>
        </div>
      </div>
      <div class="info-list">
        <div class="info-row"><span>Status</span><strong>${exists ? 'Key present \uD83D\uDD11' : 'No key yet'}</strong></div>
        ${exists ? `<div class="info-row"><span>key_id</span><strong>${escapeHtml(kid)}</strong></div>` : ''}
      </div>
      ${exists ? `
        <label>Public key (register this with your server)</label>
        <textarea id="relayKeyPub" readonly rows="2">${escapeHtml(pub)}</textarea>
        <div class="actions">
          <button id="relayKeyCopy">Copy public key</button>
          <button id="relayKeyRotate" class="secondary">Rotate key</button>
        </div>
      ` : `
        <form id="relayKeyForm">
          <label>Passphrase (protects the private key at rest)</label>
          <input type="password" id="relayKeyPass" autocomplete="new-password" required>
          <label>Confirm passphrase</label>
          <input type="password" id="relayKeyPass2" autocomplete="new-password" required>
          <p class="warn">No recovery: if you lose this passphrase the key is unrecoverable and bound conversations must be re-bound.</p>
          <div class="actions">
            <button type="submit">Generate key</button>
          </div>
        </form>
      `}
    </div>
  `;
  if (exists) {
    $('#relayKeyCopy')?.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(pub); appendLog('relay-key', 'public key copied\n'); }
      catch (err) { appendLog('relay-key', 'copy failed: ' + err.message + '\n'); }
    });
    $('#relayKeyRotate')?.addEventListener('click', () => rotateRelayKey());
  } else {
    $('#relayKeyForm')?.addEventListener('submit', generateRelayKey);
  }
}

async function generateRelayKey(event) {
  event.preventDefault();
  const p1 = $('#relayKeyPass').value;
  const p2 = $('#relayKeyPass2').value;
  if (!p1) { appendLog('relay-key', 'passphrase required\n'); return; }
  if (p1 !== p2) { appendLog('relay-key', 'passphrases do not match\n'); return; }
  try {
    const res = await window.pawflowRelay.keyInit(p1);
    appendLog('relay-key', 'key generated: key_id=' + (res && res.key_id) + '\n');
    renderRelayKeyPanel();
  } catch (err) {
    appendLog('relay-key', 'key init failed: ' + err.message + '\n');
  }
}

async function rotateRelayKey() {
  const p1 = window.prompt('New passphrase for the rotated key (invalidates the old key_id):');
  if (!p1) return;
  try {
    const res = await window.pawflowRelay.keyRotate(p1);
    appendLog('relay-key', 'key rotated: key_id=' + (res && res.key_id) + '\n');
    renderRelayKeyPanel();
  } catch (err) {
    appendLog('relay-key', 'key rotate failed: ' + err.message + '\n');
  }
}

function renderImageBuilderPanel() {
  $('#panelTitle').textContent = 'Build Relay Image';
  $('#panelSubtitle').textContent = 'Create a local Docker image for client relays.';
  const catalog = state.imageCatalog;
  if (!catalog || !catalog.features) {
    $('#detailPanel').innerHTML = `
      <div class="card">
        <h2>Relay image catalog unavailable</h2>
        <p>Refresh the app after generating the desktop runtime.</p>
      </div>
    `;
    return;
  }
  const profiles = catalog.profiles || {};
  const profileOptions = [
    '<option value="">Custom: base only</option>',
    ...Object.entries(profiles).map(([id, profile]) => (
      `<option value="${escapeAttr(id)}">${escapeHtml(profile.label || id)}</option>`
    )),
  ].join('');
  const groups = {};
  for (const [id, feature] of Object.entries(catalog.features || {})) {
    const category = feature.category || 'other';
    if (!groups[category]) groups[category] = [];
    groups[category].push([id, feature]);
  }
  const required = new Set(catalog.required_features || []);
  const featureHtml = Object.entries(groups).map(([category, items]) => {
    const rows = items.sort(([a], [b]) => a.localeCompare(b)).map(([id, feature]) => {
      const isRequired = required.has(id) || feature.required;
      const checked = isRequired ? 'checked' : '';
      const disabled = isRequired ? 'disabled' : '';
      const size = feature.estimated_size_mb ? `${feature.estimated_size_mb} MB` : '';
      const requiredClass = isRequired ? 'required' : '';
      const sizeText = size ? ` · ${escapeHtml(size)}` : '';
      return `
        <label class="feature-item ${requiredClass}">
          <input type="checkbox" name="feature" value="${escapeAttr(id)}" ${checked} ${disabled} />
          <span>
            <strong>${escapeHtml(feature.label || id)}</strong>
            <small>${escapeHtml(id)}${sizeText}</small>
          </span>
        </label>
      `;
    }).join('');
    return `
      <section class="feature-group">
        <h3>${escapeHtml(categoryLabel(category))}</h3>
        <div class="feature-grid">${rows}</div>
      </section>
    `;
  }).join('');
  $('#detailPanel').innerHTML = `
    <form id="imageBuildForm" class="card image-builder-card">
      <div class="card-head">
        <div>
          <h2>Relay image builder</h2>
          <p>Select a preset or keep custom, then add individual capabilities. The Docker build cache is left alone: it belongs to the daemon, not to this build.</p>
        </div>
      </div>
      <div class="form-grid">
        <label>Image name<input name="imageName" value="pawflow-relay-custom:latest" required /></label>
        <label>Preset<select name="profile">${profileOptions}</select></label>
      </div>
      <div class="feature-list">${featureHtml}</div>
      <div class="actions">
        <button class="button primary" type="submit" id="buildRelayImageSubmit">Build Image</button>
        <button class="button ghost" type="button" id="cancelImageBuildBtn">Cancel</button>
      </div>
    </form>
  `;
  $('#imageBuildForm').addEventListener('submit', buildRelayImage);
  $('#cancelImageBuildBtn')?.addEventListener('click', () => setSelected('home'));
}

function categoryLabel(category) {
  return String(category || 'other').replace(/_/g, ' ').replace(/\b\w/g, ch => ch.toUpperCase());
}

async function saveServer(event) {
  event.preventDefault();
  const input = formData(event.currentTarget);
  try {
    const saved = await window.pawflowRelay.addServer(input);
    toast(`Saved server ${saved.name}`);
    await refresh();
    setSelected('server', saved.name);
  } catch (err) {
    toast(err.message, true);
  }
}

async function saveWorkspace(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  const input = {
    name: form.querySelector(':scope > .form-grid [name="name"]').value,
    physicalId: form.elements.physicalId.value,
    server: form.elements.server.value,
    dockerImage: form.elements.dockerImage.value,
    workspaces: Array.from(form.querySelectorAll('.logical-config')).map(row => {
      const field = name => row.querySelector(`[name="${name}"]`);
      return {
        name: field('name').value, relay_id: field('relay_id').value,
        path: field('path').value, mode: field('mode').value,
        allow_exec: field('allowExec').checked,
        allow_remote_desktop: field('allowRemoteDesktop').checked,
        allow_local: field('allowLocal').checked,
        allow_service_tunnels: field('allowServiceTunnels').checked,
      };
    }),
  };
  submit.disabled = true;
  try {
    const saved = await window.pawflowRelay.savePhysical(input);
    toast(`Saved physical relay ${saved.name}`);
    await refresh();
    setSelected('physical', saved.name);
  } catch (err) {
    toast(err.message, true);
  } finally {
    submit.disabled = false;
  }
}

async function buildRelayImage(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = $('#buildRelayImageSubmit');
  const input = formData(form);
  const features = Array.from(form.querySelectorAll('input[name="feature"]:checked:not(:disabled)'))
    .map(el => el.value);
  submit.disabled = true;
  submit.textContent = 'Building...';
  try {
    const result = await window.pawflowRelay.buildRelayImage({
      imageName: input.imageName,
      profile: input.profile || '',
      features,
    });
    toast(`Built image ${result.image}`);
    await refresh();
    setSelected('new-workspace');
  } catch (err) {
    toast(err.message, true);
  } finally {
    submit.disabled = false;
    submit.textContent = 'Build Image';
  }
}

async function downloadRelayImageFromWorkspace() {
  const form = $('#workspaceForm');
  const select = form?.elements?.dockerImage;
  const button = $('#downloadImageBtn');
  const imageName = select?.value || '';
  button.disabled = true;
  button.textContent = 'Downloading...';
  try {
    const result = await window.pawflowRelay.downloadRelayImage({ imageName });
    toast(`Downloaded image ${result.image}`);
    await refresh();
    setSelected('physical', state.selected?.name || '');
  } catch (err) {
    toast(err.message, true);
  } finally {
    button.disabled = false;
    button.textContent = 'Download';
  }
}

async function loginServer(name) {
  try {
    await window.pawflowRelay.loginServer(name);
    toast(`Login refreshed for ${name}`);
    await refresh();
    setSelected('server', name);
  } catch (err) {
    toast(err.message, true);
  }
}

async function deleteServer(name) {
  const count = state.workspaces.filter(w => w.server === name).length;
  const suffix = count ? ` This will also delete ${count} relay workspace(s).` : '';
  if (!confirm(`Delete server "${name}"?${suffix}`)) return;
  try {
    await window.pawflowRelay.deleteServer(name);
    toast(`Deleted server ${name}`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
}

async function startRelay(name) {
  try {
    await window.pawflowRelay.start(name);
    toast(`Started ${name}`);
    await refresh();
    setSelected('physical', name);
  } catch (err) {
    toast(err.message, true);
  }
}

async function stopRelay(name) {
  try {
    await window.pawflowRelay.stop(name);
    toast(`Stopped ${name}`);
    await refresh();
    setSelected('physical', name);
  } catch (err) {
    await refresh();
    toast(err.message, true);
  }
}

async function forceCleanupRelay(name) {
  try {
    const result = await window.pawflowRelay.forceCleanup(name);
    const skipped = (result && result.skipped) || [];
    toast(`Stopped ${name}`);
    if (skipped.length) toast(`Skipped: ${skipped.join(' | ')}`);
    await refresh();
    setSelected('physical', name);
  } catch (err) {
    await refresh();
    toast(err.message, true);
  }
}

async function killInflightCalls(name) {
  try {
    const result = await window.pawflowRelay.killInflight(name);
    toast(`Killed ${result.killed} in-flight call(s) on ${name}`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
}

async function restartRelay(name) {
  if (!confirm(`Restart "${name}" completely? Its Docker container is stopped and recreated, and every logical relay in the group reconnects.`)) return;
  try {
    toast(`Restarting ${name}...`);
    await window.pawflowRelay.restart(name);
    toast(`Relay ${name} restarted`);
    await refresh();
  } catch (err) {
    await refresh();
    toast(err.message, true);
  }
}

async function deleteWorkspace(name) {
  if (!confirm(`Delete physical relay "${name}" and all its logical relay configurations? Files and profiles are retained.`)) return;
  try {
    if (state.running.has(name)) await window.pawflowRelay.stop(name);
    await window.pawflowRelay.deletePhysical(name);
    toast(`Deleted relay ${name}`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
}

function formData(form) {
  return Object.fromEntries(new FormData(form).entries());
}

function showContextMenu(x, y, type, name) {
  const menu = $('#contextMenu');
  const items = [];
  if (type === 'server') {
    items.push(['Edit', () => setSelected('server', name)]);
    items.push(['Login / Refresh Status', () => loginServer(name)]);
    items.push(['Delete Server', () => deleteServer(name), 'danger']);
  } else if (type === 'physical') {
    const running = state.running.has(name);
    items.push(['Configure physical relay', () => setSelected('physical', name)]);
    items.push([running ? 'Disconnect all' : 'Connect all', () => running ? stopRelay(name) : startRelay(name)]);
    items.push(['Delete physical relay', () => deleteWorkspace(name), 'danger']);
  } else if (type === 'workspace') {
    const share = state.workspaces.find(item => item.name === name);
    items.push(['View logical relay', () => setSelected('workspace', name)]);
    if (share) items.push(['Configure physical relay', () => setSelected('physical', share.physical_name)]);
  }
  menu.innerHTML = '';
  for (const [label, action, cls] of items) {
    const button = document.createElement('button');
    button.textContent = label;
    if (cls) button.className = cls;
    button.addEventListener('click', () => {
      hideContextMenu();
      action();
    });
    menu.appendChild(button);
  }
  menu.style.left = `${x}px`;
  menu.style.top = `${y}px`;
  menu.classList.remove('hidden');
}

function hideContextMenu() {
  $('#contextMenu').classList.add('hidden');
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function escapeAttr(value) {
  return escapeHtml(value).replace(/`/g, '&#96;');
}

$('#addServerBtn').addEventListener('click', () => setSelected('new-server'));
$('#addWorkspaceBtn').addEventListener('click', () => setSelected('new-workspace'));
$('#refreshBtn').addEventListener('click', () => refresh().catch(err => toast(err.message, true)));
$('#clearLogsBtn').addEventListener('click', () => { $('#logs').textContent = ''; });
setupResizers();

// Drag handles: sidebar width and logs height, kept between sessions.
function setupResizers() {
  const root = document.documentElement;
  const sizes = {
    sidebar: { varName: '--sidebar-width', key: 'relayDesktop.sidebarWidth', fallback: 280,
      min: 180, max: () => Math.max(220, window.innerWidth - 420) },
    logs: { varName: '--logs-height', key: 'relayDesktop.logsHeight', fallback: 220,
      min: 80, max: () => Math.max(120, window.innerHeight - 200) },
  };
  const clamp = (size, value) => Math.round(Math.min(size.max(), Math.max(size.min, value)));
  const apply = (size, value) => {
    const px = clamp(size, value);
    root.style.setProperty(size.varName, `${px}px`);
    return px;
  };
  for (const size of Object.values(sizes)) {
    let saved = NaN;
    try { saved = Number(localStorage.getItem(size.key)); } catch (err) { /* storage off */ }
    apply(size, Number.isFinite(saved) && saved > 0 ? saved : size.fallback);
  }
  const drag = (handle, size, axis) => {
    handle.addEventListener('mousedown', event => {
      event.preventDefault();
      const start = axis === 'col' ? event.clientX : event.clientY;
      const initial = parseInt(getComputedStyle(root).getPropertyValue(size.varName), 10) || size.fallback;
      document.body.classList.add('resizing', axis);
      handle.classList.add('dragging');
      let current = initial;
      const move = moveEvent => {
        const delta = (axis === 'col' ? moveEvent.clientX : moveEvent.clientY) - start;
        // The logs sit below their handle: dragging up makes them taller.
        current = apply(size, axis === 'col' ? initial + delta : initial - delta);
      };
      const stop = () => {
        window.removeEventListener('mousemove', move);
        window.removeEventListener('mouseup', stop);
        document.body.classList.remove('resizing', axis);
        handle.classList.remove('dragging');
        try { localStorage.setItem(size.key, String(current)); } catch (err) { /* storage off */ }
      };
      window.addEventListener('mousemove', move);
      window.addEventListener('mouseup', stop);
    });
    handle.addEventListener('dblclick', () => {
      apply(size, size.fallback);
      try { localStorage.removeItem(size.key); } catch (err) { /* storage off */ }
    });
  };
  drag($('#sidebarResizer'), sizes.sidebar, 'col');
  drag($('#logsResizer'), sizes.logs, 'row');
  // A smaller window must never push the panes off screen.
  window.addEventListener('resize', () => {
    for (const size of Object.values(sizes)) {
      const value = parseInt(getComputedStyle(root).getPropertyValue(size.varName), 10);
      if (Number.isFinite(value)) apply(size, value);
    }
  });
}
document.addEventListener('click', hideContextMenu);
window.pawflowRelay.onLog(payload => appendLog(payload.name, payload.text));
refresh().catch(err => toast(err.message, true));
