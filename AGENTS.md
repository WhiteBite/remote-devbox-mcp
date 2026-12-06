# AGENTS.md

> External users driving the devbox with a coding agent: read `ARENA.md` instead.
> This file is for developing this repository.

> Operational instructions for coding agents (Codex, Cursor, OpenCode, Claude Code).
> Content below is hand-verified against the repository; commands are real.

Project: WhiteBite/remote-devbox-mcp — turns your own Windows+Docker machine into a remote devbox that an external coding agent drives through an outbound Cloudflare tunnel and a containerized opencode-mcp-bridge.

## Commands

```bash
# install dev dependencies (host runtime + pytest, ruff, pyinstaller)
python -m pip install -r requirements-dev.txt

# run the test suite (pytest, tests/ with unit/integration/e2e dirs)
python -m pytest

# lint (ruff config lives in pyproject.toml; there is no compiled build step)
python -m ruff check home arena tests

# local frozen build (PyInstaller exe + compose/docker/projects zip into dist/)
python scripts/build_exe.py
```

Host orchestration (Windows): `python home/devbox.py start <profile> [--preview]`
(or `start.cmd` from the repo root) brings the stack up and prints the agent
hand-off block. Optional tray: `python -m pip install -r requirements-tray.txt`,
then `tray.cmd`.

## Repository map

| Path | Purpose |
| --- | --- |
| `home/` | host side: `devbox.py` + `rdm/` core package, `tray.py`, compose stack, `host/runner-mcp.py` |
| `home/README.md` | detailed install/run runbook (Windows), ingress and named-tunnel setup |
| `home/rdm/` | core: cli, profiles, render, envfile, ports, procman, hostos, docker, netprobe, freeze, tokens, tunnels, doctor, watchdog, `proxy/` (ingress), `runner/` (host-MCP), `ui/` (cockpit server), `events/` (metadata-only JSONL event sink), `redact.py` (secret masking) |
| `home/ui-static/` | cockpit static assets (`index.html`, `app.js`, `style.css`) |
| `arena/` | agent-side stdlib MCP client (`mcp_client.py`, `mcp`), `AGENT_INSTRUCTIONS.md`, `TOOLS.md` (canonical tool list), `SANDBOX_FACTS.md`, `README.md` |
| `skills/remote-devbox/` | agent skill describing how to drive the devbox |
| `projects/` | profile template + sanitized examples (`_template.json`, `example-*.json`); personal profiles live outside the repo |
| `tests/` | pytest suite (unit / integration / e2e) |
| `scripts/` | `build_exe.py` + frozen entrypoints (`entry_devbox.py`, `entry_tray.py`) |
| `docs/`, `llms.txt`, `llms-full.txt` | discoverability artifacts, generated from `.discoverability/project.yml` |
| `ARENA.md` | full onboarding for the external agent (bootstrap, rules, hand-off template) |
| `start.cmd` / `tray.cmd` | repo-root launchers that delegate into `home/` |
| `.discoverability/project.yml` | source of truth for repo metadata |

## Do / Don't

- **Do** run `python -m pytest` before committing.
- **Do** keep `.discoverability/project.yml`, `README.md`, `llms.txt` and `llms-full.txt` in sync (the llms files are generated from the yml; see their headers). Known upstream bug: the rdk generator unescapes backslash sequences (`\r`, `\x07`) when copying markdown into llms-full.txt, corrupting Windows paths into control chars — after every regeneration verify with `grep -P '[\x00-\x08\x0b-\x1f]' llms-full.txt` (must be empty) and restore the literals if corrupted.
- **Do** keep the exit-code line in `ARENA.md` in sync with the constants in `arena/mcp_client.py` — `tests/unit/test_docs_sync.py` gates it.
- **Do** pass explicit `encoding=` on every `text=True` subprocess call — `tests/unit/test_subprocess_encoding.py` gates it (cp1251 mojibake on ru-Windows).
- **Do** call `_free_port(...)` before spawning any port-binding service in `procman.py` — pid-files only clean tracked pids; orphaned processes double-bind ports.
- **Do** drive the LIVE stack from a single checkout (the hub submodule `plugins-src/stitch-devbox`) — spawning proxies from a second copy produces zombie listeners that pids.txt can't clean.
- **Do** keep every route advertised in manifest/handoff actually routable — `tests/unit/test_manifest_routes.py` gates it.
- **Don't** edit `.py`, `.ps1`, compose or Dockerfile files as part of doc-only work.
- **Don't** bump versions, create tags, publish, force-push or delete files without explicit human confirmation.
- **Don't** rewrite unrelated files while fixing a specific finding.
- **Don't** wrap pinned-dependency imports in try/except fallbacks — they mask API drift until runtime (`mcp>=2.3` is pinned; import `MCPServer` directly).

## Порт-политика и онбординг проекта

- Доступ агента к сервисам проекта задаётся политикой, а не перечислением портов:
  `allowed_ports` (явные) плюс `port_ranges` (диапазоны-потолки) минус `port_deny`.
  Ingress пускает порт из диапазона автоматически (token-gated), вне диапазона — 403.
  Так сервис/микросервис, поднятый агентом на любом порту диапазона, виден без правок профиля.
-   Граница ответственности: долгоживущие серверы принадлежат supervisor-MCP проекта
  (`server_ensure`/`server_start`, напр. project-supervisor); host-runner (`runner_commands`) —
  для разовых host-команд (docker infra, staging ssh). Один сервер не поднимать обоими путями.
