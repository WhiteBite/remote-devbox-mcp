"""Public payload builders shared by the cockpit server and the stitch-devbox plugin.

Both surfaces (cockpit HTTP server, plugin RPC commands) are thin clients
over these builders; payload shapes here are the frozen RPC contract.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import subprocess
import threading
import time

from rdm import cli, docker, envfile, envschema, hostos, netprobe, procman, profiles, redact, tokens
from rdm.events import jobs, sink

COMPOSE_PS_TTL_SECONDS = 15.0
PROBE_PORTS_TTL_SECONDS = 5.0
VITALS_PROBE_TIMEOUT_SECONDS = 0.3
LOG_SOURCES: dict[str, tuple[str, ...]] = {
    "host": ("rdm-host/*.out", "rdm-host/*.err"),
    "ingress": ("rdm-ingress/ingress.out", "rdm-ingress/ingress.err"),
    "watchdog": ("rdm-watchdog/watchdog.log",),
    "runner": ("rdm-runner/audit.log",),
    "gateway": (
        "rdm-gateway/gateway.out",
        "rdm-gateway/gateway.err",
        "rdm-gateway/proxy.out",
        "rdm-gateway/proxy.err",
    ),
    "hostmcp": ("rdm-hostmcp/audit.log",),
}


def _log_bases(name: str, temp: pathlib.Path) -> list[pathlib.Path]:
    """Базовые каталоги для glob-паттернов источника.

    Аудит host-mcp переехал из %TEMP% в %LOCALAPPDATA%\\rdm-hostmcp; старые
    логи остаются в TEMP — читаем оба, LOCALAPPDATA в приоритете.
    """
    if name == "hostmcp":
        local = os.environ.get("LOCALAPPDATA", "")
        bases = [pathlib.Path(local)] if local else []
        if not bases or bases[0] != temp:
            bases.append(temp)
        return bases
    return [temp]
_TAIL_LINES = 200
_EVENTS_TAIL_LINES = 2000
_DIFF_TIMEOUT_SECONDS = 5.0
_SENSITIVE_MARKERS = ("TOKEN", "SECRET", "PASSWORD")
_SENSITIVE_KEYS = ("VLESS_SUB_URL", "TUNNEL_TAIL")


def _load_profile(active: str) -> profiles.Profile | None:
    path = profiles.find(active) if active else None
    if path is None:
        return None
    try:
        return profiles.load(path)
    except (ValueError, OSError):
        return None


def read_json(path: pathlib.Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_sensitive(key: str) -> bool:
    return key in _SENSITIVE_KEYS or any(marker in key for marker in _SENSITIVE_MARKERS)


def _masked_env(env_map: dict[str, str]) -> dict[str, str]:
    return {key: tokens.mask(value) if _is_sensitive(key) else value for key, value in sorted(env_map.items())}


def _pidfile_alive(path: pathlib.Path) -> dict[str, int]:
    entries = procman._read_entries(path)
    return {"recorded": len(entries), "alive": sum(1 for entry in entries if hostos.owned(*entry))}


def _watchdog_alive() -> bool:
    return any(hostos.owned(*entry) for entry in procman._read_entries(procman.watchdog_pids_path()))


_compose_ps_lock = threading.Lock()
_compose_ps_cache: tuple[str, str, float] | None = None
_probe_lock = threading.Lock()
_probe_cache: tuple[int, int | None, int | None, int | None, dict[str, bool | None], float] | None = None
_clock = time.monotonic


def invalidate_status_cache() -> None:
    global _compose_ps_cache, _probe_cache
    with _compose_ps_lock:
        _compose_ps_cache = None
    with _probe_lock:
        _probe_cache = None


def _compose_ps(compose_file: str) -> str:
    global _compose_ps_cache
    with _compose_ps_lock:
        now = _clock()
        if _compose_ps_cache is not None:
            cached_file, value, at = _compose_ps_cache
            if cached_file == compose_file and now - at < COMPOSE_PS_TTL_SECONDS:
                return value
        value = docker.compose_ps(compose_file)
        _compose_ps_cache = (compose_file, value, now)
        return value


def _probe_ports(
    port: int, runner_port: int | None, gateway_port: int | None, hostmcp_port: int | None = None
) -> dict[str, bool | None]:
    global _probe_cache
    with _probe_lock:
        now = _clock()
        if _probe_cache is not None:
            cached_port, cached_runner, cached_gateway, cached_hostmcp, value, at = _probe_cache
            if (
                cached_port == port
                and cached_runner == runner_port
                and cached_gateway == gateway_port
                and cached_hostmcp == hostmcp_port
                and now - at < PROBE_PORTS_TTL_SECONDS
            ):
                return value
    value = _probe_ports_live(port, runner_port, gateway_port, hostmcp_port)
    with _probe_lock:
        _probe_cache = (port, runner_port, gateway_port, hostmcp_port, value, _clock())
    return value


def _probe_ports_live(
    port: int, runner_port: int | None, gateway_port: int | None, hostmcp_port: int | None
) -> dict[str, bool | None]:
    def probe(target: int) -> bool:
        return netprobe.can_connect(target, timeout=VITALS_PROBE_TIMEOUT_SECONDS)

    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        pending: dict[str, concurrent.futures.Future[bool]] = {
            "cockpit": pool.submit(probe, port),
            "ingress": pool.submit(probe, procman.INGRESS_PORT),
            "bridge": pool.submit(probe, profiles.BRIDGE_PORT),
        }
        if runner_port:
            pending["runner"] = pool.submit(probe, runner_port)
        if gateway_port:
            pending["gateway"] = pool.submit(probe, gateway_port)
        if hostmcp_port:
            # hostmcp — bearer-сервис: auth-proxy на порту, backend на port+1;
            # живость поверхности = оба слушают, иначе агент получит 502/503
            pending["hostmcp"] = pool.submit(probe, hostmcp_port)
            pending["hostmcp_backend"] = pool.submit(probe, hostmcp_port + 1)
        return {name: future.result() for name, future in pending.items()}


def build_status(port: int) -> dict[str, object]:
    env_map = envfile.EnvFile.load(cli.ENV_FILE).as_map()
    active = env_map.get("ACTIVE_PROFILE", "")
    profile_path = profiles.find(active) if active else None
    runner_port = cli._runner_port(env_map)
    gateway_port = cli._gateway_port(env_map)
    hostmcp_port, _hostmcp_tier = cli._hostmcp_access(env_map)
    profile = _load_profile(active)
    host_access: dict[str, object] = {"tier": "off", "shell_enabled": False}
    if profile is not None:
        host_access = {
            "tier": getattr(profile, "host_access", "off") or "off",
            # tier-3 shell — persistent opt-in в профиле, плитка обязана его
            # показывать всегда, а не только когда манифест свежий
            "shell_enabled": bool(getattr(profile, "host_shell_enabled", False)),
        }
    return {
        "compose_ps": _compose_ps(cli.COMPOSE_FILE),
        "ports": _probe_ports(port, runner_port, gateway_port, hostmcp_port),
        "host_services": _pidfile_alive(hostos.state_dir() / "rdm-host" / f"{active}-pids.txt"),
        "ingress_pids": _pidfile_alive(hostos.state_dir() / "rdm-ingress" / "pids.txt"),
        "watchdog": _watchdog_alive(),
        "env": _masked_env(env_map),
        "manifest": read_json(cli.MANIFEST_PATH),
        "profile": {"active": active, "source_dir": str(profile_path.parent) if profile_path else None},
        "host_access": host_access,
    }


def _tail(path: pathlib.Path, needle: str) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()[-_TAIL_LINES:]
    if needle:
        lines = [line for line in lines if needle in line.lower()]
    return [redact.redact_text(line) for line in lines]


def _active_profile() -> str:
    return envfile.EnvFile.load(cli.ENV_FILE).as_map().get("ACTIVE_PROFILE", "")


def collect_logs(source: str, needle: str) -> list[dict[str, object]]:
    temp = hostos.state_dir()
    active = _active_profile()
    logs: list[dict[str, object]] = []
    for name in (source,) if source else tuple(LOG_SOURCES):
        files = sorted(
            path
            for base in _log_bases(name, temp)
            for pattern in LOG_SOURCES[name]
            for path in base.glob(pattern)
        )
        if name == "host" and active:
            prefix = f"{active}-"
            files = [path for path in files if path.name.startswith(prefix)]
        for path in files:
            lines = _tail(path, needle)
            if lines:
                logs.append({"source": name, "file": path.name, "lines": lines})
    return logs


def exposure_payload() -> dict[str, object] | None:
    env_map = envfile.EnvFile.load(cli.ENV_FILE).as_map()
    active = env_map.get("ACTIVE_PROFILE", "")
    profile = _load_profile(active)
    if profile is None:
        return None
    manifest = read_json(cli.MANIFEST_PATH)
    manifest = manifest if isinstance(manifest, dict) else {}
    return {
        "profile": {"name": active, "project_dir": profile.project_dir},
        "allowed_ports": manifest.get("allowed_ports", []),
        "endpoints": manifest.get("endpoints", []),
    }


def _git_porcelain(project_dir: str) -> list[str] | None:
    if not project_dir:
        return None
    from rdm.runtime import _host_bin  # noqa: PLC0415

    git = _host_bin("git") or "git"
    try:
        inside = subprocess.run(
            [git, "-C", project_dir, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_DIFF_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    try:
        status = subprocess.run(
            [git, "-C", project_dir, "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_DIFF_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if status.returncode != 0:
        return None
    return [line for line in status.stdout.splitlines() if line.strip()]


def diff_payload() -> dict[str, object]:
    env_map = envfile.EnvFile.load(cli.ENV_FILE).as_map()
    profile = _load_profile(env_map.get("ACTIVE_PROFILE", ""))
    if profile is None:
        return {"git": False}
    porcelain = _git_porcelain(profile.project_dir)
    if porcelain is None:
        return {"git": False}
    return {"git": True, "porcelain": porcelain}


def read_events() -> list[dict[str, object]]:
    try:
        text = sink.default_events_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    events: list[dict[str, object]] = []
    for line in text.splitlines()[-_EVENTS_TAIL_LINES:]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def jobs_payload() -> dict[str, object]:
    events = read_events()
    return {
        "jobs": jobs.correlate(events)["jobs"],
        "stalled": jobs.stall_alarm(events, time.time()),
    }


def env_entries_payload() -> dict[str, object]:
    env_map = envfile.EnvFile.load(cli.ENV_FILE).as_map()
    return {"entries": envschema.entries(env_map)}


def env_apply_patch(patch: dict[str, object]) -> dict[str, object]:
    env = envfile.EnvFile.load(cli.ENV_FILE)
    env_map = env.as_map()
    new_map, errors, restart = envschema.apply_patch(env_map, patch)
    if errors:
        return {"valid": False, "errors": errors, "restart": []}
    dirty = False
    for key, value in new_map.items():
        if env_map.get(key, "") != value:
            env.set(key, value)
            dirty = True
    # no-op патч не должен бампать mtime .env — иначе env_version растёт
    # на каждом save и фронт перечитывает конфиг зря
    if dirty:
        env.write(cli.ENV_FILE)
    return {"valid": True, "errors": [], "restart": restart}


def permissions_payload() -> dict[str, object]:
    events = read_events()
    correlated = jobs.correlate(events)
    permissions = [
        job
        for job in correlated["jobs"]
        if job.get("permission") is not None or job.get("status") == "awaiting_permission"
    ]
    return {"permissions": permissions, "stalled": jobs.stall_alarm(events, time.time())}
