"""Tests for `scripts/pet_event.py`: the hook relay.

Covers agent-PID discovery over a synthetic /proc tree, the IPC send path over
a real Unix socket, runtime-state bookkeeping, and the `set-pet` subcommand.
"""
from __future__ import annotations

import io
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

import config
import pet_event
from tests.conftest import write_user_config


# ── synthetic /proc ───────────────────────────────────────────────────────


@pytest.fixture()
def fake_proc(tmp_path, monkeypatch):
    """Redirect `/proc/...` reads in pet_event to a temp tree.

    Returns a helper that registers a pid with a comm, argv and ppid.
    `_agent_name` uses `pet_event.Path`; `_read_ppid` uses the bare `open`
    builtin, which module-global shadowing intercepts.
    """
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    real_path = Path
    real_open = open

    def _redirect(p) -> str:
        s = str(p)
        if s == "/proc" or s.startswith("/proc/"):
            return str(proc_root) + s[len("/proc"):]
        return s

    monkeypatch.setattr(pet_event, "Path", lambda p: real_path(_redirect(p)))
    monkeypatch.setattr(
        pet_event, "open",
        lambda f, *a, **kw: real_open(_redirect(f), *a, **kw),
        raising=False,
    )

    def add(pid: int, *, comm: str = "", argv: list[str] | None = None, ppid: int = 0):
        d = proc_root / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        if comm:
            (d / "comm").write_text(comm + "\n")
        (d / "cmdline").write_bytes(b"\x00".join(a.encode() for a in (argv or [])) + b"\x00")
        (d / "status").write_text(f"Name:\t{comm or 'x'}\nPid:\t{pid}\nPPid:\t{ppid}\n")
        return d

    add.root = proc_root
    return add


class TestAgentName:
    def test_matches_comm(self, fake_proc):
        fake_proc(100, comm="claude")
        assert pet_event._agent_name(100) == "claude"

    def test_matches_comm_case_insensitively(self, fake_proc):
        fake_proc(100, comm="Codex")
        assert pet_event._agent_name(100) == "codex"

    def test_matches_argv0_basename(self, fake_proc):
        fake_proc(100, comm="node", argv=["/usr/local/bin/codex", "exec"])
        assert pet_event._agent_name(100) == "codex"

    def test_strips_exe_suffix(self, fake_proc):
        fake_proc(100, comm="wrapper", argv=["/opt/claude.exe"])
        assert pet_event._agent_name(100) == "claude"

    def test_shell_wrapper_referencing_claude_path_does_not_match(self, fake_proc):
        fake_proc(100, comm="bash", argv=["/bin/bash", "-c", "~/.claude/plugins/pet/hook.sh"])
        assert pet_event._agent_name(100) == ""

    def test_missing_pid_returns_empty(self, fake_proc):
        assert pet_event._agent_name(4242) == ""

    def test_is_agent_pid(self, fake_proc):
        fake_proc(100, comm="claude")
        fake_proc(101, comm="bash")
        assert pet_event._is_agent_pid(100) is True
        assert pet_event._is_agent_pid(101) is False


class TestIsSharedAppServer:
    def test_managed_daemon_is_shared(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "app-server", "--listen", "unix://", "--managed-daemon"])
        assert pet_event._is_shared_app_server(100) is True

    def test_remote_control_daemon_is_shared(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "app-server", "--remote-control", "--listen", "unix://"])
        assert pet_event._is_shared_app_server(100) is True

    def test_listen_equals_form(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "app-server", "--listen=ws://127.0.0.1:4500"])
        assert pet_event._is_shared_app_server(100) is True

    def test_default_stdio_is_not_shared(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "app-server"])
        assert pet_event._is_shared_app_server(100) is False

    def test_explicit_stdio_is_not_shared(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "app-server", "--listen", "stdio://"])
        fake_proc(101, comm="codex", argv=["/opt/codex", "app-server", "--stdio"])
        assert pet_event._is_shared_app_server(100) is False
        assert pet_event._is_shared_app_server(101) is False

    def test_tui_is_not_shared(self, fake_proc):
        fake_proc(100, comm="codex", argv=["/opt/codex", "--no-daemon"])
        assert pet_event._is_shared_app_server(100) is False

    def test_missing_pid_is_not_shared(self, fake_proc):
        assert pet_event._is_shared_app_server(4242) is False


