import base64
import hashlib
import json
import pathlib
from dataclasses import replace

from rdm import ports
from rdm.envfile import _CANONICAL_ORDER
from rdm.profiles import ExposedMcp, HostService, Profile, RunnerCommand, Script, SetupCommand
from rdm.render import (
    build_manifest,
    build_setup_script,
    env_fields,
    render_agents_md,
    render_override,
    setup_script_b64,
    tunnel_tail,
)

PROFILE = Profile(
    project_dir="d:/work/example",
    toolchain="java21 flutter:3.44.9",
    git_name="agent",
    git_email="agent@example.test",
    preview_origin="http://host.docker.internal:8080",
    host_services=(
        HostService(
            port=8792,
            auth="bearer",
            cwd="d:/work/example",
            cmd="python tools/example-supervisor/server.py",
        ),
    ),
    runner_commands=(
        RunnerCommand(name="gradle-test", cmd=("./gradlew", "test"), description="run tests"),
        RunnerCommand(name="psql:dump", cmd=("pg_dump",), description="dump db"),
    ),
    allowed_ports=(8765, 8080),
    deny_mounts=(".env.staging", "apps/backend/.env"),
    setup_cmds=(
        SetupCommand(cmd="echo one", marker="", required=False),
        SetupCommand(cmd="echo two", marker="m2", required=True),
    ),
    scripts=(Script(name="shots", cmd=("python", "shots.py"), description="take screenshots"),),
)

GATEWAY_PROFILE = replace(
    PROFILE,
    exposed_mcps=(
        ExposedMcp(name="codegraph", mode="readonly", tool_allow=("explore", "symbols")),
        ExposedMcp(name="playwright", mode="full", tool_allow=("click", "navigate", "snapshot")),
    ),
)


def test_override_includes_shadow_and_deny_mounts():
    override = render_override(PROFILE)

    assert override == (
        "services:\n"
        "  toolbox:\n"
        "    volumes:\n"
        "      - ./docker/workspace-empty:/workspace/.opencode:ro\n"
        "      - /dev/null:/workspace/.env.staging:ro\n"
        "      - /dev/null:/workspace/apps/backend/.env:ro\n"
    )


def test_override_without_deny_mounts():
    override = render_override(replace(PROFILE, deny_mounts=()))

    assert override == (
        "services:\n"
        "  toolbox:\n"
        "    volumes:\n"
        "      - ./docker/workspace-empty:/workspace/.opencode:ro\n"
    )


def test_setup_script_is_lf_and_marked():
    script = build_setup_script(PROFILE, "example")

    assert "\r" not in script
    first = hashlib.md5(b"echo oneexample").hexdigest()
    second = hashlib.md5(b"echo twom2example").hexdigest()
    assert script == (
        "# generated: devbox.py use example\n"
        f"if [ ! -f /opt/tools/.setup-1-{first} ]; then\n"
        "  echo one || echo '[setup] WARN: cmd 1 failed, continue'\n"
        f"  touch /opt/tools/.setup-1-{first}\n"
        "fi\n"
        f"if [ ! -f /opt/tools/.setup-2-{second} ]; then\n"
        "  echo two || exit 1\n"
        f"  touch /opt/tools/.setup-2-{second}\n"
        "fi\n"
    )


def test_setup_required_vs_optional():
    required = build_setup_script(
        replace(PROFILE, setup_cmds=(SetupCommand(cmd="install x", marker="v1", required=True),)),
        "example",
    )
    optional = build_setup_script(
        replace(PROFILE, setup_cmds=(SetupCommand(cmd="install x", marker="v1", required=False),)),
        "example",
    )

    assert "install x || exit 1\n" in required
    assert "install x || echo '[setup] WARN: cmd 1 failed, continue'\n" in optional
    assert "exit 1" not in optional


def test_setup_script_b64_roundtrip():
    encoded = setup_script_b64(PROFILE, "example")

    assert base64.b64decode(encoded).decode("utf-8") == build_setup_script(PROFILE, "example")


