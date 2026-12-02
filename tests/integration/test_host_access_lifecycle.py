"""Host-access lifecycle integration tests: real hostmcp processes where possible.

The spawn path is `procman.restart_host_services` — the same machinery
`cli._host_access enable` reaches through apply_use. MCP wire checks go through
the real auth-proxy + backend pair; docker/compose is deliberately not involved
(host-access is host processes, not containers).

Assumption about the parallel CLI work: `cli._host_access` keeps the
(action, tier, confirm) signature and the enable preflight for an occupied
port fails before the profile file is mutated.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import pathlib
import socket
import sys
import tempfile
import time

import pytest
from rdm import cli, netprobe, ports, procman
from rdm.profiles import Profile
from rdm.render import build_manifest

HOME_DIR = pathlib.Path(__file__).resolve().parents[2] / "home"
HOSTMCP_TEST_TOKEN = "integration-hostmcp-token"

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="host-mcp v1 is Windows-only")


def _ephemeral_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ephemeral_pair() -> int:
    """Порт p, где и p, и p+1 реально биндятся: backend живёт на port+1, а
    занятость второго порта иначе обнаруживается только в дочернем uvicorn
    (WSAEACCES от TIME_WAIT клиентских пробников в ephemeral-диапазоне)."""
    for _ in range(20):
        port = _ephemeral_port()
        try:
            with socket.socket() as first, socket.socket() as second:
                first.bind(("127.0.0.1", port))
                second.bind(("127.0.0.1", port + 1))
                return port
        except OSError:
            continue
    return _ephemeral_port()


def _isolate_tempdir(monkeypatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def _can_connect(port: int) -> bool:
    return netprobe.can_connect(port, timeout=0.4)


def _wait(predicate, timeout: float = 10.0, interval: float = 0.15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _hostmcp_profile(port: int, tier: str = "diag", tmp_path: pathlib.Path | None = None) -> Profile:
    base = Profile(
        project_dir=str(tmp_path or pathlib.Path.cwd()),
        host_access=tier,
        host_mcp_port=port,
    )
    return ports.with_hostmcp_service(base)


@pytest.fixture()
def hostmcp_pair(monkeypatch, tmp_path):
    """Real hostmcp backend + auth-proxy pair on an ephemeral port."""
    _isolate_tempdir(monkeypatch, tmp_path)
    # аудит ребёнка не должен писаться в реальный %LOCALAPPDATA% оператора
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    # перебираем пары портов: запуск может проиграть гонку за ephemeral-порт
    # (TIME_WAIT чужих клиентских сокетов — не дефект кода)
    last_report: list[str] = []
    port = 0
    for _attempt in range(3):
        port = _ephemeral_pair()
        profile = _hostmcp_profile(port, "diag", tmp_path)
        assert profile.host_services, "with_hostmcp_service did not add the hostmcp service"
        last_report = procman.restart_hostmcp(profile, "ha-itest", HOME_DIR, HOSTMCP_TEST_TOKEN)
        if _wait(lambda p=port: _can_connect(p) and _can_connect(p + 1), timeout=10.0):
            break
        procman.stop_host_services("ha-itest")
        procman.kill_hostmcp_processes(port)
    else:
        pytest.fail(f"hostmcp pair never listened after 3 attempts: {last_report}")
    report = last_report
    try:
        yield port, report
    finally:
        procman.stop_host_services("ha-itest")
        procman.kill_hostmcp_processes(port)
        _wait(lambda: not _can_connect(port), timeout=5.0)


def _mcp_post(port: int, message: dict, token: str = "", session: str = "") -> tuple[int, dict, bytes]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["Mcp-Session-Id"] = session
    body = json.dumps(message).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("POST", "/mcp", body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        conn.close()


def _parse_rpc_payload(raw: bytes) -> dict:
    """Streamable-http отвечает либо JSON, либо SSE-кадром `data: {json}`."""
    text = raw.decode("utf-8", errors="replace")
    stripped = text.strip()
    if stripped.startswith("{"):
        return json.loads(stripped)
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            if payload.startswith("{"):
                return json.loads(payload)
    raise AssertionError(f"no JSON-RPC payload in response: {text[:200]}")


def _initialize(port: int, token: str) -> tuple[str, dict]:
    status, headers, data = _mcp_post(
        port,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "integration-test", "version": "0"},
            },
        },
        token=token,
    )
    assert status == 200, f"initialize status {status}: {data[:200]}"
    payload = _parse_rpc_payload(data)
    session = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id") or ""
    return session, payload


def _notify_initialized(port: int, token: str, session: str) -> None:
    _mcp_post(
        port,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        token=token,
        session=session,
    )


def _tools_list(port: int, token: str, session: str) -> list[str]:
    status, _, data = _mcp_post(
        port,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        token=token,
        session=session,
    )
    assert status == 200, f"tools/list status {status}: {data[:200]}"
    payload = _parse_rpc_payload(data)
    tools = payload.get("result", {}).get("tools", [])
    return [tool["name"] for tool in tools]


@WINDOWS_ONLY
def test_enable_diag_spawns_hostmcp_pair_listening(hostmcp_pair):
    port, report = hostmcp_pair
    assert _can_connect(port), "auth-proxy port is not listening"
    assert _can_connect(port + 1), "hostmcp backend port (port+1) is not listening"
    assert not any("FAILED" in line for line in report), f"spawn report has failures: {report}"


@WINDOWS_ONLY
def test_proxy_initialize_401_without_token_and_ok_with_token(hostmcp_pair):
    port, _ = hostmcp_pair
    status, _, data = _mcp_post(
        port,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
        },
    )
    assert status == 401, f"expected 401 without token, got {status}: {data[:200]}"

    session, payload = _initialize(port, HOSTMCP_TEST_TOKEN)
    assert payload.get("result"), f"initialize without result: {payload}"
    server_info = payload["result"].get("serverInfo", {})
    assert server_info.get("name") == "devbox-host"
    assert session, "initialize must return an Mcp-Session-Id header"


@WINDOWS_ONLY
def test_diag_tier_tools_list_has_search_but_no_admin_or_shell(hostmcp_pair):
    port, _ = hostmcp_pair
    session, _ = _initialize(port, HOSTMCP_TEST_TOKEN)
    _notify_initialized(port, HOSTMCP_TEST_TOKEN, session)
    names = _tools_list(port, HOSTMCP_TEST_TOKEN, session)

    assert "host_package_search" in names
    assert "host_system_info" in names
    for mutating in ("host_package_install", "host_package_remove", "host_clean_temp", "host_service_control"):
        assert mutating not in names, f"{mutating} must not be exposed in diag tier"
    for shell in ("host_shell_open", "host_shell_exec", "host_shell_close"):
        assert shell not in names, f"{shell} requires explicit host_shell_enabled opt-in"


@WINDOWS_ONLY
def test_disable_kills_processes_and_manifest_drops_host_access(hostmcp_pair, tmp_path):
    port, _ = hostmcp_pair

    killed = procman.kill_hostmcp_processes(port)
    assert killed, "kill_hostmcp_processes returned no pids"
    assert _wait(lambda: not _can_connect(port) and not _can_connect(port + 1), timeout=5.0), (
        "hostmcp ports still answering after kill"
    )

    off_profile = Profile(project_dir=str(tmp_path), host_access="off", host_mcp_port=port)
    manifest = build_manifest(off_profile, "ha-itest", "https://example.trycloudflare.com", "standard")
    assert "host_access" not in manifest, "rendered manifest must drop host_access when tier is off"
    assert not any(ep.get("port") == port for ep in manifest["endpoints"])

    diag_profile = dataclasses.replace(off_profile, host_access="diag")
    diag_manifest = build_manifest(diag_profile, "ha-itest", "https://example.trycloudflare.com", "standard")
    assert diag_manifest["host_access"]["tier"] == "diag"


def _cli_setup(monkeypatch, tmp_path: pathlib.Path, host_access: str = "off") -> pathlib.Path:
    """Минимальный cli-контур для _host_access: профиль + .env, apply_use замокан."""
    projects = tmp_path / "projects"
    projects.mkdir()
    (tmp_path / "proj").mkdir()
    (projects / "ha.json").write_text(
        json.dumps(
            {
                "project_dir": str(tmp_path / "proj"),
                "git_name": "agent",
                "git_email": "agent@example.test",
                "mode": "standard",
                "host_access": host_access,
                "host_services": [],
                "allowed_ports": [1],
            }
        ),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("ACTIVE_PROFILE=ha\nMCP_PUBLIC_TOKEN=public-token\n", encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(cli, "ENV_FILE", env_path)
    monkeypatch.setattr(cli, "OVERRIDE_FILE", tmp_path / "override.yml")
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "manifest.json")
    monkeypatch.setattr(cli, "apply_use", lambda name, *a, **k: 0)
    return projects / "ha.json"


def test_occupied_port_preflight_fails_before_profile_mutation(monkeypatch, tmp_path, capsys):
    """Порт host-mcp занят чужим процессом: enable обязан отказать ДО правки профиля."""
    profile_path = _cli_setup(monkeypatch, tmp_path, host_access="off")
    before = profile_path.read_bytes()

    port = ports.DEFAULT_HOSTMCP_PORT
    squatter = socket.socket()
    try:
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", port))
        squatter.listen(1)
    except OSError:
        squatter.close()
        pytest.skip(f"port {port} is already occupied on this machine")
    try:
        rc = cli._host_access("enable", "diag", False)
    finally:
        squatter.close()

    assert rc != 0, "enable must fail when the hostmcp port is occupied by a foreign process"
    assert profile_path.read_bytes() == before, "profile must not be mutated when preflight fails"
    capsys.readouterr()  # не даём выводу провиснуть в других тестах


def test_handoff_block_contains_hostmcp_lines_when_tier_enabled(monkeypatch, tmp_path):
    """Cockpit handoff: тот же chat_block, что у CLI — с HOST_MCP_URL/HOSTMCP_TOKEN."""
    from rdm.ui import server as ui_server

    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "ha.json").write_text(
        json.dumps({"project_dir": str(tmp_path), "host_access": "diag", "host_mcp_port": 8811}),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text(
        "ACTIVE_PROFILE=ha\n"
        "RELAY_URL=https://relay.example.test\n"
        "HOSTMCP_TOKEN=hostmcp-secret-token\n"
        "MCP_BEARER_TOKEN=bridge-token\n"
        "INGRESS_TOKEN=ingress-token\n"
        "MCP_PUBLIC_TOKEN=public-token\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setattr(cli, "ENV_FILE", env_path)

    block = ui_server._handoff_payload(reveal=True)["handoff"]
    assert "HOST_MCP_URL=https://relay.example.test/p/8811/mcp" in block
    assert "HOSTMCP_TOKEN=hostmcp-secret-token" in block

    # tier off — поверхность наружу не рекламируется вовсе
    (projects / "ha.json").write_text(
        json.dumps({"project_dir": str(tmp_path), "host_access": "off", "host_mcp_port": 8811}),
        encoding="utf-8",
    )
    block_off = ui_server._handoff_payload(reveal=True)["handoff"]
    assert "HOST_MCP_URL" not in block_off
    assert "HOSTMCP_TOKEN" not in block_off
