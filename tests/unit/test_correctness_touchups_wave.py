"""Регрессии финальной волны correctness-touchups (R46-trap, drain-deadlock,
OOM-caps, migration-tunnels, WSL path/shell, cwd, argv-парсер, env-ярусы,
inert runner_port, probe crash, watchdog race)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import rdm.hostmcp.__main__ as hostmcp
from rdm import childproc, cli, hostos, netprobe, procman, profiles, runtime, watchdog

from stitch_devbox import service

# --- item 1: R46 profile trap -------------------------------------------------


def _profile_json(tmp_path: Path, **extra) -> Path:
    data = {
        "project_dir": str(tmp_path),
        "git_name": "agent",
        "git_email": "agent@example.test",
        "host_access": "admin",
        "host_shell_enabled": True,
    }
    data.update(extra)
    path = tmp_path / "alpha.json"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _shell_flag(raw: dict) -> bool:
    return any(
        key.lower().replace("_", "") == "hostshellenabled" and value is True
        for key, value in raw.items()
    )


def test_cli_host_access_off_clears_shell_flag_atomically(tmp_path: Path) -> None:
    path = _profile_json(tmp_path)
    cli._write_profile_host_access(path, "off")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["host_access"] == "off"
    assert not _shell_flag(raw), "host_shell_enabled обязан сниматься в той же записи"
    # Профиль валиден и use/валидация не падают на R46 — ловушки нет.
    profile = profiles.load(path)
    assert not any("R46" in problem for problem in profiles.validate(profile))


def test_cli_host_access_enable_diag_with_shell_does_not_trap(tmp_path: Path) -> None:
    path = _profile_json(tmp_path)
    cli._write_profile_host_access(path, "diag")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["host_access"] == "diag"
    assert not _shell_flag(raw)
    profile = profiles.load(path)
    assert not any("R46" in problem for problem in profiles.validate(profile))


def test_host_access_admin_keeps_shell_flag(tmp_path: Path) -> None:
    path = _profile_json(tmp_path)
    cli._write_profile_host_access(path, "admin")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert _shell_flag(raw) is True


def test_service_host_access_off_clears_shell_flag(tmp_path: Path) -> None:
    path = _profile_json(tmp_path)
    service._write_profile_host_access(path, "off")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["host_access"] == "off"
    assert not _shell_flag(raw)
    profile = profiles.load(path)
    assert not any("R46" in problem for problem in profiles.validate(profile))


def test_shell_flag_cleared_in_camelcase_spelling(tmp_path: Path) -> None:
    path = _profile_json(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["hostShellEnabled"] = raw.pop("host_shell_enabled")
    path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    cli._write_profile_host_access(path, "off")
    after = json.loads(path.read_text(encoding="utf-8"))
    assert not any("hostshellenabled" in key.lower().replace("_", "") for key in after)


# --- items 2/3/7: _run drain, caps, cwd ----------------------------------------


def test_run_grandchild_holding_pipe_returns_bounded() -> None:
    """Внук держит stdout-pipe открытым после смерти ребёнка: reap по жёсткому
    дедлайну обязан вернуть timeout-результат, а не висеть на EOF навсегда."""
    read_fd, write_fd = os.pipe()
    held = os.fdopen(write_fd, "wb")

    class FakeProc:
        pid = 4321
        returncode = None

        def __init__(self):
            self.stdout = os.fdopen(read_fd, "rb")
            self.stderr = io.BytesIO(b"")

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("tool", timeout or 1)

        def kill(self):
            return None

    import rdm.hostmcp.__main__ as hostmcp_mod

    real_popen = hostmcp_mod.subprocess.Popen
    hostmcp_mod.subprocess.Popen = lambda *a, **kw: FakeProc()
    real_kill_tree = hostmcp_mod.hostos.kill_tree
    hostmcp_mod.hostos.kill_tree = lambda pid: None
    try:
        started = time.monotonic()
        result = hostmcp._run(["tool"], timeout=1)
        elapsed = time.monotonic() - started
    finally:
        hostmcp_mod.subprocess.Popen = real_popen
        hostmcp_mod.hostos.kill_tree = real_kill_tree
        held.close()
    assert result["exit_code"] == 124
    assert result["timeout"] is True
    assert elapsed < 20, f"reap с выжившим внуком обязан быть ограничен дедлайном, а не {elapsed:.1f}s"


def test_run_real_detached_grandchild_bounded() -> None:
    """Реальный процесс: ребёнок спавнит внука, наследующего stdout, и умирает
    по timeout — _run возвращается в разумное время с exit_code 124."""
    script = (
        "import subprocess, sys, time;"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
        "time.sleep(30)"
    )
    started = time.monotonic()
    result = hostmcp._run([sys.executable, "-c", script], timeout=2)
    elapsed = time.monotonic() - started
    assert result["exit_code"] == 124
    assert elapsed < 30


def test_run_output_size_capped() -> None:
    """~5MB вывода не раздувают результат: потолок хранения применяется к байтам
    пайпа ещё до decode, а не после буферизации всего вывода в память."""
    script = "import sys; sys.stdout.write('x' * (5 * 1024 * 1024)); sys.stdout.flush()"
    result = hostmcp._run([sys.executable, "-c", script], timeout=30)
    assert result["exit_code"] == 0
    assert len(result["stdout"]) <= hostmcp._STDOUT_LIMIT
    assert len(result["stderr"]) <= hostmcp._STDERR_LIMIT


def test_run_passes_cwd_to_child(tmp_path: Path) -> None:
    result = hostmcp._run(
        [sys.executable, "-c", "import os; print(os.getcwd())"],
        timeout=10,
        cwd=tmp_path,
    )
    assert result["exit_code"] == 0
    printed = result["stdout"].strip().replace("/", "\\").lower()
    assert printed == str(tmp_path).replace("/", "\\").lower()


def test_shell_exec_uses_project_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """host_shell_exec обязан передать project cwd в сам процесс, а не только
    резолвить argv от него."""
    import asyncio

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    monkeypatch.setenv("HOSTMCP_SHELL_ENABLED", "1")
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(project))
    hostmcp._SHELL_GRANTS.clear()
    server = hostmcp.make_server("admin")

    async def call(name, args):
        result = await server.call_tool(name, args)
        return result.content[0].text

    opened = json.loads(asyncio.run(call("host_shell_open", {"ttl_minutes": "5"})))
    captured: dict = {}

    def fake_run(argv, timeout=20, *, pid_callback=None, cwd=None):
        captured["cwd"] = cwd
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(hostmcp, "_run", fake_run)
    asyncio.run(call("host_shell_exec", {"grant_id": opened["grant_id"], "executable": "mytool"}))
    assert captured.get("cwd") == project


# --- item 8: argv parser round-trips --------------------------------------------


@pytest.mark.parametrize(
    ("source", "want"),
    [
        ('--opt="a b"', ["--opt=a b"]),
        ('--path="C:\\tmp\\a b"', ["--path=C:\\tmp\\a b"]),
        ('"C:\\Program Files\\x" y', ["C:\\Program Files\\x", "y"]),
        ('a "" b', ["a", "", "b"]),
        ('"C:\\x\\\\" z', ["C:\\x\\", "z"]),
        ("plain", ["plain"]),
        ('x=""', ["x="]),
    ],
)
def test_split_shell_args_round_trips(source: str, want: list[str]) -> None:
    assert hostmcp._split_shell_args(source) == want
    assert childproc.split_argv_win(source) == want


# --- item 4: runtime migration matrix --------------------------------------------


def _arm_migration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, toolbox_state: str, stopped: list[str]):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "alpha.json").write_text(
        json.dumps(
            {
                "project_dir": str(tmp_path),
                "git_name": "agent",
                "git_email": "agent@example.test",
                "mode": "standard",
            }
        ),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("RUNTIME=auto\nRUNTIME_EFFECTIVE=host\n", encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("RDM_NO_WATCHDOG", "1")
    monkeypatch.setattr(cli, "ENV_FILE", env_path)
    monkeypatch.setattr(cli, "OVERRIDE_FILE", tmp_path / "override.yml")
    monkeypatch.setattr(cli.profiles, "validate", lambda profile: [])
    monkeypatch.setattr(cli.runtime, "_resolve_fresh", lambda env_map: "docker")

    class OldBackend:
        def toolbox_state(self) -> str:
            return toolbox_state

        def tunnels_stop(self) -> None:
            stopped.append("tunnels")

        def toolbox_stop(self) -> None:
            stopped.append("toolbox")

    monkeypatch.setattr(cli.runtime, "backend_for", lambda env_map, compose_file: OldBackend())

    class NewBackend:
        def toolbox_up(self, recreate: bool = False) -> int:
            return 0

        def emit_artifacts(self, profile, name: str, agents: str) -> bool:
            return True

        def gitleaks(self, profile, name: str, log_root: Path, config: Path) -> None:
            return None

    monkeypatch.setattr(cli, "_backend", lambda env_map: NewBackend())
    monkeypatch.setattr(cli.procman, "stop_host_services", lambda name: None)
    monkeypatch.setattr(cli.procman, "restart_host_services", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli.procman, "stop_gateway", lambda: None)
    monkeypatch.setattr(cli.procman, "stop_ingress", lambda: None)
    monkeypatch.setattr(cli.procman, "start_ingress", lambda env_map, home_dir: 1)
    monkeypatch.setattr(cli, "_start_relay", lambda env_map: 0)
    monkeypatch.setattr(cli, "_await_ingress_url", lambda env_map: None)
    monkeypatch.setattr(cli, "_write_manifest", lambda profile, name, env_map: None)
    monkeypatch.setattr(cli, "_cleanup_logs", lambda: None)


def test_migration_stops_tunnels_even_when_toolbox_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Туннели переживают toolbox: tunnels_stop обязан вызываться и при
    toolbox_state=missing — иначе cloudflared/relay старого backend уходили сиротами."""
    stopped: list[str] = []
    _arm_migration(monkeypatch, tmp_path, "missing", stopped)
    assert cli.apply_use("alpha") == 0
    assert "tunnels" in stopped
    assert "toolbox" in stopped


