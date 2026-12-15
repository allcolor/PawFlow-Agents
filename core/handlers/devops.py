"""Auto-extracted from core/tool_registry.py — see core/handlers/__init__.py"""

import logging
import os
import shlex
from typing import Dict, Any

from core.handlers._fs_base import BaseFsHandler
from core.tool_handler import ToolHandler

logger = logging.getLogger(__name__)


def _detect_related_tests(modified_file: str) -> list:
    """Given a modified file path, return likely related test file paths."""
    from pathlib import Path as _Path
    p = _Path(modified_file)
    if p.name.startswith("test_"):
        return []  # Already a test file
    stem = p.stem
    candidates = [
        f"test_{stem}.py",
        f"tests/test_{stem}.py",
        f"test/{stem}_test.py",
        f"{p.parent}/test_{stem}.py",
    ]
    return candidates





class RunTestsHandler(BaseFsHandler):
    """Run pytest on specified test files via filesystem service exec."""

    _user_id: str = ""
    _conversation_id: str = ""

    @property
    def name(self) -> str:
        return "run_tests"

    @property
    def description(self) -> str:
        return (
            "Run pytest on test files. Returns pass/fail summary with first failure details. "
            "Parameters: test_files (list), test_pattern (string, e.g. 'test_foo'), "
            "maxfail (int, default 1 — stop after N failures; pass 0 to run the whole "
            "selection and get EVERY failure in one call, which is what you want when "
            "characterizing a batch of known-red tests), "
            "timeout (int, optional — no timeout by default), max_output (int, optional)."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "test_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of test file paths to run",
                },
                "test_pattern": {
                    "type": "string",
                    "description": "Pattern to match test functions (e.g. 'test_foo')",
                },
                "maxfail": {
                    "type": "integer",
                    "description": "Stop after this many failures (default: 1, i.e. fail fast). Pass 0 for no limit: the whole selection runs and every failure is reported, so a batch of red tests takes one call instead of one call per test.",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Timeout in seconds. If omitted, no timeout is enforced (tests run to completion).",
                },
                "max_output": {
                    "type": "integer",
                    "description": "Max output characters (default: 3000, max: 150000).",
                },
                "path": {
                    "type": "string",
                    "description": "Working directory, including fs://scratchdir/<subdir>.",
                },
                "service": {
                    "type": "string",
                    "description": "Filesystem service name (optional)",
                },
                "relay": {
                    "type": "string",
                    "description": "Alias for service; filesystem relay/service id to use.",
                },
                "filesystem": {
                    "type": "string",
                    "description": "Alias for service; filesystem relay/service id to use.",
                },
                "source": {
                    "type": "string",
                    "description": "Alias for service; filesystem relay/service id to use.",
                },
            },
            "required": ["test_files"],
        }

    def set_user_id(self, user_id: str):
        self._user_id = user_id

    def set_conversation_id(self, conversation_id: str):
        self._conversation_id = conversation_id

    def _rtk_enabled(self, arguments: Dict[str, Any]) -> bool:
        """Return whether run_tests should use RTK output."""
        from core.handlers._fs_base import _truthy

        secret_env = arguments.get("_secret_env") or {}
        if "PAWFLOW_USE_RTK" in secret_env:
            return _truthy(secret_env.get("PAWFLOW_USE_RTK"))
        if "PAWFLOW_USE_RTK" in os.environ:
            return _truthy(os.environ.get("PAWFLOW_USE_RTK"))
        try:
            from core.expression import resolve_expression
            raw = resolve_expression(
                "$" + "{" + "PAWFLOW_USE_RTK:default(\"\")" + "}",
                owner=self._user_id,
                conversation_id=self._conversation_id,
            )
        except Exception:
            raw = ""
        return _truthy(raw)

    def _maybe_rewrite_with_rtk(self, svc, cmd: str,
                                arguments: Dict[str, Any], timeout) -> str:
        """Best-effort RTK rewrite for pytest commands."""
        if not self._rtk_enabled(arguments):
            return cmd
        try:
            rewrite_cmd = "rtk rewrite " + shlex.quote(cmd)
            if "timeout" in arguments:
                result = svc.exec(".", rewrite_cmd, timeout)
            else:
                result = svc.exec(".", rewrite_cmd)
        except Exception as exc:
            logger.debug("[run_tests] RTK rewrite failed; using raw command: %s", exc)
            return cmd
        if result.get("returncode", 0) != 0:
            logger.debug(
                "[run_tests] RTK rewrite unsupported rc=%s; using raw command",
                result.get("returncode"),
            )
            return cmd
        lines = [
            line.strip()
            for line in str(result.get("stdout", "")).splitlines()
            if line.strip() and not line.strip().startswith("[rtk]")
        ]
        return lines[-1] if lines else cmd


    def execute(self, arguments: Dict[str, Any]) -> str:
        from core.handlers._arg_normalize import normalize_string_list
        test_files = normalize_string_list(arguments.get("test_files"))
        test_pattern = arguments.get("test_pattern", "")
        raw_maxfail = arguments.get("maxfail", 1)
        if raw_maxfail is None:
            raw_maxfail = 1
        try:
            maxfail = int(raw_maxfail)
        except (TypeError, ValueError):
            return (f"Error: 'maxfail' must be an integer, got {raw_maxfail!r}. "
                    "Use 0 to report every failure.")
        if maxfail < 0:
            return "Error: 'maxfail' must be >= 0 (0 means no limit)."
        timeout = arguments.get("timeout")
        if timeout is not None:
            try:
                timeout = max(1, int(timeout))
            except (TypeError, ValueError):
                timeout = None
        service_name = (arguments.get("relay", "") or arguments.get("source", "")
                        or arguments.get("filesystem", "")
                        or arguments.get("service", ""))
        work_path = str(arguments.get("path") or ".")
        path_service, work_path = self._parse_fs_url(work_path)
        if path_service:
            service_name = path_service
        try:
            max_output = int(arguments.get("max_output", 3000) or 3000)
        except (TypeError, ValueError):
            max_output = 3000
        max_output = max(1, min(max_output, 150000))

        if not test_files:
            return "Error: no test files specified"

        svc, workdir = self._resolve(service_name)
        if not svc or workdir:
            return "Error: no filesystem service available to run tests"

        # Build pytest command
        files_str = " ".join(f'"{f}"' for f in test_files)
        maxfail_flag = f" --maxfail={maxfail}" if maxfail else ""
        cmd = f"python -m pytest {files_str}{maxfail_flag} -q --tb=short --no-header"
        if test_pattern:
            cmd += f" -k \"{test_pattern}\""

        cmd = self._maybe_rewrite_with_rtk(svc, cmd, arguments, timeout)

        try:
            exec_args = [work_path, cmd]
            if "timeout" in arguments:
                exec_args.append(timeout)
            exec_kwargs = {}
            if self._resolve_local(arguments):
                exec_kwargs["local"] = True
            result = svc.exec(*exec_args, **exec_kwargs)
            stdout = result.get("stdout", "")
            stderr = result.get("stderr", "")
            rc = result.get("returncode", -1)
            output = stdout
            if stderr:
                output += "\n" + stderr
            if len(output) > max_output:
                output = output[:max_output] + "\n... (truncated)"
            status = "PASSED" if rc == 0 else "FAILED"
            return f"Tests {status} (exit code {rc}):\n{output}"
        except Exception as e:
            return f"Error running tests: {e}"


