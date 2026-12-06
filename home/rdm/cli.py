"""devbox CLI: apply project profiles and orchestrate the host side."""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import os
import pathlib
import re
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable

from rdm import (
    envfile,
    freeze,
    hostos,
    netprobe,
    ports,
    procman,
    profiles,
    render,
    runtime,
    tokens,
    tunnels,
)
from rdm.ui import auth

HOME_DIR = freeze.app_dir()
ENV_FILE = HOME_DIR / ".env"
OVERRIDE_FILE = HOME_DIR / "docker-compose.override.yml"
COMPOSE_FILE = str(HOME_DIR / "docker-compose.yml")
LOG_ROOT = hostos.state_dir() / "rdm-host"
MANIFEST_PATH = LOG_ROOT / "rdm-manifest.json"
BRIDGE_PORT = ports.BRIDGE_PORT
INGRESS_PORT = 8799
_NAME_RE = re.compile(r"[\w.\-]+")
_COCKPIT_WAIT_SECONDS = 5.0
_LOCK_WAIT_SECONDS = 10.0
_LOCK_LOCAL = threading.local()


def _action_lock_path() -> pathlib.Path:
    return procman.action_lock_path()


def _single_flight(fn: Callable[..., int]) -> Callable[..., int]:
    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> int:
        if getattr(_LOCK_LOCAL, "depth", 0):
            return fn(*args, **kwargs)
        try:
            with hostos.action_lock(_action_lock_path(), timeout=_LOCK_WAIT_SECONDS):
                _LOCK_LOCAL.depth = 1
                return fn(*args, **kwargs)
        except hostos.ActionLockError as error:
            print(f"другое действие devbox уже выполняется ({error}); повтори позже", file=sys.stderr)
            return 1
        finally:
            _LOCK_LOCAL.depth = 0

    return wrapper


def _issued_url(env_map: dict[str, str]) -> str:
    return netprobe.issued_url(env_map, COMPOSE_FILE)


def _backend(
    env_map: dict[str, str],
) -> runtime.DockerBackend | runtime.HostBackend | runtime.WslBackend | runtime.UnavailableBackend:
    return runtime.backend_for(env_map, COMPOSE_FILE)


def _preview_url(env_map: dict[str, str]) -> str:
    public = env_map.get("PUBLIC_PREVIEW_URL")
    if public:
        return public
    return tunnels.from_logs(_backend(env_map).logs("cloudflared-preview"))


def _runner_port(env_map: dict[str, str]) -> int | None:
    name = env_map.get("ACTIVE_PROFILE")
    path = profiles.find(name) if name else None
    if path is None:
        return None
    try:
        profile = profiles.load(path)
    except (ValueError, OSError):
        return None
    return ports.compute_port_policy(profile).runner_port


def _self_authed_ports(env_map: dict[str, str]) -> tuple[int, ...]:
    name = env_map.get("ACTIVE_PROFILE")
    path = profiles.find(name) if name else None
    if path is None:
        return ()
    try:
        profile = profiles.load(path)
    except (ValueError, OSError):
        return ()
    return tuple(port for port in ports.compute_port_policy(profile).self_authed if port != BRIDGE_PORT)


def _load_active_profile(env_map: dict[str, str]) -> profiles.Profile | None:
    name = env_map.get("ACTIVE_PROFILE")
    path = profiles.find(name) if name else None
    if path is None:
        return None
    try:
        return profiles.load(path)
    except (ValueError, OSError):
        return None


def _gateway_port(env_map: dict[str, str]) -> int | None:
    profile = _load_active_profile(env_map)
    return tokens.gateway_port_for(profile) if profile is not None else None


def _hostmcp_access(env_map: dict[str, str]) -> tuple[int | None, str]:
    """Порт/тир host-mcp для handoff-текста; off наружу не рекламируется."""
    profile = _load_active_profile(env_map)
    if profile is None or profile.host_access == "off":
        return None, ""
    return profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT, profile.host_access


def _ensure_hostmcp_token(env: envfile.EnvFile, profile: profiles.Profile, *, rotate: bool = False) -> str:
    """Отдельный токен host-mcp: не переиспользуем MCP_PUBLIC_TOKEN."""
    token = env.get("HOSTMCP_TOKEN") or ""
    if getattr(profile, "host_access", "off") == "off":
        return token
    if rotate or not token:
        token = secrets.token_urlsafe(32)
        env.set("HOSTMCP_TOKEN", token)
    return token


def _print_host_service_report(report: list[str]) -> None:
    """Не прячем частичные падения host-сервисов в успешном apply_use."""
    for line in report:
        print(f"host-service: {line}")
    if any("FAILED" in line for line in report):
        print(
            "ВНИМАНИЕ: часть host-сервисов не поднялась — смотри FAILED выше и *.err в rdm-host",
            file=sys.stderr,
        )


def _runner_json(command: profiles.RunnerCommand) -> dict[str, object]:
    return {
        "name": command.name,
        "cmd": list(command.cmd),
        "description": command.description,
        "args": {
            name: {"type": spec.type, "position": spec.position, "allow_dash": spec.allow_dash}
            for name, spec in command.args
        },
        "background": command.background,
        "port": command.port,
        "timeout": command.timeout,
    }


def _script_json(script: profiles.Script) -> dict[str, object]:
    return {"name": script.name, "cmd": list(script.cmd), "description": script.description}


