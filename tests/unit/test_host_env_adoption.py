from __future__ import annotations

import os

from rdm import runtime

from stitch_devbox import service


def _isolate(monkeypatch) -> None:
    for name in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP", "RDM_HOST_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(service, "_host_env_adopted", False)


def test_adopt_host_env_sets_locations(monkeypatch, tmp_path) -> None:
    _isolate(monkeypatch)
    home = tmp_path / "home"
    adopted = service.adopt_host_env({"home": str(home), "temp": str(tmp_path / "t"), "path": "X;Y"})
    assert adopted is True
    assert os.environ["HOME"] == str(home)
    assert os.environ["TEMP"] == str(tmp_path / "t")
    assert os.environ["RDM_HOST_PATH"] == "X;Y"
    if os.name == "nt":
        assert os.environ["USERPROFILE"] == str(home)


def test_adopt_host_env_ignores_old_hosts(monkeypatch) -> None:
    _isolate(monkeypatch)
    assert service.adopt_host_env(None) is False
    assert service.adopt_host_env({"temp": "x"}) is False
    assert service._host_env_adopted is False


def test_registry_recovery_skipped_after_handshake(monkeypatch, tmp_path) -> None:
    _isolate(monkeypatch)
    service.adopt_host_env({"home": str(tmp_path)})
    monkeypatch.setattr(service, "_real_user_env", lambda: (_ for _ in ()).throw(AssertionError("registry read")))
    service._adopt_real_home()


def test_host_bin_uses_host_path_first(monkeypatch, tmp_path) -> None:
    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    name = "rdmprobetool"
    exe = tool_dir / (f"{name}.exe" if os.name == "nt" else name)
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("RDM_HOST_PATH", str(tool_dir))
    monkeypatch.setattr(runtime, "_registry_path_entries", lambda: [])
    assert runtime._host_bin(name) == str(exe)
