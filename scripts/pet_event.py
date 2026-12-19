#!/usr/bin/env python3
"""
Hook entry for pet4agents.

Usage:
    pet_event.py <EventName>          # called by Claude Code / Codex hooks
    pet_event.py daemon-stop          # quit the daemon
    pet_event.py set-pet <pet-id>     # switch the active pet
    pet_event.py hide [seconds]       # hide the pet (for N seconds, or until show)
    pet_event.py show                 # show a hidden pet again
    pet_event.py verify               # check config.json (exit 1 on problems)
    pet_event.py daemon-spawn         # internal: start daemon (called via fork)
    pet_event.py daemon-spawn-event   # internal: background startup + event

Reads hook JSON from stdin, sends a one-line JSON message to the daemon over a
Unix socket. If the daemon socket doesn't exist and the event is SessionStart,
spawns a detached worker to start the daemon and replay that event. All errors
are swallowed (logged to event.log) so hooks never block the coding agent.
"""
from __future__ import annotations

import base64
import fcntl
import importlib.metadata
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import NamedTuple

# Make `import config` work regardless of cwd
sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402


def _log(line: str) -> None:
    try:
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with config.LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
        max_size = config.load_user_config().get("max_log_size", 5 * 1024 * 1024)
        config.truncate_log_if_needed(config.LOG_PATH, max_size)
    except Exception:
        pass


def _log_install(line: str) -> None:
    try:
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with config.INSTALL_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
        max_size = config.load_user_config().get("max_log_size", 5 * 1024 * 1024)
        config.truncate_log_if_needed(config.INSTALL_LOG_PATH, max_size)
    except Exception:
        pass


def in_pet_venv() -> bool:
    """True if we're already running under our managed venv."""
    try:
        return Path(sys.executable).resolve() == config.VENV_PY.resolve()
    except Exception:
        return False


def expected_runtime_state() -> dict:
    state = {
        "plugin_version": config.PLUGIN_VERSION,
        "dependencies": list(config.PINNED_PYTHON_DEPENDENCIES),
    }
    if config.UV_LOCKFILE_PATH.exists():
        try:
            state["uv_lock_sha256"] = _sha256_file(config.UV_LOCKFILE_PATH)
        except Exception:
            pass
    return state