class TestReadPpid:
    def test_reads_ppid(self, fake_proc):
        fake_proc(200, comm="bash", ppid=42)
        assert pet_event._read_ppid(200) == 42

    def test_missing_pid_returns_zero(self, fake_proc):
        assert pet_event._read_ppid(9999) == 0

    def test_malformed_status_returns_zero(self, fake_proc):
        d = fake_proc(201, comm="bash")
        (d / "status").write_text("PPid:\tnot-a-number\n")
        assert pet_event._read_ppid(201) == 0


class TestInferAgentTypeFromEnv:
    def test_explicit_marker_wins(self, monkeypatch):
        monkeypatch.setenv("PET4AGENTS_AGENT", "codex")
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/x")
        assert pet_event._infer_agent_type_from_env() == "codex"

    def test_explicit_marker_is_normalized(self, monkeypatch):
        monkeypatch.setenv("PET4AGENTS_AGENT", "  Claude ")
        assert pet_event._infer_agent_type_from_env() == "claude"

    def test_antigravity_marker(self, monkeypatch):
        monkeypatch.setenv("PET4AGENTS_AGENT", "antigravity")
        assert pet_event._infer_agent_type_from_env() == "antigravity"

    def test_unknown_marker_ignored(self, monkeypatch):
        monkeypatch.setenv("PET4AGENTS_AGENT", "gemini")
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        assert pet_event._infer_agent_type_from_env() == ""

    def test_plugin_root_wins_over_claude_plugin_root(self, monkeypatch):
        """Codex injects CLAUDE_PLUGIN_ROOT for compatibility, so it must lose."""
        monkeypatch.delenv("PET4AGENTS_AGENT", raising=False)
        monkeypatch.setenv("PLUGIN_ROOT", "/x")
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/x")
        assert pet_event._infer_agent_type_from_env() == "codex"

    def test_claude_plugin_root_alone(self, monkeypatch):
        monkeypatch.delenv("PET4AGENTS_AGENT", raising=False)
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/x")
        assert pet_event._infer_agent_type_from_env() == "claude"

    def test_nothing_set(self, monkeypatch):
        for var in ("PET4AGENTS_AGENT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT"):
            monkeypatch.delenv(var, raising=False)
        assert pet_event._infer_agent_type_from_env() == ""


class TestFindAgentInfo:
    @pytest.fixture(autouse=True)
    def clean_env(self, paths, monkeypatch):
        for var in ("PET4AGENTS_AGENT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT"):
            monkeypatch.delenv(var, raising=False)

    def test_walks_up_to_the_agent(self, fake_proc, monkeypatch):
        fake_proc(10, comm="claude", ppid=1)
        fake_proc(11, comm="bash", ppid=10)
        fake_proc(12, comm="sh", ppid=11)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 12)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "claude", "")

    def test_direct_parent_is_the_agent(self, fake_proc, monkeypatch):
        fake_proc(20, comm="codex", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 20)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(20, "codex", "")

    @pytest.mark.parametrize("comm", ["agy", "antigravity", "antigravity-ide"])
    def test_antigravity_process_is_tracked(self, fake_proc, monkeypatch, comm):
        fake_proc(25, comm=comm, ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 25)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(25, "antigravity", "")

    def test_no_agent_found_returns_zero_pid(self, fake_proc, monkeypatch):
        fake_proc(30, comm="bash", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 30)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "", "")

    def test_no_agent_found_still_infers_type_from_env(self, fake_proc, monkeypatch):
        fake_proc(30, comm="bash", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 30)
        monkeypatch.setenv("PET4AGENTS_AGENT", "codex")
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "codex", "")

    def test_ppid_cycle_terminates(self, fake_proc, monkeypatch):
        fake_proc(40, comm="bash", ppid=41)
        fake_proc(41, comm="bash", ppid=40)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 40)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "", "")

    def test_depth_is_capped(self, fake_proc, monkeypatch):
        """A 200-deep chain with the agent past the cap must not be found."""
        for pid in range(50, 250):
            fake_proc(pid, comm="bash", ppid=pid + 1)
        fake_proc(250, comm="claude", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 50)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "", "")

    def test_shared_codex_app_server_yields_no_liveness_pid(self, fake_proc, monkeypatch):
        """Hooks under the Codex daemon must not track the daemon's PID."""
        fake_proc(70, comm="codex", argv=["/opt/codex", "app-server", "--listen", "unix://"], ppid=1)
        fake_proc(71, comm="sh", ppid=70)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 71)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "codex", "")

    def test_stdio_codex_app_server_is_tracked(self, fake_proc, monkeypatch):
        fake_proc(80, comm="codex", argv=["/opt/codex", "app-server"], ppid=1)
        fake_proc(81, comm="sh", ppid=80)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 81)
        assert pet_event.find_agent_info() == pet_event.AgentInfo(80, "codex", "")

    def test_find_agent_pid_is_the_first_element(self, fake_proc, monkeypatch):
        fake_proc(60, comm="claude", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 60)
        assert pet_event.find_agent_pid() == 60