class ReadParentContextHandler(ToolHandler):
    """Read messages from the parent conversation (for sub-agents)."""

    _parent_conversation_id: str = ""
    _user_id: str = ""

    @property
    def name(self) -> str:
        return "read_parent_context"

    @property
    def description(self) -> str:
        return (
            "Read recent messages from the parent conversation that spawned "
            "this agent. Use when you need more context about the overall "
            "discussion."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "last_n": {
                    "type": "integer",
                    "description": "Number of recent messages to read (default 20)",
                },
            },
        }

    def set_parent_conversation_id(self, cid: str):
        self._parent_conversation_id = cid

    def set_conversation_id(self, cid: str):
        # Auto-detect parent from sub-conv ID (parent::task::tid)
        if "::task" in cid:
            self._parent_conversation_id = cid.split("::task")[0]

    def set_user_id(self, uid: str):
        self._user_id = uid

    def execute(self, arguments: Dict[str, Any]) -> str:
        if not self._parent_conversation_id:
            return ("No parent conversation available (this agent was not "
                    "spawned from a conversation).")

        try:
            last_n = max(1, min(int(arguments.get("last_n", 20) or 20), 200))
        except (TypeError, ValueError):
            return "Error: last_n must be an integer"
        try:
            from core.conversation_store import ConversationStore
            store = ConversationStore.instance()
            # Bounded tail: a few extra rows absorb filtered system rows.
            page = store.load_page(self._parent_conversation_id,
                                   limit=last_n + 20,
                                   user_id=self._user_id) or {}
            raw = page.get("messages") or []
            non_system = [m for m in raw if m.get("role") != "system"]
            recent = non_system[-last_n:]
            lines = []
            for m in recent:
                role = m.get("role", "?")
                content = m.get("content", "")[:300]
                lines.append(f"[{role}] {content}")
            return "\n\n".join(lines) if lines else (
                "(no messages in parent conversation)")
        except Exception as e:
            return f"Error reading parent context: {e}"