def load_runtime_state() -> dict:
    try:
        if config.VENV_STATE_PATH.exists():
            data = json.loads(config.VENV_STATE_PATH.read_text("utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def write_runtime_state() -> None:
    try:
        config.VENV_STATE_PATH.write_text(
            json.dumps(expected_runtime_state(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except Exception as e:
        _log_install(f"failed to write runtime state: {e}")


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _installed_distribution_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return ""
    except Exception:
        return ""


def venv_matches_expected_runtime() -> bool:
    state = load_runtime_state()
    if state != expected_runtime_state():
        return False

    for spec in config.PINNED_PYTHON_DEPENDENCIES:
        if "==" not in spec:
            return False
        name, version = spec.split("==", 1)
        if _installed_distribution_version(name.strip()) != version.strip():
            return False
    return True


def _best_effort_stop_existing_daemon() -> None:
    try:
        if send_to_daemon({"kind": "quit"}, timeout=0.5):
            time.sleep(0.2)
    except Exception:
        pass


def _reset_managed_venv() -> None:
    _best_effort_stop_existing_daemon()
    try:
        if config.VENV_DIR.exists():
            shutil.rmtree(config.VENV_DIR)
    except Exception as e:
        _log_install(f"failed to remove old venv: {e}")


def venv_has_pyside6() -> bool:
    """Check whether PySide6 is importable in the managed venv."""
    if not config.VENV_PY.exists():
        return False
    try:
        r = subprocess.run(
            [
                str(config.VENV_PY),
                "-c",
                (
                    "import sys; "
                    "sys.path.insert(0, %r); "
                    "import pet_event; "
                    "raise SystemExit(0 if pet_event.venv_matches_expected_runtime() else 1)"
                )
                % str(Path(__file__).resolve().parent),
            ],
            capture_output=True,
            timeout=10,
        )
        return r.returncode == 0
    except Exception:
        return False


def _create_venv_with_uv(uv: str) -> bool:
    """Create the managed venv using uv. Returns True on success.

    `--seed` ensures pip/setuptools/wheel are present, so the stdlib pip
    fallback still works if the uv install step later fails.
    """
    _log_install(f"creating venv at {config.VENV_DIR} (via uv)")
    try:
        r = subprocess.run(
            [uv, "venv", "--seed", str(config.VENV_DIR)],
            capture_output=True,
            timeout=120,
        )
        if r.returncode == 0:
            return True
        _log_install("uv venv failed: " + r.stderr.decode("utf-8", "replace"))
    except Exception as e:
        _log_install(f"uv venv exception: {e}")
    return False


def _create_venv_with_stdlib() -> bool:
    """Create the managed venv using the stdlib venv module."""
    _log_install(f"creating venv at {config.VENV_DIR} (via stdlib venv)")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "venv", str(config.VENV_DIR)],
            capture_output=True,
            timeout=120,
        )
        if r.returncode != 0:
            _log_install("venv create failed: " + r.stderr.decode("utf-8", "replace"))
            return False
        return True
    except Exception as e:
        _log_install(f"venv create exception: {e}")
        return False


def _install_pyside6_with_uv(uv: str) -> bool:
    """Install PySide6 into the managed venv via uv. Returns True on success."""
    if not config.UV_LOCKFILE_PATH.exists():
        _log_install(f"uv lockfile missing: {config.UV_LOCKFILE_PATH}")
        return False
    _log_install(
        "installing pinned deps via uv with hashes from "
        + str(config.UV_LOCKFILE_PATH)
    )
    try:
        r = subprocess.run(
            [
                uv, "pip", "install",
                "--python", str(config.VENV_PY),
                "--quiet",
                "--require-hashes",
                "-r", str(config.UV_LOCKFILE_PATH),
            ],
            capture_output=True,
            timeout=600,
        )
        if r.returncode == 0:
            _log_install("pinned deps installed successfully (via uv)")
            return True
        _log_install("uv pip install failed: " + r.stderr.decode("utf-8", "replace"))
    except Exception as e:
        _log_install(f"uv pip install exception: {e}")
    return False


def _install_pyside6_with_pip() -> bool:
    """Install PySide6 into the managed venv via the venv's own pip."""
    if not config.UV_LOCKFILE_PATH.exists():
        _log_install(f"pip lockfile missing: {config.UV_LOCKFILE_PATH}")
        return False
    _log_install(
        "installing pinned deps via pip with hashes from "
        + str(config.UV_LOCKFILE_PATH)
    )
    try:
        r = subprocess.run(
            [
                str(config.VENV_PY),
                "-m", "pip", "install",
                "--quiet", "--disable-pip-version-check",
                "--require-hashes",
                "-r", str(config.UV_LOCKFILE_PATH),
            ],
            capture_output=True,
            timeout=600,
        )
        if r.returncode != 0:
            _log_install("pip install failed: " + r.stderr.decode("utf-8", "replace"))
            return False
        _log_install("pinned deps installed successfully")
        return True
    except Exception as e:
        _log_install(f"pip install exception: {e}")
        return False


def install_venv() -> bool:
    """Create the venv and install pinned deps. Returns True on success.

    Prefers `uv` when available (it's much faster) and falls back to the
    stdlib `venv` module + `pip` otherwise. The fallback is independent
    per step: if `uv venv` fails we retry creation with stdlib; if the uv
    install step fails we retry the install with the venv's own pip.
    """
    config.ensure_dirs()
    uv = shutil.which("uv")

    if not config.VENV_PY.exists():
        created = bool(uv) and _create_venv_with_uv(uv)
        if not created and not _create_venv_with_stdlib():
            return False

    if uv and _install_pyside6_with_uv(uv):
        write_runtime_state()
        return True
    ok = _install_pyside6_with_pip()
    if ok:
        write_runtime_state()
    return ok


def ensure_venv_and_reexec() -> None:
    """If not already in the managed venv, ensure it exists and re-exec under it."""
    if in_pet_venv():
        return
    if not venv_has_pyside6():
        if config.VENV_DIR.exists():
            _log_install(
                "managed venv missing expected pinned runtime; recreating it"
            )
            _reset_managed_venv()
        if not install_venv():
            _log("venv install failed; bailing out")
            sys.exit(0)
    # Re-exec under the venv python so PySide6 is available.
    os.execv(str(config.VENV_PY), [str(config.VENV_PY), os.path.abspath(__file__), *sys.argv[1:]])


def send_to_daemon(payload: dict, timeout: float = 1.0) -> bool:
    """Send one JSON line to the daemon. Returns True on success."""
    paths = (config.SOCKET_PATH, config.LEGACY_SOCKET_PATH)
    for path in paths:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(path))
                s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            return True
        except (FileNotFoundError, ConnectionRefusedError, socket.timeout, OSError):
            continue
    return False


# ------------------------- Agent PID discovery -------------------------
#
# When a session ends cleanly, Claude Code and Codex fire the SessionEnd hook,
# which tells the daemon to drain the session. Either agent may still crash / be
# SIGKILL'd / have its terminal closed. To recover, we ship the agent PID along
# with each event so the daemon can poll liveness and treat a dead PID as an
# implicit SessionEnd.
#
# `os.getppid()` alone isn't always the agent — hooks may run via a
# shell wrapper that exits as soon as the hook returns, which would make the
# daemon think the session died immediately. So we walk up the /proc tree
# until we find an ancestor whose comm/argv[0] looks like the agent: first the
# user's `process_rules` (config.json, tried in order), then the built-in
# Claude / Codex names. A custom match reports the rule instead of an agent
# type, since the rule decides the pet.
# If no reliable ancestor is found, return parent_pid=0 so the daemon will not
# use a short-lived shell wrapper for liveness. Agent type can still be inferred
# from an explicit hook command marker or hook-specific environment variables.
#
# Codex may also run sessions inside a shared `codex app-server` that listens on
# a socket (the auto-started daemon is `codex app-server --listen unix://`). The
# TUI is only a client of that server and is not in the hook's ancestry, while
# the server outlives every TUI attached to it. Its PID says nothing about
# whether the session is still in use, so we report parent_pid=0 and rely on
# SessionEnd, which Codex fires when the server unloads the idle thread. A
# stdio app-server is owned by the single client that spawned it (IDE, desktop
# app), so its PID remains a valid liveness signal.

AGENT_PROCESS_NAMES = {"claude", "codex", "antigravity"}
_BUILTIN_PROCESS_ALIASES = {
    "agy": "antigravity",
    "antigravity-ide": "antigravity",
}


def _read_argv(pid: int) -> list[str]:
    try:
        return [
            part.decode("utf-8", "replace")
            for part in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
            if part
        ]
    except OSError:
        return []


def _process_names(pid: int) -> list[str]:
    """Names a process answers to: its `comm` (kernel-truncated executable
    basename) and argv[0]'s basename. Matching these rather than the whole
    cmdline keeps us from matching shell wrappers whose cmdline merely
    references paths under `~/.claude/` or `~/.codex/`."""
    names: list[str] = []
    try:
        comm = Path(f"/proc/{pid}/comm").read_text("utf-8").strip()
        if comm:
            names.append(comm)
    except OSError:
        pass
    argv = _read_argv(pid)
    if argv:
        names.append(Path(argv[0]).name)
    return names


def _builtin_agent_name(names: list[str]) -> str:
    """Return "claude"|"codex"|"antigravity" if one of `names` is a supported agent binary."""
    for name in names:
        # Strip a trailing .exe defensively for unusual wrapper builds.
        name = name.lower().removesuffix(".exe")
        name = _BUILTIN_PROCESS_ALIASES.get(name, name)
        if name in AGENT_PROCESS_NAMES:
            return name
    return ""


def _agent_name(pid: int) -> str:
    """Return the agent name ("claude"|"codex") if pid is a supported agent binary, else ""."""
    return _builtin_agent_name(_process_names(pid))


STDIO_LISTEN_URLS = {"stdio", "stdio://"}


def _is_shared_app_server(pid: int) -> bool:
    """True if pid is a `codex app-server` serving clients over a socket.

    Codex's app-server defaults to stdio; any other `--listen` URL (the
    daemon's `unix://`, `ws://...`) means clients connect and disconnect
    independently of the server process.
    """
    argv = _read_argv(pid)
    if len(argv) < 2 or argv[1] != "app-server":
        return False
    args = argv[2:]
    for i, arg in enumerate(args):
        if arg == "--stdio":
            return False
        if arg == "--listen" and i + 1 < len(args):
            return args[i + 1] not in STDIO_LISTEN_URLS
        if arg.startswith("--listen="):
            return arg.split("=", 1)[1] not in STDIO_LISTEN_URLS
    return False


def _is_agent_pid(pid: int) -> bool:
    return bool(_agent_name(pid))


def _read_ppid(pid: int) -> int:
    """Read PPid from /proc/<pid>/status. Returns 0 on error."""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def _infer_agent_type_from_env() -> str:
    """Infer the hook source without claiming a reliable liveness PID."""
    explicit = os.environ.get("PET4AGENTS_AGENT", "").strip().lower()
    if explicit in AGENT_PROCESS_NAMES:
        return explicit
    # Codex intentionally injects CLAUDE_PLUGIN_ROOT for compatibility with
    # Claude plugins, so PLUGIN_ROOT must win when both are present.
    if os.environ.get("PLUGIN_ROOT"):
        return "codex"
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        return "claude"
    return ""


class AgentInfo(NamedTuple):
    """Who fired a hook. `pid` is the process to poll for liveness (0 = none
    reliable). A custom `process_rules` match sets `rule` (that rule's
    `process` regex) and leaves `agent_type` empty; built-in detection sets
    `agent_type` ("claude"|"codex") and leaves `rule` empty. `enabled` is
    false when the matching rule excludes this session from the pet."""

    pid: int
    agent_type: str
    rule: str = ""
    enabled: bool = True


def _ancestor_pids() -> list[int]:
    """Process ancestors of this hook, nearest first."""
    chain: list[int] = []
    pid = os.getppid()
    # Cap iterations to defend against hostile /proc edits — process trees
    # in practice are well under 64 deep.
    for _ in range(64):
        if pid <= 1 or pid in chain:
            break
        chain.append(pid)
        pid = _read_ppid(pid)
    return chain


def find_agent_info() -> AgentInfo:
    """Walk up the process tree to find the agent process.

    Custom `process_rules` win over built-in detection: rules are tried in
    config order, each against the ancestors nearest first. Without a custom
    match the nearest Claude Code or Codex ancestor is used.
    Returns pid=0 with the type inferred from the environment if no reliable
    liveness PID is found, and pid=0 for a shared Codex app-server."""
    fallback = AgentInfo(0, _infer_agent_type_from_env())
    try:
        if not Path("/proc").exists():
            return fallback
        ancestors = _ancestor_pids()
        names = {pid: _process_names(pid) for pid in ancestors}
        for rule in config.load_process_rules():
            for pid in ancestors:
                if rule.matches(names[pid]):
                    return AgentInfo(pid, "", rule.process, rule.enabled)
        for pid in ancestors:
            name = _builtin_agent_name(names[pid])
            if name:
                if name == "codex" and _is_shared_app_server(pid):
                    return AgentInfo(0, name)
                return AgentInfo(pid, name)
    except Exception:
        pass
    return fallback


def find_agent_pid() -> int:
    return find_agent_info()[0]


def spawn_daemon() -> None:
    """Detached spawn of pet_daemon.py under the managed venv."""
    daemon_script = Path(__file__).resolve().parent / "pet_daemon.py"
    if not daemon_script.exists():
        _log(f"daemon script not found: {daemon_script}")
        return
    try:
        config.ensure_dirs()
        log_f = config.LOG_PATH.open("a", encoding="utf-8")
        env = os.environ.copy()
        if env.get("CLAUDE_PET_QPA_PLATFORM"):
            env["QT_QPA_PLATFORM"] = env["CLAUDE_PET_QPA_PLATFORM"]
        elif env.get("DISPLAY"):
            # Prefer XWayland (xcb) when an X server is reachable. The daemon
            # relies on X11 no-focus / bypass-window-manager hints so clicks
            # and client-side drags can still be handled without stealing
            # focus from the terminal. Users who explicitly want native
            # Wayland can set CLAUDE_PET_QPA_PLATFORM=wayland.
            env["QT_QPA_PLATFORM"] = "xcb"
        subprocess.Popen(
            [str(config.VENV_PY), str(daemon_script)],
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        _log("spawned daemon")
    except Exception as e:
        _log(f"spawn_daemon failed: {e}\n{traceback.format_exc()}")


def spawn_daemon_event_worker(payload: dict) -> None:
    """Start a detached worker that can take its time installing deps.

    Codex still kills a SessionStart hook, async or not, when its timeout
    fires. The foreground hook must not spend minutes creating the venv or
    downloading PySide6. The worker re-enters this script, performs the
    heavy setup, starts the daemon, then delivers the original SessionStart.
    """
    try:
        config.ensure_dirs()
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload).encode("utf-8")
        ).decode("ascii")
        log_f = config.LOG_PATH.open("a", encoding="utf-8")
        subprocess.Popen(
            [
                sys.executable,
                os.path.abspath(__file__),
                "daemon-spawn-event",
                encoded,
            ],
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
            close_fds=True,
            env=os.environ.copy(),
        )
        _log("spawned daemon event worker")
    except Exception as e:
        _log(f"spawn_daemon_event_worker failed: {e}\n{traceback.format_exc()}")


def cmd_daemon_spawn_event(encoded_payload: str) -> None:
    """Internal detached worker: ensure daemon exists, then send one event."""
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload.encode("ascii")).decode("utf-8")
        )
    except Exception as e:
        _log(f"daemon-spawn-event payload decode failed: {e}")
        return

    ensure_venv_and_reexec()
    spawn_daemon()
    for _ in range(120):
        time.sleep(0.1)
        if send_to_daemon(payload):
            return
    _log("daemon did not come up in time after background spawn")


