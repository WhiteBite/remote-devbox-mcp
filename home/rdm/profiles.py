"""Типизированные профили projects/*.json и валидация R1-R42.

Ключи JSON нормализуются регистронезависимо (наследие профилей
PowerShell ConvertTo-Json).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from rdm.freeze import app_dir
from rdm.gateway.data import DEFAULT_DENY_SERVERS, NETWORK_EGRESS_SERVERS, SECRET_TOUCHING_SERVERS

BRIDGE_PORT = 8787
MAX_PORT_RANGES = 32


def projects_dirs() -> tuple[Path, ...]:
    """Каталоги профилей в порядке приоритета: $RDM_PROJECTS_DIR, ~/.devbox/projects, projects/ у репо."""
    candidates: list[Path] = []
    env_dir = os.environ.get("RDM_PROJECTS_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path.home() / ".devbox" / "projects")
    candidates.append(app_dir().parent / "projects")
    return tuple(candidates)


def find(name: str) -> Path | None:
    for directory in projects_dirs():
        path = directory / f"{name}.json"
        if path.exists():
            return path
    return None


def new_path(name: str) -> Path:
    for directory in projects_dirs():
        if directory.is_dir():
            return directory / f"{name}.json"
    target = projects_dirs()[0]
    target.mkdir(parents=True, exist_ok=True)
    return target / f"{name}.json"


def available() -> list[str]:
    names: set[str] = set()
    for directory in projects_dirs():
        try:
            names.update(path.stem for path in directory.glob("*.json"))
        except OSError:
            continue
    return sorted(name for name in names if not name.startswith("_"))


def runner_tool_name(name: str) -> str:
    return f"run_{name.replace(':', '_').replace('-', '_')}"


def runner_kill_tool_name(name: str) -> str:
    return f"{runner_tool_name(name)}_kill"


@dataclass(frozen=True, slots=True)
class HostService:
    port: int = 0
    auth: str = ""
    cwd: str = ""
    cmd: str = ""
    deps: tuple[str, ...] = ()
    requirements: str = ""
    python: str = ""


@dataclass(frozen=True, slots=True)
class ArgSpec:
    type: str = "str"
    position: str = "append"
    allow_dash: bool = False


@dataclass(frozen=True, slots=True)
class RunnerCommand:
    name: str = ""
    cmd: tuple[str, ...] = ()
    description: str = ""
    args: tuple[tuple[str, ArgSpec], ...] = ()
    background: bool = False
    port: int | None = None
    timeout: int | None = None


@dataclass(frozen=True, slots=True)
class SetupCommand:
    cmd: str = ""
    marker: str = ""
    required: bool = False


@dataclass(frozen=True, slots=True)
class Script:
    name: str = ""
    cmd: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True, slots=True)
class ExposedMcp:
    name: str = ""
    mode: str = "readonly"
    tool_allow: tuple[str, ...] = ()
    # осознанный opt-in для default-deny серверов (ssh/lgm/stitch-manager/playwright):
    # пользователь явно принимает риск экспорта этого сервера внешнему агенту
    trust: bool = False


@dataclass(frozen=True, slots=True)
class Profile:
    project_dir: str = ""
    toolchain: str = ""
    git_name: str = ""
    git_email: str = ""
    preview_origin: str = ""
    mode: str = "standard"
    ui_port: int | None = None
    host_services: tuple[HostService, ...] = ()
    runner_commands: tuple[RunnerCommand, ...] = ()
    runner_port: int | None = None
    host_access: str = "off"
    host_mcp_port: int | None = None
    host_shell_enabled: bool = False
    allowed_ports: tuple[int, ...] = ()
    port_ranges: tuple[tuple[int, int], ...] = ()
    port_deny: tuple[int, ...] = ()
    deny_mounts: tuple[str, ...] = ()
    setup_cmds: tuple[SetupCommand, ...] = ()
    scripts: tuple[Script, ...] = ()
    gateway_port: int | None = None
    exposed_mcps: tuple[ExposedMcp, ...] = ()


_TOP_KEYS = {
    "projectdir": "project_dir",
    "toolchain": "toolchain",
    "gitname": "git_name",
    "gitemail": "git_email",
    "previeworigin": "preview_origin",
    "uiport": "ui_port",
    "mode": "mode",
    "hostservices": "host_services",
    "runnercommands": "runner_commands",
    "runnerport": "runner_port",
    "hostaccess": "host_access",
    "hostmcpport": "host_mcp_port",
    "hostshellenabled": "host_shell_enabled",
    "allowedports": "allowed_ports",
    "portranges": "port_ranges",
    "portdeny": "port_deny",
    "denymounts": "deny_mounts",
    "setupcmds": "setup_cmds",
    "scripts": "scripts",
    "gatewayport": "gateway_port",
    "exposedmcps": "exposed_mcps",
}
_HOST_KEYS = {
    "port": "port",
    "auth": "auth",
    "cwd": "cwd",
    "cmd": "cmd",
    "deps": "deps",
    "requirements": "requirements",
    "python": "python",
}
_RUNNER_KEYS = {
    "name": "name",
    "cmd": "cmd",
    "description": "description",
    "args": "args",
    "background": "background",
    "port": "port",
    "timeout": "timeout",
}
_SETUP_KEYS = {"cmd": "cmd", "marker": "marker", "required": "required"}
_SCRIPT_KEYS = {"name": "name", "cmd": "cmd", "description": "description"}
_ARGSPEC_KEYS = {"type": "type", "position": "position", "allowdash": "allow_dash"}
_EXPOSED_KEYS = {"name": "name", "mode": "mode", "toolallow": "tool_allow", "trust": "trust"}

_MOUNT_RE = re.compile(r"[A-Za-z0-9._\-/]+")
_TOOLCHAIN_RE = re.compile(r"[A-Za-z0-9._:\-+ ]*")
_SERVER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def _norm(key: str) -> str:
    """ConvertTo-Json капитализирует ключи PowerShell — сравниваем без регистра и '_'."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _fields(raw: object, table: Mapping[str, str], where: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: ожидался объект")
    values: dict[str, object] = {}
    unknown: list[str] = []
    for key, value in raw.items():
        name = table.get(_norm(str(key)))
        if name is None:
            unknown.append(str(key))
        else:
            values[name] = value
    if unknown:
        raise ValueError(f"{where}: неизвестные ключи: {', '.join(sorted(unknown))}")
    return values


