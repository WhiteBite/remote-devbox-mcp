"""Security-гейты host-mcp: backend auth, file-read allowlist, clean_temp, аудит."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time

import pytest
import rdm.hostmcp.__main__ as hostmcp
from rdm.redact import redact_text


def _call(server, name, args):
    async def go():
        result = await server.call_tool(name, args)
        return result.content[0].text

    return asyncio.run(go())


def test_authorization_exact_bearer_token():
    assert hostmcp._authorization_valid("Bearer secret", "secret")
    assert hostmcp._authorization_valid("bearer secret", "secret")
    assert not hostmcp._authorization_valid(None, "secret")
    assert not hostmcp._authorization_valid("", "secret")
    assert not hostmcp._authorization_valid("Bearer wrong", "secret")
    assert not hostmcp._authorization_valid("Bearer secret", "")
    assert not hostmcp._authorization_valid("Token secret", "secret")


def test_asgi_auth_rejects_before_dispatch_and_accepts_valid_token():
    reached = []

    async def app(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    wrapped = hostmcp._BearerAuthASGI(app, "secret")

    async def request(headers):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
        await wrapped(scope, receive, send)
        return messages

    async def scenario():
        missing = await request([])
        wrong = await request([(b"authorization", b"Bearer wrong")])
        valid = await request([(b"authorization", b"Bearer secret")])
        return missing, wrong, valid

    missing, wrong, valid = asyncio.run(scenario())
    assert missing[0]["status"] == 401
    assert wrong[0]["status"] == 401
    assert json.loads(missing[1]["body"])["error"] == "unauthorized"
    assert valid[0]["status"] == 200
    assert reached == ["/mcp"]


def test_streamable_http_app_auth_end_to_end(monkeypatch, tmp_path):
    from starlette.testclient import TestClient

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    app = hostmcp.build_http_app(hostmcp.make_server("diag"), 8802, "secret")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    with TestClient(app) as client:
        missing = client.post("/mcp", json=payload, headers={"host": "127.0.0.1:8802"})
        wrong = client.post(
            "/mcp",
            json=payload,
            headers={"host": "127.0.0.1:8802", "authorization": "Bearer wrong"},
        )
        valid = client.post(
            "/mcp",
            json=payload,
            headers={"host": "127.0.0.1:8802", "authorization": "Bearer secret"},
        )
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert missing.json()["error"] == "unauthorized"
    # 200 означает именно прохождение auth-gate; ошибка параметров initialize
    # уже относится к MCP-протоколу, а не к bearer-валидации.
    assert valid.status_code == 200


def test_main_refuses_missing_hostmcp_token(monkeypatch):
    monkeypatch.delenv("HOSTMCP_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        hostmcp.main()


def test_file_read_allows_only_active_project_file(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "note.txt"
    target.write_text("hello", encoding="utf-8")
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(project))
    result = hostmcp._read_file_secure(str(target), 4096)
    assert result["text"] == "hello"

    monkeypatch.delenv("HOSTMCP_PROJECT_DIR", raising=False)
    with pytest.raises(ValueError, match="вне разрешённых корней"):
        hostmcp._read_file_secure(str(target), 4096)


def test_file_read_rejects_ads_colon(monkeypatch, tmp_path):
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="alternate data streams"):
        hostmcp._read_file_secure(str(tmp_path / "a.txt") + ":hidden", 4096)


def test_file_read_rejects_deny_mount_fragment(monkeypatch, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    target = blocked / "a.txt"
    target.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("HOSTMCP_DENY_MOUNTS", "blocked:other-fragment")
    with pytest.raises(ValueError, match="deny-mount|секретная зона"):
        hostmcp._read_file_secure(str(target), 4096)


def test_file_read_rejects_secret_zone_inside_project(monkeypatch, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    target = ssh / "config"
    target.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="секретная зона"):
        hostmcp._read_file_secure(str(target), 4096)


def test_file_read_rejects_hardlink_when_nlink_visible(monkeypatch, tmp_path):
    if not hasattr(os, "link"):
        pytest.skip("os.link недоступен на платформе")
    original = tmp_path / "original.txt"
    hardlink = tmp_path / "hardlink.txt"
    original.write_text("x", encoding="utf-8")
    os.link(original, hardlink)
    if hardlink.stat().st_nlink < 2:
        pytest.skip("FS не сообщает st_nlink для hardlink")
    monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="hardlink"):
        hostmcp._read_file_secure(str(hardlink), 4096)


@pytest.mark.skipif(sys.platform != "win32", reason="создание настоящего junction требует Windows")
def test_file_read_rejects_junction_component(monkeypatch, tmp_path):
    project = tmp_path / "project"
    real = project / "real"
    real.mkdir(parents=True)
    (real / "a.txt").write_text("x", encoding="utf-8")
    junction = project / "jlink"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(real)], capture_output=True, check=True)
    try:
        monkeypatch.setenv("HOSTMCP_PROJECT_DIR", str(project))
        with pytest.raises(ValueError, match="junction|symlink"):
            hostmcp._read_file_secure(str(junction / "a.txt"), 4096)
    finally:
        os.rmdir(junction)


def test_clean_temp_never_touches_top_level_rdm_entries(tmp_path):
    old = time.time() - 3 * 86400
    ordinary = tmp_path / "ordinary.tmp"
    ordinary.write_bytes(b"x")
    infra = tmp_path / "rdm-test"
    infra.mkdir()
    infra_file = infra / "audit.log"
    infra_file.write_bytes(b"audit")
    for path in (ordinary, infra_file):
        os.utime(path, (old, old))

    dry = hostmcp._clean_temp_tree(tmp_path, 1, True)
    assert dry["files_matched"] == 1
    real = hostmcp._clean_temp_tree(tmp_path, 1, False)
    assert real["files_deleted"] == 1
    assert not ordinary.exists()
    assert infra_file.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="создание настоящего junction требует Windows")
def test_clean_temp_does_not_descend_into_junction(tmp_path):
    old = time.time() - 3 * 86400
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_bytes(b"keep")
    os.utime(victim, (old, old))
    junction = tmp_path / "junction"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True, check=True)
    try:
        result = hostmcp._clean_temp_tree(tmp_path, 1, False)
        assert result["files_deleted"] == 0
        assert victim.exists()
    finally:
        os.rmdir(junction)
        shutil.rmtree(outside)


def test_service_control_critical_denylist_case_insensitive(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server = hostmcp.make_server("admin")
    for service in ("WinDefend", "windefend", "EVENTLOG", "vss"):
        out = json.loads(_call(server, "host_service_control", {"name": service, "action": "stop"}))
        assert "критическая служба" in out["error"]


def test_mutating_tool_fails_closed_when_audit_write_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server = hostmcp.make_server("admin")
    monkeypatch.setattr(hostmcp, "_audit_event", lambda obj, run_dir: False)
    out = json.loads(_call(server, "host_clean_temp", {"older_than_days": "1", "dry_run": "true"}))
    assert out["error"] == "audit unavailable: mutating tool refused"


def test_audit_writes_completion_event(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server = hostmcp.make_server("admin")
    out = json.loads(_call(server, "host_service_control", {"name": "WinDefend", "action": "stop"}))
    assert "error" in out
    log = tmp_path / "rdm-hostmcp" / "audit.log"
    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
    completion = [event for event in events if event.get("kind") == "completion"]
    assert completion
    assert completion[-1]["tool"] == "host_service_control"
    assert completion[-1]["exit_kind"] == "validation_error"
    assert isinstance(completion[-1]["duration_ms"], int)


@pytest.mark.skipif(sys.platform != "win32", reason="IsUserAnAdmin существует только на Windows")
def test_is_elevated_uses_windows_admin_check(monkeypatch):
    import ctypes

    monkeypatch.setattr(ctypes.windll.shell32, "IsUserAnAdmin", lambda: 1)
    assert hostmcp._is_elevated() is True
    monkeypatch.setattr(ctypes.windll.shell32, "IsUserAnAdmin", lambda: 0)
    assert hostmcp._is_elevated() is False


def test_elevation_degrades_admin_to_diag(monkeypatch, capsys):
    monkeypatch.setattr(hostmcp, "_is_elevated", lambda: True)
    monkeypatch.delenv("HOSTMCP_ALLOW_ELEVATED", raising=False)
    assert hostmcp._effective_tier("admin") == "diag"
    assert "degrade" in capsys.readouterr().err.lower()
    monkeypatch.setenv("HOSTMCP_ALLOW_ELEVATED", "1")
    assert hostmcp._effective_tier("admin") == "admin"


def test_net_summary_has_no_mac_and_redacts_proxy_userinfo(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    adapters = [{
        "name": "Ethernet",
        "status": "Up",
        "ipv4": [{"address": "192.0.2.10", "prefix_length": 24}],
        "ipv6": [],
        "gateway": ["192.0.2.1"],
        "dns_servers": ["192.0.2.1"],
        "MacAddress": "AA-BB-CC-DD-EE-FF",
    }]
    proxy = {"ProxyEnable": 0, "AutoConfigURL": "http://user:pass@example.test/proxy.pac"}

    def fake_ps(script, timeout=20):
        if "Get-NetAdapter" in script:
            return {"exit_code": 0, "stdout": json.dumps(adapters), "stderr": ""}
        return {"exit_code": 0, "stdout": json.dumps(proxy), "stderr": ""}

    monkeypatch.setattr(hostmcp, "_ps", fake_ps)
    server = hostmcp.make_server("diag")
    out = json.loads(_call(server, "host_net_summary", {}))
    assert "mac" not in json.dumps(out).lower()
    assert out["proxy"]["AutoConfigURL"] == "http://example.test/proxy.pac"
    assert out["adapters"][0]["ipv4"][0]["address"] == "192.0.2.10"
    assert out["adapters"][0]["ipv4"][0]["mask"] == "255.255.255.0"


def test_ipconfig_fallback_parser_returns_minimal_adapter_shape():
    sample = """