class TestProcessRules:
    """Custom `process_rules` are tried before the built-in claude/codex names."""

    @pytest.fixture(autouse=True)
    def clean_env(self, paths, monkeypatch):
        for var in ("PET4AGENTS_AGENT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT"):
            monkeypatch.delenv(var, raising=False)
        self.paths = paths

    def rules(self, *rules):
        write_user_config(self.paths, {"process_rules": list(rules)})

    @pytest.mark.parametrize("host,expected_enabled", [("ChatGPT", False), ("terminal", True)])
    def test_chatgpt_exclusion_preserves_terminal_codex(self, fake_proc, monkeypatch,
                                                       host, expected_enabled):
        fake_proc(10, comm=host, ppid=1)
        fake_proc(11, comm="codex", ppid=10)
        fake_proc(12, comm="sh", ppid=11)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 12)
        self.rules({"process": "^ChatGPT$", "enabled": False},
                   {"process": "^codex$", "id": "terminal-pet"})
        info = pet_event.find_agent_info()
        assert info.enabled is expected_enabled
        assert info.rule == ("^codex$" if expected_enabled else "^ChatGPT$")

    def test_custom_rule_matches_comm(self, fake_proc, monkeypatch):
        fake_proc(10, comm="my-agent", ppid=1)
        fake_proc(11, comm="bash", ppid=10)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 11)
        self.rules({"process": "^my-"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "", "^my-")

    def test_custom_rule_matches_argv0_basename(self, fake_proc, monkeypatch):
        fake_proc(10, comm="node", argv=["/opt/bin/aider", "--yes"], ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 10)
        self.rules({"process": "^aider$"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "", "^aider$")

    def test_custom_rule_wins_over_a_nearer_builtin_agent(self, fake_proc, monkeypatch):
        fake_proc(10, comm="wrapper", ppid=1)
        fake_proc(11, comm="claude", ppid=10)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 11)
        self.rules({"process": "wrapper"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "", "wrapper")

    def test_builtin_is_used_when_no_rule_matches(self, fake_proc, monkeypatch):
        fake_proc(10, comm="claude", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 10)
        self.rules({"process": "^nothing$"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "claude", "")

    def test_rules_are_tried_in_order(self, fake_proc, monkeypatch):
        fake_proc(10, comm="alpha", ppid=1)
        fake_proc(11, comm="beta", ppid=10)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 11)
        self.rules({"process": "alpha"}, {"process": "beta"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "", "alpha")

    def test_nearest_ancestor_wins_within_a_rule(self, fake_proc, monkeypatch):
        fake_proc(10, comm="agent", ppid=1)
        fake_proc(11, comm="agent", ppid=10)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 11)
        self.rules({"process": "agent"})
        assert pet_event.find_agent_info().pid == 11

    def test_regex_is_case_sensitive(self, fake_proc, monkeypatch):
        fake_proc(10, comm="Agent", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 10)
        self.rules({"process": "agent"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(0, "", "")

    def test_invalid_rule_is_skipped_not_fatal(self, fake_proc, monkeypatch):
        fake_proc(10, comm="agent", ppid=1)
        monkeypatch.setattr(pet_event.os, "getppid", lambda: 10)
        self.rules({"process": "("}, {"nope": 1}, {"process": "agent"})
        assert pet_event.find_agent_info() == pet_event.AgentInfo(10, "", "agent")


# ── IPC ───────────────────────────────────────────────────────────────────


class _FakeDaemon:
    """Minimal Unix socket server that records one JSON line per connection."""

    def __init__(self, path: Path):
        self.received: list[dict] = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        self.sock.listen(4)
        self._stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(65536).decode("utf-8").strip()
            if data:
                try:
                    self.received.append(json.loads(data))
                except ValueError:
                    pass

    def wait_for(self, count: int, timeout: float = 2.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while len(self.received) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(self.received) >= count, f"daemon received {self.received}"
        return self.received

    def close(self):
        self._stop = True
        self.sock.close()


@pytest.fixture()
def fake_daemon(paths):
    d = _FakeDaemon(config.SOCKET_PATH)
    yield d
    d.close()


class TestSendToDaemon:
    def test_returns_false_when_no_socket(self, paths):
        assert pet_event.send_to_daemon({"kind": "quit"}) is False

    def test_sends_payload(self, fake_daemon):
        assert pet_event.send_to_daemon({"kind": "event", "event": "Stop"}) is True
        assert fake_daemon.wait_for(1)[0] == {"kind": "event", "event": "Stop"}

    def test_falls_back_to_legacy_socket(self, paths):
        legacy = _FakeDaemon(config.LEGACY_SOCKET_PATH)
        try:
            assert pet_event.send_to_daemon({"kind": "quit"}) is True
            assert legacy.wait_for(1)[0] == {"kind": "quit"}
        finally:
            legacy.close()

    def test_stale_socket_file_is_not_fatal(self, paths):
        config.SOCKET_PATH.write_text("")  # a regular file, not a socket
        assert pet_event.send_to_daemon({"kind": "quit"}) is False

    def test_payload_is_newline_terminated(self, paths):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(config.SOCKET_PATH))
        srv.listen(1)
        try:
            assert pet_event.send_to_daemon({"kind": "quit"}) is True
            conn, _ = srv.accept()
            with conn:
                assert conn.recv(4096).decode("utf-8").endswith("\n")
        finally:
            srv.close()


class TestCmdEventNoise:
    @pytest.fixture()
    def run_event(self, monkeypatch):
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, "claude"))

        def _run(event, hook_data):
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(hook_data)))
            pet_event.cmd_event(event)

        return _run

    def test_noise_is_dropped_before_the_daemon(self, fake_daemon, run_event):
        run_event("SubagentStop", {"session_id": "s1", "agent_type": ""})
        run_event("Notification", {"session_id": "s1", "notification_type": "permission_prompt"})
        run_event("SubagentStop", {"session_id": "s1", "agent_type": "claude"})
        received = fake_daemon.wait_for(1)
        time.sleep(0.1)
        assert [m["event"] for m in received] == ["SubagentStop"]


