"""Execution actions for the filesystem relay.

Split from fs_actions.py — shell and streaming exec.
"""

import os
import re
import subprocess  # nosec B404
from pathlib import Path
from typing import Any, Dict

from fs_common import (
    MAX_EXEC_OUTPUT,
    _docker_cmd,
    _resolve_shell,
    _translate_path,
    _to_host_path,
    detect_available_shells,
    prefer_as_oom_victim,
    run_cancellable as _run_cancellable,
    user_bin_path,
    windows_shell_cwd,
)
from pawflow_relay.proc_registry import (
    register_inflight_proc,
    unregister_inflight_proc,
)


def _is_powershell_shell(shell_name: str, executable: str = "") -> bool:
    name = (shell_name or "").lower()
    exe = str(executable or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in ("powershell", "pwsh", "ps") or exe in ("powershell.exe", "pwsh.exe")


def _powershell_command(executable: str, command: str):
    return [executable, "-NoProfile", "-NonInteractive", "-Command", command]


def _interpreter_argv(shell_name: str, executable: str, command: str):
    """Return an explicit argv for an interpreter shell, or None for the OS shell.

    subprocess's ``shell=True`` always adds the OS shell flag to ``executable``:
    on POSIX it runs ``[executable, "-c", command]``, which turns node into
    ``node -c`` (syntax check only); on Windows (Python >= 3.12, gh-101283) it
    runs the unquoted string ``executable /c "command"``, which no interpreter
    but cmd.exe understands and which splits ``C:\\Program Files\\Git\\bin\\bash.exe``
    at the space. Interpreters therefore get their own flag and ``shell=False``.
    """
    if not executable:
        return None
    name = (shell_name or "").lower()
    exe = str(executable).replace("\\", "/").rsplit("/", 1)[-1].lower()
    exe = exe.removesuffix(".exe")
    if _is_powershell_shell(shell_name, executable):
        return _powershell_command(executable, command) if os.name == "nt" else None
    if name in ("python", "python3", "py") or exe.startswith("python"):
        return [executable, "-c", command]
    if name in ("node", "js") or exe == "node":
        return [executable, "-e", command]
    if os.name == "nt" and name != "cmd" and exe != "cmd":
        return [executable, "-c", command]
    return None


def _scratch_command_paths(command: str, root_abs: str) -> str:
    command = re.sub(
        r"fs://scratchdir/(\S*)",
        lambda match: str(
            Path(root_abs) / (match.group(1) or ".")
        ).replace("\\", "/"),
        command,
    )
    return re.sub(
        r"(?<![A-Za-z0-9_.-])/scratch(?=/|\s|$)",
        root_abs.replace("\\", "/"),
        command,
    )


def action_exec(root_dir: str, path: str, req: Dict[str, Any], *,
                allow_exec: bool = False) -> Any:
    """Execute either a shell command or an explicit argument vector."""
    if not allow_exec:
        raise PermissionError("Shell execution disabled. Start relay with --allow-exec")
    command = req.get("command", "")
    argv = req.get("argv")
    timeout = req.get("timeout")  # None = no limit
    shell_name = req.get("shell", "")  # optional: powershell, bash, python, node, cmd
    if command and argv is not None:
        raise ValueError("Provide exactly one of 'command' or 'argv'")
    if argv is not None:
        if (not isinstance(argv, list) or not argv or len(argv) > 256
                or any(not isinstance(arg, str) or not arg or len(arg) > 8192
                       for arg in argv)):
            raise ValueError("'argv' must contain 1 to 256 non-empty strings")
        argv = list(argv)
    elif not command:
        raise ValueError("Missing 'command' or 'argv' parameter")
    # Resolve fs:// URLs in the command to real local paths
    root_abs = str(Path(root_dir).resolve())
    run_cwd = str(Path(path).resolve())
    is_scratchdir = isinstance(req.get("scratchdir"), dict)
    if argv is not None:
        def _resolve_argv_path(value: str) -> str:
            if value.startswith("fs://scratchdir/"):
                return str(Path(root_abs) / value[len("fs://scratchdir/"):])
            match = re.fullmatch(r"fs://[^/]+/(.*)", value)
            return str(Path(root_abs) / match.group(1)) if match else value
        argv = [_resolve_argv_path(value) for value in argv]
    elif is_scratchdir:
        command = _scratch_command_paths(command, root_abs)
    else:
        _fs_url_pattern = re.compile(r'fs://[^/\s]+/(\S+)')
        command = _fs_url_pattern.sub(
            lambda m: str(Path(root_abs) / m.group(1)).replace("\\", "/"), command)
    # Force UTF-8 output from child process (Windows defaults to cp850/cp1252)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PAWFLOW_FS_ROOT"] = root_abs
    env["PATH"] = user_bin_path(env)
    # Inject server-side secrets as environment variables
    _extra_env = req.get("env")
    if isinstance(_extra_env, dict):
        env.update(_extra_env)
    # Relay-level Docker container: exec commands inside the persistent container
    # _DOCKER_CONTAINERS: {root_dir: container_name} — supports multiple relays
    _relay_container = req.get("_docker_container")
    if not _relay_container:
        _containers = globals().get('_DOCKER_CONTAINERS', {})
        _relay_container = _containers.get(root_abs) or globals().get('_DOCKER_EXEC_CONTAINER')
    if _relay_container and not (shell_name and shell_name.startswith("docker-")):
        if is_scratchdir:
            raise RuntimeError(
                "scratchdir_unavailable: persistent execution container "
                "does not expose the scoped /scratch mount")
        # Determine shell/interpreter for the container
        if argv is not None:
            _container_shell = argv
        elif shell_name in ("python", "python3"):
            _container_shell = ["python3", "-c", command]
        elif shell_name == "node":
            _container_shell = ["node", "-e", command]
        else:
            _container_shell = ["bash", "-c", command]
        _docker_env_args = ["-e", "PYTHONIOENCODING=utf-8"]
        if isinstance(_extra_env, dict):
            for _ek, _ev in _extra_env.items():
                _docker_env_args.extend(["-e", f"{_ek}={_ev}"])
        relative_cwd = os.path.relpath(run_cwd, root_abs).replace(os.sep, "/")
        container_cwd = "/workspace"
        if relative_cwd != ".":
            container_cwd += "/" + relative_cwd
        docker_exec_cmd = _docker_cmd() + [
            "exec", "-w", container_cwd,
        ] + _docker_env_args + [
            _relay_container,
        ] + _container_shell
        result = _run_cancellable(
            req.get("request_id", ""),
            docker_exec_cmd,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        stdout = result.stdout or ""
        stderr = result.stderr or ""
        if len(stdout) > MAX_EXEC_OUTPUT:
            stdout = stdout[:MAX_EXEC_OUTPUT] + "\n... (truncated)"
        if len(stderr) > MAX_EXEC_OUTPUT:
            stderr = stderr[:MAX_EXEC_OUTPUT] + "\n... (truncated)"
        return {"stdout": stdout, "stderr": stderr, "returncode": result.returncode}

    # Docker-based execution: docker-python, docker-node, docker-bash
    if argv is not None and shell_name:
        raise ValueError("'shell' is not supported with 'argv'")
    if argv is not None:
        result = _run_cancellable(
            req.get("request_id", ""), argv,
            shell=False,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout, cwd=run_cwd, env=env,
        )
    elif shell_name and shell_name.startswith("docker-"):
        _lang = shell_name.split("-", 1)[1]
        _images = {
            "python": "python:3.12-slim",
            "node": "node:22-slim",
            "bash": "ubuntu:24.04",
        }
        _cmds = {
            "python": ["python3", "-c", command],
            "node": ["node", "-e", command],
            "bash": ["bash", "-c", command],
        }
        _image = _images.get(_lang)
        _exec_cmd = _cmds.get(_lang)
        if not _image or not _exec_cmd:
            raise ValueError(f"Unknown docker shell '{shell_name}'. "
                             f"Use docker-python, docker-node, or docker-bash.")
        mount_target = "/scratch" if is_scratchdir else "/workspace"
        relative_cwd = os.path.relpath(run_cwd, root_abs).replace(os.sep, "/")
        container_cwd = mount_target
        if relative_cwd != ".":
            container_cwd += "/" + relative_cwd
        docker_run_args = [
            "--rm",
            "--init",
            "-v", f"{_translate_path(_to_host_path(root_abs))}:{mount_target}",
            "-w", container_cwd,
            "-e", "PYTHONIOENCODING=utf-8",
            "--cpus", "2",
            "--memory", "1g",
            "--network", "none",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",  # nosec B108 - Docker tmpfs mount target inside ephemeral container.
            "--security-opt", "no-new-privileges",
            _image,
        ] + _exec_cmd
        result = _run_cancellable(
            req.get("request_id", ""),
            _docker_cmd() + ["run"] + docker_run_args,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    else:
        # Native execution
        executable = None
        if shell_name:
            executable = _resolve_shell(shell_name)
            if not executable:
                raise ValueError(f"Shell '{shell_name}' not found. "
                                 f"Available: {', '.join(detect_available_shells().keys())}")
        interpreter_argv = _interpreter_argv(shell_name, executable or "", command)
        if interpreter_argv is not None:
            result = _run_cancellable(
                req.get("request_id", ""),
                interpreter_argv,
                shell=False,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=timeout,
                cwd=run_cwd,
                env=env,
            )
        else:
            if not executable and os.name == "nt":
                # Default: cmd.exe with UTF-8 codepage
                command = f"chcp 65001 >nul 2>&1 & {command}"
            command, run_cwd = windows_shell_cwd(
                command, run_cwd, shell_name=shell_name, executable=executable or "")
            result = _run_cancellable(
                req.get("request_id", ""),
                command, shell=True,  # nosec B604 - relay exec tool intentionally runs shell commands.
                executable=executable,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=timeout,
                cwd=run_cwd,
                env=env,
            )
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    if len(stdout) > MAX_EXEC_OUTPUT:
        stdout = stdout[:MAX_EXEC_OUTPUT] + f"\n... (truncated, {len(result.stdout)} bytes total)"
    if len(stderr) > MAX_EXEC_OUTPUT:
        stderr = stderr[:MAX_EXEC_OUTPUT] + f"\n... (truncated, {len(result.stderr)} bytes total)"
    return {
        "stdout": stdout,
        "stderr": stderr,
        "returncode": result.returncode,
    }



def action_exec_stream(root_dir: str, path: str, req: Dict[str, Any], *,
                       allow_exec: bool = False,
                       on_output=None) -> Any:
    """Execute a shell command with streaming output.

    on_output(stream: str, data: str) is called for each line of output.
    stream is "stdout" or "stderr".
    Returns the same dict as action_exec (stdout, stderr, returncode).
    If on_output is None, behaves exactly like action_exec.
    """
    if not allow_exec:
        raise PermissionError("Shell execution disabled. Start relay with --allow-exec")
    command = req.get("command", "")
    timeout = req.get("timeout")  # None = no limit
    shell_name = req.get("shell", "")
    if not command:
        raise ValueError("Missing 'command' parameter")

    root_abs = str(Path(root_dir).resolve())
    run_cwd = str(Path(path).resolve())
    is_scratchdir = isinstance(req.get("scratchdir"), dict)
    if is_scratchdir:
        command = _scratch_command_paths(command, root_abs)
    else:
        _fs_url_pattern = re.compile(r'fs://[^/\s]+/(\S+)')
        command = _fs_url_pattern.sub(
            lambda m: str(Path(root_abs) / m.group(1)).replace("\\", "/"), command)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PAWFLOW_FS_ROOT"] = root_abs
    env["PATH"] = user_bin_path(env)
    # Inject server-side secrets as environment variables (same as action_exec)
    _extra_env = req.get("env")
    if isinstance(_extra_env, dict):
        env.update(_extra_env)

    # Build Popen args (same logic as action_exec for shell resolution)
    popen_kwargs = dict(
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )

    _relay_container = req.get("_docker_container")
    if not _relay_container:
        _containers = globals().get('_DOCKER_CONTAINERS', {})
        _relay_container = _containers.get(root_abs) or globals().get('_DOCKER_EXEC_CONTAINER')

    if _relay_container and not (shell_name and shell_name.startswith("docker-")):
        if is_scratchdir:
            raise RuntimeError(
                "scratchdir_unavailable: persistent execution container "
                "does not expose the scoped /scratch mount")
        if shell_name in ("python", "python3"):
            _container_shell = ["python3", "-c", command]
        elif shell_name == "node":
            _container_shell = ["node", "-e", command]
        else:
            _container_shell = ["bash", "-c", command]
        _docker_env_args = ["-e", "PYTHONIOENCODING=utf-8"]
        if isinstance(_extra_env, dict):
            for _ek, _ev in _extra_env.items():
                _docker_env_args.extend(["-e", f"{_ek}={_ev}"])
        cmd = _docker_cmd() + [
            "exec", "-w", "/workspace",
        ] + _docker_env_args + [
            _relay_container,
        ] + _container_shell
        popen_kwargs["shell"] = False
    elif shell_name and shell_name.startswith("docker-"):
        # Docker-based shells — not streamable (run, not exec), fallback to action_exec
        return action_exec(root_dir, path, req, allow_exec=allow_exec)
    else:
        executable = None
        if shell_name:
            executable = _resolve_shell(shell_name)
            if not executable:
                raise ValueError(f"Shell '{shell_name}' not found.")
        interpreter_argv = _interpreter_argv(shell_name, executable or "", command)
        if interpreter_argv is not None:
            cmd = interpreter_argv
            popen_kwargs["shell"] = False
        else:
            command, run_cwd = windows_shell_cwd(
                command, run_cwd, shell_name=shell_name, executable=executable or "")
            if not executable and os.name == "nt":
                command = f"chcp 65001 >nul 2>&1 & {command}"
            cmd = command
            popen_kwargs["shell"] = True
            if executable:
                popen_kwargs["executable"] = executable
        popen_kwargs["cwd"] = run_cwd
        popen_kwargs["env"] = env

    proc = subprocess.Popen(cmd if not popen_kwargs.get("shell") else cmd, **popen_kwargs)  # nosec B603
    prefer_as_oom_victim(proc)
    _request_id = req.get("request_id", "")
    register_inflight_proc(_request_id, proc)

    stdout_lines = []
    stderr_lines = []
    total_stdout = 0
    total_stderr = 0
    truncated_out = False
    truncated_err = False

    try:
        import selectors
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

        import time as _time
        # timeout=None → no deadline, run forever (project rule: no arbitrary timeouts).
        deadline = _time.monotonic() + timeout if timeout is not None else None
        open_streams = 2

        while open_streams > 0:
            if deadline is not None:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise TimeoutError(f"Command timed out after {timeout}s")
                events = sel.select(timeout=min(remaining, 1.0))
            else:
                events = sel.select(timeout=1.0)
            for key, _ in events:
                stream_name = key.data
                line = key.fileobj.readline()
                if not line:
                    sel.unregister(key.fileobj)
                    open_streams -= 1
                    continue
                if stream_name == "stdout":
                    total_stdout += len(line)
                    if total_stdout <= MAX_EXEC_OUTPUT:
                        stdout_lines.append(line)
                        if on_output:
                            on_output("stdout", line)
                    elif not truncated_out:
                        truncated_out = True
                        if on_output:
                            on_output("stdout", f"\n... (truncating, >{MAX_EXEC_OUTPUT} bytes)\n")
                else:
                    total_stderr += len(line)
                    if total_stderr <= MAX_EXEC_OUTPUT:
                        stderr_lines.append(line)
                        if on_output:
                            on_output("stderr", line)
                    elif not truncated_err:
                        truncated_err = True
                        if on_output:
                            on_output("stderr", f"\n... (truncating, >{MAX_EXEC_OUTPUT} bytes)\n")

        sel.close()
        proc.wait()
    finally:
        unregister_inflight_proc(_request_id)

    stdout = "".join(stdout_lines)
    stderr = "".join(stderr_lines)
    if truncated_out:
        stdout += f"\n... (truncated, {total_stdout} bytes total)"
    if truncated_err:
        stderr += f"\n... (truncated, {total_stderr} bytes total)"
    return {"stdout": stdout, "stderr": stderr, "returncode": proc.returncode}
