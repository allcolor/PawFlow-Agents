"""Server relay CPU/memory limits: system parameters applied live."""

import json
import subprocess

import pytest

from core import FlowFile
from core import _relay_naming as rn
from core import server_relay_limits as limits


def _admin_flowfile():
    return FlowFile(content=b"{}", attributes={"http.auth.roles": "admin"})


def _call(action, body):
    from tasks.ai.actions.admin_settings import _handle_admin_settings

    ff = _admin_flowfile()
    result = _handle_admin_settings(None, action, body, None, "admin", ff)
    return (json.loads(result[0].get_content().decode("utf-8")),
            result[0].get_attribute("http.response.status") or "200")


class _Docker:
    """Records docker argv; `ps` lists the given container names."""

    def __init__(self, names, update_rc=0):
        self.names = names
        self.update_rc = update_rc
        self.calls = []

    def __call__(self, cmd, **_kwargs):
        self.calls.append(cmd)
        if "ps" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "\n".join(self.names) + "\n", "")
        if "update" in cmd:
            err = "" if self.update_rc == 0 else "Minimum memoryswap limit should be larger"
            return subprocess.CompletedProcess(cmd, self.update_rc, "", err)
        raise AssertionError(f"unexpected docker call {cmd}")

    def updates(self):
        return [c for c in self.calls if "update" in c]


@pytest.fixture
def no_env(monkeypatch, tmp_path):
    """No env override and a fresh params file (conftest's is per session)."""
    monkeypatch.setattr("core.paths.GLOBAL_PARAMS_FILE", tmp_path / "global_parameters.json")
    for key in limits.RELAY_LIMIT_KEYS:
        monkeypatch.delenv("PAWFLOW_" + key.upper(), raising=False)


def test_cfg_returns_a_string_for_a_saved_parameter(no_env):
    # docker run argv only takes str; the params file yields ConfigValue.
    from tasks.ai.actions.admin_settings import _set_global_param

    _set_global_param("server_relay_memory", "6g")
    value = rn._cfg("server_relay_memory")
    assert value == "6g" and type(value) is str
    cfg = rn._relay_kind_config("workspace")
    assert type(cfg["memory"]) is str and type(cfg["cpus"]) is str


def test_cfg_falls_back_to_default_for_an_empty_saved_value(no_env):
    from tasks.ai.actions.admin_settings import _set_global_param

    _set_global_param("server_relay_cpus", "")
    assert rn._cfg("server_relay_cpus") == "2"


@pytest.mark.parametrize("key,value,expected", [
    ("server_relay_memory", " 6G ", "6g"),
    ("server_relay_memory", "1.5g", "1.5g"),
    ("server_relay_minimal_memory", "512m", "512m"),
    ("server_relay_cpus", "4", "4"),
    ("server_relay_minimal_cpus", "0.5", "0.5"),
])
def test_normalize_accepts_docker_sizes(key, value, expected):
    assert limits.normalize_limit(key, value) == expected


@pytest.mark.parametrize("key,value", [
    ("server_relay_memory", ""),
    ("server_relay_memory", "6"),
    ("server_relay_memory", "6gb"),
    ("server_relay_memory", "32m"),
    ("server_relay_cpus", "many"),
    ("server_relay_cpus", "0"),
    ("server_relay_cpus", "100000"),
])
def test_normalize_rejects_bad_values(key, value):
    with pytest.raises(ValueError):
        limits.normalize_limit(key, value)


def test_dialog_shows_effective_values_and_env_lock(no_env, monkeypatch):
    monkeypatch.setenv("PAWFLOW_SERVER_RELAY_MINIMAL_CPUS", "3")
    payload, status = _call("system_params_get", {})

    assert status == "200"
    assert payload["values"]["server_relay_memory"] == "2g"
    assert payload["values"]["server_relay_minimal_cpus"] == "3"
    locked = {item["key"]: item.get("locked") for item in payload["manifest"]}
    assert "PAWFLOW_SERVER_RELAY_MINIMAL_CPUS" in locked["server_relay_minimal_cpus"]
    assert locked["server_relay_memory"] is None