# ── runtime state ─────────────────────────────────────────────────────────


class TestRuntimeState:
    def test_expected_state_reports_version_and_deps(self, paths):
        state = pet_event.expected_runtime_state()
        assert state["plugin_version"] == config.PLUGIN_VERSION
        assert state["dependencies"] == list(config.PINNED_PYTHON_DEPENDENCIES)

    def test_expected_state_includes_lockfile_hash(self, paths):
        assert config.UV_LOCKFILE_PATH.exists(), "repo should ship a uv lockfile"
        assert len(pet_event.expected_runtime_state()["uv_lock_sha256"]) == 64

    def test_lockfile_pins_every_declared_dependency(self):
        lock = config.UV_LOCKFILE_PATH.read_text("utf-8")
        for spec in config.PINNED_PYTHON_DEPENDENCIES:
            assert spec.lower() in lock.lower(), spec

    def test_load_runtime_state_missing_file(self, paths):
        assert pet_event.load_runtime_state() == {}

    def test_load_runtime_state_corrupt(self, paths):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        config.VENV_STATE_PATH.write_text("{oops")
        assert pet_event.load_runtime_state() == {}

    def test_load_runtime_state_non_dict(self, paths):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        config.VENV_STATE_PATH.write_text("[]")
        assert pet_event.load_runtime_state() == {}

    def test_write_then_load_roundtrips(self, paths):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        pet_event.write_runtime_state()
        assert pet_event.load_runtime_state() == pet_event.expected_runtime_state()

    def test_write_failure_is_swallowed(self, paths):
        # Parent dir does not exist -> write raises, must be caught and logged.
        config.STATE_DIR.mkdir(exist_ok=True)
        pet_event.write_runtime_state()
        assert not config.VENV_STATE_PATH.exists()

    def test_matches_expected_false_on_stale_version(self, paths, monkeypatch):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        pet_event.write_runtime_state()
        monkeypatch.setattr(config, "PLUGIN_VERSION", "999.0.0")
        assert pet_event.venv_matches_expected_runtime() is False

    def test_matches_expected_false_when_state_missing(self, paths):
        assert pet_event.venv_matches_expected_runtime() is False

    def test_matches_expected_false_when_dep_not_installed(self, paths, monkeypatch):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        monkeypatch.setattr(config, "PINNED_PYTHON_DEPENDENCIES", ("Nonexistent==1.2.3",))
        pet_event.write_runtime_state()
        assert pet_event.venv_matches_expected_runtime() is False

    def test_matches_expected_false_for_unpinned_dep(self, paths, monkeypatch):
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        monkeypatch.setattr(config, "PINNED_PYTHON_DEPENDENCIES", ("pytest",))
        pet_event.write_runtime_state()
        assert pet_event.venv_matches_expected_runtime() is False

    def test_matches_expected_true_when_dep_versions_line_up(self, paths, monkeypatch):
        import importlib.metadata

        spec = f"pytest=={importlib.metadata.version('pytest')}"
        config.VENV_STATE_PATH.parent.mkdir(parents=True)
        monkeypatch.setattr(config, "PINNED_PYTHON_DEPENDENCIES", (spec,))
        pet_event.write_runtime_state()
        assert pet_event.venv_matches_expected_runtime() is True

    def test_installed_distribution_version_unknown_package(self):
        assert pet_event._installed_distribution_version("no-such-dist-xyz") == ""

    def test_sha256_matches_hashlib(self, tmp_path):
        import hashlib

        p = tmp_path / "blob.bin"
        p.write_bytes(b"pet4agents" * 1000)
        assert pet_event._sha256_file(p) == hashlib.sha256(p.read_bytes()).hexdigest()


