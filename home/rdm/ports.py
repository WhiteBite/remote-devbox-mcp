"""Единая портовая политика ingress: self-authed, allowed и runner-порты.

Все потребители (cli use/allow, манифест, чат-блок) обязаны сходиться к
одному результату — считать эти множества где-то ещё запрещено.
"""

from __future__ import annotations

import dataclasses
import sys

from rdm import freeze
from rdm.profiles import BRIDGE_PORT, HostService, Profile

DEFAULT_RUNNER_PORT = 8796
DEFAULT_HOSTMCP_PORT = 8801
DEFAULT_GATEWAY_PORT = 8794
COCKPIT_PORT = 8793
INGRESS_PORT = 8799


@dataclasses.dataclass(frozen=True, slots=True)
class PortPolicy:
    self_authed: tuple[int, ...]
    allowed: tuple[int, ...]
    runner_port: int | None = None
    ranges: tuple[tuple[int, int], ...] = ()
    denied: tuple[int, ...] = ()

    @property
    def runner_http_port(self) -> int | None:
        return self.runner_port + 1 if self.runner_port is not None else None


def is_port_allowed(policy: PortPolicy, port: int) -> bool:
    """Ingress-доступ: явный allowed или диапазон, deny сильнее обоих.

    self-authed сервис форвардит на порт+1 без своей авторизации — этот бэкенд
    закрыт всегда, диапазон его не открывает.
    """
    protected = {COCKPIT_PORT}
    protected |= {p for service_port in policy.self_authed for p in (service_port, service_port + 1)}
    if port in policy.denied or port in protected:
        return False
    return port in policy.allowed or any(lo <= port <= hi for lo, hi in policy.ranges)


def with_runner_service(profile: Profile) -> Profile:
    if not profile.runner_commands:
        return profile
    port = profile.runner_port or DEFAULT_RUNNER_PORT
    if freeze.FROZEN:
        cmd = f'"{sys.executable}" runner'
    else:
        cmd = f'"{sys.executable}" host/runner-mcp.py'
    service = HostService(port=port, auth="bearer", cwd=str(freeze.app_dir()), cmd=cmd)
    return dataclasses.replace(profile, host_services=(*profile.host_services, service))


def with_gateway_service(profile: Profile) -> Profile:
    if not profile.exposed_mcps:
        return profile
    port = profile.gateway_port or DEFAULT_GATEWAY_PORT
    if freeze.FROZEN:
        cmd = f'"{sys.executable}" gateway'
    else:
        cmd = f'"{sys.executable}" -m rdm.gateway'
    service = HostService(port=port, auth="bearer", cwd=str(freeze.app_dir()), cmd=cmd)
    return dataclasses.replace(profile, host_services=(*profile.host_services, service))


def with_hostmcp_service(profile: Profile) -> Profile:
    if profile.host_access == "off":
        return profile
    port = profile.host_mcp_port or DEFAULT_HOSTMCP_PORT
    if freeze.FROZEN:
        cmd = f'"{sys.executable}" hostmcp'
    else:
        cmd = f'"{sys.executable}" host/host-mcp.py'
    service = HostService(port=port, auth="bearer", cwd=str(freeze.app_dir()), cmd=cmd)
    return dataclasses.replace(profile, host_services=(*profile.host_services, service))


def compute_port_policy(profile: Profile) -> PortPolicy:
    runner_port = (profile.runner_port or DEFAULT_RUNNER_PORT) if profile.runner_commands else None
    self_authed = {
        BRIDGE_PORT,
        *(service.port for service in profile.host_services if service.auth == "bearer"),
    }
    if runner_port is not None:
        self_authed.add(runner_port)
    if profile.host_access != "off":
        self_authed.add(profile.host_mcp_port or DEFAULT_HOSTMCP_PORT)
    if profile.exposed_mcps:
        self_authed.add(profile.gateway_port or DEFAULT_GATEWAY_PORT)
    allowed = set(profile.allowed_ports)
    allowed |= {service.port for service in profile.host_services if service.auth != "bearer"}
    allowed |= {command.port for command in profile.runner_commands if command.port}
    return PortPolicy(
        tuple(sorted(self_authed)),
        tuple(sorted(allowed)),
        runner_port,
        tuple(profile.port_ranges),
        tuple(profile.port_deny),
    )
