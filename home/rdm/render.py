"""Детерминированные генераторы артефактов профиля: env-поля, override-compose, setup-скрипт, manifest, AGENTS.md, TUNNEL_TAIL."""

from __future__ import annotations

import base64
import hashlib
import json

from rdm import ports
from rdm.profiles import BRIDGE_PORT, Profile, runner_kill_tool_name, runner_tool_name
from rdm.tokens import gateway_port_for

_PERMISSIONS_JSON = {
    "readonly": '{"write":"deny","edit":"deny","apply_patch":"deny","bash":"deny","webfetch":"deny"}',
    "full": '{"write":"allow","edit":"allow","apply_patch":"allow","bash":"allow","webfetch":"allow"}',
}

# файловые тулы, на которые распространяется deny_mounts-analog через permission
# glob'ы; bash сюда не входит — его паттерн это строка команды, не путь
_DENY_GLOB_TOOLS = ("read", "write", "edit", "apply_patch", "glob", "grep")


def _permissions_json(profile: Profile) -> str | None:
    """Mode-пермишены + deny_mounts как permission-glob'ы.

    В docker-режиме deny_mounts закрыты маунтами (/dev/null/tmpfs) — паттерны
    дублируют их на случай host/wsl-рантайма, где маунтов нет. findLast в
    Permission.evaluate берёт ПОСЛЕДНЕЕ подходящее правило — deny-паттерны
    идут после `*` и потому выигрывают у базового allow.
    Паттерны эмитятся в двух формах: абсолютный хост-путь (host/wsl, root =
    project_dir) и /workspace-путь (docker-контейнер).
    """
    base = _PERMISSIONS_JSON.get(profile.mode)
    if not profile.deny_mounts:
        return base
    rules: dict[str, object] = json.loads(base) if base else {}
    root = profile.project_dir.replace("\\", "/").rstrip("/")
    deny_patterns: dict[str, str] = {}
    for mount in profile.deny_mounts:
        rel = mount.replace("\\", "/").lstrip("/")
        for prefix in (f"{root}/{rel}", f"/workspace/{rel}"):
            deny_patterns[prefix] = "deny"
            deny_patterns[f"{prefix}/*"] = "deny"
    for tool in _DENY_GLOB_TOOLS:
        existing = rules.get(tool, {})
        if isinstance(existing, str):
            existing = {"*": existing}
        rules[tool] = {**existing, **deny_patterns}
    return json.dumps(rules, separators=(",", ":"), ensure_ascii=False)

_BRIDGE_TOOLS: list[dict[str, object]] = [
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
]


def env_fields(profile: Profile, name: str, tunnel_token: str) -> dict[str, str | None]:
    """Env-поля профиля одним вызовом; None означает «удалить ключ» из .env."""
    policy = ports.compute_port_policy(profile)
    return {
        "PROJECT_DIR": profile.project_dir,
        "TOOLCHAIN": profile.toolchain,
        "GIT_NAME": profile.git_name,
        "GIT_EMAIL": profile.git_email,
        "PREVIEW_ORIGIN": profile.preview_origin or None,
        "UI_PORT": str(profile.ui_port) if profile.ui_port else None,
        "SELF_AUTHED_PORTS": ",".join(str(port) for port in policy.self_authed),
        "ALLOWED_PORTS": ",".join(str(port) for port in policy.allowed),
        "ALLOWED_PORT_RANGES": ",".join(f"{lo}-{hi}" for lo, hi in policy.ranges),
        "DENIED_PORTS": ",".join(str(port) for port in policy.denied),
        "OPENCODE_MCP_PERMISSIONS": _permissions_json(profile),
        "SETUP_SCRIPT_B64": setup_script_b64(profile, name),
        "TUNNEL_TAIL": tunnel_tail(tunnel_token),
        "ACTIVE_PROFILE": name,
    }


def render_override(profile: Profile, dir_mounts: frozenset[str] | set[str] = frozenset()) -> str:
    lines = [
        "services:",
        "  toolbox:",
        "    volumes:",
        "      - ./docker/workspace-empty:/workspace/.opencode:ro",
    ]
    lines.extend(
        f"      - /dev/null:/workspace/{mount}:ro"
        for mount in profile.deny_mounts
        if mount not in dir_mounts
    )
    if dir_mounts:
        lines.append("    tmpfs:")
        lines.extend(f"      - /workspace/{mount}" for mount in sorted(dir_mounts))
    return "\n".join(lines) + "\n"