def _with_runner(profile: profiles.Profile, name: str) -> profiles.Profile:
    if profile.host_access != "off":
        # HOSTMCP_* передаётся дочернему процессу whitelist'ом в procman, не через os.environ.
        profile = ports.with_hostmcp_service(profile)
    if not profile.runner_commands:
        os.environ.pop("RUNNER_CONFIG", None)
        return profile
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    config = LOG_ROOT / f"runner-{name}.json"
    config.write_text(
        json.dumps(
            {
                "profile": name,
                "cwd": profile.project_dir,
                "commands": [_runner_json(command) for command in profile.runner_commands],
                "scripts": [_script_json(script) for script in profile.scripts],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.environ["RUNNER_CONFIG"] = str(config)
    return ports.with_runner_service(profile)


def _ingress_env(env_map: dict[str, str]) -> dict[str, str]:
    return {
        "INGRESS_TOKEN": env_map.get("INGRESS_TOKEN", ""),
        "PROXY_PORT": str(INGRESS_PORT),
        "SELF_AUTHED_PORTS": env_map.get("SELF_AUTHED_PORTS", ""),
        "ALLOWED_PORTS": env_map.get("ALLOWED_PORTS", ""),
        "ALLOWED_PORT_RANGES": env_map.get("ALLOWED_PORT_RANGES", ""),
        "DENIED_PORTS": env_map.get("DENIED_PORTS", ""),
        "RDM_MANIFEST_PATH": str(MANIFEST_PATH),
    }


def _ensure_relay_subdomain(env: envfile.EnvFile) -> None:
    if (env.get("INGRESS_MODE") or "").strip().lower() != "relay":
        return
    if (env.get("RELAY_SUBDOMAIN") or "").strip():
        return
    env.set("RELAY_SUBDOMAIN", f"devbox-{secrets.token_hex(4)}")


def _start_relay(env_map: dict[str, str]) -> int:
    mode = env_map.get("INGRESS_MODE", "").strip().lower()
    if mode == "manual":
        return 0
    backend = _backend(env_map)
    if mode == "auto":
        if backend.tunnel_up("relay") != 0:
            print("auto: relay не поднялся, ingress останется на PUBLIC_URL", file=sys.stderr)
        return 0
    if mode == "relay":
        rc = backend.tunnel_up("relay")
        # именованный туннель поднимаем параллельно: PUBLIC_URL — браузерный
        # вход без localtunnel-заглушки, лок.lt остаётся MCP-входом
        if (env_map.get("PUBLIC_URL") or "").strip() and (env_map.get("TUNNEL_TAIL") or "").strip():
            backend.tunnel_up("cloudflared-ingress")
        return rc
    return backend.tunnel_up("cloudflared-ingress")


def _ingress_candidates(env_map: dict[str, str]) -> list[str]:
    """URL-кандидаты на роль выдаваемого ingress-адреса, в порядке приоритета."""
    candidates: list[str] = []
    resolved = netprobe.ingress_url(env_map, COMPOSE_FILE)
    if resolved:
        candidates.append(resolved)
    subdomain = (env_map.get("RELAY_SUBDOMAIN") or "").strip()
    if subdomain:
        candidates.append(f"https://{subdomain}.loca.lt")
    issued = (env_map.get("RELAY_URL") or "").strip()
    if issued:
        candidates.append(issued)
    public = (env_map.get("PUBLIC_URL") or "").strip()
    if public:
        candidates.append(public)
    return list(dict.fromkeys(candidates))


def _await_ingress_url(env_map: dict[str, str], timeout: float = 60.0) -> None:
    """Wait for the tunnel to produce a URL; in manual mode there is no tunnel to wait for."""
    mode = (env_map.get("INGRESS_MODE") or "").strip().lower()
    if mode == "manual":
        return
    token = env_map.get("INGRESS_TOKEN") or None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Логи туннеля могут содержать мёртвый субдомен (localtunnel
        # переподключается на случайный адрес, а старый анонс остаётся в
        # хвосте): перед записью в RELAY_URL проверяем, что адрес отвечает.
        for url in _ingress_candidates(env_map):
            if netprobe.tunnel_alive(url, token):
                env = envfile.EnvFile.load(ENV_FILE)
                env.set("RELAY_URL", url)
                env.write(ENV_FILE)
                return
        time.sleep(1.0)


def _write_manifest_with_url(profile: profiles.Profile, name: str, env_map: dict[str, str], ingress_url: str) -> None:
    manifest_profile = ports.with_hostmcp_service(ports.with_runner_service(profile))
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(
        json.dumps(
            render.build_manifest(
                manifest_profile,
                name,
                ingress_url,
                manifest_profile.mode,
                (env_map.get("PUBLIC_URL") or "").strip(),
            ),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _write_manifest(profile: profiles.Profile, name: str, env_map: dict[str, str]) -> None:
    _write_manifest_with_url(profile, name, env_map, _issued_url(env_map))


def _env_only_ingress_url(env_map: dict[str, str]) -> str:
    """Ingress URL из уже записанного env без docker/compose log inspection.

    Семантика повторяет netprobe.issued_url: в manual-режиме PUBLIC_URL важнее
    любого исторического RELAY_URL, иначе fast-path мог записать в manifest
    мёртвый relay после переключения оператора на named tunnel.
    """
    if (env_map.get("INGRESS_MODE") or "").strip().lower() == "manual":
        return (env_map.get("PUBLIC_URL") or "").strip()
    return (
        (env_map.get("RELAY_URL") or "").strip()
        or (env_map.get("PUBLIC_URL") or "").strip()
    )


def _refresh_manifest_from_env() -> None:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    name = env_map.get("ACTIVE_PROFILE")
    path = profiles.find(name) if name else None
    if path is None:
        return
    try:
        profile = profiles.load(path)
    except (ValueError, OSError):
        return
    _write_manifest(profile, name, env_map)


def _emit_agent_artifacts(profile: profiles.Profile, name: str, allowed: str, env_map: dict[str, str]) -> bool:
    agents = render.render_agents_md(
        profile, name, profile.toolchain, profile.mode, allowed, profiles.available()
    )
    return _backend(env_map).emit_artifacts(profile, name, agents)


def _start_gitleaks(profile: profiles.Profile, name: str, env_map: dict[str, str]) -> None:
    if os.environ.get("SKIP_GITLEAKS"):
        return
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    config = HOME_DIR / "docker" / "gitleaks.toml"
    _backend(env_map).gitleaks(profile, name, LOG_ROOT, config)


@_single_flight
def apply_use(name: str, with_watchdog: bool = True) -> int:
    path = profiles.find(name)
    if path is None:
        print(f"нет профиля {name}", file=sys.stderr)
        return 1
    if not _NAME_RE.fullmatch(name):
        print(f"имя профиля {name!r}: допустимы только буквы, цифры, точка, дефис, подчёркивание", file=sys.stderr)
        return 1
    try:
        profile = profiles.load(path)
    except (ValueError, OSError) as error:
        print(f"profile error: {error}", file=sys.stderr)
        return 1
    problems = profiles.validate(profile)
    for problem in problems:
        if problem.startswith("WARN"):
            print(f"profile warn: {problem[5:]}")
    errors = [problem for problem in problems if not problem.startswith("WARN")]
    if errors:
        for error in errors:
            print(f"profile error: {error}", file=sys.stderr)
        return 1
    if profile.preview_origin:
        origin_probe = profile.preview_origin.replace("host.docker.internal", "127.0.0.1")
        if netprobe.probe_http(origin_probe, None, timeout=2.0) == 0:
            print(
                f"profile warn: preview_origin {profile.preview_origin} не отвечает — "
                "preview-туннель будет мёртв до запуска dev-сервера"
            )
    base_profile = profile
    profile = _with_runner(profile, name)
    env = envfile.EnvFile.load(ENV_FILE)
    hostmcp_token = _ensure_hostmcp_token(env, base_profile)
    active = env.get("ACTIVE_PROFILE")
    if active:
        procman.stop_host_services(active)
    for key, value in render.env_fields(profile, name, env.get("TUNNEL_TOKEN") or "").items():
        if value is None:
            env.remove(key)
        else:
            env.set(key, value)
    policy = ports.compute_port_policy(profile)
    allowed_text = ",".join(str(port) for port in policy.allowed)
    if policy.ranges:
        range_text = ",".join(f"{lo}-{hi}" for lo, hi in policy.ranges)
        allowed_text = f"{allowed_text}; ranges {range_text}" if allowed_text else f"ranges {range_text}"
    _ensure_relay_subdomain(env)
    # Пин эффективного runtime на время жизни стека: иначе смена окружения
    # (погасший Docker Desktop и т.п.) молча переключила бы backend, а процессы
    # старого остались бы висеть (split-brain). Пин пересчитывается при каждом
    # apply_use от свежего резолва — миграция осознанная, через down && start.
    fresh_runtime = runtime._resolve_fresh(env.as_map())
    old_runtime = (env.get("RUNTIME_EFFECTIVE") or "").strip().lower()
    if (
        fresh_runtime != "unavailable"
        and old_runtime in ("docker", "podman", "wsl", "host")
        and old_runtime != fresh_runtime
    ):
        # Смена backend'а без остановки старого оставляла split-brain: pin уже
        # перезаписан, а процессы/контейнеры прежнего backend'а жили вне нового
        # lifecycle. Останавливаем именно старый backend до смены пина.
        # Туннели переживают toolbox (у host/wsl это отдельные процессы), поэтому
        # tunnels_stop вызывается ВСЕГДА, даже когда toolbox уже missing.
        old_env = dict(env.as_map())
        old_env["RUNTIME_EFFECTIVE"] = old_runtime
        old_backend = runtime.backend_for(old_env, COMPOSE_FILE)
        print(f"runtime migration: останавливаю старый backend {old_runtime} перед переходом на {fresh_runtime}")
        old_backend.tunnels_stop()
        old_backend.toolbox_stop()
        # Best-effort верификация остановки: stop-API ничего не возвращают,
        # поэтому перепроверяем состояние и громко предупреждаем о сиротах —
        # pin всё равно перезаписывается, молчать о выживших процессах нельзя.
        state_after = old_backend.toolbox_state()
        if state_after != "missing":
            print(
                f"ВНИМАНИЕ: runtime migration: старый backend {old_runtime} не остановился "
                f"(toolbox_state={state_after}); процессы прежнего runtime могли уйти сиротами — "
                "проверь devbox.py doctor и зачисти вручную",
                file=sys.stderr,
            )
    if fresh_runtime != "unavailable":
        env.set("RUNTIME_EFFECTIVE", fresh_runtime)
    env.write(ENV_FILE)
    dir_mounts = frozenset(
        mount
        for mount in profile.deny_mounts
        if (pathlib.Path(profile.project_dir) / mount).is_dir()
    )
    OVERRIDE_FILE.write_text(render.render_override(profile, dir_mounts), encoding="utf-8")
    env_map = env.as_map()
    report = procman.restart_host_services(
        profile,
        name,
        HOME_DIR,
        env_map.get("MCP_PUBLIC_TOKEN", ""),
        hostmcp_token=hostmcp_token,
    )
    _print_host_service_report(report)
    if profile.exposed_mcps and env_map.get("GATEWAY_TOKEN"):
        procman.start_gateway(profile, env_map["GATEWAY_TOKEN"], HOME_DIR)
    else:
        procman.stop_gateway()
    procman.stop_ingress()
    procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    if _start_relay(env_map) != 0:
        print("docker compose up (ingress) не удался", file=sys.stderr)
        return 1
    _await_ingress_url(env_map)
    _write_manifest(base_profile, name, env.as_map())
    if _backend(env_map).toolbox_up(recreate=True) != 0:
        print("toolbox не поднялся — смотри логи бэкенда", file=sys.stderr)
        return 1
    if not _emit_agent_artifacts(profile, name, allowed_text, env_map):
        return 1
    _start_gitleaks(profile, name, env_map)
    _cleanup_logs()
    # любой путь, поднимающий стек, обязан вернуть и надзирателя: без watchdog
    # мёртвые ingress/relay висят незамеченными до следующего ручного doctor
    if with_watchdog and not os.environ.get("RDM_NO_WATCHDOG"):
        procman.start_watchdog(env_map, HOME_DIR)
    print(f"профиль {name} ← {path.parent}")
    print(f"профиль {name} применён; тулчейны ставятся при старте toolbox")
    return 0


def _active_profile_path(env_map: dict[str, str]) -> tuple[str, pathlib.Path] | tuple[None, None]:
    name = env_map.get("ACTIVE_PROFILE", "")
    path = profiles.find(name) if name else None
    return (name, path) if name and path is not None else (None, None)


def _write_profile_host_access(path: pathlib.Path, tier: str) -> None:
    """Atomic точечное изменение host_access даже для временно невалидного профиля.

    При переходе с admin на diag/off в ТОЙ ЖЕ атомарной записи снимается
    host_shell_enabled: R46 (shell требует admin) иначе делал профиль
    невалидным, а profile_put это поле исправлять отказывается сознательно —
    оператор попадал в ловушку ручного редактирования JSON после kill-switch.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"profile unreadable: {path.name}") from error
    if not isinstance(data, dict):
        raise ValueError(f"profile unreadable: {path.name}")
    data["host_access"] = tier
    if tier != "admin":
        # Ключи нормализуются загрузчиком (host_shell_enabled/hostShellEnabled/...),
        # поэтому снимаем все написания, а не только каноническое.
        for key in list(data):
            if re.sub(r"[^a-z0-9]", "", str(key).lower()) == "hostshellenabled":
                del data[key]
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _kill_hostmcp_processes(port: int) -> list[int]:
    return procman.kill_hostmcp_processes(port)


def _hostmcp_stopped(port: int) -> bool:
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not netprobe.can_connect(port, timeout=0.3) and not netprobe.can_connect(port + 1, timeout=0.3):
            return True
        time.sleep(0.1)
    return False


def _owned_hostmcp_process(pid: int) -> bool:
    return procman.hostmcp_pair_process(pid)


def _port_blocker(port: int) -> str | None:
    """Описание чужого держателя порта; None — свободен или занят нашей парой."""
    pid = hostos.find_pid_by_port(port)
    if pid is None or _owned_hostmcp_process(pid):
        return None
    exe = hostos.process_exe(pid) or "unknown-exe"
    return f"port {port} занят pid={pid} exe={exe}"


def _hostmcp_preflight(port: int) -> list[str]:
    """Fail-fast до записи профиля: оба служебных порта свободны/наши."""
    return [blocker for blocker in (_port_blocker(port), _port_blocker(port + 1)) if blocker]


def _wait_hostmcp_ready(port: int, timeout: float = 15.0) -> tuple[bool, str]:
    """TCP proxy+backend и 401-without-token форма backend auth middleware."""
    deadline = time.monotonic() + timeout
    last = "connect"
    while time.monotonic() < deadline:
        proxy_up = netprobe.can_connect(port, timeout=0.4)
        backend_up = netprobe.can_connect(port + 1, timeout=0.4)
        if proxy_up and backend_up:
            if netprobe.bearer_challenge(port + 1, timeout=0.8):
                return True, ""
            last = "backend listener есть, но bearer-middleware не вернул JSON 401"
        else:
            missing = []
            if not proxy_up:
                missing.append(f"proxy :{port}")
            if not backend_up:
                missing.append(f"backend :{port + 1}")
            last = "не слушает " + "+".join(missing)
        time.sleep(0.25)
    return False, last


def read_hostmcp_effective_status() -> dict[str, object]:
    """Статус эффективного tier из marker-файла, если он принадлежит живому backend'у.

    Marker выбран как самый простой надёжный канал: MCP status-endpoint потребовал бы
    отдельного auth-исключения, а файл пишется процессом после elevation-degrade и
    валидируется по pid+cmdline на читающей стороне.
    """
    path = procman.hostmcp_status_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    pid = data.get("pid")
    if not isinstance(pid, int) or not procman.hostmcp_backend_process(pid):
        return {}
    recorded_create = data.get("create_time")
    if isinstance(recorded_create, int | float) and hostos.create_time(pid) != float(recorded_create):
        return {}
    return data


def _update_env_for_profile(env: envfile.EnvFile, profile: profiles.Profile, name: str) -> dict[str, str]:
    """Перерендерить env-поля профиля без toolbox/compose provisioning."""
    for key, value in render.env_fields(profile, name, env.get("TUNNEL_TOKEN") or "").items():
        if value is None:
            env.remove(key)
        else:
            env.set(key, value)
    env.write(ENV_FILE)
    return env.as_map()


def apply_host_access_fast(name: str, *, verify_timeout: float = 15.0) -> dict[str, object]:
    """Host-access-scoped apply без Docker/toolbox/compose/tunnel provisioning.

    Пайплайн единый для CLI и service: env-поля профиля → hostmcp pair →
    ingress refresh → manifest → readiness verify. Docker нужен только для
    контейнерного runtime и сознательно не требуется для host-access lifecycle.
    """
    path = profiles.find(name)
    if path is None:
        return {"ok": False, "error": f"нет профиля {name}"}
    try:
        profile = profiles.load(path)
    except (ValueError, OSError) as error:
        return {"ok": False, "error": f"profile error: {error}"}
    port = profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT
    env = envfile.EnvFile.load(ENV_FILE)
    hostmcp_token = _ensure_hostmcp_token(env, profile)
    env_map = _update_env_for_profile(env, profile, name)
    report = procman.restart_hostmcp(profile, name, HOME_DIR, hostmcp_token)
    # ingress читает SELF_AUTHED_PORTS только на старте: restart обязателен,
    # иначе route 8801 оставался self-authed даже после host_access=off.
    procman.stop_ingress()
    try:
        procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    except OSError as error:
        return {"ok": False, "error": f"ingress restart failed: {error}", "report": report, "port": port}
    _write_manifest_with_url(profile, name, env_map, _env_only_ingress_url(env_map))
    failures = [line for line in report if "FAILED" in line]
    if profile.host_access == "off":
        return {"ok": not failures, "error": "; ".join(failures), "report": report, "port": port, "verified_stopped": _hostmcp_stopped(port)}
    ready, reason = _wait_hostmcp_ready(port, timeout=verify_timeout)
    if failures:
        reason = "; ".join([*failures, reason] if reason else failures)
    return {"ok": ready and not failures, "error": reason, "report": report, "port": port, "ready": ready}


def _rollback_host_access(name: str, path: pathlib.Path, previous: str) -> dict[str, object]:
    """Вернуть profile tier после failed enable; при повторном сбое hard-kill."""
    try:
        _write_profile_host_access(path, previous)
        rollback = apply_host_access_fast(name, verify_timeout=5.0)
    except (OSError, ValueError) as error:
        rollback = {"ok": False, "error": str(error)}
    if not rollback.get("ok"):
        profile_port = ports.DEFAULT_HOSTMCP_PORT
        try:
            profile_port = profiles.load(path).host_mcp_port or profile_port
        except (OSError, ValueError):
            pass
        # Hard-kill без durable off был бы временным: watchdog увидел бы прежний
        # non-off tier и мёртвые entries и легально пересоздал hostmcp. Поэтому
        # failed rollback деградирует профиль в off перед принудительной зачисткой.
        try:
            _write_profile_host_access(path, "off")
            rollback["forced_off"] = True
        except (OSError, ValueError) as error:
            rollback["forced_off_error"] = str(error)
        procman.kill_hostmcp_processes(profile_port)
        procman.kill_stray_hostmcp_processes()
        rollback["hard_killed"] = True
        if rollback.get("forced_off"):
            # forced off без refresh повторял бы исходный kill-switch bug:
            # self-authed route/manifest могли продолжать рекламировать уже
            # запрещённую surface. Это best-effort cleanup, не рекурсивный rollback.
            cleanup = apply_host_access_fast(name, verify_timeout=1.0)
            rollback["off_cleanup_ok"] = bool(cleanup.get("ok"))
            if cleanup.get("error"):
                rollback["off_cleanup_error"] = cleanup["error"]
    return rollback


@_single_flight
def _host_access(action: str, tier: str = "", confirm: bool = False) -> int:
    """Операторский lifecycle host-access без обязательного UI/plugin RPC."""
    env = envfile.EnvFile.load(ENV_FILE)
    env_map = env.as_map()
    name, path = _active_profile_path(env_map)
    if name is None or path is None:
        print("ACTIVE_PROFILE не задан или профиль не найден", file=sys.stderr)
        return 1
    try:
        profile = profiles.load(path)
    except (ValueError, OSError) as error:
        print(f"profile error: {error}", file=sys.stderr)
        return 1
    port = profile.host_mcp_port or ports.DEFAULT_HOSTMCP_PORT

    if action == "status":
        proxy_alive = netprobe.can_connect(port, timeout=0.5) if profile.host_access != "off" else False
        backend_alive = netprobe.can_connect(port + 1, timeout=0.5) if profile.host_access != "off" else False
        effective = read_hostmcp_effective_status()
        effective_tier = str(effective.get("tier") or "unknown")
        print(json.dumps({
            "profile": name,
            "tier": profile.host_access,
            "effective_tier": effective_tier,
            "degraded": bool(effective.get("degraded")) or (bool(effective) and effective_tier != profile.host_access),
            "port": port if profile.host_access != "off" else None,
            "proxy_alive": proxy_alive,
            "backend_alive": backend_alive,
            "alive": proxy_alive and backend_alive,
        }, ensure_ascii=False))
        return 0

    if action == "restart":
        if profile.host_access == "off":
            print("host-access restart отклонён: host_access=off", file=sys.stderr)
            return 1
        applied = apply_host_access_fast(name, verify_timeout=15.0)
        if not applied.get("ok"):
            print(f"host-access restart failed: {applied.get('error') or 'неизвестная ошибка'}", file=sys.stderr)
            return 1
        print(f"host-access restarted и verified на :{port}/{port + 1}; tier {profile.host_access}")
        return 0

    if action == "rotate-token":
        if profile.host_access == "off":
            print("host-access rotate-token отклонён: host_access=off", file=sys.stderr)
            return 1
        env.set("HOSTMCP_TOKEN", secrets.token_urlsafe(32))
        env.write(ENV_FILE)
        applied = apply_host_access_fast(name, verify_timeout=15.0)
        if not applied.get("ok"):
            print(f"host-access rotate-token failed: {applied.get('error') or 'неизвестная ошибка'}", file=sys.stderr)
            return 1
        print("HOSTMCP_TOKEN ротирован; hostmcp pair перезапущен и verified; handoff обновлён")
        return 0

    if action == "disable":
        _write_profile_host_access(path, "off")
        killed = _kill_hostmcp_processes(port)
        env.set("HOSTMCP_TOKEN", secrets.token_urlsafe(32))
        env.write(ENV_FILE)
        applied = apply_host_access_fast(name, verify_timeout=3.0)
        stopped = bool(applied.get("verified_stopped"))
        print(
            f"host-access disabled в профиле {name}; killed {killed or '∅'}; "
            f"verified_stopped={str(stopped).lower()}; ingress+manifest refreshed"
        )
        if not stopped or not applied.get("ok"):
            print(
                "ВНИМАНИЕ: host-mcp ещё отвечает или cleanup завершился с ошибкой; "
                "профиль off, токен ротирован, ingress/manifest обновлены",
                file=sys.stderr,
            )
            return 1
        return 0

    normalized = (tier or "").strip().lower()
    if normalized not in ("off", "diag", "admin"):
        print("host-access enable <off|diag|admin>", file=sys.stderr)
        return 2
    if normalized == "admin" and not confirm:
        print("admin tier требует явного --confirm", file=sys.stderr)
        return 2
    previous = profile.host_access
    if normalized == "off":
        return _host_access("disable")
    if sys.platform != "win32":
        print("host-access enable поддерживается только на Windows; профиль не изменён", file=sys.stderr)
        return 2
    blockers = _hostmcp_preflight(port)
    if blockers:
        for blocker in blockers:
            print(f"host-access preflight: {blocker}", file=sys.stderr)
        print("освободи порты или задай host_mcp_port в профиле; профиль не изменён", file=sys.stderr)
        return 1
    rotate = previous != normalized
    if rotate:
        # Смена tier — смена privilege boundary. Старый backend сначала умирает:
        # при сбое последующего apply не остаётся процесса со старым tier/token.
        # Помимо pid-file/port-owned пары снимаем exact-marker strays: backend
        # мог остаться от прошлого host_mcp_port или crash-mid-restart.
        procman.retire_hostmcp_entries(name)
        _kill_hostmcp_processes(port)
        procman.kill_stray_hostmcp_processes()
    _write_profile_host_access(path, normalized)
    # Перезагружаем профиль после записи: helper получает фактический tier.
    updated = profiles.load(path)
    _ensure_hostmcp_token(env, updated, rotate=rotate)
    env.write(ENV_FILE)
    applied = apply_host_access_fast(name, verify_timeout=15.0)
    if not applied.get("ok"):
        rollback = _rollback_host_access(name, path, previous)
        print(
            f"host-access enable failed: {applied.get('error') or 'неизвестная ошибка'}; "
            f"profile rollback -> {previous} (rollback_ok={str(bool(rollback.get('ok'))).lower()})",
            file=sys.stderr,
        )
        return 1
    print(f"host-access {previous} -> {normalized}; token {'rotated' if rotate else 'kept'}; readiness verified")
    return 0


def _status() -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    sys.stdout.write(_backend(env_map).status())
    active = env_map.get("ACTIVE_PROFILE", "")
    print(f"active profile: {active}")
    pids = hostos.state_dir() / "rdm-host" / f"{active}-pids.txt"
    if pids.exists():
        for line in pids.read_text(encoding="utf-8").splitlines():
            print(f"host pid: {line}")
    return 0


def _stop_host() -> int:
    active = envfile.EnvFile.load(ENV_FILE).get("ACTIVE_PROFILE")
    if active:
        procman.stop_host_services(active)
    else:
        print("ACTIVE_PROFILE не задан")
    procman.stop_gateway()
    return 0


def _doctor() -> int:
    from rdm import doctor

    return doctor.run(envfile.EnvFile.load(ENV_FILE).as_map(), compose_file=COMPOSE_FILE)


def _watch() -> int:
    from rdm import watchdog

    watchdog.run(envfile.EnvFile.load(ENV_FILE).as_map(), compose_file=COMPOSE_FILE)
    return 0


def _chat(full: bool) -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    print(f"Профиль:    {env_map.get('ACTIVE_PROFILE', '')}")
    print(f"Проект:     {env_map.get('PROJECT_DIR', '')}")
    print(f"Тулчейны:   {env_map.get('TOOLCHAIN', '')}")
    print(f"Git:        {env_map.get('GIT_NAME', '')} <{env_map.get('GIT_EMAIL', '')}>")
    print(f"INGRESS:    {_issued_url(env_map)}")
    print(f"Порты:      self-authed {env_map.get('SELF_AUTHED_PORTS', '')}; allowed {env_map.get('ALLOWED_PORTS', '')}")
    print(f"Preview:    {env_map.get('PREVIEW_ORIGIN', '')}")
    print(f"Профили:    {', '.join(profiles.available())}")
    if not full:
        print("--- чат-блок (маскированный) ---")
    _refresh_manifest_from_env()
    hostmcp_port, hostmcp_tier = _hostmcp_access(env_map)
    print(
        tokens.chat_block(
            env_map, _issued_url(env_map), full, _preview_url(env_map),
            _runner_port(env_map), _self_authed_ports(env_map), _gateway_port(env_map),
            hostmcp_port=hostmcp_port, hostmcp_tier=hostmcp_tier,
        )
    )
    return 0


@_single_flight
def _start(name: str | None, with_preview: bool, with_watchdog: bool = True) -> int:
    applied = False
    if name:
        rc = apply_use(name, with_watchdog)
        if rc:
            return rc
        applied = True
    else:
        env_map = envfile.EnvFile.load(ENV_FILE).as_map()
        active = env_map.get("ACTIVE_PROFILE", "")
        if active:
            rc = apply_use(active, with_watchdog)
            if rc:
                return rc
            applied = True
        else:
            if _backend(env_map).stack_up() != 0:
                print("стек не поднялся — смотри логи бэкенда", file=sys.stderr)
                return 1
            procman.stop_ingress()
            procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    if _start_relay(env_map) != 0:
        print("ingress-туннель не поднялся", file=sys.stderr)
        return 1
    _await_ingress_url(env_map)
    if not env_map.get("PUBLIC_PREVIEW_URL") and with_preview:
        _backend(env_map).tunnel_up("cloudflared-preview")
    _refresh_manifest_from_env()
    print()
    print("=== Скопируй агенту (arena.ai и любой агентский сайт) ===")
    hostmcp_port, hostmcp_tier = _hostmcp_access(env_map)
    print(
        tokens.chat_block(
            env_map, _issued_url(env_map), True, _preview_url(env_map),
            _runner_port(env_map), _self_authed_ports(env_map), _gateway_port(env_map),
            hostmcp_port=hostmcp_port, hostmcp_tier=hostmcp_tier,
        )
    )
    print("=== Затем напиши задачу. ===")
    print(f"(хост) профили: {', '.join(profiles.available())}")
    if with_watchdog and not os.environ.get("RDM_NO_WATCHDOG") and not applied:
        print(f"watchdog запущен (pid {procman.start_watchdog(env_map, HOME_DIR)})")
    return 0


def _preview(origin: str | None) -> int:
    env = envfile.EnvFile.load(ENV_FILE)
    if origin:
        env.set("PREVIEW_ORIGIN", origin)
        env.write(ENV_FILE)
    env_map = env.as_map()
    if not env_map.get("PREVIEW_ORIGIN"):
        print("укажи origin: devbox.py preview http://host.docker.internal:<port>", file=sys.stderr)
        return 1
    if _backend(env_map).tunnel_up("cloudflared-preview", recreate=True) != 0:
        print("preview-туннель не поднялся — смотри логи бэкенда", file=sys.stderr)
        return 1
    url = _preview_url(env_map)
    print(f"PREVIEW={url}" if url else "preview поднимается; повтори `devbox.py preview` через пару секунд")
    return 0


def _token_selfcheck(env_map: dict[str, str]) -> str | None:
    """Verify the live surfaces actually accept the freshly rotated tokens."""
    import urllib.error
    import urllib.request

    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "rdm-selfcheck", "version": "0"},
            },
        }
    ).encode()
    deadline = time.monotonic() + 20.0
    last = "connect"
    while time.monotonic() < deadline:
        last = None
        request = urllib.request.Request(
            f"http://127.0.0.1:{INGRESS_PORT}/p/{BRIDGE_PORT}/mcp",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {env_map.get('MCP_BEARER_TOKEN', '')}",
                "MCP-Protocol-Version": "2025-06-18",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read(1)
        except urllib.error.HTTPError as exc:
            last = f"bridge HTTP {exc.code}"
        except (urllib.error.URLError, OSError):
            last = "bridge connect"
        if last is None:
            manifest_req = urllib.request.Request(
                f"http://127.0.0.1:{INGRESS_PORT}/p/9000/manifest.json",
                headers={"Authorization": f"Bearer {env_map.get('INGRESS_TOKEN', '')}"},
            )
            try:
                with urllib.request.urlopen(manifest_req, timeout=5) as response:
                    response.read(1)
            except urllib.error.HTTPError as exc:
                last = f"manifest HTTP {exc.code}"
            except (urllib.error.URLError, OSError):
                last = "manifest connect"
        if last is None:
            return None
        time.sleep(1)
    return last


@_single_flight
def _issue_tokens() -> int:
    env = envfile.EnvFile.load(ENV_FILE)
    try:
        previous_env_text = ENV_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        previous_env_text = ""

    # HOSTMCP_TOKEN ротируется безусловно: пропуск при host_access=off оставлял
    # старый bearer вечным, а при ошибке загрузки профиля — рассинхрон .env/proc.
    tokens.rotate_tokens(env)
    env.set("HOSTMCP_TOKEN", secrets.token_urlsafe(32))
    env.write(ENV_FILE)

    active = env.get("ACTIVE_PROFILE")
    profile = None
    if active:
        profile_path = profiles.find(active)
        if profile_path is None:
            ENV_FILE.write_text(previous_env_text, encoding="utf-8")
            print(f"нет профиля {active}; .env откачен, toolbox не тронут", file=sys.stderr)
            return 1
        try:
            profile = _with_runner(profiles.load(profile_path), active)
        except (ValueError, OSError) as error:
            ENV_FILE.write_text(previous_env_text, encoding="utf-8")
            print(f"profile error: {error}; .env откачен, toolbox не тронут", file=sys.stderr)
            return 1

    env_map = env.as_map()
    try:
        toolbox_rc = _backend(env_map).toolbox_up(recreate=True)
    except Exception as error:  # backend failure не должен прерывать синхронизацию токенов
        toolbox_rc = 1
        print(f"toolbox rotation raised {type(error).__name__}: {error}", file=sys.stderr)
    # Даже при failure toolbox продолжаем синхронный restart host services+ingress:
    # иначе новые токены оставались бы в .env рядом с процессами на старых bearer.
    if profile is not None and active:
        report = procman.restart_host_services(
            profile,
            active,
            HOME_DIR,
            env_map.get("MCP_PUBLIC_TOKEN", ""),
            hostmcp_token=env_map.get("HOSTMCP_TOKEN", ""),
        )
        _print_host_service_report(report)
        if profile.exposed_mcps:
            procman.start_gateway(profile, env_map.get("GATEWAY_TOKEN", ""), HOME_DIR)
        else:
            procman.stop_gateway()
    procman.stop_ingress()
    procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    _refresh_manifest_from_env()
    rejected = _token_selfcheck(env_map)
    if toolbox_rc != 0:
        print(
            "toolbox не поднялся после ротации токенов; host services+ingress всё же перезапущены на новых токенах",
            file=sys.stderr,
        )
        return 1
    if rejected is not None:
        print(
            f"issue_tokens: сервисы не приняли новые токены ({rejected}) — повтори или перезапусти стек",
            file=sys.stderr,
        )
        return 1
    hostmcp_port, hostmcp_tier = _hostmcp_access(env_map)
    print(
        tokens.chat_block(
            env_map, _issued_url(env_map), True, _preview_url(env_map),
            _runner_port(env_map), _self_authed_ports(env_map), _gateway_port(env_map),
            hostmcp_port=hostmcp_port, hostmcp_tier=hostmcp_tier,
        )
    )
    return 0


def _profile(target: str) -> int:
    path = profiles.find(target)
    if path is None:
        print(f"нет профиля {target}", file=sys.stderr)
        return 1
    sys.stdout.write(path.read_text(encoding="utf-8"))
    return 0


@_single_flight
def _ingress(action: str) -> int:
    env = envfile.EnvFile.load(ENV_FILE)
    env_map = env.as_map()
    if action != "start":
        procman.stop_ingress()
        return 0
    procman.stop_ingress()
    procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    tail = render.tunnel_tail(env_map.get("TUNNEL_TOKEN") or "")
    if tail != env_map.get("TUNNEL_TAIL"):
        env.set("TUNNEL_TAIL", tail)
        env.write(ENV_FILE)
        env_map = env.as_map()
    if _start_relay(env_map) != 0:
        print("docker compose up (ingress) не удался", file=sys.stderr)
        return 1
    _await_ingress_url(env_map)
    _refresh_manifest_from_env()
    return 0


def _watchdog_control(action: str) -> int:
    if action == "start":
        pid = procman.start_watchdog(envfile.EnvFile.load(ENV_FILE).as_map(), HOME_DIR)
        print(f"watchdog запущен (pid {pid})")
    else:
        procman.stop_watchdog()
        print("watchdog остановлен")
    return 0


def _cockpit() -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    procman.start_ui(env_map, HOME_DIR)
    deadline = time.monotonic() + _COCKPIT_WAIT_SECONDS
    while not netprobe.can_connect(ports.COCKPIT_PORT):
        if time.monotonic() >= deadline:
            print(f"cockpit не поднялся на 127.0.0.1:{ports.COCKPIT_PORT}", file=sys.stderr)
            return 1
        time.sleep(0.2)
    token = auth.write_bootstrap()
    url = f"http://127.0.0.1:{ports.COCKPIT_PORT}/?t={token}"
    print(url)
    webbrowser.open(url)
    return 0


def _block(masked: bool) -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    hostmcp_port, hostmcp_tier = _hostmcp_access(env_map)
    print(
        tokens.chat_block(
            env_map, _issued_url(env_map), not masked, _preview_url(env_map),
            _runner_port(env_map), _self_authed_ports(env_map), _gateway_port(env_map),
            hostmcp_port=hostmcp_port, hostmcp_tier=hostmcp_tier,
        )
    )
    return 0


def _url(preview: bool) -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    print(_preview_url(env_map) if preview else _issued_url(env_map))
    return 0


def _stop_host_side() -> None:
    active = envfile.EnvFile.load(ENV_FILE).get("ACTIVE_PROFILE")
    if active:
        procman.stop_host_services(active)
    procman.stop_gateway()
    procman.stop_ingress()
    procman.stop_watchdog()
    _backend(envfile.EnvFile.load(ENV_FILE).as_map()).tunnels_stop()


def _cleanup_logs() -> None:
    try:
        from rdm.events import sink
        from rdm.proxy import access_log

        access_log.cleanup()
        sink.cleanup()
    except Exception:
        pass


@_single_flight
def _down() -> int:
    _stop_host_side()
    _cleanup_logs()
    print("host-сервисы и ingress остановлены; туннели остановлены (стек оставлен)")
    return 0


@_single_flight
def _full_down() -> int:
    _stop_host_side()
    if _backend(envfile.EnvFile.load(ENV_FILE).as_map()).stack_down() != 0:
        print("стек не снялся — смотри логи бэкенда", file=sys.stderr)
        return 1
    print("стек снят (toolbox + туннели)")
    return 0


def _health() -> int:
    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    if not _backend(env_map).toolbox_healthy():
        return 1
    url = _issued_url(env_map)
    if not url:
        return 1
    ok = netprobe.probe_http(f"{url}/p/{BRIDGE_PORT}/healthz", env_map.get("MCP_BEARER_TOKEN", ""), timeout=8.0) == 200
    return 0 if ok else 1


def _allow(port: int, ui: bool) -> int:
    if port == ports.COCKPIT_PORT:
        print(f"порт {port} — cockpit; открывать его наружу нельзя", file=sys.stderr)
        return 1
    env = envfile.EnvFile.load(ENV_FILE)
    active = env.get("ACTIVE_PROFILE")
    if not active:
        print("нет активного профиля", file=sys.stderr)
        return 1
    path = profiles.find(active)
    if path is None:
        print(f"нет профиля {active}", file=sys.stderr)
        return 1
    if port < 1 or port > 65535:
        print(f"порт {port} вне 1-65535", file=sys.stderr)
        return 1
    try:
        profile = profiles.load(path)
    except (ValueError, OSError) as error:
        print(f"profile error: {error}", file=sys.stderr)
        return 1
    policy = ports.compute_port_policy(profile)
    if port == BRIDGE_PORT:
        print(f"порт {port} — порт моста; открывать его наружу нельзя", file=sys.stderr)
        return 1
    if policy.runner_http_port == port:
        print(f"порт {port} — HTTP раннера без авторизации; открывать его наружу нельзя", file=sys.stderr)
        return 1
    if port in policy.self_authed:
        print(f"порт {port} уже в SELF_AUTHED_PORTS (сервис со своей авторизацией)", file=sys.stderr)
        return 1
    if any(service.port == port for service in profile.host_services if service.auth != "bearer"):
        print(f"порт {port} — host-сервис без своей авторизации; открывать его наружу нельзя", file=sys.stderr)
        return 1
    if port in policy.denied:
        print(f"порт {port} в port_deny; сначала убери его оттуда", file=sys.stderr)
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    allowed = set(profile.allowed_ports)
    allowed.add(port)
    data["allowed_ports"] = sorted(allowed)
    if ui:
        data["ui_port"] = port
    mutated = dataclasses.replace(
        profile,
        allowed_ports=tuple(sorted(allowed)),
        ui_port=port if ui else profile.ui_port,
    )
    problems = [problem for problem in profiles.validate(mutated) if not problem.startswith("WARN")]
    if problems:
        for problem in problems:
            print(f"profile error: {problem}", file=sys.stderr)
        return 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    policy = ports.compute_port_policy(mutated)
    env.set("SELF_AUTHED_PORTS", ",".join(str(p) for p in policy.self_authed))
    env.set("ALLOWED_PORTS", ",".join(str(p) for p in policy.allowed))
    env.set("ALLOWED_PORT_RANGES", ",".join(f"{lo}-{hi}" for lo, hi in policy.ranges))
    env.set("DENIED_PORTS", ",".join(str(p) for p in policy.denied))
    if ui:
        env.set("UI_PORT", str(port))
    env.write(ENV_FILE)
    env_map = env.as_map()
    _write_manifest(mutated, active, env_map)
    procman.stop_ingress()
    procman.start_ingress(_ingress_env(env_map), HOME_DIR)
    print(f"{active}: порт {port} открыт" + (" как UI" if ui else ""))
    return 0


def _verify_audit(path: str | None) -> int:
    from rdm import audit_verify

    return audit_verify.main([path] if path else [])


def _clean_tools() -> int:
    from rdm import clean_tools, docker

    env_map = envfile.EnvFile.load(ENV_FILE).as_map()
    resolved = runtime.resolve(env_map)
    if resolved in ("docker", "podman"):
        return clean_tools.clean_tools(runner=functools.partial(docker.run, exe=resolved))
    if resolved == "unavailable":
        print(runtime.UnavailableBackend()._instructions(), file=sys.stderr)
        return 1
    removed = clean_tools.clean_volume(runtime.host_root() / "tools")
    for spec in removed:
        print(f"удалён {spec}")
    if not removed:
        print("unreferenced тулчейнов нет")
    return 0


def _embedded(argv: list[str]) -> int:
    if argv[0] == "proxy":
        sys.argv = ["rdm.proxy", *argv[1:]]
        from rdm.proxy.__main__ import main as proxy_main

        proxy_main()
        return 0
    if argv[0] == "ui":
        sys.argv = ["rdm.ui", *argv[1:]]
        from rdm.ui.__main__ import main as ui_main

        ui_main()
        return 0
    if argv[0] == "gateway":
        sys.argv = ["rdm.gateway", *argv[1:]]
        from rdm.gateway.__main__ import main as gateway_main

        gateway_main()
        return 0
    if argv[0] == "hostmcp":
        sys.argv = ["rdm.hostmcp", *argv[1:]]
        from rdm.hostmcp.__main__ import main as hostmcp_main

        hostmcp_main()
        return 0
    from rdm.runner.__main__ import main as runner_main

    runner_main()
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows-консоль на CI — cp1252; кириллица в профилях/блоке валит print
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else list(argv)
    # скрытые подкоманды: spawn_entry запускает proxy/runner/ui/gateway через этот же CLI
    if argv and argv[0] in ("proxy", "runner", "ui", "gateway", "hostmcp"):
        return _embedded(argv)
    parser = argparse.ArgumentParser(prog="devbox")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status")
    start = sub.add_parser("start")
    start.add_argument("name", nargs="?", default=None)
    start.add_argument("--preview", action="store_true")
    start.add_argument("--no-watchdog", action="store_true")
    preview = sub.add_parser("preview")
    preview.add_argument("origin", nargs="?", default=None)
    use = sub.add_parser("use")
    use.add_argument("name")
    sub.add_parser("stop-host")
    sub.add_parser("doctor")
    sub.add_parser("watch")
    sub.add_parser("info")
    sub.add_parser("share")
    sub.add_parser("issue-tokens")
    profile = sub.add_parser("profile")
    profile.add_argument("action", choices=("show",))
    profile.add_argument("target")
    ingress = sub.add_parser("ingress")
    ingress.add_argument("action", choices=("start", "stop"))
    block = sub.add_parser("block")
    block.add_argument("--masked", action="store_true")
    url = sub.add_parser("url")
    url.add_argument("--preview", action="store_true")
    sub.add_parser("down")
    sub.add_parser("full-down")
    watchdog_ctl = sub.add_parser("watchdog")
    watchdog_ctl.add_argument("action", choices=("start", "stop"))
    host_access = sub.add_parser("host-access")
    host_access.add_argument("action", choices=("status", "enable", "disable", "restart", "rotate-token"))
    host_access.add_argument("tier", nargs="?", default="")
    host_access.add_argument("--confirm", action="store_true")
    sub.add_parser("health")
    allow = sub.add_parser("allow")
    allow.add_argument("port", type=int)
    allow.add_argument("--ui", action="store_true")
    sub.add_parser("cockpit")
    verify_audit = sub.add_parser("verify-audit")
    verify_audit.add_argument("path", nargs="?", default=None)
    sub.add_parser("clean-tools")
    args = parser.parse_args(argv)

    if args.command == "use":
        return apply_use(args.name)
    if args.command == "start":
        return _start(args.name, args.preview, not args.no_watchdog)
    if args.command == "preview":
        return _preview(args.origin)
    if args.command == "stop-host":
        return _stop_host()
    if args.command == "doctor":
        return _doctor()
    if args.command == "watch":
        return _watch()
    if args.command == "info":
        return _chat(False)
    if args.command == "share":
        return _chat(True)
    if args.command == "issue-tokens":
        return _issue_tokens()
    if args.command == "profile":
        return _profile(args.target)
    if args.command == "ingress":
        return _ingress(args.action)
    if args.command == "block":
        return _block(args.masked)
    if args.command == "url":
        return _url(args.preview)
    if args.command == "down":
        return _down()
    if args.command == "full-down":
        return _full_down()
    if args.command == "watchdog":
        return _watchdog_control(args.action)
    if args.command == "host-access":
        return _host_access(args.action, args.tier, args.confirm)
    if args.command == "health":
        return _health()
    if args.command == "allow":
        return _allow(args.port, args.ui)
    if args.command == "cockpit":
        return _cockpit()
    if args.command == "verify-audit":
        return _verify_audit(args.path)
    if args.command == "clean-tools":
        return _clean_tools()
    return _status()