class TestInPetVenv:
    def test_false_outside_venv(self, paths):
        assert pet_event.in_pet_venv() is False

    def test_true_when_executable_matches(self, paths, monkeypatch):
        monkeypatch.setattr(config, "VENV_PY", Path(sys.executable))
        assert pet_event.in_pet_venv() is True


# ── set-pet ───────────────────────────────────────────────────────────────


class TestCmdSetPet:
    def test_writes_pet_id(self, paths, capsys):
        pet_event.cmd_set_pet("kitty")
        assert json.loads(config.CONFIG_PATH.read_text())["pet_id"] == "kitty"
        assert "pet set to kitty" in capsys.readouterr().out

    def test_strips_whitespace(self, paths):
        pet_event.cmd_set_pet("  kitty \n")
        assert json.loads(config.CONFIG_PATH.read_text())["pet_id"] == "kitty"

    def test_preserves_other_keys(self, paths):
        config.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_PATH.write_text(json.dumps({"look_radius": 42, "pet_id": "old"}))
        pet_event.cmd_set_pet("new")
        cfg = json.loads(config.CONFIG_PATH.read_text())
        assert cfg == {"look_radius": 42, "pet_id": "new"}

    def test_corrupt_config_is_replaced(self, paths):
        config.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_PATH.write_text("{broken")
        pet_event.cmd_set_pet("kitty")
        assert json.loads(config.CONFIG_PATH.read_text()) == {"pet_id": "kitty"}

    @pytest.mark.parametrize("bad", ["", "   ", "../escape", "a/b", ".hidden"])
    def test_rejects_unsafe_ids(self, paths, bad, capsys):
        pet_event.cmd_set_pet(bad)
        assert "invalid pet id" in capsys.readouterr().out
        assert not config.CONFIG_PATH.exists()


class TestMain:
    def test_no_args_prints_usage(self, paths, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["pet_event.py"])
        assert pet_event.main() == 0
        assert capsys.readouterr().out.strip()

    def test_set_pet_without_id_is_an_error(self, paths, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["pet_event.py", "set-pet"])
        assert pet_event.main() == 1
        assert "usage" in capsys.readouterr().out

    def test_daemon_stop_without_daemon(self, paths, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["pet_event.py", "daemon-stop"])
        assert pet_event.main() == 0
        assert "not running" in capsys.readouterr().out

    def test_daemon_spawn_event_without_payload(self, paths, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["pet_event.py", "daemon-spawn-event"])
        assert pet_event.main() == 1

    def test_bad_base64_payload_does_not_spawn(self, paths, monkeypatch):
        called = []
        monkeypatch.setattr(pet_event, "ensure_venv_and_reexec", lambda: called.append(1))
        pet_event.cmd_daemon_spawn_event("!!!not-base64!!!")
        assert called == []