def test_manifest_endpoints():
    manifest = build_manifest(PROFILE, "example", "https://x.trycloudflare.com", "standard")

    assert manifest == {
        "profile": "example",
        "project": "d:/work/example",
        "ingress_url": "https://x.trycloudflare.com",
        "public_url": "https://x.trycloudflare.com",
        "endpoints": [
            {
                "name": "manifest",
                "port": 9000,
                "auth": "ingress",
                "token": "INGRESS_TOKEN",
                "header": "Authorization: Bearer",
                "path": "/p/9000/manifest.json",
            },
            {
                "name": "bridge",
                "port": 8787,
                "auth": "bearer",
                "token": "BRIDGE_TOKEN",
                "header": "Authorization: Bearer",
                "path": "/p/8787/mcp",
            },
            {
                "name": "host-8792",
                "port": 8792,
                "auth": "self",
                "token": "HOST_TOKEN",
                "header": "Authorization: Bearer",
                "path": "/p/8792/mcp",
            },
            {
                "name": "allowed-8080",
                "port": 8080,
                "auth": "ingress",
                "token": "INGRESS_TOKEN",
                "header": "Authorization: Bearer",
                "path": "/p/8080",
            },
            {
                "name": "allowed-8765",
                "port": 8765,
                "auth": "ingress",
                "token": "INGRESS_TOKEN",
                "header": "Authorization: Bearer",
                "path": "/p/8765",
            },
        ],
        "allowed_ports": [8080, 8765],
        "port_ranges": [],
        "port_deny": [],
        "runner_commands": [
            {"name": "gradle-test", "tool": "run_gradle_test", "description": "run tests", "kill_tool": None},
            {"name": "psql:dump", "tool": "run_psql_dump", "description": "dump db", "kill_tool": None},
        ],
        "scripts": [
            {"name": "shots", "tool": "run_script_shots", "description": "take screenshots", "kill_tool": None},
        ],
        "bridge_tools": [
            {"name": "read", "mutating": False},
            {"name": "write", "mutating": True},
            {"name": "edit", "mutating": True},
            {"name": "apply_patch", "mutating": True},
            {"name": "glob", "mutating": False},
            {"name": "grep", "mutating": False},
            {"name": "bash", "mutating": True},
            {"name": "webfetch", "mutating": True},
            {"name": "todowrite", "mutating": False},
            {"name": "lsp", "mutating": False},
            {"name": "opencode_native_info", "mutating": False},
            {"name": "opencode_job_list", "mutating": False},
            {"name": "opencode_job_result", "mutating": False},
            {"name": "opencode_job_cancel", "mutating": False},
            {"name": "opencode_permissions_pending", "mutating": False},
            {"name": "opencode_permission_reply", "mutating": False},
        ],
        "preview_origin": "http://host.docker.internal:8080",
        "mode": "standard",
        "host_requirements": {
            "memory_mb": 4096,
            "storage_mb": 20480,
            "note": "toolchains in /opt/tools volume",
        },
    }


def test_manifest_runner_kill_tool_for_background():
    profile = replace(
        PROFILE,
        runner_commands=(RunnerCommand(name="dev:start", cmd=("npm",), description="dev server", background=True),),
    )

    manifest = build_manifest(profile, "example", "https://x", "standard")

    assert manifest["runner_commands"] == [
        {"name": "dev:start", "tool": "run_dev_start", "description": "dev server", "kill_tool": "run_dev_start_kill"}
    ]


def test_manifest_bridge_tools_match_arena_tools_md():
    repo = pathlib.Path(__file__).resolve().parents[2]
    tools_md = (repo / "arena" / "TOOLS.md").read_text(encoding="utf-8")
    canonical = tools_md.split("\n## ", 1)[0]
    documented = {line.split("`")[1] for line in canonical.splitlines() if line.startswith("| `")}

    manifest = build_manifest(PROFILE, "example", "https://x", "standard")

    assert {tool["name"] for tool in manifest["bridge_tools"]} == documented


def test_manifest_bridge_tools_mutating_set():
    manifest = build_manifest(PROFILE, "example", "https://x", "standard")

    mutating = {tool["name"] for tool in manifest["bridge_tools"] if tool["mutating"]}

    assert mutating == {"write", "edit", "apply_patch", "bash", "webfetch"}


def test_tunnel_tail_named_vs_quick():
    assert tunnel_tail("eyJtoken") == "run --token eyJtoken"
    assert tunnel_tail("") == "--protocol http2 --url http://host.docker.internal:8799"


def test_agents_md_sections():
    text = render_agents_md(PROFILE, "example", "java21 flutter:3.44.9", "standard", "8765,8080")

    assert text == (
        "<!-- auto-generated: devbox.py use example -->\n"
        "## Environment\n"
        "- profile: example; project: d:/work/example\n"
        "- toolchain: java21 flutter:3.44.9\n"
        "- mode: standard; allowed ports: 8765,8080\n"
        "## Runner commands\n"
        "- run_gradle_test: run tests\n"
        "- run_psql_dump: dump db\n"
        "## Scripts\n"
        "- run_script_shots: take screenshots\n"
        "## Back-pointers\n"
        "- repo: https://github.com/WhiteBite/remote-devbox-mcp\n"
        "- skill: skills/remote-devbox/SKILL.md\n"
        "- manifest: /p/9000/manifest.json\n"
        "- если читаешь копию из /agent и read её не берёт: `bash cat /agent/AGENTS.md`\n"
    )


def test_agents_md_empty_sections():
    empty = replace(PROFILE, runner_commands=(), scripts=())

    text = render_agents_md(empty, "example", "java21", "standard", "")

    assert "## Runner commands\n- (нет)\n" in text
    assert "## Scripts\n- (нет)\n" in text


