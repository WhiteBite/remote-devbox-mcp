"""RPC entry point for the stitch-devbox service plugin.

Spawned by ``ServicePluginHost`` as ``python -m stitch_devbox``.
Implements the JSON-RPC 2.0 line protocol via ``RpcPluginServer``.

Read commands mirror the cockpit payload builders; write commands enqueue
the devbox CLI entry points on the single-flight action queue (see
``service.py``).  No plugin-local storage: state lives in the devbox repo
(``.env``, profiles, events, logs).
"""

# _generated_by: stitch_plugin_tools scaffold v3

from __future__ import annotations

from typing import Any

from . import jobcontrol, service

try:
    from autoreg.plugin.rpc import RpcPluginServer
except ImportError:
    from ._vendor.rpc_server import RpcPluginServer


class _Ctx:
    """Mutable container for plugin.init handshake state."""

    db_path: str = ""
    data_dir: str = ""
    supported: list[str] = []


ctx = _Ctx()


def _handle_init(params: dict[str, Any]) -> dict[str, Any]:
    ctx.db_path = str(params.get("db_path", ""))
    ctx.data_dir = str(params.get("data_dir", ""))
    supported = params.get("supported")
    ctx.supported = list(supported) if isinstance(supported, list) else []
    service.set_host_capabilities(ctx.supported)
    service.adopt_host_env(params.get("host_env"))
    service.reconcile_actions()
    return {
        "plugin_id": params.get("plugin_id", ""),
        "db_path": ctx.db_path,
        "data_dir": ctx.data_dir,
        "capabilities": [],
    }


def _handle_migrate_db(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "from_version": params.get("from_version", 0),
        "to_version": params.get("to_version", 1),
    }


def _handle_health_check(params: dict[str, Any]) -> dict[str, Any]:
    return service.health_check()


def _handle_status(params: dict[str, Any]) -> dict[str, Any]:
    return service.status()


def _handle_overview(params: dict[str, Any]) -> dict[str, Any]:
    return service.overview()


def _handle_jobs(params: dict[str, Any]) -> dict[str, Any]:
    return service.jobs()


def _handle_env_get(params: dict[str, Any]) -> dict[str, Any]:
    return service.env_get()


def _handle_env_set(params: dict[str, Any]) -> dict[str, Any]:
    patch = params.get("patch")
    if not isinstance(patch, dict):
        raise ValueError("patch must be a JSON object")
    return service.env_set(patch)


def _handle_permissions(params: dict[str, Any]) -> dict[str, Any]:
    return service.permissions()


def _handle_exposure(params: dict[str, Any]) -> dict[str, Any]:
    return service.exposure()


def _handle_diff(params: dict[str, Any]) -> dict[str, Any]:
    return service.diff()


def _handle_manifest(params: dict[str, Any]) -> dict[str, Any]:
    return service.manifest()


def _handle_events_tail(params: dict[str, Any]) -> list[dict[str, Any]]:
    return service.events_tail(int(params.get("limit", 50)))


def _handle_logs(params: dict[str, Any]) -> dict[str, Any]:
    return service.logs(
        str(params.get("source", "")),
        str(params.get("filter", "")),
        int(params.get("limit", 80)),
    )


def _handle_logs_text(params: dict[str, Any]) -> dict[str, Any]:
    return service.logs_text(int(params.get("limit", 80)))


def _handle_profiles_list(params: dict[str, Any]) -> list[dict[str, Any]]:
    return service.profiles_list()


