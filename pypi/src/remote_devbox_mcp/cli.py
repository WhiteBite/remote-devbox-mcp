"""Bootstrapper CLI for remote-devbox-mcp.

Thin installer: clones the upstream repository into ~/.devbox/dist/ on first
run, creates a dedicated venv with the host dependencies, and forwards every
command to the checkout's home/devbox.py.
"""

from __future__ import annotations

import subprocess
import sys
import venv
from pathlib import Path

from remote_devbox_mcp import __version__

REPO_URL = "https://github.com/WhiteBite/remote-devbox-mcp.git"
DIST_DIR = Path.home() / ".devbox" / "dist"
REPO_DIR = DIST_DIR / "remote-devbox-mcp"
VENV_DIR = DIST_DIR / "venv"


def _venv_python(venv_dir: Path | None = None) -> Path:
    venv_dir = venv_dir if venv_dir is not None else VENV_DIR
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _run(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, encoding="utf-8", errors="replace", **kwargs)


def _ensure_checkout() -> Path:
    if not (REPO_DIR / "home" / "devbox.py").is_file():
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        print(f"[remote-devbox] cloning {REPO_URL} -> {REPO_DIR}", file=sys.stderr)
        result = _run(
            ["git", "clone", "--depth", "1", REPO_URL, str(REPO_DIR)],
        )
        if result.returncode != 0:
            raise SystemExit(
                "[remote-devbox] git clone failed; check git and network access"
            )
    return REPO_DIR


def _create_venv(target: Path) -> None:
    venv.create(target, with_pip=True)


def _spawn(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv)


def _deps_marker(venv_dir: Path | None = None) -> Path:
    venv_dir = venv_dir if venv_dir is not None else VENV_DIR
    return venv_dir / ".deps-installed"


def _install_requirements(python: Path, requirements: Path) -> None:
    result = _run(
        [str(python), "-m", "pip", "install", "--quiet", "-r", str(requirements)],
    )
    if result.returncode != 0:
        raise SystemExit(
            "[remote-devbox] pip install of host dependencies failed; "
            f"see {requirements}"
        )
    _deps_marker().write_text("ok" + chr(10), encoding="utf-8")


def _ensure_venv() -> Path:
    python = _venv_python()
    if python.is_file() and _deps_marker().is_file():
        return python
    if not python.is_file():
        print(f"[remote-devbox] creating venv at {VENV_DIR}", file=sys.stderr)
        _create_venv(VENV_DIR)
    requirements = REPO_DIR / "requirements.txt"
    _install_requirements(python, requirements)
    return python


def _self_update() -> int:
    checkout = _ensure_checkout()
    print("[remote-devbox] pulling latest upstream main", file=sys.stderr)
    result = _run(["git", "-C", str(checkout), "pull", "--ff-only"])
    if result.returncode != 0:
        return result.returncode
    python = _venv_python()
    if python.is_file():
        requirements = checkout / "requirements.txt"
        try:
            _install_requirements(python, requirements)
        except SystemExit:
            return 1
        return 0
    _ensure_venv()
    return 0


def _forward(args: list[str]) -> int:
    checkout = _ensure_checkout()
    python = _ensure_venv()
    completed = _spawn([str(python), str(checkout / "home" / "devbox.py"), *args])
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-V", "--version"):
        print(f"remote-devbox-mcp bootstrapper {__version__}")
        return 0
    if args and args[0] == "self-update":
        return _self_update()
    if not args:
        print(
            "usage: remote-devbox <command> [args...]\n"
            "  self-update        pull latest upstream + refresh dependencies\n"
            "  anything else      forwarded to devbox.py of the pinned checkout\n"
            "                     (use / start / stop / doctor / status / ...)",
            file=sys.stderr,
        )
        return 2
    return _forward(args)


if __name__ == "__main__":
    raise SystemExit(main())
