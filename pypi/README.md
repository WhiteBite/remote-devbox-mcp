# remote-devbox-mcp (PyPI bootstrapper)

<!-- mcp-name: io.github.WhiteBite/remote-devbox-mcp -->

Thin installer for [remote-devbox-mcp](https://github.com/WhiteBite/remote-devbox-mcp):
turn your own Windows+Docker machine into a remote devbox that an external
coding agent drives through an outbound Cloudflare tunnel — edits, builds,
tests and dev-server previews run on your hardware while the agent stays in
its cloud sandbox.

This package is a bootstrapper: it does not contain the devbox itself. On the
first run it clones the pinned upstream repository into `~/.devbox/dist/` and
creates a dedicated venv with the host dependencies there. Every later
`remote-devbox` invocation is forwarded to `home/devbox.py` of that checkout.

## Install

```bash
pip install remote-devbox-mcp
```

Prerequisites stay the same as upstream: Python 3.10+, git, and Docker
Desktop for the container runtime.

## Use

```bash
remote-devbox self-update       # pull the latest upstream checkout + deps
remote-devbox use <profile>     # everything else is forwarded to devbox.py
remote-devbox start <profile>
remote-devbox doctor
```

All arguments after the command are passed through unchanged; the exit code
is the exit code of the underlying `devbox.py` run.

## Why a bootstrapper

The devbox is a docker-compose orchestration with build contexts, profiles
and state files — it is a machine layout, not a library. Shipping it as a
pinned checkout under the user's own `.devbox` state directory keeps one
source of truth (the upstream repo) and makes `pip install` a real one-line
install path without rewriting the host layout.
