from __future__ import annotations

import importlib
import json
from pathlib import Path

from stitch_devbox import service


def test_every_plugin_json_command_is_registered_in_rpc_server() -> None:
    manifest = json.loads((Path(__file__).resolve().parents[2] / "plugin.json").read_text(encoding="utf-8"))
    declared = {entry["name"] for entry in manifest["contributions"]["commands"]}
    rpc_main = importlib.import_module("stitch_devbox.__main__")

    server = rpc_main._build_server()
    registered = set(server._handlers)

    missing = sorted(declared - registered)
    assert not missing, f"commands declared in plugin.json but not registered in RPC: {missing}"
    undeclared_public = sorted(name for name in registered - declared if not name.startswith("_"))
    assert not undeclared_public, f"public RPC handlers missing from plugin.json: {undeclared_public}"
    for name in (
        "host_access_status",
        "host_access_kill",
        "host_access_restart",
        "host_access_disable",
        "host_access_enable",
    ):
        assert name in declared
        assert callable(server._handlers[name])


# Зеркало контракта python/autoreg/plugin/manifest.py (_validate_command_params):
# hub-валидатор отклоняет params-списки, dev-install падает на них.
VALID_PARAM_TYPES = ("string", "number", "boolean", "object", "array")


def test_command_params_match_hub_manifest_contract() -> None:
    manifest = json.loads((Path(__file__).resolve().parents[2] / "plugin.json").read_text(encoding="utf-8"))
    offenders = []
    for entry in manifest["contributions"]["commands"]:
        params = entry.get("params")
        if params is None:
            continue
        if not isinstance(params, dict):
            offenders.append(f"{entry['name']}.params: must be an object, got {type(params).__name__}")
            continue
        for param_name, spec in params.items():
            if not isinstance(spec, dict):
                offenders.append(f"{entry['name']}.params.{param_name}: must be an object")
                continue
            if spec.get("type") not in VALID_PARAM_TYPES:
                offenders.append(f"{entry['name']}.params.{param_name}: bad type {spec.get('type')!r}")
            if "required" in spec and not isinstance(spec["required"], bool):
                offenders.append(f"{entry['name']}.params.{param_name}: required must be boolean")
    assert not offenders, "; ".join(offenders)


def test_host_access_enable_confirm_must_be_json_true(monkeypatch) -> None:
    rpc_main = importlib.import_module("stitch_devbox.__main__")
    seen: list[bool] = []

    def fake_enable(tier: str, confirm: bool = False):
        seen.append(confirm)
        return {"accepted": False}

    monkeypatch.setattr(service, "host_access_enable", fake_enable)

    rpc_main._handle_host_access_enable({"tier": "admin", "confirm": "true"})
    rpc_main._handle_host_access_enable({"tier": "admin", "confirm": True})

    assert seen == [False, True]