class TestCmdEvent:
    @pytest.fixture()
    def no_stdin(self, monkeypatch):
        class _Tty:
            def isatty(self):
                return True

        monkeypatch.setattr(sys, "stdin", _Tty())

    @pytest.mark.parametrize("event", ["SessionStart", "UserPromptSubmit", "PostToolUse",
                                       "Stop", "SessionEnd"])
    def test_disabled_session_neither_forwards_nor_spawns(self, paths, no_stdin,
                                                        monkeypatch, event):
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(7, "", "^ChatGPT$", False))
        def unexpected(*args):
            pytest.fail("disabled session must not contact or start the daemon")
        monkeypatch.setattr(pet_event, "send_to_daemon", unexpected)
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", unexpected)
        pet_event.cmd_event(event)

    def test_forwards_event_payload(self, fake_daemon, no_stdin, monkeypatch):
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(1234, "claude"))
        pet_event.cmd_event("Stop")
        msg = fake_daemon.wait_for(1)[0]
        assert msg["kind"] == "event"
        assert msg["event"] == "Stop"
        assert msg["parent_pid"] == 1234
        assert msg["agent_type"] == "claude"
        assert msg["process_rule"] == ""
        assert msg["cwd"] == os.getcwd()

    def test_forwards_matched_process_rule(self, fake_daemon, no_stdin, monkeypatch):
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(7, "", "^my-agent$"))
        pet_event.cmd_event("Stop")
        msg = fake_daemon.wait_for(1)[0]
        assert msg["parent_pid"] == 7
        assert msg["agent_type"] == ""
        assert msg["process_rule"] == "^my-agent$"

    def test_reads_session_id_from_stdin(self, fake_daemon, tmp_path, monkeypatch, request):
        payload = json.dumps({"session_id": "abc", "cwd": "/somewhere"})
        stdin = tmp_path / "stdin.json"
        stdin.write_text(payload)
        fh = stdin.open()
        monkeypatch.setattr(sys, "stdin", fh)
        request.addfinalizer(fh.close)
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, "codex"))
        pet_event.cmd_event("SessionStart")
        msg = fake_daemon.wait_for(1)[0]
        assert msg["session_id"] == "abc"
        assert msg["cwd"] == "/somewhere"
        assert "source" not in msg

    def test_forwards_session_start_source(self, fake_daemon, tmp_path, monkeypatch, request):
        payload = json.dumps({"session_id": "abc", "source": "compact"})
        stdin = tmp_path / "stdin.json"
        stdin.write_text(payload)
        fh = stdin.open()
        monkeypatch.setattr(sys, "stdin", fh)
        request.addfinalizer(fh.close)
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, "codex"))
        pet_event.cmd_event("SessionStart")
        msg = fake_daemon.wait_for(1)[0]
        assert msg["source"] == "compact"
        assert msg["session_id"] == "abc"

    def test_malformed_stdin_does_not_crash(self, fake_daemon, tmp_path, monkeypatch, request):
        stdin = tmp_path / "stdin.txt"
        stdin.write_text("not json at all")
        fh = stdin.open()
        monkeypatch.setattr(sys, "stdin", fh)
        request.addfinalizer(fh.close)
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, ""))
        pet_event.cmd_event("Stop")
        assert fake_daemon.wait_for(1)[0]["event"] == "Stop"

    def test_non_session_start_does_not_spawn_daemon(self, paths, no_stdin, monkeypatch):
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, ""))
        pet_event.cmd_event("Stop")
        assert spawned == []

    @pytest.mark.parametrize("event", ["SessionStart", "PreInvocation"])
    def test_session_start_spawns_daemon_worker(self, paths, no_stdin, monkeypatch, event):
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info", lambda: pet_event.AgentInfo(0, ""))
        pet_event.cmd_event(event)
        assert len(spawned) == 1 and spawned[0]["event"] == event

    def test_antigravity_camelcase_payload_and_stdout(
        self, fake_daemon, tmp_path, monkeypatch, request, capsys
    ):
        payload = json.dumps({
            "conversationId": "conv-123",
            "workspacePaths": ["/ws/proj"],
        })
        stdin = tmp_path / "stdin.json"
        stdin.write_text(payload)
        fh = stdin.open()
        monkeypatch.setattr(sys, "stdin", fh)
        request.addfinalizer(fh.close)
        monkeypatch.setenv("PET4AGENTS_AGENT", "antigravity")
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(42, "antigravity"))
        pet_event.cmd_event("PreInvocation")
        msg = fake_daemon.wait_for(1)[0]
        assert msg["event"] == "PreInvocation"
        assert msg["session_id"] == "conv-123"
        assert msg["cwd"] == "/ws/proj"
        assert msg["agent_type"] == "antigravity"
        assert json.loads(capsys.readouterr().out) == {}

    @pytest.mark.parametrize("event,body,expected", [
        ("PostToolUse", {"error": "exit status 1"}, "PostToolUseFailure"),
        ("PostToolUse", {"error": ""}, "PostToolUse"),
        ("Stop", {"terminationReason": "error"}, "StopFailure"),
        ("Stop", {"terminationReason": "model_stop", "error": ""}, "Stop"),
    ])
    def test_antigravity_error_normalization(
        self, fake_daemon, tmp_path, monkeypatch, request, capsys, event, body, expected
    ):
        stdin = tmp_path / "stdin.json"
        stdin.write_text(json.dumps({"conversationId": "c1", **body}))
        fh = stdin.open()
        monkeypatch.setattr(sys, "stdin", fh)
        request.addfinalizer(fh.close)
        monkeypatch.setenv("PET4AGENTS_AGENT", "antigravity")
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(42, "antigravity"))
        pet_event.cmd_event(event)
        assert fake_daemon.wait_for(1)[0]["event"] == expected
        assert json.loads(capsys.readouterr().out) == {}

    @pytest.mark.parametrize("enabled", [True, False])
    def test_antigravity_pre_tool_use_always_allows(
        self, fake_daemon, no_stdin, monkeypatch, capsys, enabled
    ):
        monkeypatch.setenv("PET4AGENTS_AGENT", "antigravity")
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(42, "antigravity", enabled=enabled))
        pet_event.cmd_event("PreToolUse")
        assert json.loads(capsys.readouterr().out) == {"decision": "allow"}