def _handle_profile_get(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_get(str(params.get("name", "")))


def _handle_profile_put(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_put(
        str(params.get("name", "")),
        str(params.get("json", "")),
    )


def _handle_profile_delete(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_delete(str(params.get("name", "")))


def _handle_folder_check(params: dict[str, Any]) -> dict[str, Any]:
    return service.folder_check(str(params.get("path", "")))


def _handle_profile_defaults(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_defaults(str(params.get("project_dir", "")))


def _handle_profile_detect(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_detect(str(params.get("path", "")))


def _handle_mcp_candidates(params: dict[str, Any]) -> dict[str, Any]:
    return service.mcp_candidates(str(params.get("name", "")))


def _handle_cockpit_open(params: dict[str, Any]) -> dict[str, Any]:
    return service.cockpit_open()


def _handle_action_status(params: dict[str, Any]) -> dict[str, Any]:
    return service.action_status()


def _handle_stack_start(params: dict[str, Any]) -> dict[str, Any]:
    return service.stack_start(
        str(params.get("name", "")),
        bool(params.get("preview", False)),
    )


def _handle_stack_down(params: dict[str, Any]) -> dict[str, Any]:
    return service.stack_down()


def _handle_profile_use(params: dict[str, Any]) -> dict[str, Any]:
    return service.profile_use(str(params.get("name", "")))


def _handle_host_access_status(params: dict[str, Any]) -> dict[str, Any]:
    return service.host_access_status()


def _handle_host_access_kill(params: dict[str, Any]) -> dict[str, Any]:
    return service.host_access_kill()


def _handle_host_access_restart(params: dict[str, Any]) -> dict[str, Any]:
    return service.host_access_restart()


def _handle_host_access_disable(params: dict[str, Any]) -> dict[str, Any]:
    return service.host_access_disable()


def _handle_host_access_enable(params: dict[str, Any]) -> dict[str, Any]:
    return service.host_access_enable(
        str(params.get("tier", "")),
        params.get("confirm") is True,
    )


def _handle_stop_host(params: dict[str, Any]) -> dict[str, Any]:
    return service.stop_host()


def _handle_ingress_control(params: dict[str, Any]) -> dict[str, Any]:
    return service.ingress_control(str(params.get("action", "up")))


def _handle_watchdog_control(params: dict[str, Any]) -> dict[str, Any]:
    return service.watchdog_control(str(params.get("action", "start")))


def _handle_stack_full_down(params: dict[str, Any]) -> dict[str, Any]:
    return service.stack_full_down()


def _handle_issue_tokens(params: dict[str, Any]) -> dict[str, Any]:
    return service.issue_tokens()


def _handle_run_doctor(params: dict[str, Any]) -> dict[str, Any]:
    return service.run_doctor()


def _handle_jobs_live(params: dict[str, Any]) -> dict[str, Any]:
    return jobcontrol.jobs_live()


def _handle_job_cancel(params: dict[str, Any]) -> dict[str, Any]:
    return jobcontrol.job_cancel(str(params.get("jobId", "")))


def _handle_permissions_pending(params: dict[str, Any]) -> dict[str, Any]:
    return jobcontrol.permissions_pending()


def _handle_permission_reply(params: dict[str, Any]) -> dict[str, Any]:
    return jobcontrol.permission_reply(
        str(params.get("permissionId", "")),
        str(params.get("decision", "")),
    )


def _handle_handoff_block(params: dict[str, Any]) -> dict[str, Any]:
    # Базовая read-only команда никогда не раскрывает токены, даже если клиент
    # передал reveal=true: reveal вынесен в отдельную mutating/secret_access команду.
    return service.handoff_block(False)


def _handle_handoff_reveal(params: dict[str, Any]) -> dict[str, Any]:
    return service.handoff_block(True)


def _handle_agent_prompt(params: dict[str, Any]) -> dict[str, Any]:
    return service.agent_prompt(
        str(params.get("task", "")),
        str(params.get("acceptance", "")),
        False,
        str(params.get("client", "universal")),
    )


def _handle_agent_prompt_reveal(params: dict[str, Any]) -> dict[str, Any]:
    return service.agent_prompt(
        str(params.get("task", "")),
        str(params.get("acceptance", "")),
        True,
        str(params.get("client", "universal")),
    )


def _handle_poll(params: dict[str, Any]) -> dict[str, Any]:
    return service.poll()


def _handle_connection_check(params: dict[str, Any]) -> dict[str, Any]:
    return service.connection_check()


def _build_server() -> RpcPluginServer:
    server = RpcPluginServer()
    server.set_init_handler(_handle_init)
    server.register("_migrate_db", _handle_migrate_db)
    server.register("health_check", _handle_health_check)
    server.register("status", _handle_status)
    server.register("overview", _handle_overview)
    server.register("jobs", _handle_jobs)
    server.register("permissions", _handle_permissions)
    server.register("env_get", _handle_env_get)
    server.register("env_set", _handle_env_set)
    server.register("exposure", _handle_exposure)
    server.register("diff", _handle_diff)
    server.register("manifest", _handle_manifest)
    server.register("events_tail", _handle_events_tail)
    server.register("logs", _handle_logs)
    server.register("logs_text", _handle_logs_text)
    server.register("profiles_list", _handle_profiles_list)
    server.register("profile_get", _handle_profile_get)
    server.register("profile_put", _handle_profile_put)
    server.register("profile_delete", _handle_profile_delete)
    server.register("folder_check", _handle_folder_check)
    server.register("profile_defaults", _handle_profile_defaults)
    server.register("profile_detect", _handle_profile_detect)
    server.register("mcp_candidates", _handle_mcp_candidates)
    server.register("cockpit_open", _handle_cockpit_open)
    server.register("action_status", _handle_action_status)
    server.register("stack_start", _handle_stack_start)
    server.register("stack_down", _handle_stack_down)
    server.register("profile_use", _handle_profile_use)
    server.register("host_access_status", _handle_host_access_status)
    server.register("host_access_kill", _handle_host_access_kill)
    server.register("host_access_restart", _handle_host_access_restart)
    server.register("host_access_disable", _handle_host_access_disable)
    server.register("host_access_enable", _handle_host_access_enable)
    server.register("stop_host", _handle_stop_host)
    server.register("ingress_control", _handle_ingress_control)
    server.register("watchdog_control", _handle_watchdog_control)
    server.register("stack_full_down", _handle_stack_full_down)
    server.register("issue_tokens", _handle_issue_tokens)
    server.register("run_doctor", _handle_run_doctor)
    server.register("jobs_live", _handle_jobs_live)
    server.register("job_cancel", _handle_job_cancel)
    server.register("permissions_pending", _handle_permissions_pending)
    server.register("permission_reply", _handle_permission_reply)
    server.register("handoff_block", _handle_handoff_block)
    server.register("handoff_reveal", _handle_handoff_reveal)
    server.register("agent_prompt", _handle_agent_prompt)
    server.register("agent_prompt_reveal", _handle_agent_prompt_reveal)
    server.register("poll", _handle_poll)
    server.register("connection_check", _handle_connection_check)
    return server


def main() -> None:
    """Register handlers and serve the JSON-RPC loop."""
    _build_server().serve()


if __name__ == "__main__":
    main()
