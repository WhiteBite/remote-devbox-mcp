"""host-mcp: tier split, валидация аргументов, wiring в профиль/порты/манифест."""

import asyncio
import dataclasses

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
    out = _call(server, "host_clean_temp", {"older_than_days": "9999", "dry_run": "true"})
    assert "dry_run" in out and "true" in out.lower()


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