def _str(values: Mapping[str, object], key: str, default: str = "") -> str:
    value = values.get(key, default)
    return value if isinstance(value, str) else str(value)


def _bool(values: Mapping[str, object], key: str, default: bool = False) -> bool:
    value = values.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key}: ожидался bool")
    return value


def _int(value: object) -> int:
    return value if isinstance(value, int) else int(str(value))


def _opt_int(values: Mapping[str, object], key: str) -> int | None:
    value = values.get(key)
    return None if value is None else _int(value)


def _seq(values: Mapping[str, object], key: str) -> list[object]:
    value = values.get(key, ())
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{key}: ожидался список")
    return list(value)


def _cmd(values: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(str(item) for item in _seq(values, "cmd"))


def _port_range(raw: object) -> tuple[int, int]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError("port_ranges: ожидался [lo, hi]")
    return (_int(raw[0]), _int(raw[1]))


def _host_service(raw: object) -> HostService:
    values = _fields(raw, _HOST_KEYS, "hostservice")
    return HostService(
        port=_int(values.get("port", 0)),
        auth=_str(values, "auth"),
        cwd=_str(values, "cwd"),
        cmd=_str(values, "cmd"),
        deps=tuple(str(item) for item in _seq(values, "deps")),
        requirements=_str(values, "requirements"),
        python=_str(values, "python"),
    )


def _argspec(raw: object) -> ArgSpec:
    values = _fields(raw, _ARGSPEC_KEYS, "argspec")
    allow_dash = values.get("allow_dash", False)
    if not isinstance(allow_dash, bool):
        raise ValueError("argspec: allow_dash должен быть bool")
    return ArgSpec(
        type=_str(values, "type", "str"),
        position=_str(values, "position", "append"),
        allow_dash=allow_dash,
    )


def _args(raw: object) -> tuple[tuple[str, ArgSpec], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("args: ожидался объект")
    return tuple((str(name), _argspec(spec)) for name, spec in raw.items())


def _runner(raw: object) -> RunnerCommand:
    values = _fields(raw, _RUNNER_KEYS, "runnercommand")
    return RunnerCommand(
        name=_str(values, "name"),
        cmd=_cmd(values),
        description=_str(values, "description"),
        args=_args(values.get("args")),
        background=bool(values.get("background", False)),
        port=_opt_int(values, "port"),
        timeout=_opt_int(values, "timeout"),
    )


def _setup(raw: object) -> SetupCommand:
    values = _fields(raw, _SETUP_KEYS, "setupcmd")
    return SetupCommand(
        cmd=_str(values, "cmd"),
        marker=_str(values, "marker"),
        required=bool(values.get("required", False)),
    )


def _script(raw: object) -> Script:
    values = _fields(raw, _SCRIPT_KEYS, "script")
    return Script(name=_str(values, "name"), cmd=_cmd(values), description=_str(values, "description"))


def _exposed(raw: object) -> ExposedMcp:
    values = _fields(raw, _EXPOSED_KEYS, "exposedmcp")
    return ExposedMcp(
        name=_str(values, "name"),
        mode=_str(values, "mode", "readonly"),
        tool_allow=tuple(str(item) for item in _seq(values, "tool_allow")),
        trust=_bool(values, "trust"),
    )


def _build(values: Mapping[str, object]) -> Profile:
    return Profile(
        project_dir=_str(values, "project_dir"),
        toolchain=_str(values, "toolchain"),
        git_name=_str(values, "git_name"),
        git_email=_str(values, "git_email"),
        preview_origin=_str(values, "preview_origin"),
        mode=_str(values, "mode", "standard"),
        ui_port=_opt_int(values, "ui_port"),
        host_services=tuple(_host_service(item) for item in _seq(values, "host_services")),
        runner_commands=tuple(_runner(item) for item in _seq(values, "runner_commands")),
        runner_port=_opt_int(values, "runner_port"),
        host_access=_str(values, "host_access", "off").lower(),
        host_shell_enabled=_bool(values, "host_shell_enabled"),
        host_mcp_port=_opt_int(values, "host_mcp_port"),
        allowed_ports=tuple(_int(item) for item in _seq(values, "allowed_ports")),
        port_ranges=tuple(_port_range(item) for item in _seq(values, "port_ranges")),
        port_deny=tuple(_int(item) for item in _seq(values, "port_deny")),
        deny_mounts=tuple(str(item) for item in _seq(values, "deny_mounts")),
        setup_cmds=tuple(_setup(item) for item in _seq(values, "setup_cmds")),
        scripts=tuple(_script(item) for item in _seq(values, "scripts")),
        gateway_port=_opt_int(values, "gateway_port"),
        exposed_mcps=tuple(_exposed(item) for item in _seq(values, "exposed_mcps")),
    )


def load(path: str | os.PathLike[str]) -> Profile:
    values = _fields(json.loads(Path(path).read_text(encoding="utf-8")), _TOP_KEYS, "profile")
    return _build(values)


def write_raw(path: str | os.PathLike[str], data: dict) -> None:
    values = _fields(data, _TOP_KEYS, "profile")
    profile = _build(values)
    problems = [problem for problem in validate(profile) if not problem.startswith("WARN")]
    if problems:
        raise ValueError("; ".join(problems))
    pending_snapshot = None
    if profile.exposed_mcps:
        # fail-closed: экспозиция, которую нельзя снять в snapshot (сервер отсутствует
        # в конфиге opencode, битая команда), не сохраняется вовсе — иначе шлюз
        # потом отказывается стартовать молча и сохранение "уходит в никуда".
        # отложенный импорт: gateway.snapshot импортирует profiles на уровне модуля
        from rdm.gateway import snapshot as gateway_snapshot

        try:
            pending_snapshot = gateway_snapshot.build(profile)
        except gateway_snapshot.GatewaySnapshotError as error:
            raise ValueError(f"exposed_mcps: {error}") from error
    target = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    if pending_snapshot is not None:
        gateway_snapshot.save(pending_snapshot, gateway_snapshot.snapshot_path(path))


def validate(profile: Profile) -> list[str]:
    # отложенный импорт: ports импортирует profiles на уровне модуля
    from rdm.ports import COCKPIT_PORT, DEFAULT_GATEWAY_PORT, DEFAULT_HOSTMCP_PORT, INGRESS_PORT

    problems: list[str] = []
    if not profile.project_dir:
        problems.append("R1: задай $ProjectDir")
    elif not os.path.exists(profile.project_dir):
        problems.append(f"R2: папка проекта {profile.project_dir} не существует")
    if not _TOOLCHAIN_RE.fullmatch(profile.toolchain):
        problems.append("R22: Toolchain: допустимы только символы [A-Za-z0-9._:+- ]")
    if not profile.git_name:
        problems.append("R4: задай $GitName")
    if not profile.git_email or "@" not in profile.git_email:
        problems.append("R5: задай $GitEmail (с @)")

    ports: list[int] = []
    for i, service in enumerate(profile.host_services, 1):
        if not service.port or service.port < 1 or service.port > 65535:
            problems.append(f"R6: HostService[{i}]: Port 1-65535 обязателен")
        else:
            ports.append(service.port)
        if not service.cmd:
            problems.append(f"R6: HostService[{i}]: Cmd непустой")
        else:
            tokens = shlex.split(service.cmd, posix=False)
            for left, right in zip(tokens, tokens[1:], strict=False):
                joined = f"{left.strip(chr(34))} {right.strip(chr(34))}"
                if (("\\" in left or "/" in left) and ("\\" in right or "/" in right)) and os.path.exists(joined):
                    problems.append(f"WARN R26: HostService[{i}]: путь с пробелом вне кавычек: {joined}")
                    break
        if any(op in service.cmd for op in ("&&", "||", ";", "|")):
            problems.append(
                f"WARN R18: HostService[{i}]: Cmd содержит shell-оператор; host-сервисы запускаются argv-only"
            )
    if len(ports) != len(set(ports)):
        problems.append("R7: дубликат порта в HostServices")

    metachars = "|&;$()<>%!'\""
    names: list[str] = []
    for i, command in enumerate(profile.runner_commands, 1):
        if not command.name:
            problems.append(f"R8: RunnerCommand[{i}]: Name обязателен")
        else:
            names.append(command.name)
        if not command.cmd:
            problems.append(f"R8: RunnerCommand[{i}]: Cmd непустой массив")
        else:
            for element in command.cmd:
                if any(ch in metachars for ch in element):
                    problems.append(f"R9: Cmd элемент '{element}' содержит shell-символ")
        for arg_name, spec in command.args:
            if spec.type not in ("str", "path"):
                problems.append(f"R23: RunnerCommand[{i}] args.{arg_name}: type должен быть str или path")
            if spec.position not in ("append", "template"):
                problems.append(f"R23: RunnerCommand[{i}] args.{arg_name}: position должен быть append или template")
            if command.cmd and command.cmd[0] == "{" + arg_name + "}":
                problems.append(f"R23: RunnerCommand[{i}]: шаблон {{{arg_name}}} в argv[0] — аргумент станет исполняемым")
        if command.timeout is not None and not 1 <= command.timeout <= 86400:
            problems.append(f"R25: RunnerCommand[{i}]: timeout должен быть 1-86400")
    if len(names) != len(set(names)):
        problems.append("R10: дубликат имени в RunnerCommands")
    tool_owners: dict[str, str] = {}
    tool_sources = [(command.name, runner_tool_name(command.name)) for command in profile.runner_commands]
    tool_sources += [(script.name, runner_tool_name(f"script:{script.name}")) for script in profile.scripts]
    for raw_name, tool in tool_sources:
        if tool in tool_owners and tool_owners[tool] != raw_name:
            problems.append(f"R10: имена {tool_owners[tool]} и {raw_name} нормализуются в один tool {tool}")
        else:
            tool_owners[tool] = raw_name

    exposed_names: list[str] = []
    for i, mcp in enumerate(profile.exposed_mcps, 1):
        if not _SERVER_NAME_RE.fullmatch(mcp.name):
            problems.append(f"R36: ExposedMcp[{i}]: name {mcp.name!r} должен соответствовать ^[a-z0-9][a-z0-9-]*$")
        else:
            exposed_names.append(mcp.name)
        if mcp.mode not in ("readonly", "full"):
            problems.append(f"R37: ExposedMcp[{i}]: mode должен быть readonly или full")
        if any(not tool for tool in mcp.tool_allow):
            problems.append(f"R38: ExposedMcp[{i}]: tool_allow: только непустые строки")
        if len(mcp.tool_allow) != len(set(mcp.tool_allow)):
            problems.append(f"R38: ExposedMcp[{i}]: tool_allow: дубликаты")
        if mcp.name in DEFAULT_DENY_SERVERS and not mcp.trust:
            problems.append(
                f"R40: ExposedMcp[{i}]: сервер {mcp.name} не подлежит экспорту"
                " (осознанное исключение — trust: true)"
            )
    if len(exposed_names) != len(set(exposed_names)):
        problems.append("R39: дубликат имени в ExposedMcps")
    exposed_set = set(exposed_names)
    if exposed_set & NETWORK_EGRESS_SERVERS and exposed_set & SECRET_TOUCHING_SERVERS:
        problems.append("R41: exposed_mcps: egress-серверы и секретные серверы вместе запрещены")

    # Эффективный runner-порт: без runner_commands runner никогда не стартует
    # (та же логика, что в портовой политике ports.py), поэтому inert runner_port не резервирует
    # порты и не создаёт ложных коллизий (R45/R42/R35/R14/R15/R20/R36).
    runner_port = profile.runner_port if profile.runner_commands else None
    if profile.runner_commands and (not runner_port or runner_port < 1 or runner_port > 65535):
        problems.append("R11: $RunnerPort 1-65535")

    host_access = profile.host_access
    if host_access not in ("off", "diag", "admin"):
        problems.append("R42: $HostAccess должен быть off, diag или admin")
    hostmcp_port = profile.host_mcp_port
    if profile.host_shell_enabled and host_access != "admin":
        problems.append("R46: host_shell_enabled требует host_access=admin")
    if host_access != "off" and hostmcp_port is not None and not 1 <= hostmcp_port <= 65534:
        # bearer-сервис hostmcp занимает ПАРУ портов (port и port+1 backend),
        # поэтому 65535 недопустим — backend не влезает в диапазон
        problems.append("R43: $HostMcpPort 1-65534 (bearer-сервис занимает порт и порт+1)")

    allowed: list[int] = []
    for port in profile.allowed_ports:
        if port < 1 or port > 65535:
            problems.append(f"R12: порт {port} вне 1-65535")
        else:
            allowed.append(port)
    if len(allowed) != len(set(allowed)):
        problems.append("R12: дубликат в AllowedPorts")

    for port in ports:
        if port in allowed:
            problems.append(f"R13: порт {port} и в HostServices, и в AllowedPorts")

    ranges = profile.port_ranges
    if len(ranges) > MAX_PORT_RANGES:
        problems.append(f"R29: port_ranges: не более {MAX_PORT_RANGES} диапазонов")
    protected = {BRIDGE_PORT, BRIDGE_PORT + 1}
    for service in profile.host_services:
        if service.auth == "bearer":
            protected.update((service.port, service.port + 1))
    if runner_port:
        protected.update((runner_port, runner_port + 1))
    hostmcp_effective = hostmcp_port if hostmcp_port is not None else DEFAULT_HOSTMCP_PORT
    if host_access != "off":
        protected.update((hostmcp_effective, hostmcp_effective + 1))
    ordered: list[tuple[int, int]] = []
    for lo, hi in ranges:
        if not 1 <= lo <= 65535 or not 1 <= hi <= 65535:
            problems.append(f"R27: диапазон {lo}-{hi} вне 1-65535")
            continue
        if lo > hi:
            problems.append(f"R28: диапазон {lo}-{hi}: lo > hi")
            continue
        if lo <= BRIDGE_PORT <= hi:
            problems.append(f"R31: диапазон {lo}-{hi} содержит порт моста {BRIDGE_PORT}")
        for guard in sorted(protected):
            if guard != BRIDGE_PORT and lo <= guard <= hi:
                problems.append(f"R34: диапазон {lo}-{hi} содержит защищённый порт {guard}")
        ordered.append((lo, hi))
    ordered.sort()
    for (lo1, hi1), (lo2, hi2) in zip(ordered, ordered[1:], strict=False):
        if lo2 <= hi1:
            problems.append(f"R30: диапазоны {lo1}-{hi1} и {lo2}-{hi2} пересекаются")
    for deny_port in profile.port_deny:
        if deny_port < 1 or deny_port > 65535:
            problems.append(f"R32: порт {deny_port} в PortDeny вне 1-65535")

    for service in profile.host_services:
        if service.auth != "bearer":
            continue
        http_port = service.port + 1
        if http_port > 65535:
            problems.append(f"R44: HostService {service.port}: HTTP-порт {http_port} вне 1-65535")
            continue
        if http_port in ports:
            problems.append(f"R44: HostService {service.port}: HTTP-порт {http_port} занят другим HostService")
        if http_port in (BRIDGE_PORT, BRIDGE_PORT + 1):
            problems.append(f"R44: HostService {service.port}: HTTP-порт {http_port} конфликтует с мостом")
        if http_port == COCKPIT_PORT:
            problems.append(f"R35: HostService {service.port}: HTTP-порт {http_port} совпадает с cockpit")
        if runner_port and http_port in (runner_port, runner_port + 1):
            problems.append(
                f"R36: HostService {service.port}: HTTP-порт {http_port} конфликтует с runner-портом {runner_port}"
            )
        if profile.exposed_mcps:
            gateway_port = profile.gateway_port or DEFAULT_GATEWAY_PORT
            if http_port in (gateway_port, gateway_port + 1):
                problems.append(
                    f"R36: HostService {service.port}: HTTP-порт {http_port} конфликтует с GatewayPort {gateway_port}"
                )

    if COCKPIT_PORT in profile.allowed_ports:
        problems.append(f"R35: AllowedPorts содержит cockpit-порт {COCKPIT_PORT}")
    for lo, hi in ordered:
        if lo <= COCKPIT_PORT <= hi:
            problems.append(f"R35: диапазон {lo}-{hi} содержит cockpit-порт {COCKPIT_PORT}")
    if any(service.port == COCKPIT_PORT for service in profile.host_services):
        problems.append(f"R35: HostService содержит cockpit-порт {COCKPIT_PORT}")
    if runner_port == COCKPIT_PORT:
        problems.append(f"R35: RunnerPort содержит cockpit-порт {COCKPIT_PORT}")
    for i, command in enumerate(profile.runner_commands, 1):
        if command.port == COCKPIT_PORT:
            problems.append(f"R35: RunnerCommand[{i}] Port содержит cockpit-порт {COCKPIT_PORT}")

    if profile.exposed_mcps:
        gateway_port = profile.gateway_port or DEFAULT_GATEWAY_PORT
        if not 1 <= gateway_port <= 65534:
            problems.append(f"R42: GatewayPort {gateway_port} вне 1-65534")
        else:
            for port in (gateway_port, gateway_port + 1):
                if port in (BRIDGE_PORT, BRIDGE_PORT + 1):
                    problems.append(f"R42: GatewayPort {port} конфликтует с портом моста {BRIDGE_PORT}")
                if runner_port and port in (runner_port, runner_port + 1):
                    problems.append(f"R42: GatewayPort {port} конфликтует с runner-портом {runner_port}")
                if port == COCKPIT_PORT:
                    problems.append(f"R42: GatewayPort {port} конфликтует с cockpit-портом {COCKPIT_PORT}")
                if port in ports:
                    problems.append(f"R42: GatewayPort {port} в HostServices")
                if port in allowed:
                    problems.append(f"R42: GatewayPort {port} в AllowedPorts")
                for lo, hi in ordered:
                    if lo <= port <= hi:
                        problems.append(f"R42: GatewayPort {port} внутри диапазона {lo}-{hi}")

    if profile.ui_port is not None:
        in_policy = profile.ui_port in profile.allowed_ports or any(
            lo <= profile.ui_port <= hi for lo, hi in profile.port_ranges
        )
        if not in_policy or profile.ui_port in profile.port_deny:
            problems.append(
                f"R33: ui_port {profile.ui_port} не входит в AllowedPorts и port_ranges или закрыт PortDeny"
            )

    if runner_port:
        if runner_port in allowed:
            problems.append(f"R14: RunnerPort {runner_port} в AllowedPorts")
        if runner_port in ports:
            problems.append(f"R15: RunnerPort {runner_port} в HostServices")
        if runner_port == BRIDGE_PORT or runner_port + 1 == BRIDGE_PORT:
            problems.append(f"R20: RunnerPort {runner_port} конфликтует с портом моста {BRIDGE_PORT}")
        naked = runner_port + 1
        if naked in allowed:
            problems.append(f"R20: порт {naked} (HTTP раннера без авторизации) в AllowedPorts")
        if naked in ports:
            problems.append(f"R20: порт {naked} (HTTP раннера без авторизации) в HostServices")
        for i, command in enumerate(profile.runner_commands, 1):
            if command.port == naked:
                problems.append(f"R20: RunnerCommand[{i}]: port {naked} — HTTP раннера без авторизации")

    if host_access != "off" and 1 <= hostmcp_effective <= 65534:
        # Порт-пара hostmcp (bearer + backend +1) не должна пересекаться ни с
        # одной занятой парой/портом стека: коллизия backend'а молча вешала бы
        # сервис на чужой listener.
        occupied: dict[int, str] = {
            BRIDGE_PORT: f"портом моста {BRIDGE_PORT}",
            BRIDGE_PORT + 1: f"портом моста {BRIDGE_PORT}",
            COCKPIT_PORT: f"cockpit-портом {COCKPIT_PORT}",
            INGRESS_PORT: f"ingress-портом {INGRESS_PORT}",
        }
        if runner_port:
            occupied[runner_port] = f"runner-портом {runner_port}"
            occupied[runner_port + 1] = f"runner-портом {runner_port}"
        if profile.exposed_mcps:
            gw_port = profile.gateway_port or DEFAULT_GATEWAY_PORT
            occupied[gw_port] = f"GatewayPort {gw_port}"
            occupied[gw_port + 1] = f"GatewayPort {gw_port}"
        for service in profile.host_services:
            occupied.setdefault(service.port, f"HostService {service.port}")
            if service.auth == "bearer":
                occupied.setdefault(service.port + 1, f"backend HostService {service.port}")
        for hm_port in (hostmcp_effective, hostmcp_effective + 1):
            if hm_port in occupied:
                problems.append(f"R45: HostMcpPort {hm_port} конфликтует с {occupied[hm_port]}")

    project_root = Path(profile.project_dir).resolve()
    for mount in profile.deny_mounts:
        if not _MOUNT_RE.fullmatch(mount):
            problems.append(f"R21: DenyMounts {mount!r}: допустимы только символы [A-Za-z0-9._-/]")
            continue
        if mount.startswith("/") or ".." in Path(mount).parts:
            problems.append(f"R43: DenyMounts {mount!r}: путь должен быть относительным и без '..'")
            continue
        target = (project_root / mount).resolve()
        if not target.is_relative_to(project_root):
            problems.append(f"R43: DenyMounts {mount!r}: путь выходит за пределы проекта")
            continue
        if not target.exists():
            problems.append(
                f"WARN R16: DenyMounts {profile.project_dir}/{mount} не существует (ничего не денится)"
            )

    for i, setup in enumerate(profile.setup_cmds, 1):
        if not setup.cmd:
            problems.append(f"R17: SetupCmd[{i}]: Cmd обязателен")

    if not profile.preview_origin:
        problems.append("WARN R19: $PreviewOrigin не задан — preview-туннель не поднимется")

    return problems