def test_env_fields_covered_by_canonical_order():
    profile = Profile(
        project_dir=".",
        preview_origin="",
        mode="standard",
        runner_commands=(RunnerCommand(name="x", cmd=("npm",)),),
        runner_port=8796,
    )
    fields = env_fields(profile, "p", "")
    assert set(fields) <= set(_CANONICAL_ORDER)


def test_env_fields_none_means_remove():
    profile = Profile(project_dir=".", preview_origin="", mode="readonly", runner_commands=())
    fields = env_fields(profile, "p", "")
    assert fields["PREVIEW_ORIGIN"] is None
    assert fields["UI_PORT"] is None
    assert fields["OPENCODE_MCP_PERMISSIONS"].startswith('{"write":"deny"')


def test_env_fields_deny_mounts_in_permissions():
    profile = Profile(project_dir="d:/work/example", mode="readonly", deny_mounts=(".env", "secrets"))
    rules = json.loads(env_fields(profile, "p", "")["OPENCODE_MCP_PERMISSIONS"])
    assert rules["write"]["*"] == "deny"
    assert rules["read"]["d:/work/example/.env"] == "deny"
    assert rules["read"]["/workspace/secrets/*"] == "deny"
    assert rules["glob"]["d:/work/example/secrets"] == "deny"
    assert rules["bash"] == "deny"


def test_env_fields_permissions_without_deny_mounts():
    profile = Profile(project_dir="d:/work/example", mode="full")
    assert env_fields(profile, "p", "")["OPENCODE_MCP_PERMISSIONS"] == (
        '{"write":"allow","edit":"allow","apply_patch":"allow","bash":"allow","webfetch":"allow"}'
    )


def test_agents_md_projects_section():
    text = render_agents_md(PROFILE, "example", "java21", "standard", "8080", ["example-service", "example-simple"])
    assert "## Projects" in text
    assert "example-service, example-simple" in text


def test_env_fields_emit_ranges_and_deny():
    profile = replace(PROFILE, port_ranges=((47000, 47999), (48000, 48010)), port_deny=(47500,))

    fields = env_fields(profile, "example", "")

    assert fields["ALLOWED_PORT_RANGES"] == "47000-47999,48000-48010"
    assert fields["DENIED_PORTS"] == "47500"


def test_env_fields_empty_ranges_and_deny():
    fields = env_fields(PROFILE, "example", "")

    assert fields["ALLOWED_PORT_RANGES"] == ""
    assert fields["DENIED_PORTS"] == ""


def test_manifest_includes_ranges_and_deny():
    profile = replace(PROFILE, port_ranges=((47000, 47999),), port_deny=(47500,))

    manifest = build_manifest(profile, "example", "https://x", "standard")

    assert manifest["port_ranges"] == [[47000, 47999]]
    assert manifest["port_deny"] == [47500]


def test_manifest_allowed_matches_computed_policy():
    profile = replace(
        PROFILE,
        host_services=PROFILE.host_services + (HostService(port=9100, auth=""),),
        runner_commands=(RunnerCommand(name="srv", cmd=("npm", "start"), port=9001),),
    )

    manifest = build_manifest(profile, "example", "https://x", "standard")

    assert manifest["allowed_ports"] == list(ports.compute_port_policy(profile).allowed)


def test_manifest_gateway_endpoint_when_exposed_mcps():
    manifest = build_manifest(GATEWAY_PROFILE, "example", "https://x", "standard")

    assert {
        "name": "gateway",
        "port": 8794,
        "auth": "self",
        "token": "GATEWAY_TOKEN",
        "header": "Authorization: Bearer",
        "path": "/p/8794/mcp",
    } in manifest["endpoints"]


def test_manifest_gateway_endpoint_uses_profile_gateway_port():
    profile = replace(GATEWAY_PROFILE, gateway_port=8801)

    manifest = build_manifest(profile, "example", "https://x", "standard")

    assert {
        "name": "gateway",
        "port": 8801,
        "auth": "self",
        "token": "GATEWAY_TOKEN",
        "header": "Authorization: Bearer",
        "path": "/p/8801/mcp",
    } in manifest["endpoints"]


def test_manifest_exposed_mcps_block_names_mode_tools_only():
    manifest = build_manifest(GATEWAY_PROFILE, "example", "https://x", "standard")

    assert manifest["exposed_mcps"] == [
        {"name": "codegraph", "mode": "readonly", "tools": ["explore", "symbols"]},
        {"name": "playwright", "mode": "full", "tools": ["click", "navigate", "snapshot"]},
    ]


def test_manifest_no_gateway_without_exposed_mcps():
    manifest = build_manifest(PROFILE, "example", "https://x", "standard")

    assert "exposed_mcps" not in manifest
    assert all(endpoint["name"] != "gateway" for endpoint in manifest["endpoints"])
