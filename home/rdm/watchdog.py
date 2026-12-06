"""Tunnel and host-service watchdog loop."""

from __future__ import annotations

import datetime
import os
import pathlib
import time

from rdm import envfile, hostos, netprobe, procman, profiles, runtime
from rdm.freeze import app_dir

_HOME = app_dir()
_DEFAULT_COMPOSE = str(_HOME / "docker-compose.yml")
START_DELAY = 15.0
RECREATE_DELAY = 30.0
UNHEALTHY_RUNS_BEFORE_RECREATE = 3
TOOLBOX_RECREATE_COOLDOWN_SECONDS = 120.0
TUNNEL_RECREATE_COOLDOWN_SECONDS = 300.0


def _probe_url(env_map: dict[str, str], compose_file: str) -> str:
    """URL, чьё здоровье гарантирует watchdog.

    В relay/auto агенту выдали адрес на старте (RELAY_URL): если relay сел на
    случайный поддомен, фактический URL из логов жив, а выданный — 503. Пробовать
    надо выданный, иначе потерю субдомена не видно. В manual туннель поднят
    пользователем — пробуем PUBLIC_URL.
    """
    mode = (env_map.get("INGRESS_MODE") or "").strip().lower()
    if mode == "manual":
        return (env_map.get("PUBLIC_URL") or "").strip()
    if mode in ("relay", "auto"):
        published = (env_map.get("RELAY_URL") or "").strip()
        if published:
            return published
        sub = (env_map.get("RELAY_SUBDOMAIN") or "").strip()
        if sub:
            return f"https://{sub}.loca.lt"
    return netprobe.ingress_url(env_map, compose_file)


def _tunnel_service(env_map: dict[str, str], url: str) -> str:
    """Контейнер туннеля, который имеет смысл пересоздать; "" — туннель не наш."""
    mode = (env_map.get("INGRESS_MODE") or "").strip().lower()
    if mode == "manual":
        return ""
    if mode in ("relay", "auto"):
        return "relay" if url.endswith(".loca.lt") else ""
    if mode == "cloudflare":
        return "cloudflared-ingress"
    if url.endswith(".loca.lt"):
        return "relay"
    return "cloudflared-ingress"


def _adopt_healthy_relay(
    env_map: dict[str, str],
    compose_file: str,
    probed_url: str,
    probe,
    log_path: pathlib.Path,
) -> bool:
    """lt пересел на новый URL (прошлый субдомен занят или сессия умерла): живой
    туннель adopt'им вместо force-recreate — recreate убивал рабочий вход.
    """
    actual = netprobe.ingress_url(env_map, compose_file)
    if not actual or actual == probed_url or not actual.endswith(".loca.lt"):
        return False
    code = probe(f"{actual}/p/{profiles.BRIDGE_PORT}/healthz", env_map.get("MCP_BEARER_TOKEN"))
    if code != 200:
        return False
    from rdm import cli as _cli

    env = envfile.EnvFile.load(_cli.ENV_FILE)
    env.set("RELAY_URL", actual)
    env.write(_cli.ENV_FILE)
    env_map["RELAY_URL"] = actual
    _cli._refresh_manifest_from_env()
    _log(log_path, f"relay adopted live url: {actual}")
    return True


def _host_services_stale(name: str) -> bool:
    if procman.host_services_dead(name):
        return True
    if procman.host_services_recorded(name):
        return False
    path = profiles.find(name)
    if path is None:
        return False
    from rdm import cli as _cli

    return bool(_cli._with_runner(profiles.load(path), name).host_services)


def _cli_action_in_flight() -> bool:
    try:
        with hostos.action_lock(procman.action_lock_path(), timeout=0.0):
            return False
    except hostos.ActionLockError:
        return True


def _log(path: pathlib.Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.datetime.now().isoformat()} {message}\n")