def test_migration_warns_when_stop_unverified(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    """Stop-API ничего не возвращают: выживший toolbox обязан громко логироваться."""
    stopped: list[str] = []
    _arm_migration(monkeypatch, tmp_path, "running", stopped)
    assert cli.apply_use("alpha") == 0
    err = capsys.readouterr().err
    assert "не остановился" in err


# --- items 5/6: WSL state-dir и login-shell ---------------------------------------


def test_wsl_toolbox_up_uses_linux_state_dir_and_login_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    backend = runtime.WslBackend({"PROJECT_DIR": "D:\\proj"}, "Ubuntu")
    monkeypatch.setattr(backend, "_bridge_installed", lambda: True)
    monkeypatch.setattr(backend, "toolbox_stop", lambda: None)
    monkeypatch.setattr(procman, "_free_port", lambda port, markers: None)
    monkeypatch.setattr(procman, "_write_entries", lambda path, entries: None)

    spawned: list[list[str]] = []

    def fake_spawn(argv, **kwargs):
        spawned.append(list(argv))
        return 1234

    monkeypatch.setattr(hostos, "spawn", fake_spawn)
    monkeypatch.setattr(runtime.hostos, "spawn", fake_spawn)
    monkeypatch.setattr(hostos, "create_time", lambda pid: 1.0)

    assert backend.toolbox_up() == 0
    assert spawned, "toolbox spawn не вызван"
    argv = spawned[0]
    assert "-lc" in argv, "daemon start обязан идти через login-shell (nvm инициализирует PATH в профиле)"
    script = argv[-1]
    assert 'OPENCODE_MCP_STATE_DIR="$HOME/.devbox/state"' in script
    assert "/mnt/c" not in script.split("OPENCODE_MCP_STATE_DIR", 1)[1].split()[0]
    assert "\\.devbox" not in script.split("OPENCODE_MCP_STATE_DIR", 1)[1].split()[0]


# --- item 9: env-ярусы -------------------------------------------------------------


def test_child_env_whitelist_includes_corporate_toolchain_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "GIT_SSH_COMMAND"):
        monkeypatch.setenv(key, "x")
    env = childproc.base_child_env()
    for key in ("DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "GIT_SSH_COMMAND"):
        assert env.get(key) == "x"


def test_proxy_vars_only_in_infra_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://user:pass@proxy:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@proxy:8080")
    base = childproc.base_child_env()
    assert "HTTP_PROXY" not in base and "HTTPS_PROXY" not in base
    infra = childproc.infra_child_env()
    assert infra.get("HTTP_PROXY") == "http://user:pass@proxy:8080"
    assert infra.get("HTTPS_PROXY") == "http://user:pass@proxy:8080"


# --- item 10: inert runner_port ------------------------------------------------------


def test_inert_runner_port_no_hostmcp_collision() -> None:
    """Без runner_commands runner не стартует: runner_port не резервирует порты
    и hostmcp на том же порту коллизией не считается."""
    profile = profiles.Profile(host_access="diag", host_mcp_port=8801, runner_port=8801, runner_commands=())
    assert not any("R45" in problem for problem in profiles.validate(profile))


def test_active_runner_port_still_collides_hostmcp() -> None:
    command = profiles.RunnerCommand(name="x", cmd="echo hi")
    profile = profiles.Profile(host_access="diag", host_mcp_port=8801, runner_port=8801, runner_commands=(command,))
    assert any("R45" in problem for problem in profiles.validate(profile))


# --- item 11: malformed URL probe -----------------------------------------------------


def test_probe_http_malformed_url_returns_failure() -> None:
    assert netprobe.probe_http("http://[::1", None, timeout=0.5) == 0
    assert netprobe.probe_http("not a url at all:://x", None, timeout=0.5) == 0


# --- item 12: watchdog single-instance lock --------------------------------------------


def test_watchdog_single_instance_lock_contended(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(procman, "watchdog_pids_path", lambda: tmp_path / "wd" / "pids.txt")
    # scan машинно-глобален: без изоляции тест находит production-watchdog
    monkeypatch.setattr(watchdog, "_scan_sibling_watchdog", lambda: None)
    lock_path = tmp_path / "wd" / "watchdog-instance.lock"
    lock_path.parent.mkdir(parents=True)
    log_path = tmp_path / "watchdog.log"
    with hostos.action_lock(lock_path, timeout=1.0):
        assert watchdog._acquire_single_instance(log_path) is False
    # Без конкурента acquisition проходит и записывает pidfile.
    assert watchdog._acquire_single_instance(log_path) is True
    entries = procman._read_entries(tmp_path / "wd" / "pids.txt")
    assert entries and entries[0][0] == os.getpid()
