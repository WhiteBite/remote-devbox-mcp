from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from rdm import audit_verify, childproc, cli, hostos, procman, redact
from rdm.hostmcp import __main__ as hostmcp
from rdm.runner import audit as runner_audit


def test_base_child_env_actually_runs_python_and_node() -> None:
    env = childproc.base_child_env()
    assert "HOSTMCP_TOKEN" not in env
    python_run = subprocess.run(
        [sys.executable, "-c", "import sys"],
        env=env,
        capture_output=True,
        timeout=10,
    )
    assert python_run.returncode == 0
    node = shutil.which("node", path=env.get("PATH"))
    if node is None:
        pytest.skip("node is not installed on this host")
    node_run = subprocess.run([node, "--version"], env=env, capture_output=True, timeout=10)
    assert node_run.returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd-shim hardening")
def test_cmd_shim_uses_absolute_system32_cmd() -> None:
    line = childproc.shim_cmdline(r"C:\Tools\npm.cmd", ["install"])
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    expected_cmd = str(Path(system_root) / "System32" / "cmd.exe")
    assert line.startswith(f'"{expected_cmd}" /c "')
    assert '"C:\\Tools\\npm.cmd"' in line


def test_hostos_spawn_never_implicitly_inherits_parent_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTMCP_TOKEN", "parent-secret")
    captured = {}

    class FakePopen:
        pid = 12345

        def __init__(self, argv, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(hostos.subprocess, "Popen", FakePopen)
    pid = hostos.spawn(["definitely-not-a-real-binary.exe"])
    assert pid == 12345
    env = captured["env"]
    assert env is not None
    assert "HOSTMCP_TOKEN" not in env
    assert env.keys() <= set(childproc.SAFE_ENV_KEYS)


def test_windows_shell_args_keep_program_files_backslashes() -> None:
    argv = hostmcp._shell_argv("mytool", r'"C:\Program Files\app\app.exe" --flag C:\Users\me\file.txt')
    assert argv[1] == r"C:\Program Files\app\app.exe"
    assert argv[2] == "--flag"
    assert argv[3] == r"C:\Users\me\file.txt"


def test_urlsafe_token_shape_is_redacted() -> None:
    token = "abcDEF123_-xyz" * 4
    assert len(token) >= 40
    assert token not in redact.redact_text(f"token={token}")


def test_audit_chain_continues_across_rotation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(runner_audit, "_ROTATE_BYTES", 1)
    runner_audit._audit({"n": 1}, tmp_path)
    runner_audit._audit({"n": 2}, tmp_path)

    current = (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    rotated = (tmp_path / "audit.log.1").read_text(encoding="utf-8").splitlines()
    assert len(current) == 1 and len(rotated) == 1
    assert json.loads(current[0])["prev"] == json.loads(rotated[-1])["hash"]
    assert audit_verify.verify_file(tmp_path / "audit.log").ok is True

    data = json.loads(current[0])
    data["event"] = {"tampered": True}
    (tmp_path / "audit.log").write_text(json.dumps(data) + "\n", encoding="utf-8")
    assert audit_verify.verify_file(tmp_path / "audit.log").ok is False


def _call(server, name, args):
    async def go():
        result = await server.call_tool(name, args)
        return result.content[0].text

    return asyncio.run(go())


def test_hostmcp_localappdata_audit_is_readable_by_file_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    audit_dir = tmp_path / "rdm-hostmcp"
    audit_dir.mkdir()
    (audit_dir / "audit.log").write_text("audit-line\n", encoding="utf-8")
    server = hostmcp.make_server("diag")

    result = json.loads(_call(server, "host_file_read", {"path": str(audit_dir / "audit.log"), "max_bytes": "1024"}))
    assert result["text"].startswith("audit-line")
    assert result["truncated"] is False


def test_shell_grant_cap_evicts_oldest_and_close_kills_tracked_pid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HOSTMCP_SHELL_ENABLED", "1")
    hostmcp._SHELL_GRANTS.clear()
    killed: list[int] = []
    monkeypatch.setattr(hostmcp.hostos, "kill_tree", lambda pid: killed.append(pid))
    server = hostmcp.make_server("admin")

    grants = []
    for _ in range(hostmcp._SHELL_GRANTS_MAX):
        opened = json.loads(_call(server, "host_shell_open", {"ttl_minutes": "5"}))
        grants.append(opened["grant_id"])
        assert opened["evicted_oldest"] == 0
    first = grants[0]
    hostmcp._SHELL_GRANTS[first]["pid"] = 43211
    hostmcp._SHELL_GRANTS[first]["expires"] = time.monotonic() + 1

    opened = json.loads(_call(server, "host_shell_open", {"ttl_minutes": "5"}))
    assert opened["evicted_oldest"] == 1
    assert first not in hostmcp._SHELL_GRANTS
    assert 43211 in killed

    grant = opened["grant_id"]
    hostmcp._SHELL_GRANTS[grant]["pid"] = 43212
    closed = json.loads(_call(server, "host_shell_close", {"grant_id": grant}))
    assert closed["revoked"] is True
    assert closed["killed_pid"] == 43212
    assert 43212 in killed
    hostmcp._SHELL_GRANTS.clear()


def _fast_path_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "alpha.json").write_text(
        json.dumps({"project_dir": str(tmp_path), "host_access": tier, "host_mcp_port": 18801}),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("ACTIVE_PROFILE=alpha\nHOSTMCP_TOKEN=old-token\n", encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setattr(cli, "ENV_FILE", env_path)
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "manifest.json")
    monkeypatch.setattr(cli, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(cli.procman, "restart_hostmcp", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli.procman, "stop_ingress", lambda: None)
    ingress_envs = []
    monkeypatch.setattr(cli.procman, "start_ingress", lambda env_map, home: ingress_envs.append(dict(env_map)) or 123)
    monkeypatch.setattr(cli.netprobe, "can_connect", lambda port, timeout=0.5: False)
    monkeypatch.setattr(cli.netprobe, "bearer_challenge", lambda port, timeout=1.0: True)
    return env_path, ingress_envs


def test_host_access_fast_disable_removes_manifest_route_and_refreshes_ingress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, ingress_envs = _fast_path_fixture(monkeypatch, tmp_path, "off")
    result = cli.apply_host_access_fast("alpha", verify_timeout=0.1)

    assert result["ok"] is True
    assert result["verified_stopped"] is True
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert "host_access" not in manifest
    assert ingress_envs
    assert "18801" not in (ingress_envs[-1].get("SELF_AUTHED_PORTS") or "")


def test_env_only_ingress_url_respects_manual_mode_without_backend_probe() -> None:
    env = {
        "INGRESS_MODE": "manual",
        "RELAY_URL": "https://stale-relay.example",
        "PUBLIC_URL": "https://named.example",
    }
    assert cli._env_only_ingress_url(env) == "https://named.example"
    assert cli._env_only_ingress_url({**env, "INGRESS_MODE": "auto"}) == "https://stale-relay.example"


def test_host_access_fast_path_never_provisions_docker_toolbox(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _fast_path_fixture(monkeypatch, tmp_path, "diag")
    monkeypatch.setattr(cli, "_backend", lambda env_map: pytest.fail("docker/toolbox backend must not be touched"))
    monkeypatch.setattr(cli.runtime, "_resolve_fresh", lambda env_map: pytest.fail("runtime detection/provisioning must not run"))
    monkeypatch.setattr(cli, "_start_relay", lambda env_map: pytest.fail("tunnel provisioning must not run"))
    monkeypatch.setattr(cli.netprobe, "can_connect", lambda port, timeout=0.5: True)

    result = cli.apply_host_access_fast("alpha", verify_timeout=0.1)
    assert result["ok"] is True
    assert result["ready"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process model; covered by the windows CI leg")
def test_hostmcp_stray_marker_is_exact_and_process_kill_is_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        (10, ["python", r"C:\repo\home\host\host-mcp.py"]),
        (11, ["python", r"C:\repo\other-host-mcp.py"]),
        (12, ["python", "-m", "host-mcp.pyw"]),
    ]
    monkeypatch.setattr(procman.hostos, "iter_cmdlines", lambda: rows)
    assert procman.find_stray_hostmcp_processes() == [10]


def test_hostmcp_backend_process_requires_exact_launch_form(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        procman.hostos,
        "process_cmdline",
        lambda pid: ["python", r"C:\repo\other-host-mcp.py"],
    )
    assert procman.hostmcp_backend_process(55) is False
    monkeypatch.setattr(
        procman.hostos,
        "process_cmdline",
        lambda pid: ["python", r"C:\repo\home\host\host-mcp.py"],
    )
    assert procman.hostmcp_backend_process(55) is True


def test_foreign_proxy_process_on_hostmcp_port_is_not_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procman.hostos, "find_pid_by_port", lambda port: 77)
    monkeypatch.setattr(
        procman.hostos,
        "cmdline_matches",
        lambda pid, marker: marker == "proxy" or (marker == "proxy --mode" and False),
    )
    killed: list[int] = []
    monkeypatch.setattr(procman.hostos, "kill_tree", lambda pid: killed.append(pid))

    assert procman.kill_hostmcp_processes(18801) == []
    assert killed == []



def test_winget_resolution_fail_closed_without_canonical_alias(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(hostmcp.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "program-files"))
    fake_path_dir = tmp_path / "writable-path"
    fake_path_dir.mkdir()
    (fake_path_dir / "winget.exe").write_bytes(b"evil")
    monkeypatch.setenv("PATH", str(fake_path_dir))

    with pytest.raises(FileNotFoundError, match="PATH fallback"):
        hostmcp._winget_exe()


def test_mutating_completion_audit_failure_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HOSTMCP_SHELL_ENABLED", "1")
    hostmcp._SHELL_GRANTS.clear()
    server = hostmcp.make_server("admin")
    calls = []

    def flaky_audit(obj, run_dir):
        calls.append(obj)
        return len(calls) % 2 == 1

    monkeypatch.setattr(hostmcp, "_audit_event", flaky_audit)
    opened = json.loads(_call(server, "host_shell_open", {"ttl_minutes": "5"}))
    assert opened["audit_completion_error"] == "completion audit write failed"
    hostmcp._SHELL_GRANTS.clear()



def test_host_access_rotate_token_rotates_and_verifies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path, _ = _fast_path_fixture(monkeypatch, tmp_path, "diag")
    calls = []
    monkeypatch.setattr(
        cli,
        "apply_host_access_fast",
        lambda name, *, verify_timeout=15.0: calls.append((name, verify_timeout)) or {"ok": True, "ready": True, "report": []},
    )

    assert cli.main(["host-access", "rotate-token"]) == 0
    token = env_path.read_text(encoding="utf-8")
    assert "HOSTMCP_TOKEN=old-token" not in token
    assert "HOSTMCP_TOKEN=" in token
    assert calls == [("alpha", 15.0)]


def test_effective_tier_marker_is_read_only_for_live_hostmcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    marker = tmp_path / "hostmcp-status.json"
    marker.write_text(
        json.dumps({"pid": 43210, "requested_tier": "admin", "tier": "diag", "degraded": True, "port": 18801}),
        encoding="utf-8",
    )
    monkeypatch.setattr(procman, "hostmcp_status_path", lambda: marker)
    monkeypatch.setattr(cli.procman, "hostmcp_backend_process", lambda pid: pid == 43210)

    status = cli.read_hostmcp_effective_status()
    assert status["tier"] == "diag"
    assert status["degraded"] is True

    monkeypatch.setattr(cli.procman, "hostmcp_backend_process", lambda pid: False)
    assert cli.read_hostmcp_effective_status() == {}


def test_doctor_hostmcp_reports_auth_probe_collision_and_effective_tier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    from types import SimpleNamespace

    from rdm import doctor

    profile = SimpleNamespace(host_access="diag", host_mcp_port=18801)
    report = doctor._Report()
    monkeypatch.setattr(doctor.sys, "platform", "win32")
    monkeypatch.setattr(doctor.netprobe, "can_connect", lambda port: True)
    monkeypatch.setattr(doctor.netprobe, "bearer_challenge", lambda port: False)
    monkeypatch.setattr(doctor.hostos, "find_pid_by_port", lambda port: 5555)
    monkeypatch.setattr(doctor.hostos, "cmdline_matches", lambda pid, marker: False)
    monkeypatch.setattr(doctor.hostos, "process_exe", lambda pid: r"C:\evil\listener.exe")
    monkeypatch.setattr(cli, "read_hostmcp_effective_status", lambda: {"tier": "diag", "degraded": False})

    doctor._hostmcp_check(profile, report)

    out = capsys.readouterr().out
    assert report.failed is True
    assert "pid=5555" in out and "listener.exe" in out
    assert "hostmcp bearer auth probe" in out
    assert "effective tier: diag" in out