Windows IP Configuration

Ethernet adapter Ethernet:

   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-FF
   IPv4 Address. . . . . . . . . . . : 192.0.2.10(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : 192.0.2.1
   DNS Servers . . . . . . . . . . . : 192.0.2.1
                                       198.51.100.1
"""
    adapters = hostmcp._parse_ipconfig_all(sample)
    assert adapters[0]["name"] == "Ethernet"
    assert adapters[0]["ipv4"] == [{"address": "192.0.2.10", "mask": "255.255.255.0"}]
    assert adapters[0]["gateway"] == ["192.0.2.1"]
    assert adapters[0]["dns_servers"] == ["192.0.2.1", "198.51.100.1"]
    assert "AA-BB" not in json.dumps(adapters)


def test_winget_commands_pin_official_source(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    calls = []

    def fake_run(argv, timeout=20, *, cwd=None):
        calls.append(argv)
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(hostmcp, "_run", fake_run)
    monkeypatch.setattr(hostmcp, "_winget_exe", lambda: r"C:\WindowsApps\winget.exe")
    server = hostmcp.make_server("admin")
    out = json.loads(_call(server, "host_package_install", {"package_id": "Git.Git", "version": ""}))
    assert out["exit_code"] == 0
    argv = calls[-1]
    assert argv[argv.index("--source") + 1] == "winget"
    assert "msstore" not in argv


def test_redact_catches_json_and_machine_token_shapes():
    assert "abc123" not in redact_text('{"token":"abc123"}')
    token = "ghp_" + "a" * 24
    assert token not in redact_text(f"clone with {token}")
    pat = "github_pat_" + "a" * 24
    assert pat not in redact_text(pat)
    akia = "AKIA" + "A" * 16
    assert akia not in redact_text(akia)
    slack = "xoxb-" + "a" * 12
    assert slack not in redact_text(slack)