def build_setup_script(profile: Profile, profile_name: str) -> str:
    parts = [f"# generated: devbox.py use {profile_name}\n"]
    for index, setup in enumerate(profile.setup_cmds, 1):
        digest = hashlib.md5(f"{setup.cmd}{setup.marker}{profile_name}".encode()).hexdigest()
        marker = f"/opt/tools/.setup-{index}-{digest}"
        on_fail = "exit 1" if setup.required else f"echo '[setup] WARN: cmd {index} failed, continue'"
        parts.append(f"if [ ! -f {marker} ]; then\n  {setup.cmd} || {on_fail}\n  touch {marker}\nfi\n")
    return "".join(parts)


def setup_script_b64(profile: Profile, profile_name: str) -> str:
    return base64.b64encode(build_setup_script(profile, profile_name).encode("utf-8")).decode("ascii")


HOSTMCP_DIAG_TOOLS = (
    "host_system_info", "host_disk_usage", "host_processes", "host_services",
    "host_net_summary", "host_net_test", "host_net_listeners", "host_file_read",
    "host_package_search",
)
HOSTMCP_ADMIN_TOOLS = (
    "host_package_install", "host_package_remove",
    "host_clean_temp", "host_service_control",
)
HOSTMCP_SHELL_TOOLS = ("host_shell_open", "host_shell_exec", "host_shell_close")


def hostmcp_tools(tier: str, shell_enabled: bool = False) -> tuple[str, ...]:
    tools = HOSTMCP_DIAG_TOOLS
    if tier == "admin":
        tools += HOSTMCP_ADMIN_TOOLS
        if shell_enabled:
            tools += HOSTMCP_SHELL_TOOLS
    return tools


def build_manifest(
    profile: Profile,
    profile_name: str,
    ingress_url: str,
    mode: str,
    public_url: str = "",
) -> dict[str, object]:
    policy = ports.compute_port_policy(profile)
    allowed = list(policy.allowed)
    gateway_port = gateway_port_for(profile)
    endpoints: list[dict[str, object]] = [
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
            "port": BRIDGE_PORT,
            "auth": "bearer",
            "token": "BRIDGE_TOKEN",
            "header": "Authorization: Bearer",
            "path": f"/p/{BRIDGE_PORT}/mcp",
        },
    ]
    if gateway_port:
        endpoints.append(
            {
                "name": "gateway",
                "port": gateway_port,
                "auth": "self",
                "token": "GATEWAY_TOKEN",
                "header": "Authorization: Bearer",
                "path": f"/p/{gateway_port}/mcp",
            }
        )
    for service in profile.host_services:
        if service.port in policy.self_authed:
            auth = "self"
        elif service.auth == "bearer":
            auth = "bearer"
        else:
            auth = "ingress"
        endpoints.append(
            {
                "name": f"host-{service.port}",
                "port": service.port,
                "auth": auth,
                "token": "HOST_TOKEN" if auth in ("self", "bearer") else "INGRESS_TOKEN",
                "header": "Authorization: Bearer",
                "path": f"/p/{service.port}/mcp",
            }
        )
    for port in allowed:
        endpoints.append(
            {
                "name": f"allowed-{port}",
                "port": port,
                "auth": "ingress",
                "token": "INGRESS_TOKEN",
                "header": "Authorization: Bearer",
                "path": f"/p/{port}",
            }
        )
    manifest = {
        "profile": profile_name,
        "project": profile.project_dir,
        "ingress_url": ingress_url,
        "public_url": public_url or ingress_url,
        "endpoints": endpoints,
        "allowed_ports": allowed,
        "port_ranges": [[lo, hi] for lo, hi in profile.port_ranges],
        "port_deny": list(profile.port_deny),
        "runner_commands": [
            {
                "name": command.name,
                "tool": runner_tool_name(command.name),
                "description": command.description,
                "kill_tool": runner_kill_tool_name(command.name) if command.background else None,
            }
            for command in profile.runner_commands
        ],
        "scripts": [
            {
                "name": script.name,
                "tool": runner_tool_name(f"script:{script.name}"),
                "description": script.description,
                "kill_tool": None,
            }
            for script in profile.scripts
        ],
        "bridge_tools": _BRIDGE_TOOLS,
        "preview_origin": profile.preview_origin,
        "mode": mode,
        "host_requirements": {
            "memory_mb": 4096,
            "storage_mb": 20480,
            "note": "toolchains in /opt/tools volume",
        },
    }
    if profile.host_access != "off":
        hostmcp_port = profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT
        manifest["host_access"] = {
            "tier": profile.host_access,
            "port": hostmcp_port,
            "path": f"/p/{hostmcp_port}/mcp",
            "token": "HOSTMCP_TOKEN",
            "host_shell_enabled": profile.host_shell_enabled,
            "tools": list(hostmcp_tools(profile.host_access, profile.host_shell_enabled)),
            "warning": "операции выполняются на машине оператора без контейнерной изоляции",
        }
    if profile.exposed_mcps:
        manifest["exposed_mcps"] = [
            {"name": mcp.name, "mode": mcp.mode, "tools": list(mcp.tool_allow)}
            for mcp in profile.exposed_mcps
        ]
    return manifest


