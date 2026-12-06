"""host-mcp: tier split, валидация аргументов, wiring в профиль/порты/манифест."""

import asyncio
import dataclasses

import sys

import pytest
from rdm import ports, profiles, render
from rdm.hostmcp.__main__ import _HOSTNAME_RE, _PACKAGE_ID_RE, _validate, make_server


def _tools(server):
    async def go():
        return {tool.name for tool in await server.list_tools()}

    return asyncio.run(go())


def _call(server, name, args):
    async def go():
        result = await server.call_tool(name, args)
        return result.content[0].text

    return asyncio.run(go())


def test_diag_tier_has_no_mutating_tools():
    tools = _tools(make_server("diag"))
    assert "host_system_info" in tools
    assert "host_net_test" in tools
    assert "host_package_install" not in tools
    assert "host_clean_temp" not in tools
    assert "host_service_control" not in tools


def test_admin_tier_adds_mutating_tools():
    tools = _tools(make_server("admin"))
    assert "host_package_install" in tools
    assert "host_package_remove" in tools
    assert "host_clean_temp" in tools
    assert "host_service_control" in tools


def test_unknown_tier_is_diag_only():
    tools = _tools(make_server("bogus"))
    assert "host_package_install" not in tools


@pytest.mark.parametrize("bad", ["x;whoami", "$(id)", "a`b", "host|cat", "--evil", "a b", ""])
def test_hostname_validation_rejects_injection(bad):
    with pytest.raises(ValueError):
        _validate(_HOSTNAME_RE, bad, "target")


@pytest.mark.parametrize("bad", ["x;rm", "pkg`id`", "a|b", "--scope", "", " space start"])
def test_package_id_validation_rejects_injection(bad):
    with pytest.raises(ValueError):
        _validate(_PACKAGE_ID_RE, bad, "package_id")


@pytest.mark.parametrize("ok", ["Git.Git", "Microsoft.PowerToys", "some-app_1.2"])
def test_package_id_accepts_realistic(ok):
    assert _validate(_PACKAGE_ID_RE, ok, "package_id") == ok


def test_net_test_rejects_malicious_target():
    server = make_server("diag")
    out = _call(server, "host_net_test", {"target": "x;whoami", "count": "1"})
    assert "error" in out
    assert "whoami" not in out.split("error")[0]


def test_package_install_rejects_bad_id():
    server = make_server("admin")
    out = _call(server, "host_package_install", {"package_id": "x;format c:", "version": ""})
    assert "error" in out


def test_clean_temp_default_is_dry_run():
    server = make_server("admin")
    out = _call(server, "host_clean_temp", {"older_than_days": "0", "dry_run": "true"})
    assert "dry_run" in out and "true" in out.lower()
    # нижняя граница — 1 день; dry-run отчитывается files_matched, а не files_deleted
    assert '"older_than_days": 1' in out
    assert "files_matched" in out
    assert "files_deleted" not in out


def test_profile_validation_rejects_bad_tier():
    profile = dataclasses.replace(profiles.Profile(), host_access="bogus")
    problems = profiles.validate(profile)
    assert any("R42" in problem for problem in problems)


def test_hostmcp_service_wiring():
    profile = dataclasses.replace(profiles.Profile(), host_access="diag", project_dir="D:/x")
    augmented = ports.with_hostmcp_service(profile)
    service = augmented.host_services[-1]
    assert service.port == ports.DEFAULT_HOSTMCP_PORT
    assert service.auth == "bearer"
    policy = ports.compute_port_policy(profile)
    assert ports.DEFAULT_HOSTMCP_PORT in policy.self_authed
    assert not ports.is_port_allowed(policy, ports.DEFAULT_HOSTMCP_PORT)


def test_off_tier_adds_nothing():
    profile = profiles.Profile()
    assert ports.with_hostmcp_service(profile).host_services == ()
    assert ports.DEFAULT_HOSTMCP_PORT not in ports.compute_port_policy(profile).self_authed
    manifest = render.build_manifest(profile, "t", "https://x", "standard")
    assert "host_access" not in manifest


def test_manifest_and_handoff_advertise_host_access():
    profile = dataclasses.replace(profiles.Profile(), host_access="admin", project_dir="D:/x")
    augmented = ports.with_hostmcp_service(profile)
    manifest = render.build_manifest(augmented, "t", "https://x", "standard")
    section = manifest["host_access"]
    assert section["tier"] == "admin"
    assert section["port"] == ports.DEFAULT_HOSTMCP_PORT
    assert "host_package_install" in section["tools"]
    assert "host_system_info" in section["tools"]
    endpoint = [e for e in manifest["endpoints"] if e["port"] == ports.DEFAULT_HOSTMCP_PORT]
    assert endpoint, "endpoint для host-mcp обязан быть в манифесте"
    handoff = render.render_agents_md(augmented, "t", "", "standard", "")
    assert "## Host access" in handoff