- Web под префиксом `/p/<port>/`: ingress переписывает `<base href>` для length-framed
  HTML-ответов, поэтому Flutter web (уважающий `<base>`) грузит ассеты без `--base-href`;
  chunked/gzip HTML и приложения с корне-абсолютными путями (Vite/React) — нет.
- Дрейф «профиль ↔ реальность» ловит `devbox.py doctor`: сверяет порты профиля с
  `tools/*/registry.json` проекта и печатает точный `devbox.py allow <port>`; реверс-скан
  показывает живые loopback-порты.
- Новый проект: скопировать `projects/_template.json`, задать `project_dir`, `toolchain`,
  `host_services`/`runner_commands` и диапазоны портов; `devbox.py use <имя>` валидирует
  профиль (R1–R45) fail-fast. Профили ищутся в `$RDM_PROJECTS_DIR` → `~/.devbox/projects/`
  → `projects/` репо (fallback); `use` печатает каталог-источник.

## Discoverability (RDK)

- On-demand only: run these when the user explicitly asks; never proactively.
- `npx repo-aeo audit` — Discoverability Score 0-100 and findings; read-only.
- The `rdk-audit` workflow fails pull requests below `vars.RDK_MIN_SCORE`.

<!-- stitch-canonical:begin -->
<!-- Maintained by stitch_plugin_tools. Do not edit inside these
     markers — `python -m stitch_plugin_tools upgrade .` rewrites
     this block. Add repo-specific notes outside the markers. -->


## Stitch plugin development

This repository is a Stitch **service plugin**: an out-of-process
subprocess talking to the host over stdio JSON-RPC. The protocol contract
is [docs/service-plugins.md](https://github.com/StitchWB/Stitch-Manager/blob/main/docs/service-plugins.md)
in the Stitch-Manager repo — consult it before changing the manifest,
the RPC surface or the declarative UI.

### Commands

Run from the repository root. `stitch_plugin_tools` must be importable:
`pip install -e python/` inside a Stitch-Manager checkout, or the
`stitch_plugin_sdk` wheel where distributed.

| Command | Purpose |
| --- | --- |
| `python -m stitch_plugin_tools dev .` | Inner loop: sandbox doctor, then a REPL that reloads the plugin when sources change. |
| `python -m stitch_plugin_tools run .` | Spawn the plugin exactly as the host does; `run . <command> --params '<json>'` for a one-shot call. |
| `python -m stitch_plugin_tools check .` | Every dev gate (lint, manifest, fast-tier tests, contract, drift). Must be green before committing. |
| `python -m stitch_plugin_tools check . --tier full` | Whole suite except `tests/e2e` — the shape publication runs. |
| `python -m stitch_plugin_tools doctor .` | What the plugin sees inside the host sandbox; flags host tools the sandboxed PATH cannot resolve. |
| `python -m stitch_plugin_tools test .` | The plugin's own pytest suite. |
| `python -m stitch_plugin_tools upgrade .` | Preview a canonical-region refresh; `--apply` writes. Run after tooling updates instead of hand-editing generated content. |

### The sandbox contract

- The host spawns the plugin with a **reduced PATH**, a **scoped TEMP**
  and a **scoped HOME**. `run` and `dev` reproduce this faithfully: if it
  works there, it works under the host.
- **stdout is the JSON-RPC wire.** Never `print()` in plugin code — write
  diagnostics to stderr (the host surfaces them in the plugin log).
- Persist all plugin state under **`data_dir`** (or the SQLite database
  at `db_path`) from the `plugin.init` handshake. Never in the home
  directory (scoped per-plugin under the host) and never in TEMP: temp
  is disposable, OS cleaners wipe it, and pid/lock files lost there
  corrupt process tracking.
- Never mutate `os.environ["PATH"]`. A plugin granted the `host_driver`
  capability receives `host_env` in `plugin.init` — `{home, temp, path}`
  of the real user. Resolve host tools (`git`, `npm`, `docker`) by
  searching those path entries. Plugins without the capability never see
  the field; older hosts never send it — always `.get("host_env")`.
- Never edit `_vendor/` or anything inside `stitch-canonical` markers:
  `upgrade` regenerates both.

### Tests

- Unit tests must be hermetic — no network, no real machine state, no
  machine-global paths. `check` runs the fast tier by default:
  `tests/unit/` when the suite is split that way, otherwise tests not
  marked `integration` / `e2e` / `slow`. `--tier full` runs everything
  except `tests/e2e`.
- `tests/test_plugin_protocol.py` (generated) drives the raw JSON-RPC
  protocol over stdin/stdout — copy that pattern for new commands.

### Traps (symptom / cause / fix)

| Symptom | Cause | Fix |
| --- | --- | --- |
| Works in a plain shell, fails under the host with a missing tool | The sandbox PATH is reduced | `doctor .` shows the resolution; locate the binary via `host_env.path` (host_driver) or ship it with the plugin |
| Host never receives the response, protocol garbage in logs | Handler printed to stdout | stdout is the wire — print to stderr |
| Plugin state disappears, double instances after a cleanup | State written to TEMP | Move state under `data_dir` |
| `_vendor/` edits keep reverting | The directory is regenerated | Never edit it; run `upgrade` instead |
| `check` red on `typegen-drift` or `vendor-drift` | Generated artifacts are stale | regenerate and commit the result |

### Before committing

1. `python -m stitch_plugin_tools check .` is green.
2. If `plugin.json` changed, the package must be re-signed before
   publishing.

<!-- stitch-canonical:end -->
