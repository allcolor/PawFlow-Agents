/* Hosted MCP agents (core/hosted_mcp_pool.py).
 *
 * An agent bound to a hosted_* LLM service runs its MCP client (Claude Code,
 * Codex, Agy, ...) in a PawFlow container. Its agent row gets a status badge
 * and Start / Stop / Terminal controls. Start is asynchronous server-side:
 * the row polls hosted_mcp_status while the state is "starting".
 */

const _hostedMcpStatus = {};
const _HOSTED_MCP_REFRESH_MS = 15000;
const _HOSTED_MCP_POLL_MS = 2500;

function isHostedMcpProvider(provider) {
  return String(provider || '').indexOf('hosted_') === 0;
}

function _hostedMcpKey(agentName) {
  return String(agentName || '').toLowerCase();
}

function _hostedMcpStateColor(state) {
  if (state === 'ready') return 'var(--pf-success)';
  if (state === 'running' || state === 'starting') return 'var(--pf-accent-2)';
  if (state === 'error') return 'var(--pf-danger)';
  return 'var(--pf-muted)';
}

function _hostedMcpInnerHtml(agentName) {
  const status = _hostedMcpStatus[_hostedMcpKey(agentName)] || {};
  const state = String(status.state || '');
  const live = state === 'running' || state === 'ready';
  const busy = state === 'starting';
  const arg = _pfpJsArg(agentName);
  const label = state ? t('hostedMcpState_' + state) : t('hostedMcpStateUnknown');
  const title = state === 'error' && status.error ? status.error
    : (state === 'running' ? t('hostedMcpRunningHint') : '');
  const button = function(text, onclick, color) {
    return '<span style="cursor:pointer;font-size:10px;padding:0 4px;color:' + color + ';"'
      + ' onclick="' + onclick + '">' + escapeHtml(text) + '</span>';
  };
  let html = '<span title="' + _pfpAttr(title) + '" style="font-size:9px;padding:1px 5px;'
    + 'border-radius:3px;border:1px solid ' + _hostedMcpStateColor(state) + ';color:'
    + _hostedMcpStateColor(state) + ';">' + escapeHtml(t('hostedMcpTitle')) + ': '
    + escapeHtml(label) + '</span>';
  if (!live && !busy) {
    html += button('\u25B6 ' + t('hostedMcpStart'), 'hostedMcpStart(' + arg + ')', 'var(--pf-success)');
  }
  if (live || busy) {
    html += button('\u25A0 ' + t('hostedMcpStop'), 'hostedMcpStop(' + arg + ')', 'var(--pf-danger)');
  }
  if (live) {
    html += button('\u2328 ' + t('hostedMcpTerminal'), 'hostedMcpTerminal(' + arg + ')', 'var(--pf-accent-2)');
  }
  return html;
}

/** Agent-row controls; the caller renders them only for hosted agents. */
function hostedMcpControlsHtml(agentName) {
  setTimeout(function() { hostedMcpRequestStatus(agentName, false); }, 0);
  return '<div data-hosted-mcp-agent="' + _pfpAttr(_hostedMcpKey(agentName)) + '"'
    + ' style="margin-left:24px;margin-bottom:3px;display:flex;flex-wrap:wrap;align-items:center;gap:3px;">'
    + _hostedMcpInnerHtml(agentName) + '</div>';
}

function _hostedMcpRefreshRow(agentName) {
  const key = _hostedMcpKey(agentName);
  document.querySelectorAll('[data-hosted-mcp-agent]').forEach(function(el) {
    if (el.getAttribute('data-hosted-mcp-agent') === key) {
      el.innerHTML = _hostedMcpInnerHtml(agentName);
    }
  });
}

function _hostedMcpSet(agentName, status) {
  _hostedMcpStatus[_hostedMcpKey(agentName)] = Object.assign(
    { at: Date.now() }, status || {});
  _hostedMcpRefreshRow(agentName);
  if (status && status.state === 'starting') {
    setTimeout(function() { hostedMcpRequestStatus(agentName, true); }, _HOSTED_MCP_POLL_MS);
  }
}

function hostedMcpRequestStatus(agentName, force) {
  if (!conversationId || !agentName) return;
  const current = _hostedMcpStatus[_hostedMcpKey(agentName)];
  if (!force && current && current.at && Date.now() - current.at < _HOSTED_MCP_REFRESH_MS) return;
  if (current) current.at = Date.now();
  action$('hosted_mcp_status', {
    conversation_id: conversationId, agent_name: agentName,
  }).subscribe({
    next: function(data) {
      if (data && data.error && !data.state) {
        _hostedMcpSet(agentName, { state: 'error', error: data.error });
        return;
      }
      _hostedMcpSet(agentName, data || {});
    },
    error: function() {},
  });
}

function hostedMcpStart(agentName) {
  _hostedMcpSet(agentName, { state: 'starting' });
  action$('hosted_mcp_start', {
    conversation_id: conversationId, agent_name: agentName,
  }).subscribe({
    next: function(data) {
      if (data && data.error) {
        _hostedMcpSet(agentName, { state: 'error', error: data.error });
        addMsg('error', data.error);
      }
    },
    error: function(error) {
      _hostedMcpSet(agentName, { state: 'error', error: String(error && error.message || error) });
    },
  });
}

function hostedMcpStop(agentName) {
  action$('hosted_mcp_stop', {
    conversation_id: conversationId, agent_name: agentName,
  }).subscribe({
    next: function(data) {
      if (data && data.error) {
        addMsg('error', data.error);
        return;
      }
      _hostedMcpSet(agentName, { state: 'stopped' });
    },
    error: function(error) { addMsg('error', String(error && error.message || error)); },
  });
}

/** The client's tmux: log in there once, then watch or steer it. */
function hostedMcpTerminal(agentName) {
  if (typeof cmdAgentTmux === 'function') return cmdAgentTmux(agentName);
  return false;
}