def _is_antigravity_hook() -> bool:
    return os.environ.get("PET4AGENTS_AGENT", "").strip().lower() == "antigravity"


def _antigravity_hook_response(event_name: str) -> dict:
    """Return the synchronous JSON response required by Antigravity hooks."""
    if event_name == "PreToolUse":
        return {"decision": "allow"}
    return {}


def _emit_antigravity_hook_response(event_name: str) -> None:
    if _is_antigravity_hook():
        print(json.dumps(_antigravity_hook_response(event_name)), flush=True)


def _normalize_antigravity_event(event_name: str, hook_data: dict) -> str:
    """Map Antigravity error fields onto existing failure events."""
    if event_name == "PostToolUse" and hook_data.get("error"):
        return "PostToolUseFailure"
    if event_name == "Stop" and (
        hook_data.get("terminationReason") == "error" or hook_data.get("error")
    ):
        return "StopFailure"
    return event_name


def _read_process_starttime(pid: int) -> str:
    """Read field 22 (starttime) from /proc/<pid>/stat, or "" if unavailable."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text("utf-8")
    except OSError:
        return ""
    rparen = stat.rfind(")")
    if rparen < 0:
        return ""
    fields = stat[rparen + 1 :].split()
    # Field 3 (state) is fields[0], so field 22 (starttime) is fields[19].
    return fields[19] if len(fields) > 19 else ""


def _is_seen_pid_alive(pid: int, starttime: str) -> bool:
    if starttime:
        return _read_process_starttime(pid) == starttime
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _spawn_key(parent_pid: int, session_id: str) -> str:
    """Identity key for per-process spawn-once tracking."""
    if parent_pid > 0:
        return f"pid:{parent_pid}:{_read_process_starttime(parent_pid)}"
    if session_id:
        return f"session:{session_id}"
    return ""


_SEEN_SESSION_TTL_SECS = 24 * 60 * 60
_SEEN_SESSION_MAX = 64


def _prune_seen_agents(entries: dict[str, float], now: float) -> dict[str, float]:
    """Drop exited PIDs and stale fallback session entries."""
    kept: dict[str, float] = {}
    sessions: list[tuple[float, str]] = []
    for key, ts in entries.items():
        if not isinstance(key, str) or not isinstance(ts, (int, float)):
            continue
        if key.startswith("pid:"):
            parts = key.split(":", 2)
            if len(parts) == 3:
                try:
                    pid = int(parts[1])
                except ValueError:
                    continue
                if _is_seen_pid_alive(pid, parts[2]):
                    kept[key] = float(ts)
        elif key.startswith("session:"):
            if now - float(ts) <= _SEEN_SESSION_TTL_SECS:
                sessions.append((float(ts), key))
    sessions.sort(reverse=True)
    for ts, key in sessions[:_SEEN_SESSION_MAX]:
        kept[key] = ts
    return kept


def _claim_spawn_key(key: str) -> bool:
    """Atomically record `key` as having been seen for daemon startup.

    Returns True if `key` was not recorded yet (first sight for this process
    or session), False if it was already recorded. Empty keys cannot be
    tracked and always return True.
    """
    if not key:
        return True
    try:
        config.ensure_dirs()
        fd = os.open(str(config.SEEN_AGENTS_PATH), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            raw += chunk
        entries: dict[str, float] = {}
        if raw.strip():
            try:
                loaded = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(loaded, dict):
                    entries = loaded
            except ValueError:
                entries = {}
        if key in entries:
            return False
        now = time.time()
        entries = _prune_seen_agents(entries, now)
        entries[key] = now
        encoded = (json.dumps(entries) + "\n").encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, encoded)
        return True
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def cmd_event(event_name: str) -> None:
    """Forward a hook event to the daemon."""
    try:
        raw = ""
        try:
            if not sys.stdin.isatty():
                raw = sys.stdin.read()
        except Exception:
            raw = ""

        hook_data = {}
        if raw.strip():
            try:
                hook_data = json.loads(raw)
            except Exception:
                hook_data = {"raw": raw[:200]}

        if config.is_noise_event(event_name, hook_data):
            return

        agent = find_agent_info()
        if not agent.enabled:
            return

        effective_event = (
            _normalize_antigravity_event(event_name, hook_data)
            if agent.agent_type == "antigravity"
            else event_name
        )
        workspace_paths = hook_data.get("workspacePaths")
        default_cwd = (
            workspace_paths[0]
            if isinstance(workspace_paths, list) and workspace_paths
            else os.getcwd()
        )
        payload = {
            "kind": "event",
            "event": effective_event,
            "session_id": hook_data.get("session_id") or hook_data.get("conversationId", ""),
            "cwd": hook_data.get("cwd") or default_cwd,
            # Daemon polls this PID for liveness so it can drain the session even
            # if SessionEnd never fires (agent crash / SIGKILL / terminal closed).
            # 0 when no process's lifetime matches the session's (see above).
            "parent_pid": agent.pid,
            # Which agent fired this event — selects the pet and animation timing.
            # Either a built-in type or the custom `process_rules` entry that matched.
            "agent_type": agent.agent_type,
            "process_rule": agent.rule,
        }
        # SessionStart.source decides whether the greeting wave plays. Other
        # events ignore it.
        source = hook_data.get("source")
        if isinstance(source, str) and source:
            payload["source"] = source

        ok = send_to_daemon(payload)
        first_seen = (
            _claim_spawn_key(_spawn_key(agent.pid, payload["session_id"]))
            if effective_event in {"SessionStart", "PreInvocation"}
            else False
        )
        if not ok:
            # Daemon not running. Spawn on SessionStart, or on the first
            # PreInvocation of an agent process (covers Antigravity resuming an
            # existing conversation without SessionStart, while respecting a
            # manual Exit / daemon-stop for the rest of that process's life).
            if effective_event == "SessionStart" or (
                effective_event == "PreInvocation" and first_seen
            ):
                spawn_daemon_event_worker(payload)
            else:
                _log(f"daemon not running, skipping event={effective_event}")
    finally:
        _emit_antigravity_hook_response(event_name)


def cmd_daemon_stop() -> None:
    if not send_to_daemon({"kind": "quit"}):
        print("pet daemon is not running")
        return
    print("pet daemon stop requested")


def cmd_set_pet(pet_id: str) -> None:
    pet_id = pet_id.strip()
    if not pet_id or "/" in pet_id or pet_id.startswith("."):
        print(f"invalid pet id: {pet_id!r}")
        return
    config.ensure_dirs()
    cfg: dict = {}
    if config.CONFIG_PATH.exists():
        try:
            cfg = json.loads(config.CONFIG_PATH.read_text("utf-8"))
        except Exception:
            cfg = {}
    cfg["pet_id"] = pet_id
    config.CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    sent = send_to_daemon({"kind": "reload"})
    print(f"pet set to {pet_id}" + ("" if sent else " (daemon not running)"))


def parse_hide_seconds(arg: str | None) -> float | None:
    """`hide` argument -> seconds (0 = until `show`), or None if invalid."""
    if arg is None or arg == "":
        return 0.0
    try:
        seconds = float(arg)
    except ValueError:
        return None
    if seconds != seconds or seconds < 0 or seconds == float("inf"):
        return None
    return seconds


def cmd_hide(arg: str | None) -> int:
    seconds = parse_hide_seconds(arg)
    if seconds is None:
        print(f"invalid seconds: {arg!r}")
        return 1
    payload: dict = {"kind": "hide"}
    if seconds:
        payload["seconds"] = seconds
    if not send_to_daemon(payload):
        print("pet daemon is not running")
        return 0
    if seconds:
        print(f"pet hidden for {seconds:g}s")
    else:
        print("pet hidden (run `pet_event.py show` to bring it back)")
    return 0


def cmd_show() -> None:
    if not send_to_daemon({"kind": "show"}):
        print("pet daemon is not running")
        return
    print("pet shown")


def cmd_verify() -> int:
    """Validate `config.json`; nonzero exit when it has deprecated, unknown or
    malformed entries."""
    path = config.CONFIG_PATH
    if not path.exists():
        print(f"{path}: not found, defaults apply")
        return 0
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as e:
        print(f"{path}: cannot parse: {e}")
        return 1
    problems = config.verify_config(data)
    if not problems:
        print(f"{path}: OK")
        return 0
    print(f"{path}: {len(problems)} problem(s)")
    for problem in problems:
        print(f"  - {problem}")
    return 1


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 0

    sub = args[0]

    # Subcommands that don't require the venv (no PySide6 needed)
    if sub == "daemon-stop":
        cmd_daemon_stop()
        return 0
    if sub == "set-pet":
        if len(args) < 2:
            print("usage: pet_event.py set-pet <pet-id>")
            return 1
        cmd_set_pet(args[1])
        return 0
    if sub == "hide":
        return cmd_hide(args[1] if len(args) > 1 else None)
    if sub == "show":
        cmd_show()
        return 0
    if sub == "verify":
        return cmd_verify()
    if sub == "daemon-spawn-event":
        if len(args) < 2:
            _log("usage: pet_event.py daemon-spawn-event <base64-json-payload>")
            return 1
        cmd_daemon_spawn_event(args[1])
        return 0

    if sub == "daemon-spawn":
        ensure_venv_and_reexec()
        spawn_daemon()
        return 0

    # Default: treat the first arg as a hook event name.
    cmd_event(sub)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        _log(f"top-level exception: {e}\n{traceback.format_exc()}")
        if len(sys.argv) > 1 and sys.argv[1] not in {
            "daemon-stop",
            "set-pet",
            "hide",
            "show",
            "verify",
            "daemon-spawn-event",
            "daemon-spawn",
        }:
            _emit_antigravity_hook_response(sys.argv[1])
        sys.exit(0)