def render_agents_md(
    profile: Profile,
    profile_name: str,
    toolchain: str,
    mode: str,
    allowed_ports: str,
    available_profiles: list[str] | None = None,
) -> str:
    runner_lines = [
        f"- {runner_tool_name(command.name)}: {command.description}"
        for command in profile.runner_commands
    ]
    script_lines = [
        f"- {runner_tool_name(f'script:{script.name}')}: {script.description}"
        for script in profile.scripts
    ]
    parts = [
        f"<!-- auto-generated: devbox.py use {profile_name} -->",
        "## Environment",
        f"- profile: {profile_name}; project: {profile.project_dir}",
        f"- toolchain: {toolchain}",
        f"- mode: {mode}; allowed ports: {allowed_ports}",
        "## Runner commands",
        "\n".join(runner_lines) or "- (нет)",
        "## Scripts",
        "\n".join(script_lines) or "- (нет)",
    ]
    if profile.host_access != "off":
        hostmcp_port = profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT
        tier = profile.host_access
        parts += [
            "## Host access (machine of the operator)",
            f"- tier: {tier}; endpoint: /p/{hostmcp_port}/mcp; token: HOSTMCP_TOKEN (Bearer)",
            "- ВНИМАНИЕ: host_* тулы работают с реальным ПК оператора, а не с контейнером проекта.",
            "- diag = только чтение/диагностика; admin = + мутации (пакеты, очистка, службы).",
            ("- host_shell_enabled=true: tier-3 argv-shell активен только через session grant TTL; redline policy не отключается." if profile.host_shell_enabled else "- tier-3 shell выключен (host_shell_enabled не задан)."),
            "- tools: " + ", ".join(hostmcp_tools(tier, profile.host_shell_enabled)),
            "- Четыре разные поверхности — не путать:",
            "  bridge/toolbox = проект в контейнере (/workspace): read/edit/bash — вся работа с кодом;",
            "  runner = host-команды, объявленные профилем проекта (run_<имя>);",
            "  host-access (этот endpoint) = диагностика/администрирование самого ПК оператора;",
            "  RUNTIME=host = bash проекта без контейнера — опасный режим, не host-access.",
            "- Обязательные правила host_*:",
            "  host_* — только для задач машины (сеть/диск/процессы/службы/пакеты/очистка),",
            "  НИКОГДА не как замена generic-shell для работы с проектом;",
            "  перед host_package_install всегда host_package_search (точный id пакета);",
            "  host_clean_temp — сначала dry_run=true, потом выполнение;",
            "  действие может поднять окно UAC у оператора — не ретрай-лупить:",
            "  один таймаут = стоп и репорт пользователю.",
        ]
    parts += [
        "## Back-pointers",
        "- repo: https://github.com/WhiteBite/remote-devbox-mcp",
        "- skill: skills/remote-devbox/SKILL.md",
        "- manifest: /p/9000/manifest.json",
        "- если читаешь копию из /agent и read её не берёт: `bash cat /agent/AGENTS.md`",
    ]
    if available_profiles is not None:
        parts += ["## Projects", ", ".join(available_profiles) or "- (нет)"]
    parts.append("")
    return "\n".join(parts)


def tunnel_tail(tunnel_token: str) -> str:
    if tunnel_token:
        return f"run --token {tunnel_token}"
    return "--protocol http2 --url http://host.docker.internal:8799"
