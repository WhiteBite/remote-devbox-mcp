"""Сетевые пробы (HTTP/loopback) и ingress-URL — общие для cli/doctor/watchdog.

Считать их копиями в модулях выше запрещено: таймауты и поведение при обрыве
уже расходились.
"""

from __future__ import annotations

import socket
import urllib.error
import urllib.parse
import urllib.request

from rdm import runtime, tunnels

# Direct-opener без системного прокси: urllib.request.urlopen по умолчанию
# ходит через Windows system proxy, и мёртвый корпоративный прокси превращал
# loopback-пробу в 16-секундный сталл (инцидент с зависшим detect).
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    return host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")


def probe_http(url: str, token: str | None, timeout: float = 10.0) -> int:
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        request = urllib.request.Request(url, headers=headers)
        # Direct-opener нужен только loopback: мёртвый системный прокси не должен
        # вешать локальный detect. Публичные tunnel-пробы наоборот обязаны уважать
        # корпоративный proxy, иначе в ограниченной сети ложно считаются мёртвыми.
        # urlsplit/Request на malformed URL (битый IPv6-бракет и т.п.) кидают
        # ValueError ДО try вокруг open — probe обязан вернуть failure, а не
        # ронять watchdog/doctor исключением.
        loopback = _loopback_url(url)
    except ValueError:
        return 0
    opener = _DIRECT_OPENER if loopback else urllib.request.build_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)
    except (urllib.error.URLError, OSError):
        return 0


def can_connect(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def bearer_challenge(port: int, path: str = "/mcp", timeout: float = 1.0) -> bool:
    """401+JSON unauthorized на loopback без токена — auth middleware реально жив.

    Один TCP connect доказывает только занятость порта (возможно чужим процессом);
    readiness host-mcp проверяет форму ответа bearer-middleware на backend-порту.
    Системный прокси обходим через direct-opener, как и остальные loopback-пробы.
    """
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with _DIRECT_OPENER.open(request, timeout=timeout) as response:
            body = response.read(512)
            code = int(response.status)
    except urllib.error.HTTPError as error:
        body = error.read(512)
        code = int(error.code)
    except (urllib.error.URLError, OSError):
        return False
    return code == 401 and b'"unauthorized"' in body.replace(b" ", b"")


def _backend(env_map: dict[str, str], compose_file: str | None):
    return runtime.backend_for(env_map, compose_file)


def _relay_url(env_map: dict[str, str], compose_file: str | None) -> str:
    published = tunnels.from_relay_logs(_backend(env_map, compose_file).logs("relay"))
    if published:
        return published
    return (env_map.get("RELAY_URL") or "").strip()


# 407/403 — типичные ответы перехватившего прокси/чужого ingress: манифест-путь
# отдаётся самим ingress-proxy, 403 там означает сломанный апстрим, а не живой
# туннель; считать такое «живым» — ложноположительный health.
_TUNNEL_DEAD_CODES = frozenset({0, 403, 407, 502, 503, 504, 530})


def tunnel_alive(url: str, token: str | None, timeout: float = 8.0) -> bool:
    """Любой HTTP-ответ через туннель = жив; 0/5xx — мёртвый субдомен/edge.

    Пробуем манифест-путь: ingress-proxy отвечает на него сам (даже 404),
    так что ответ доказывает живость туннеля, а не бэкенда.
    """
    code = probe_http(f"{url}/p/9000/manifest.json", token, timeout)
    return code not in _TUNNEL_DEAD_CODES


def issued_url(env_map: dict[str, str], compose_file: str | None = None) -> str:
    """URL, который реально выдан агенту; fallback — резолв по логам.

    Манифест/handoff/UI обязаны показывать этот адрес, а не свежий резолв:
    логи туннеля содержат старые анонсы и могут вернуть мёртвый субдомен,
    уже отличный от того, что ушёл в RELAY_URL.
    """
    mode = (env_map.get("INGRESS_MODE") or "").strip().lower()
    if mode == "manual":
        return (env_map.get("PUBLIC_URL") or "").strip()
    issued = (env_map.get("RELAY_URL") or "").strip()
    if issued:
        return issued
    return ingress_url(env_map, compose_file)


def ingress_url(env_map: dict[str, str], compose_file: str | None = None) -> str:
    mode = (env_map.get("INGRESS_MODE") or "").strip().lower()
    if mode == "relay":
        return _relay_url(env_map, compose_file)
    if mode == "manual":
        return (env_map.get("PUBLIC_URL") or "").strip()
    if mode == "auto":
        relay = _relay_url(env_map, compose_file)
        if relay:
            return relay
        return (env_map.get("PUBLIC_URL") or "").strip()
    public = env_map.get("PUBLIC_URL")
    if public:
        return public
    backend = _backend(env_map, compose_file)
    published = tunnels.from_logs(backend.logs("cloudflared-ingress"))
    if published:
        return published
    return tunnels.from_relay_logs(backend.logs("relay"))