def _restart_host_services_guarded(active: str, env_map: dict[str, str], log_path: pathlib.Path) -> None:
    """Restart host-services только внутри action_lock и по профилю, перечитанному в lock.

    Иначе было check-then-act окно: watchdog мог реанимировать hostmcp между
    kill-switch'ем и записью host_access=off. При off дополнительно делаем
    reconcile stray backend'ов по точному cmdline-маркеру независимо от порта.
    """
    try:
        lock = hostos.action_lock(procman.action_lock_path(), timeout=0.0)
        lock.__enter__()
    except hostos.ActionLockError:
        _log(log_path, "host services dead: cli action in flight, skip restart")
        return
    try:
        from rdm import cli as _cli

        profile_path = profiles.find(active)
        if profile_path is None:
            return
        profile = _cli._with_runner(profiles.load(profile_path), active)
        if getattr(profile, "host_access", "off") == "off":
            retired = procman.retire_hostmcp_entries(active)
            stray = procman.kill_stray_hostmcp_processes()
            if retired or stray:
                _log(log_path, f"host_access=off reconcile: retired {retired or '∅'} stray {stray or '∅'}")
            # off выключает только hostmcp; runner/projective host-services
            # всё ещё подлежат обычному watchdog-restart ниже.
        if not _host_services_stale(active):
            return
        _log(log_path, "host services dead: restart")
        env_file = _cli.envfile.EnvFile.load(_cli.ENV_FILE)
        before_token = env_file.get("HOSTMCP_TOKEN") or ""
        hostmcp_token = _cli._ensure_hostmcp_token(env_file, profile)
        if hostmcp_token != before_token:
            env_file.write(_cli.ENV_FILE)
            env_map.update(env_file.as_map())
        procman.restart_host_services(
            profile,
            active,
            _HOME,
            env_map.get("MCP_PUBLIC_TOKEN", ""),
            hostmcp_token=hostmcp_token,
        )
        fresh = _cli.envfile.EnvFile.load(_cli.ENV_FILE).as_map()
        if profile.exposed_mcps and fresh.get("GATEWAY_TOKEN"):
            procman.start_gateway(profile, fresh["GATEWAY_TOKEN"], _HOME)
        else:
            procman.stop_gateway()
    finally:
        lock.__exit__(None, None, None)


def _reconcile_host_access_off(active: str, log_path: pathlib.Path) -> None:
    """Периодический reconcile: durable off важнее любых stray hostmcp процессов."""
    path = profiles.find(active)
    if path is None:
        return
    try:
        profile = profiles.load(path)
    except (OSError, ValueError):
        return
    if getattr(profile, "host_access", "off") != "off":
        return
    try:
        with hostos.action_lock(procman.action_lock_path(), timeout=0.0):
            # Профиль обязан быть перечитан внутри lock: cheap-check выше мог
            # увидеть off непосредственно перед enable, и без повторного чтения
            # reconcile убил бы только что легально поднятый hostmcp.
            try:
                locked_profile = profiles.load(path)
            except (OSError, ValueError):
                return
            if getattr(locked_profile, "host_access", "off") != "off":
                return
            retired = procman.retire_hostmcp_entries(active)
            stray = procman.kill_stray_hostmcp_processes()
    except hostos.ActionLockError:
        return
    if retired or stray:
        _log(log_path, f"host_access=off reconcile: retired {retired or '∅'} stray {stray or '∅'}")


def _is_watchdog_cmdline(cmdline: list[str]) -> bool:
    """Строгая форма watchdog-команды: `<python> devbox.py watch` либо
    frozen `devbox.exe watch`. Свободный маркер " watch" ловил бы чужие
    `npm run watch`/`cargo watch` на той же машине — и watchdog отказывался
    бы стартовать, пока жив чужой процесс."""
    if len(cmdline) < 2 or cmdline[-1] != "watch":
        return False
    program = cmdline[-2].replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return program in ("devbox.py", "devbox.exe", "devbox")