class SecurityScanHandler(BaseFsHandler):
    """Run security scans on code via bandit or semgrep."""

    _user_id: str = ""
    _conversation_id: str = ""

    def set_conversation_id(self, conversation_id: str):
        self._conversation_id = conversation_id or ""

    @property
    def name(self) -> str:
        return "security_scan"

    @property
    def description(self) -> str:
        return (
            "Run a security scan on Python code files. "
            "Uses bandit (Python-specific) or semgrep (multi-language) via the filesystem exec. "
            "Returns findings with severity, file, line, and description."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File or directory to scan"},
                "tool": {"type": "string", "description": "'bandit' (default) or 'semgrep'"},
                "service": {"type": "string", "description": "Filesystem service"},
                "relay": {"type": "string", "description": "Alias for service"},
                "source": {"type": "string", "description": "Alias for service"},
                "filesystem": {"type": "string", "description": "Alias for service"},
            },
            "required": ["path"],
        }

    def set_user_id(self, uid: str):
        self._user_id = uid

    def execute(self, arguments: Dict[str, Any]) -> str:
        path = arguments.get("path", ".")
        tool = arguments.get("tool", "bandit")
        service_name = (
            arguments.get("relay", "") or arguments.get("source", "")
            or arguments.get("filesystem", "") or arguments.get("service", "")
        )
        path_service, path = self._parse_fs_url(path)
        if path_service:
            service_name = path_service

        svc, workdir = self._resolve(service_name)
        if not svc or workdir:
            return "Error: no filesystem service available"

        try:
            local = self._resolve_local(arguments)
            quoted_path = shlex.quote(path)
            if tool == "semgrep":
                result = svc.exec(
                    ".", f"semgrep scan --json {quoted_path}",
                    timeout=120, local=local)
            else:
                result = svc.exec(
                    ".", f"python -m bandit -r -f json {quoted_path}",
                    timeout=60, local=local)
            stdout = result.get("stdout", "")
            stderr = result.get("stderr", "")
            rc = result.get("returncode", -1)
            if not stdout and stderr:
                return f"Scan error: {stderr[:500]}"
            # Parse JSON output for summary
            try:
                import json
                data = json.loads(stdout)
                if tool == "bandit":
                    results = data.get("results", [])
                    if not results:
                        return "No security issues found."
                    lines = [f"Found {len(results)} issue(s):"]
                    for r in results[:20]:
                        sev = r.get("issue_severity", "?")
                        fname = r.get("filename", "?")
                        line = r.get("line_number", "?")
                        text = r.get("issue_text", "?")
                        lines.append(f"  [{sev}] {fname}:{line} — {text}")
                    return "\n".join(lines)
                return stdout[:2000]
            except Exception:
                return stdout[:2000] if stdout else f"Exit {rc}: {stderr[:500]}"
        except Exception as e:
            return f"Error running {tool}: {e}"