def test_changed_limit_is_saved_and_applied_to_running_relays_of_its_kind(no_env, monkeypatch):
    docker = _Docker(["pawflow-relay-srv-MyWorkspace", "pawflow-relay-min-abc",
                      "pf-x-cci-1"])
    monkeypatch.setattr(limits.subprocess, "run", docker)

    payload, status = _call("system_param_set",
                            {"key": "server_relay_memory", "value": "6G"})

    assert status == "200"
    assert rn._cfg("server_relay_memory") == "6g"
    assert payload["applied"] == {"updated": {"pawflow-relay-srv-MyWorkspace": ""},
                                  "failed": {}}
    (update,) = docker.updates()
    assert update[update.index("update"):] == [
        "update", "--cpus", "2", "--memory", "6g",
        "--memory-swap", str(12 * 1024 ** 3), "pawflow-relay-srv-MyWorkspace"]


def test_unchanged_limit_does_not_touch_containers(no_env, monkeypatch):
    docker = _Docker(["pawflow-relay-srv-MyWorkspace"])
    monkeypatch.setattr(limits.subprocess, "run", docker)

    payload, status = _call("system_param_set",
                            {"key": "server_relay_cpus", "value": "2"})

    assert status == "200" and "applied" not in payload
    assert docker.calls == []


def test_failed_live_update_is_reported_and_value_kept(no_env, monkeypatch):
    docker = _Docker(["pawflow-relay-min-abc"], update_rc=1)
    monkeypatch.setattr(limits.subprocess, "run", docker)

    payload, _status = _call("system_param_set",
                             {"key": "server_relay_minimal_memory", "value": "1g"})

    assert rn._cfg("server_relay_minimal_memory") == "1g"
    assert "memoryswap" in payload["applied"]["failed"]["pawflow-relay-min-abc"]


def test_invalid_value_is_refused_and_not_saved(no_env, monkeypatch):
    monkeypatch.setattr(limits.subprocess, "run", _Docker([]))
    payload, status = _call("system_param_set",
                            {"key": "server_relay_memory", "value": "lots"})

    assert status == "400" and "Invalid memory size" in payload["error"]
    assert rn._cfg("server_relay_memory") == "2g"


def test_env_override_refuses_a_different_value(no_env, monkeypatch):
    # The forced value is compared before the host-CPU range check: it is what
    # the server uses, even on a host with fewer CPUs (CI runners have 4).
    monkeypatch.setattr(limits.os, "cpu_count", lambda: 4)
    monkeypatch.setenv("PAWFLOW_SERVER_RELAY_CPUS", "8")
    docker = _Docker(["pawflow-relay-srv-MyWorkspace"])
    monkeypatch.setattr(limits.subprocess, "run", docker)

    payload, status = _call("system_param_set",
                            {"key": "server_relay_cpus", "value": "4"})
    assert status == "400" and "PAWFLOW_SERVER_RELAY_CPUS" in payload["error"]

    payload, status = _call("system_param_set",
                            {"key": "server_relay_cpus", "value": "8"})
    assert status == "200" and docker.calls == []


def test_limits_saved_together_end_with_both_new_values_applied(no_env, monkeypatch):
    # The dialog saves every row in parallel: the last docker update must
    # carry both new values, and both must be saved.
    import threading

    monkeypatch.setattr(limits.os, 'cpu_count', lambda: 8)
    docker = _Docker(['pawflow-relay-srv-MyWorkspace'])
    monkeypatch.setattr(limits.subprocess, 'run', docker)
    rows = {'server_relay_cpus': '4', 'server_relay_memory': '6g',
            'server_relay_minimal_cpus': '1', 'server_relay_minimal_memory': '512m'}
    start = threading.Barrier(len(rows))
    statuses = []

    def save(key, value):
        start.wait()
        statuses.append(_call('system_param_set', {'key': key, 'value': value})[1])

    threads = [threading.Thread(target=save, args=item) for item in rows.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses == ['200'] * len(rows)
    saved = json.loads(limits_file().read_text(encoding='utf-8'))
    assert {k: saved[k] for k in rows} == rows
    last = docker.updates()[-1]
    assert last[last.index('update'):last.index('--memory-swap')] == [
        'update', '--cpus', '4', '--memory', '6g']


def limits_file():
    from core import paths
    return paths.GLOBAL_PARAMS_FILE