def _scan_sibling_watchdog() -> int | None:
    """Pid живого чужого watchdog'а по маркеру в cmdline, либо None.

    Собственный pid исключается; лончеры и родители маркера не несут,
    поэтому специально не фильтруются. psutil может отсутствовать — тогда
    честно отвечаем «не знаем» и полагаемся на pidfile-протокол.
    """
    if hostos.psutil is None:
        return None
    me = os.getpid()
    for proc in hostos.psutil.process_iter(["cmdline"]):
        if proc.pid == me:
            continue
        try:
            cmdline = proc.info.get("cmdline") or []
        except (hostos.psutil.NoSuchProcess, hostos.psutil.AccessDenied):
            continue
        if _is_watchdog_cmdline(cmdline):
            return proc.pid
    return None


def _acquire_single_instance(log_path: pathlib.Path) -> bool:
    path = procman.watchdog_pids_path()
    # check-then-write без блокировки проигрывал гонку двум одновременно
    # стартующим watchdog'ам (оба видели пустой pidfile и оба записывались).
    # Отдельный lock-файл именно для single-instance: общий action_lock здесь
    # нельзя — его держат длинные cli-операции, и watchdog не должен глохнуть
    # на старте от чужого use/enable.
    instance_lock = path.parent / "watchdog-instance.lock"
    try:
        # Таймаут короткий: critical section — микросекунды, поэтому проигравший
        # конкурент дождётся освобождения и честно увидит pidfile победителя.
        with hostos.action_lock(instance_lock, timeout=2.0):
            for pid, recorded, marker in procman._read_entries(path):
                # venv-спавн: pidfile держит pid лончера, реальный процесс — его ребёнок
                if pid not in (os.getpid(), os.getppid()) and hostos.owned(pid, recorded, marker):
                    _log(log_path, f"watchdog already running (pid {pid})")
                    print(f"watchdog уже запущен (pid {pid}); выходим")
                    return False
            # Pidfile-протокол проигрывает гонку двух одновременных спавнов:
            # venv-лончер завершается до проверки sibling'а, и owned() по
            # записи даёт False обоим конкурентам. Живой процесс с маркером
            # в cmdline — факт, который не зависит от того, кто и когда
            # успел записать pidfile.
            sibling = _scan_sibling_watchdog()
            if sibling is not None:
                _log(log_path, f"watchdog already running (pid {sibling}, scan)")
                print(f"watchdog уже запущен (pid {sibling}); выходим")
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            procman._write_entries(
                path, [(os.getpid(), hostos.create_time(os.getpid()), procman._WATCHDOG_MARKER)]
            )
            return True
    except hostos.ActionLockError:
        _log(log_path, "watchdog single-instance lock занят; выходим")
        print("watchdog single-instance lock занят конкурентом; выходим")
        return False


def _release_single_instance() -> None:
    path = procman.watchdog_pids_path()
    entries = procman._read_entries(path)
    if entries and all(pid == os.getpid() for pid, _, _ in entries):
        path.unlink(missing_ok=True)