def test_diag_manifest_hides_admin_tools():
    profile = dataclasses.replace(profiles.Profile(), host_access="diag", project_dir="D:/x")
    manifest = render.build_manifest(ports.with_hostmcp_service(profile), "t", "https://x", "standard")
    assert "host_package_install" not in manifest["host_access"]["tools"]
    assert "host_net_test" in manifest["host_access"]["tools"]


def test_decode_trims_incomplete_utf8_tail():
    """Обрезка по лимиту посередине '€' (3 байта) — не весь файл в cp866."""
    from rdm.hostmcp.__main__ import _decode

    payload = "€" * 100
    raw = payload.encode("utf-8")[:-1]  # хвост последнего символа отрезан
    decoded = _decode(raw)
    assert decoded == "€" * 99
    # обрезка после первого байта последовательности
    raw2 = payload.encode("utf-8")[:-2]
    assert _decode(raw2) == "€" * 99


def test_decode_utf16_variants():
    from rdm.hostmcp.__main__ import _decode

    bom_text = "привет мир"
    assert _decode(bom_text.encode("utf-16")) == bom_text
    # UTF-16LE без BOM — детект по плотным NUL
    le = "hello world test".encode("utf-16-le")
    assert _decode(le) == "hello world test"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only console/shim behaviour; covered by the windows CI leg")
def test_decode_cp866_still_works():
    from rdm.hostmcp.__main__ import _decode

    # cp866-вывод консольной утилиты: байты невалидны в utf-8 в середине данных
    raw = "output: привет".encode("cp866")
    decoded = _decode(raw)
    assert "привет" in decoded


def test_run_timeout_kills_process_tree(monkeypatch):
    """subprocess.run(timeout) убивал только прямого ребёнка — теперь kill_tree."""
    import subprocess as sp

    from rdm import hostos
    from rdm.hostmcp import __main__ as hostmcp

    killed: list[int] = []

    class FakeProc:
        """wait-based интерфейс reap_with_deadline: первый wait висит до timeout,
        после kill_tree ребёнок умирает; pipe'ы пустые, но дренируемые."""
        pid = 4242
        returncode = None
        calls = 0

        def __init__(self):
            import io

            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise sp.TimeoutExpired(cmd=["x"], timeout=timeout)
            self.returncode = -9
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(hostmcp.subprocess, "Popen", lambda *a, **kw: FakeProc())
    monkeypatch.setattr(hostos, "kill_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(hostmcp, "hostos", hostos)
    result = hostmcp._run(["winget", "install", "x"], timeout=1)
    assert result["exit_code"] == 124
    assert killed == [4242]


def test_clean_temp_reports_caps(tmp_path):
    from rdm.hostmcp.__main__ import _SCAN_CAP, _clean_temp_tree

    # малое дерево — лимиты не сработали, поля присутствуют и честны
    old = tmp_path / "old.txt"
    old.write_bytes(b"x" * 100)
    import os

    old_time = 1_000_000_000
    os.utime(old, (old_time, old_time))
    result = _clean_temp_tree(tmp_path, 1, True)
    assert result["scan_limit_hit"] is False
    assert result["skipped_by_cap"] == 0
    assert result["truncated"] is False
    assert result["bytes_total"] == 100
    assert result["files_matched"] == 1

    # лимит сработал: подменяем cap и проверяем честный репорт
    import rdm.hostmcp.__main__ as hostmcp

    monkeypatch_cap = 2
    original = hostmcp._SCAN_CAP
    hostmcp._SCAN_CAP = monkeypatch_cap
    try:
        for i in range(5):
            f = tmp_path / f"f{i}.txt"
            f.write_bytes(b"x")
            os.utime(f, (old_time, old_time))
        capped = _clean_temp_tree(tmp_path, 1, True)
    finally:
        hostmcp._SCAN_CAP = original
    assert capped["scan_limit_hit"] is True
    assert capped["truncated"] is True
    assert capped["skipped_by_cap"] > 0
    assert capped["files_scanned"] <= monkeypatch_cap
    assert _SCAN_CAP == 20000