class TestPreInvocationSpawnOnce:
    @pytest.fixture()
    def no_stdin(self, monkeypatch):
        class _Tty:
            def isatty(self):
                return True

        monkeypatch.setattr(sys, "stdin", _Tty())

    @staticmethod
    def _write_stat(proc_dir: Path, pid: int, comm: str, starttime: int) -> None:
        # Fields 3..21 (19 fields) followed by field 22 (starttime).
        rest = " ".join(["S"] + ["0"] * 18 + [str(starttime)])
        (proc_dir / "stat").write_text(f"{pid} ({comm}) {rest}\n")

    def test_read_process_starttime_handles_spaces_and_parens(self, fake_proc):
        d = fake_proc(123, comm="agy (cli)")
        self._write_stat(d, 123, "agy (cli)", 987654)
        assert pet_event._read_process_starttime(123) == "987654"
        assert pet_event._read_process_starttime(999) == ""

    def test_pre_invocation_spawns_once_per_process(
        self, paths, fake_proc, no_stdin, monkeypatch
    ):
        d = fake_proc(200, comm="agy")
        self._write_stat(d, 200, "agy", 1111)
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(200, "antigravity"))

        pet_event.cmd_event("PreInvocation")
        pet_event.cmd_event("PreInvocation")
        assert len(spawned) == 1

    def test_pre_invocation_spawns_for_new_process_or_recycled_pid(
        self, paths, fake_proc, no_stdin, monkeypatch
    ):
        d = fake_proc(200, comm="agy")
        self._write_stat(d, 200, "agy", 1111)
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(200, "antigravity"))

        pet_event.cmd_event("PreInvocation")
        # Same PID reused by a newer process (different starttime).
        self._write_stat(d, 200, "agy", 2222)
        pet_event.cmd_event("PreInvocation")
        assert len(spawned) == 2

    def test_pre_invocation_does_not_respawn_after_daemon_exits(
        self, paths, fake_proc, fake_daemon, no_stdin, monkeypatch
    ):
        d = fake_proc(300, comm="agy")
        self._write_stat(d, 300, "agy", 3333)
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(300, "antigravity"))

        # First PreInvocation goes to the running daemon and marks pid 300 seen.
        pet_event.cmd_event("PreInvocation")
        assert len(fake_daemon.wait_for(1)) == 1

        # User manually exits the daemon; socket is gone.
        monkeypatch.setattr(pet_event, "send_to_daemon", lambda payload, timeout=1.0: False)
        pet_event.cmd_event("PreInvocation")
        assert spawned == []

    def test_session_start_always_spawns_even_when_process_already_seen(
        self, paths, fake_proc, no_stdin, monkeypatch
    ):
        d = fake_proc(400, comm="antigravity")
        self._write_stat(d, 400, "antigravity", 4444)
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(400, "antigravity"))

        pet_event.cmd_event("SessionStart")
        # Subsequent PreInvocation does not respawn...
        pet_event.cmd_event("PreInvocation")
        assert len(spawned) == 1
        # ...but a brand new conversation (SessionStart) in the same process does.
        pet_event.cmd_event("SessionStart")
        assert len(spawned) == 2

    def test_fallback_to_session_id_when_pid_unknown(
        self, paths, tmp_path, monkeypatch
    ):
        spawned = []
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: spawned.append(p))
        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(0, "antigravity"))

        def send(conv_id: str) -> None:
            p = tmp_path / f"{conv_id}.json"
            p.write_text(json.dumps({"conversationId": conv_id}))
            with p.open() as fh:
                monkeypatch.setattr(sys, "stdin", fh)
                pet_event.cmd_event("PreInvocation")

        send("conv-1")
        send("conv-1")
        send("conv-2")
        assert [s["session_id"] for s in spawned] == ["conv-1", "conv-2"]

    def test_prunes_dead_pids_on_new_claim(
        self, paths, fake_proc, no_stdin, monkeypatch
    ):
        d1 = fake_proc(501, comm="agy")
        self._write_stat(d1, 501, "agy", 5001)
        d2 = fake_proc(502, comm="agy")
        self._write_stat(d2, 502, "agy", 5002)
        monkeypatch.setattr(pet_event, "spawn_daemon_event_worker", lambda p: None)

        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(501, "antigravity"))
        pet_event.cmd_event("PreInvocation")

        # Process 501 exits.
        (d1 / "stat").unlink()

        monkeypatch.setattr(pet_event, "find_agent_info",
                            lambda: pet_event.AgentInfo(502, "antigravity"))
        pet_event.cmd_event("PreInvocation")

        data = json.loads(config.SEEN_AGENTS_PATH.read_text("utf-8"))
        assert "pid:501:5001" not in data
        assert "pid:502:5002" in data


