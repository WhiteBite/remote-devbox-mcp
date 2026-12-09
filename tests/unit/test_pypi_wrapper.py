"""Unit tests for the PyPI bootstrapper package (pypi/src/remote_devbox_mcp).

Hermetic: no network, no real clone — subprocess and venv creation are
monkeypatched, dist paths are redirected into tmp_path.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pypi" / "src"))

from remote_devbox_mcp import cli  # noqa: E402


@pytest.fixture()
def sandbox(monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    repo = dist / "remote-devbox-mcp"
    venv_dir = dist / "venv"
    monkeypatch.setattr(cli, "DIST_DIR", dist)
    monkeypatch.setattr(cli, "REPO_DIR", repo)
    monkeypatch.setattr(cli, "VENV_DIR", venv_dir)
    return {"dist": dist, "repo": repo, "venv": venv_dir}


def _plant_checkout(repo: Path) -> None:
    (repo / "home").mkdir(parents=True)
    (repo / "home" / "devbox.py").write_text("# stub\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("psutil\n", encoding="utf-8")


def _plant_venv(venv_dir: Path, provisioned: bool = True) -> None:
    python = cli._venv_python(venv_dir)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    if provisioned:
        cli._deps_marker(venv_dir).write_text("ok" + chr(10), encoding="utf-8")


def test_venv_python_platform_shape() -> None:
    python = cli._venv_python(Path("/x"))
    if sys.platform == "win32":
        assert python == Path("/x") / "Scripts" / "python.exe"
    else:
        assert python == Path("/x") / "bin" / "python"


def test_version(capsys) -> None:
    assert cli.main(["--version"]) == 0
    assert "bootstrapper" in capsys.readouterr().out


def test_no_args_prints_usage(capsys) -> None:
    assert cli.main([]) == 2
    assert "self-update" in capsys.readouterr().err


def test_forward_clones_when_missing(monkeypatch, sandbox) -> None:
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[1:2] == ["clone"]:
            _plant_checkout(sandbox["repo"])
        if "venv" in str(argv[0]) or argv[0].endswith(("python.exe", "python")):
            pass

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_spawn", fake_run)
    monkeypatch.setattr(cli, "_create_venv", lambda d: _plant_venv(sandbox["venv"]))

    assert cli.main(["doctor"]) == 0
    clone = next(c for c in calls if c[1:2] == ["clone"])
    assert "--depth" in clone
    assert cli.REPO_URL in clone
    forward = calls[-1]
    assert forward[1].endswith("devbox.py")
    assert forward[2:] == ["doctor"]


def test_forward_reuses_existing_checkout(monkeypatch, sandbox) -> None:
    _plant_checkout(sandbox["repo"])
    _plant_venv(sandbox["venv"])
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))

        class Result:
            returncode = 7

        return Result()

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_spawn", fake_run)

    assert cli.main(["status"]) == 7
    assert not any(c[1:2] == ["clone"] for c in calls)
    assert len(calls) == 1
    assert calls[0][2:] == ["status"]


def test_self_update_pulls_ff_only(monkeypatch, sandbox) -> None:
    _plant_checkout(sandbox["repo"])
    _plant_venv(sandbox["venv"])
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_spawn", fake_run)

    assert cli.main(["self-update"]) == 0
    pull = next(c for c in calls if "pull" in c)
    assert "--ff-only" in pull
    assert any("pip" in c for c in calls)


def test_clone_failure_exits(monkeypatch, sandbox) -> None:
    def fake_run(argv, **kwargs):
        class Result:
            returncode = 128

        return Result()

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_spawn", fake_run)
    with pytest.raises(SystemExit):
        cli.main(["doctor"])


def test_half_provisioned_venv_reinstalls(monkeypatch, sandbox) -> None:
    """pip failure during first provision must not brick later runs."""
    _plant_checkout(sandbox["repo"])
    _plant_venv(sandbox["venv"], provisioned=False)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_spawn", fake_run)

    assert cli.main(["doctor"]) == 0
    assert any("pip" in c for c in calls)
    assert cli._deps_marker(sandbox["venv"]).is_file()