def run(
    env_map: dict[str, str],
    compose_file: str | None = None,
    interval: float = 15.0,
    iterations: int | None = None,
    prober=None,
) -> None:
    compose_file = compose_file or _DEFAULT_COMPOSE
    probe = prober or netprobe.probe_http
    log_path = hostos.state_dir() / "rdm-watchdog" / "watchdog.log"
    if not _acquire_single_instance(log_path):
        return
    try:
        active = env_map.get("ACTIVE_PROFILE", "")
        fails = 0
        count = 0
        toolbox_state = ""
        unhealthy_runs = 0
        last_toolbox_recreate = 0.0
        last_tunnel_recreate = -TUNNEL_RECREATE_COOLDOWN_SECONDS
        if iterations is None:
            time.sleep(START_DELAY)
        while iterations is None or count < iterations:
            count += 1
            try:
                # .env перечитываем каждую итерацию: INGRESS_MODE, RELAY_URL и
                # ротированные токены меняются cli/tray после старта watch;
                # иначе проба идёт по протухшему URL до ближайшего recreate
                from rdm import cli as _cli

                env_map.update(envfile.EnvFile.load(_cli.ENV_FILE).as_map())
                # активный профиль тоже перечитывается: use/disable не должен ждать рестарт watchdog
                active = env_map.get("ACTIVE_PROFILE", "")
                if not netprobe.can_connect(procman.INGRESS_PORT):
                    if _cli_action_in_flight():
                        _log(log_path, "ingress proxy dead: cli action in flight, skip restart")
                    else:
                        _log(log_path, "ingress proxy dead: restart")
                        procman.stop_ingress()
                        from rdm import cli as _cli

                        # .env перечитываем: issue-tokens ротирует INGRESS_TOKEN уже после старта watch
                        fresh = _cli.envfile.EnvFile.load(_cli.ENV_FILE).as_map()
                        procman.start_ingress(_cli._ingress_env(fresh), _HOME)
                        _cli._refresh_manifest_from_env()
                        fails = 0
                backend = runtime.backend_for(env_map, compose_file)
                url = _probe_url(env_map, compose_file)
                code = probe(f"{url}/p/{profiles.BRIDGE_PORT}/healthz", env_map.get("MCP_BEARER_TOKEN")) if url else 0
                fails = fails + 1 if code != 200 else 0
                if fails >= 3 and time.monotonic() - last_tunnel_recreate > TUNNEL_RECREATE_COOLDOWN_SECONDS:
                    service = _tunnel_service(env_map, url)
                    if service == "relay" and _adopt_healthy_relay(
                        env_map, compose_file, url, probe, log_path
                    ):
                        fails = 0
                        continue
                    last_tunnel_recreate = time.monotonic()
                    fails = 0
                    if service:
                        _log(log_path, f"tunnel flap: recreate {service}")
                        backend.tunnel_up(service, recreate=True)
                        from rdm import cli as _cli

                        # _await ждёт свежий URL в логах и перезаписывает RELAY_URL
                        _cli._await_ingress_url(env_map)
                        _cli._refresh_manifest_from_env()
                        # env_map — снимок на старт: перечитываем, чтобы следующая
                        # проба шла по уже опубликованному (возможно новому) адресу
                        env_map.update(_cli.envfile.EnvFile.load(_cli.ENV_FILE).as_map())
                        if iterations is None:
                            time.sleep(RECREATE_DELAY)
                    else:
                        _log(log_path, f"tunnel probe fails: {url or 'no url'} — туннель внешний, пересоздавать нечего")
                if active:
                    _reconcile_host_access_off(active, log_path)
                    if _host_services_stale(active):
                        _restart_host_services_guarded(active, env_map, log_path)
                toolbox_state_now = backend.toolbox_state()
                if toolbox_state_now != toolbox_state:
                    _log(log_path, f"toolbox state: {toolbox_state_now}")
                    toolbox_state = toolbox_state_now
                if toolbox_state_now == "unhealthy":
                    unhealthy_runs += 1
                    cooled = time.monotonic() - last_toolbox_recreate > TOOLBOX_RECREATE_COOLDOWN_SECONDS
                    if unhealthy_runs >= UNHEALTHY_RUNS_BEFORE_RECREATE and cooled:
                        _log(log_path, "toolbox unhealthy: recreate")
                        backend.toolbox_up(recreate=True)
                        unhealthy_runs = 0
                        last_toolbox_recreate = time.monotonic()
                elif toolbox_state_now == "missing":
                    backend.toolbox_up()
                else:
                    unhealthy_runs = 0
            except (OSError, ValueError) as error:
                _log(log_path, f"watchdog error: {error}")
            if iterations is None:
                time.sleep(interval)
    finally:
        _release_single_instance()