class TestHideShow:
    @pytest.mark.parametrize("arg,expected", [
        (None, 0.0), ("", 0.0), ("0", 0.0), ("30", 30.0), ("1.5", 1.5),
    ])
    def test_parse_valid(self, arg, expected):
        assert pet_event.parse_hide_seconds(arg) == expected

    @pytest.mark.parametrize("arg", ["-1", "abc", "nan", "inf"])
    def test_parse_invalid(self, arg):
        assert pet_event.parse_hide_seconds(arg) is None

    def test_hide_sends_seconds(self, fake_daemon, capsys):
        assert pet_event.cmd_hide("30") == 0
        assert fake_daemon.wait_for(1)[0] == {"kind": "hide", "seconds": 30.0}
        assert "30s" in capsys.readouterr().out

    def test_hide_without_seconds(self, fake_daemon):
        pet_event.cmd_hide(None)
        assert fake_daemon.wait_for(1)[0] == {"kind": "hide"}

    def test_invalid_seconds_sends_nothing(self, paths, capsys):
        assert pet_event.cmd_hide("abc") == 1
        assert "invalid" in capsys.readouterr().out

    def test_show(self, fake_daemon):
        pet_event.cmd_show()
        assert fake_daemon.wait_for(1)[0] == {"kind": "show"}

    def test_not_running(self, paths, capsys):
        pet_event.cmd_show()
        assert "not running" in capsys.readouterr().out


# ── verify ────────────────────────────────────────────────────────────────


class TestVerify:
    def test_missing_config_ok(self, paths):
        assert pet_event.cmd_verify() == 0

    def test_deprecated_key_fails(self, paths, capsys):
        write_user_config(paths, {"codex_pet_id": "x"})
        assert pet_event.cmd_verify() == 1
        assert "deprecated" in capsys.readouterr().out

    def test_clean_config_ok(self, paths):
        write_user_config(paths, {"pet_id": "x"})
        assert pet_event.cmd_verify() == 0
