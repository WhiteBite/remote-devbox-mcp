"""Chain diagnostics for the devbox host side."""

from __future__ import annotations

import json
import pathlib
import secrets
import sys

from rdm import docker, hostos, netprobe, ports, procman, profiles, runtime
from rdm.events import sink
from rdm.freeze import app_dir

_HOME = app_dir()
_DEFAULT_COMPOSE = str(_HOME / "docker-compose.yml")
_INGRESS_PORT = 8799
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "0.0.0.0", "::"})
_COCKPIT_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1"})
_EVENTS_DROP_WARN_RATIO = 0.2


def _first_entry(path: pathlib.Path) -> tuple[int, float | None, str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    for line in text.splitlines():
        fields = line.split("|", 2)
        if fields and fields[0].isdigit():
            try:
                recorded = float(fields[1]) if len(fields) > 1 and fields[1] else None
            except ValueError:
                recorded = None
            marker = fields[2] if len(fields) > 2 else ""
            return (int(fields[0]), recorded, marker)
    return None


class _Report:
    def __init__(self) -> None:
        self.failed = False

    def check(self, name: str, ok: bool, hint: str = "") -> None:
        if ok:
            print(f"[PASS] {name}")
        else:
            self.failed = True
            print(f"[FAIL] {name} — {hint}")


def _port_allowed(profile: profiles.Profile, port: int) -> bool:
    if port in profile.port_deny:
        return False
    return port in profile.allowed_ports or any(lo <= port <= hi for lo, hi in profile.port_ranges)


def _registry_ports(project_dir: str) -> frozenset[int] | None:
    if not project_dir:
        return None
    found: set[int] = set()
    seen = False
    for path in pathlib.Path(project_dir).glob("tools/*/registry.json"):
        seen = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ops = data.get("ops") if isinstance(data, dict) else None
        if not isinstance(ops, dict):
            continue
        found.update(
            spec["port"] for spec in ops.values() if isinstance(spec, dict) and isinstance(spec.get("port"), int)
        )
    return frozenset(found) if seen else None


def _runner_check(profile: profiles.Profile, report: _Report) -> None:
    if not profile.runner_commands:
        return
    port = profile.runner_port or ports.DEFAULT_RUNNER_PORT
    try:
        listening = netprobe.can_connect(port)
    except OSError:
        print(f"[WARN] runner {port}: проба невозможна")
        return
    report.check(f"runner listen {port}", listening, "devbox.py start, затем devbox.py doctor")


def _gateway_check(profile: profiles.Profile, report: _Report) -> None:
    if not profile.exposed_mcps:
        return
    port = profile.gateway_port or ports.DEFAULT_GATEWAY_PORT
    try:
        listening = netprobe.can_connect(port)
    except OSError:
        print(f"[WARN] gateway {port}: проба невозможна")
        return
    report.check(f"gateway listen {port}", listening, "devbox.py use <имя> перезапустит gateway")


def _hostmcp_check(profile: profiles.Profile, report: _Report) -> None:
    if profile.host_access == "off":
        return
    port = profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT
    if sys.platform != "win32":
        report.check(
            "hostmcp platform",
            False,
            "host-access v1 поддерживается только на Windows; host-access enable взаимно отклоняется до мутаций",
        )
        return
    proxy = netprobe.can_connect(port)
    backend = netprobe.can_connect(port + 1)
    report.check(
        f"hostmcp listen {port}/{port + 1}",
        proxy and backend,
        "devbox.py host-access disable && devbox.py host-access enable <tier> или devbox.py use <имя>",
    )
    owners = []
    for busy in (port, port + 1):
        pid = hostos.find_pid_by_port(busy)
        if pid is None:
            continue
        ours = procman.hostmcp_pair_process(pid)
        if not ours:
            exe = hostos.process_exe(pid) or "unknown-exe"
            owners.append(f":{busy} pid={pid} exe={exe}")
    report.check(
        "hostmcp port owner",
        not owners,
        "порты держит чужой процесс: " + "; ".join(owners),
    )
    report.check(
        "hostmcp bearer auth probe",
        netprobe.bearer_challenge(port + 1),
        "backend не вернул JSON 401 без токена — возможно слушает чужой процесс или middleware мертво",
    )
    try:
        from rdm import cli as _cli

        effective = _cli.read_hostmcp_effective_status()
    except (ImportError, OSError, ValueError):
        effective = {}
    if effective:
        tier = str(effective.get("tier") or profile.host_access)
        degraded = bool(effective.get("degraded")) or tier != profile.host_access
        print(f"[INFO] hostmcp effective tier: {tier}" + (" (degraded by elevation policy)" if degraded else ""))
    else:
        print("[WARN] hostmcp effective tier: marker отсутствует/протух — перезапусти devbox.py host-access restart")


def _runtime_drift_check(env_map: dict[str, str], report: _Report) -> None:
    pinned = (env_map.get("RUNTIME_EFFECTIVE") or "").strip().lower()
    if pinned not in ("docker", "podman", "wsl", "host"):
        return
    fresh = runtime._resolve_fresh(env_map)
    report.check(
        f"runtime pin {pinned}",
        fresh == pinned or fresh == "unavailable",
        f"свежий резолв runtime={fresh}; выполни devbox.py down && devbox.py start для миграции",
    )


def _ui_port_check(profile: profiles.Profile, report: _Report) -> None:
    if profile.ui_port is None:
        return
    ui_port = profile.ui_port
    allowed = ui_port in profile.allowed_ports or any(lo <= ui_port <= hi for lo, hi in profile.port_ranges)
    report.check(
        f"ui_port {ui_port}",
        allowed and ui_port not in profile.port_deny,
        f"devbox.py allow {ui_port} --ui",
    )


def _cockpit_loopback_check(report: _Report) -> None:
    if hostos.psutil is None:
        return
    try:
        connections = hostos.psutil.net_connections(kind="tcp")
    except (OSError, hostos.psutil.AccessDenied):
        print("[WARN] cockpit loopback: net_connections недоступен — пропуск")
        return
    binds = [
        conn.laddr.ip
        for conn in connections
        if conn.status == hostos.psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == ports.COCKPIT_PORT
    ]
    if not binds:
        report.check("cockpit loopback", True)
        return
    foreign = sorted({ip for ip in binds if ip not in _COCKPIT_LOOPBACK_IPS})
    report.check(
        "cockpit loopback",
        not foreign,
        f"порт {ports.COCKPIT_PORT} слушает на {', '.join(foreign)} — cockpit требует только 127.0.0.1/::1",
    )


def _cockpit_protected_check(report: _Report) -> None:
    manifest_path = hostos.state_dir() / "rdm-host" / "rdm-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("[SKIP] cockpit port protected: манифест ещё не опубликован")
        return
    except (OSError, ValueError):
        print("[WARN] cockpit port protected: манифест нечитаем — пропуск")
        return
    allowed = manifest.get("allowed_ports") if isinstance(manifest, dict) else None
    published = allowed if isinstance(allowed, list) else []
    report.check(
        "cockpit port protected",
        ports.COCKPIT_PORT not in published,
        f"cockpit-порт {ports.COCKPIT_PORT} в allowed_ports манифеста — devbox.py use <имя>",
    )


def _events_parse_rate_warn() -> None:
    path = sink.default_events_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print("[SKIP] events parse-rate: файл событий ещё не создан")
        return
    except (OSError, UnicodeDecodeError):
        print("[WARN] events parse-rate: файл нечитаем — пропуск")
        return
    total = 0
    dropped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        total += 1
        if event.get("unparsed") or event.get("truncated"):
            dropped += 1
    if total == 0:
        print("[SKIP] events parse-rate: событий ещё нет")
        return
    if dropped / total > _EVENTS_DROP_WARN_RATIO:
        print(
            f"[WARN] events parse-rate: {dropped}/{total} не распознано —"
            " возможен дрейф формы JobView в ответах моста"
        )
    else:
        print(f"[PASS] events parse-rate: {dropped}/{total} не распознано")


def _drift_warns(profile: profiles.Profile, registry: frozenset[int]) -> None:
    for port in sorted(registry):
        if port in profile.port_deny:
            continue
        if not _port_allowed(profile, port):
            print(f"[WARN] drift: порт {port} в registry, но не в политике профиля — devbox.py allow {port}")
    for port in profile.allowed_ports:
        if port in profile.port_deny:
            continue
        if any(lo <= port <= hi for lo, hi in profile.port_ranges):
            continue
        if port not in registry:
            print(f"[WARN] drift: порт {port} в allowed_ports без потребителя в registry — перенеси в port_ranges или убери")


def _reverse_scan_warns(profile: profiles.Profile, registry: frozenset[int] | None) -> None:
    if hostos.psutil is None:
        return
    live: set[int] = set()
    try:
        connections = hostos.psutil.net_connections(kind="tcp")
    except (OSError, hostos.psutil.AccessDenied):
        print("[WARN] scan: net_connections недоступен — пропуск")
        return
    for conn in connections:
        if conn.status != hostos.psutil.CONN_LISTEN or not conn.laddr:
            continue
        if conn.laddr.ip in _LOOPBACK_IPS:
            live.add(conn.laddr.port)
    for port in sorted(live):
        if any(lo <= port <= hi for lo, hi in profile.port_ranges) and port in profile.port_deny:
            print(f"[WARN] scan: порт {port} жив, в port_ranges и port_deny — диапазон его не открывает")
        if registry is not None and port in registry and port not in profile.port_deny and not _port_allowed(profile, port):
            print(f"[WARN] scan: порт {port} жив (loopback, registry), но закрыт политикой — devbox.py allow {port}")


def run(env_map: dict[str, str], compose_file: str | None = None, prober=None) -> int:
    compose_file = compose_file or _DEFAULT_COMPOSE
    probe = prober or netprobe.probe_http
    report = _Report()
    backend = runtime.backend_for(env_map, compose_file)
    runtime_name = backend.name
    _runtime_drift_check(env_map, report)
    if runtime_name == "docker":
        report.check("docker engine", docker.run("info").returncode == 0, "Docker Desktop не запущен")
    elif runtime_name == "podman":
        report.check("podman engine", runtime.podman_available(), "podman machine старт/установка")
    elif runtime_name == "wsl":
        distros = runtime.wsl_distros()
        report.check("wsl distro", bool(distros), "нет пользовательского WSL2-дистрибутива (wsl --install)")
    else:
        tools = runtime.host_tools()
        report.check(
            "host tools (node/npm/git)",
            all(tools[name] for name in ("node", "npm", "git")),
            "host runtime: поставь node 22+, npm и git — они нужны мосту вне контейнера",
        )
        print("[WARN] host runtime: без контейнерной изоляции — deny-mounts и sandbox не действуют")
    report.check("psutil", hostos.psutil is not None, "python -m pip install psutil")
    keys = ("MCP_BEARER_TOKEN", "MCP_PUBLIC_TOKEN", "INGRESS_TOKEN", "PROJECT_DIR")
    report.check(".env keys", all(env_map.get(key) for key in keys), "заполни токены и PROJECT_DIR в home/.env")
    report.check(
        "token lengths >=24",
        all(len(env_map.get(key, "")) >= 24 for key in ("MCP_BEARER_TOKEN", "MCP_PUBLIC_TOKEN", "INGRESS_TOKEN")),
        "токен короче 24 символов",
    )
    active = env_map.get("ACTIVE_PROFILE", "")
    profile_path = profiles.find(active) if active else None
    report.check("profile exists", profile_path is not None, "devbox.py use <имя>")
    profile: profiles.Profile | None = None
    if profile_path is not None:
        profile = profiles.load(profile_path)
        problems = [p for p in profiles.validate(profile) if not p.startswith("WARN")]
        report.check("profile validation", not problems, "; ".join(problems))
    if runtime_name in ("docker", "podman"):
        report.check("override yml", (_HOME / "docker-compose.override.yml").exists(), "devbox.py use <имя>")
    report.check(
        f"toolbox healthy ({runtime_name})",
        backend.toolbox_healthy(),
        "devbox.py start / docker compose up -d toolbox",
    )
    if runtime_name not in ("docker", "podman"):
        print(f"[SKIP] relay/egress: compose-проверки не применимы к runtime={runtime_name}")
    elif env_map.get("INGRESS_MODE", "").strip().lower() == "relay":
        relay = docker.compose("ps", "relay", "--format", "{{.Status}}", compose_file=compose_file, exe=backend.exe).stdout
        report.check("relay up", "Up" in relay, "docker compose --profile relay up -d relay")
    else:
        egress_service = "vpn" if env_map.get("EGRESS_CONTAINER") == "rdm-vpn" else "egress"
        egress = docker.compose("ps", egress_service, "--format", "{{.Status}}", compose_file=compose_file, exe=backend.exe).stdout
        report.check(f"egress {egress_service} healthy", "healthy" in egress, f"docker compose logs {egress_service}")
    ingress_entry = _first_entry(hostos.state_dir() / "rdm-ingress" / "pids.txt")
    report.check(
        "ingress pid",
        ingress_entry is not None and hostos.owned(*ingress_entry),
        "devbox.py ingress start",
    )
    report.check("ingress listen 8799", netprobe.can_connect(_INGRESS_PORT), "перезапусти devbox.py ingress start")
    listener_pid = hostos.find_pid_by_port(_INGRESS_PORT)
    report.check(
        "ingress port owner",
        listener_pid is None or (ingress_entry is not None and listener_pid == ingress_entry[0]),
        f"порт 8799 держит зомби-процесс pid={listener_pid} — devbox.py ingress stop && devbox.py ingress start",
    )
    watchdog_entry = _first_entry(procman.watchdog_pids_path())
    report.check(
        "watchdog",
        watchdog_entry is not None and hostos.owned(*watchdog_entry),
        "devbox.py watchdog start — без него мёртвые ingress/relay не реанимируются",
    )
    url = netprobe.issued_url(env_map)
    report.check("ingress url", bool(url), "docker compose logs cloudflared-ingress")
    if url:
        report.check(
            "bridge via ingress 200",
            probe(f"{url}/p/{profiles.BRIDGE_PORT}/healthz", env_map.get("MCP_BEARER_TOKEN")) == 200,
            "docker compose logs toolbox",
        )
        report.check(
            "ingress auth 401",
            probe(f"{url}/p/{profiles.BRIDGE_PORT}/mcp", "wrong-" + secrets.token_hex(8)) == 401,
            "проверь MCP_BEARER_TOKEN/INGRESS_TOKEN",
        )
        report.check(
            "allowlist 403",
            probe(f"{url}/p/1/", env_map.get("INGRESS_TOKEN")) == 403,
            "проверь ALLOWED_PORTS",
        )
    preview_origin = (env_map.get("PREVIEW_ORIGIN") or "").strip()
    if preview_origin:
        origin_probe = preview_origin.replace("host.docker.internal", "127.0.0.1")
        report.check(
            "preview origin",
            probe(origin_probe, None) != 0,
            f"{preview_origin} не отвечает — preview-туннель мёртв до запуска dev-сервера",
        )
    pids_path = hostos.state_dir() / "rdm-host" / f"{active}-pids.txt"
    dead = 0
    try:
        for line in pids_path.read_text(encoding="utf-8").splitlines():
            fields = line.split("|", 2)
            if not fields or not fields[0].isdigit():
                continue
            marker = fields[2] if len(fields) > 2 else ""
            recorded = float(fields[1]) if len(fields) > 1 and fields[1] else None
            if not hostos.owned(int(fields[0]), recorded, marker):
                dead += 1
    except FileNotFoundError:
        pass
    report.check("host services alive", dead == 0, "devbox.py use <имя> перезапустит")
    _cockpit_loopback_check(report)
    _cockpit_protected_check(report)
    _events_parse_rate_warn()
    if profile is not None:
        _runner_check(profile, report)
        _ui_port_check(profile, report)
        _gateway_check(profile, report)
        _hostmcp_check(profile, report)
        registry = _registry_ports(profile.project_dir)
        if registry is not None:
            _drift_warns(profile, registry)
        _reverse_scan_warns(profile, registry)
    gitleaks = hostos.state_dir() / "rdm-host" / f"gitleaks-{active}.json"
    if gitleaks.exists():
        try:
            findings = json.loads(gitleaks.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            findings = []
        if findings:
            print(f"[WARN] gitleaks: найдено секретов {len(findings)} — проверь DenyMounts")
        else:
            print("[PASS] gitleaks clean")
    else:
        print("[SKIP] gitleaks отчёт ещё не готов")
    return 1 if report.failed else 0