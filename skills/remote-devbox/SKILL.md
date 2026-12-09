---
name: remote-devbox
description: >-
  Drive the user's own Windows + Docker machine as a remote devbox through the
  remote-devbox-mcp bridge: clone the tiny arena client, connect over their
  Cloudflare ingress, and run edits, builds, tests and a running app on their
  hardware instead of a cloud sandbox. Use when the user shares a
  remote-devbox-mcp repository link together with an INGRESS URL and tokens, or
  says "use my machine/devbox", "run this on my computer", "connect to my
  devbox", "arena agent", or "remote devbox". Do not use for local-only tasks or
  when no devbox URL/token is available.
---

# remote-devbox

Turn the user's machine into your build/test host. You keep the brain; their
machine only executes tools (no LLM, no agent on their side).

One devbox runs exactly **one project at a time**: only the active profile's
folder is mounted at `/workspace`. You work on that single project, you never
see other projects' files, and you do not switch projects — that is the user's
host-side action.

## What you get

A bridge exposing OpenCode-native tools over the tunnel:
`read/write/edit/apply_patch/glob/grep/bash/todowrite/lsp` plus the
permission-gated `webfetch`, and the control tools `opencode_native_info`,
`opencode_job_list`, `opencode_job_result`, `opencode_job_cancel`,
`opencode_permissions_pending` and `opencode_permission_reply`, with a job +
permission protocol. Canonical list (10 native + 6 control): `arena/TOOLS.md`.
You call them through a stdlib-only Python client
(`arena/mcp_client.py` + the `mcp` wrapper).

## Client capability matrix

| Client | Reads | Mutations |
|---|---|---|
| arena `./mcp` client | yes | yes — `--auto` answers the permission request itself |
| stdio adapter `arena/mcp-stdio-adapter.py` | yes | yes with `--trust` (auto-approve); `--readonly` refuses them |
| stock MCP client straight at the bridge `/p/8787/mcp` | yes | only in profile mode `full` (auto-allow); in `standard` the job stalls in `awaiting_permission`; in `readonly` mutations are rejected |
| stock MCP client at runner / supervisor | yes | yes — plain MCP, no job protocol |

The bridge answers every call with a job (JobView), so a client that cannot
answer permission requests sees a stalled job instead of a result.

## Runtime discovery

Three surfaces, all discoverable from the INGRESS alone:

- Endpoint registry — `GET <INGRESS>/p/9000/manifest.json` with
  `Authorization: Bearer <INGRESS_TOKEN>`: every endpoint with its port, path
  and token role (`INGRESS_TOKEN` / `BRIDGE_TOKEN` / `HOST_TOKEN`), the
  runner's `run_*` tool names, and the bridge tool list. Read it instead of
  guessing ports.
- Environment manifest — `/workspace/.devbox/AGENTS.md` (active profile,
  toolchain, mode, allowed ports, runner commands), readable via the bridge
  `read` tool. The `/agent/AGENTS.md` copy lives outside the bridge root —
  reach it with `bash cat /agent/AGENTS.md`.
- Supervisor / host services — plain MCP at `<INGRESS>/p/<port>/mcp` with
  `HOST_TOKEN`: call tools with `./mcp call`, not `./mcp run` (no job
  protocol there).

## Environment manifest

`devbox use` writes the environment manifest (active profile, toolchain, mode,
allowed ports, runner commands) to `/workspace/.devbox/AGENTS.md` — open it
with the bridge `read` tool. The `/agent/AGENTS.md` copy lives outside the
bridge root, so `read` rejects it; use `bash cat /agent/AGENTS.md` there.
`.devbox/AGENTS.md` is generated — do not commit or edit it. The sibling
`.devbox/sessions/` is different: the session journal below.

## Session memory: devbox-session (mandatory)

Your conversations do not remember each other; devbox tasks usually outlive
one conversation. The memory is a journal inside the project itself —
`.devbox/sessions/` (JSONL index + per-checkpoint markdown), written by the
`devbox-session` CLI baked into the toolbox image. You call it through the
plain bridge `bash` tool — no extra ports, tokens or MCP surfaces:

1. Right after `./mcp check`, before any work: `bash devbox-session bootstrap`.
   The digest shows recent checkpoints, commits since the last one and current
   uncommitted files. An empty journal means this is the project's first session.
2. Checkpoint at every meaningful milestone and always before ending work:
   `bash devbox-session checkpoint --summary "one line of what is done" --done "fact1;fact2" --next "next step" --blockers "what blocks" --files "path/a,path/b"`
   Git state (branch, HEAD, dirty files, diffstat since the previous checkpoint)
   is captured automatically — do not duplicate it into the summary by hand.
3. Never write secrets or tokens into checkpoints: the journal lives inside
   the project repo and may be committed with it.

`bash devbox-session` with no arguments prints usage (`list`, `lint`); humans
read the journal as plain markdown files.

## Skill distribution

Canonical distribution is URL-fetch: `git clone --depth 1` the repo, then read
this file. Install paths if you want it loaded as a native skill:

- Claude Code: `~/.claude/skills/remote-devbox/SKILL.md` (or project-level
  `.claude/skills/remote-devbox/SKILL.md`)
- OpenCode: `~/.config/opencode/skills/remote-devbox/SKILL.md` (or project-level
  `.opencode/skills/remote-devbox/SKILL.md`)

## What the user must give you

- a repository link: `https://github.com/WhiteBite/remote-devbox-mcp`
- `INGRESS` — the public base URL (e.g. `https://xxxx.trycloudflare.com`)
- `BRIDGE_TOKEN` — equals `MCP_BEARER_TOKEN`
- optionally `RUNNER_URL` (`<INGRESS>/p/<port>/mcp`) and `HOST_TOKEN`
  (== `MCP_PUBLIC_TOKEN`), present only when the project exposes a runner:
  write `~/.mcp-runner.conf` with `MCP_URL=RUNNER_URL`, `MCP_TOKEN=HOST_TOKEN`
  and call its `run_*` commands

If any of these are missing, ask — do not invent them.

## Bootstrap

1. Fetch the agent side (no install needed beyond `python3` 3.10+ and `bash`):
   `git clone --depth 1 <repo> devbox && cd devbox/arena && chmod +x mcp`
   (the exec bit is lost after a sandbox snapshot — re-`chmod` each session).
2. Write `~/.remote-devbox-mcp.conf` from `mcp.conf.example`:
   `MCP_URL=<INGRESS>/p/8787/mcp`, `MCP_TOKEN=<BRIDGE_TOKEN>`, `MCP_TIMEOUT=300`.
3. Handshake: `./mcp check` — expect `opencode-mcp-bridge` and the tool list.
   A single `530` is normal (tunnel reconnecting); on persistent `530/1033`
   wait 2-3 min, retry once, then stop and report to the user.
4. Read `arena/AGENT_INSTRUCTIONS.md` (full rules) and `arena/SANDBOX_FACTS.md`
   (measured facts about your sandbox). The task comes from the user in the chat.

## Persistence: your sandbox resets

Your sandbox is ephemeral; your workspace is not. Right after a successful
bootstrap, copy the connection state into the workspace:

```bash
mkdir -p "$WORKSPACE/devbox-state"   # your platform's persistent storage
cp ~/.remote-devbox-mcp.conf ~/.mcp-runner.conf "$WORKSPACE/devbox-state/"
```

At the start of every later session (fresh sandbox), restore BEFORE anything
else:

```bash
cp "$WORKSPACE"/devbox-state/*.conf ~/
git clone --depth 1 <repo> devbox && cd devbox/arena && chmod +x mcp
./mcp check
```

Keep screenshots, reports and artifacts in the workspace too. Tokens do not
change across sandbox resets — reuse them; ask the user only if they stop
working (401 with a full-length token).

## Two configs, two tokens (do not mix — 401 means you did)

- `~/.remote-devbox-mcp.conf` → `MCP_URL=<INGRESS>/p/8787/mcp`,
  `MCP_TOKEN=<BRIDGE_TOKEN>` — file tools (`read/edit/write/bash`).
  Default conf: used WITHOUT `MCP_CONF`.
- `~/.mcp-runner.conf` → `MCP_URL=<RUNNER_URL>`, `MCP_TOKEN=<HOST_TOKEN>` —
  only the runner's `run_*` commands, always via `MCP_CONF=~/.mcp-runner.conf`.
  The tokens are NOT interchangeable: a 401 on one endpoint means you sent the
  other conf's token.

Conf resolution is one mechanism: the `mcp` wrapper reads
`~/.remote-devbox-mcp.conf` by default, `MCP_CONF=<path>` selects another
file, and `./mcp --conf NAME` reads `~/.devbox/NAME.conf`.

Endpoint registry (ports, runner commands):
`curl <INGRESS>/p/9000/manifest.json -H "Authorization: Bearer <INGRESS_TOKEN>"`.

## Quick reference

```bash
git clone --depth 1 <repo> devbox && cd devbox/arena && chmod +x mcp
# write ~/.remote-devbox-mcp.conf: MCP_URL=<INGRESS>/p/8787/mcp, MCP_TOKEN=<BRIDGE_TOKEN>, MCP_TIMEOUT=300
./mcp check            # handshake + tool list
python devbox.py doctor   # user-side full-chain PASS/FAIL check (run by the user, in home/)
```

| Error / state | Action |
|---|---|
| 401 on an endpoint | wrong conf's token sent — tokens are not interchangeable, re-check |
| 403 on `/p/<port>` | port not in profile allowlist; ask the user to add it |
| persistent 530 >3 min (single 530 is normal) | wait 2-3 min, retry `check` once, then stop and ask the user |
| 1033 tunnel errors | VLESS/DPI rotation; same as persistent 530 |
| `metadata.exit != 0` | client exits 5; read `metadata.outputPath` if output is truncated |
| job stuck in `awaiting_permission` | rerun with `--auto`, or print `./mcp reply <job> <perm> once` to the user |
| sandbox reset, jobs may still be open | `./mcp resume` — re-fetches unfinished jobs from the state file |

## Client commands

```bash
./mcp check                                   # handshake + tools
./mcp list                                    # tool names
./mcp schema edit                             # argument schema
./mcp run read '{"filePath":"src/Main.java","offset":1,"limit":80}'
./mcp run --auto edit '{"filePath":"...","oldString":"...","newString":"..."}'
./mcp run --auto bash '{"command":"./gradlew test"}'
./mcp reply <job_id> <permission_id> once     # approve one request
./mcp job <job_id>                            # re-fetch a long job's result
./mcp resume                                  # recover open jobs after a sandbox reset
./mcp run --auto --wait-seconds auto --polls auto bash '{"command":"./gradlew test"}'
```

Mutations (`write/edit/apply_patch/bash/webfetch`) default to
`awaiting_permission`; `--auto` replies `once` and waits.

## Stock MCP clients (OpenCode / Claude family)

`arena/mcp-config.example.json` is a ready-made config: `devbox-runner` and
`devbox-supervisor` as `type: "remote"` servers with
`Authorization: Bearer {env:MCP_PUBLIC_TOKEN}` headers (plain MCP, work
directly); `devbox-bridge` as a `type: "local"` stdio server running
`arena/mcp-stdio-adapter.py --trust` with `MCP_URL` / `MCP_TOKEN` in its
environment. `--trust` auto-approves mutations; `--readonly` refuses them.
Take the real ports from the endpoint manifest. Token name mapping: arena
conf `MCP_TOKEN` == `MCP_BEARER_TOKEN` in `home/.env` (bridge); `HOST_TOKEN`
== `MCP_PUBLIC_TOKEN` (runner and self-authed host services); `INGRESS_TOKEN`
guards all `/p/<port>` HTTP including `/p/9000/manifest.json`. Stdio-only
clients (Codex-class):
`npx mcp-remote <url> --header "Authorization: Bearer <token>"`.

### Owner MCP gateway (`devbox-gateway`)

When the hand-off block carries a `GATEWAY_TOKEN=` line, the user exposes some
of their **own local MCP servers** through a fourth surface: a streamable-HTTP
gateway at `<INGRESS>/p/<gw>/mcp` (default port 8794; the gateway process
listens on 8795 behind its own auth-proxy). The hand-off template in `ARENA.md`
(section «MCP хозяина (gateway)») documents the policy model. Config entry per
client — env interpolation clients:

```json
{"mcpServers":{"devbox-gateway":{"type":"http","url":"<INGRESS>/p/8794/mcp","headers":{"Authorization":"Bearer ${DEVBOX_GATEWAY_TOKEN}"}}}}
```

OpenCode family: `{"mcp":{"devbox-gateway":{"type":"remote","url":"...","enabled":true,"oauth":false,"headers":{"Authorization":"Bearer {env:DEVBOX_GATEWAY_TOKEN}"}}}}`.
Codex (`~/.codex/config.toml`, bearer token only via env var name):
`[mcp_servers.devbox-gateway]` + `url = "<INGRESS>/p/8794/mcp"` +
`bearer_token_env_var = "DEVBOX_GATEWAY_TOKEN"`. The env variable holding the
token is always named `DEVBOX_GATEWAY_TOKEN`.

Verify: `tools/list` on the gateway shows namespaced names `<server>__<tool>`
(e.g. `codegraph__explore`). What is exposed, in which mode, with which tool
allowlist: the `exposed_mcps` section of `/p/9000/manifest.json`. P1 modes are
`readonly` and `full`; there is no approval flow — a mutation only passes where
the owner explicitly put it in a `full` server's allowlist. Servers
`stitch-manager`, `lgm`, `ssh`, `playwright` are default-deny and meta-tools
(`execute_any`, `list_mcp_commands`, ...) are hard-denied regardless. SSE
notification streams are not resumable: after a disconnect re-initialize a new
session instead of expecting missed events.

### Host access (`host_*` tools — the operator's real PC)

When the hand-off block carries `HOST_MCP_URL=` and `HOSTMCP_TOKEN=` lines, the
user exposes a fifth surface: machine diagnostics/administration of **their own
PC** — NOT the project container. Endpoint `<INGRESS>/p/<port>/mcp` (default
port 8801), bearer `HOSTMCP_TOKEN` — distinct from `HOST_TOKEN` (runner) and
not interchangeable with it (401 = wrong token). Plain MCP, no job protocol:
use `call` with a separate conf, same as runner/supervisor.

Four surfaces that must not be confused:

| Surface | What it is | Use for |
|---|---|---|
| bridge/toolbox `/p/8787/mcp` | project container: `read/edit/write/bash` in `/workspace` | ALL project work — the default |
| runner `run_<name>` (HOST_TOKEN) | host commands declared by the project profile | only what the profile declares |
| host-access `host_*` (HOSTMCP_TOKEN) | operator machine: network/disk/processes/services/packages/cleanup | machine tasks only |
| `RUNTIME=host` | project bash running uncontainerized | not a surface — a dangerous runtime mode, never a target |

Machine-readable rules:

1. Use `host_*` ONLY for machine tasks (network, disk, processes, services,
   packages, cleanup). Never as a generic shell replacement; never for project
   work — the bridge exists for that.
2. Tiers: `diag` = read-only diagnostics (`host_system_info`,
   `host_disk_usage`, `host_processes`, `host_services`, `host_net_summary`,
   `host_net_test`, `host_net_listeners`, `host_file_read`,
   `host_package_search`); `admin` = diag +
   mutations (`host_package_install`,
   `host_package_remove`, `host_clean_temp`, `host_service_control`).
   Tier 3 `shell` (`host_shell_open`, `host_shell_exec`, `host_shell_close`)
   exists only when the operator explicitly set `host_shell_enabled=true` in
   the profile — work happens inside a one-time TTL grant requested via
   `host_shell_open`. The active tier and exact tool list live in the
   `host_access` section of `/p/9000/manifest.json` — read it, do not guess.
3. Mandatory workflows: `host_package_search` BEFORE any
   `host_package_install` (install by exact package id);
   `host_clean_temp` always with `dry_run=true` first, report what would be
   deleted, execute only after that.
4. Mutations may pop a UAC prompt on the operator's screen: the call can hang
   or time out while the user clicks it. NEVER retry-loop — one timeout or
   denial means stop and report to the user ("action awaits UAC confirmation
   on your PC").
5. The user can kill the surface at any moment (kill-switch): a vanished
   endpoint is a policy decision, not a tunnel outage — ask, do not work
   around it.

## OpenCode integration

For a **local** OpenCode install driving the devbox:

- Skill install: `~/.config/opencode/skills/remote-devbox/` or project
  `.opencode/skills/remote-devbox/` (see Skill distribution).
- Config: `arena/mcp-config.example.json` — runner/supervisor as `type: "remote"`
  (work as-is); the bridge via the stdio adapter. MCP tools are prefixed
  `<server>_<tool>`; gate them with `permission` globs (e.g. `"devboxbridge_*": false`).
- Optional plugin `arena/opencode-plugin/devbox.ts`: injects `MCP_URL`/`MCP_TOKEN`
  into the agent shell (so `./mcp` works without a conf file), blocks secret
  reads, and with `DEVBOX_READONLY=1` blocks the devbox server's mutating tools;
  with `DEVBOX_REGISTER_MCP=1` it also registers the bridge as the local stdio
  server `devbox-bridge` via the SDK (`client.mcp.add`, the same `POST /mcp`
  the serve API exposes). Example, not covered by the repo test suite.
- A running `opencode serve` can register a server dynamically via its API
  `POST /mcp` with `{name, config}`.
- `.well-known/opencode` is an organization announce channel for MCP defaults —
  never put a bearer token in it.

## Where the rules live

- `arena/AGENT_INSTRUCTIONS.md` — job/permission protocol, tool names, exit
  codes, obligations (diagnostics after edits, git discipline, never read
  secrets).
- `arena/SANDBOX_FACTS.md` — your sandbox limits (bash timeout default 30 s,
  max 1800 s; only `/home/user` persists).
- `ARENA.md` — the human-facing entry point (bootstrap, workflow, hand-off
  template).

## Task convention

The task arrives **in the chat** from the user. Read it before any plan; never
invent it. Expect: goal, scope, acceptance criteria, verification procedure,
what not to touch.

## Exit codes

`0` ok · `2` config · `3` tunnel · `4` permission needed · `5` job error.
A `completed` job with a non-zero bash exit still exits `5`, and so does a job
that never finished (polls exhausted) — a failed or hung test is never a success.

## Do / Don't

- **Do** run every build/test on the devbox via `bash`, not in your sandbox.
- **Do** verify after every edit (LSP or a compile/test run).
- **Do** rename via `lsp`, not text replace.
- **Don't** read or print secrets (`.env`, keys, `application-prod.*`).
- **Don't** write outside `/workspace` — the bridge rejects it.
- **Don't** run `cat > file` via `bash`; use the file tools.
- **Don't** install packages inside the container for host-build projects
  (MidasAI etc.) — use the runner there instead.
- **Don't** call gateway meta-tools (`execute_any`, `list_mcp_commands`, ...)
  even if they appear somewhere — they are hard-denied by design, not by
  oversight.
- **Don't** treat a denied gateway tool as an outage: a denial
  (`default-deny` / `tool-not-allowed` / `meta-tool-deny`) is the owner's
  policy; report it and move on, do not retry or work around it.

## Verify UI (Playwright)

Your playwright/chromium runs in your sandbox; the app runs on the devbox.
The hand-off block prints `UI=<INGRESS>/p/<port>/` — the ready URL for the active
project's app; open that with your Playwright and the bearer header.
Reach it over the tunnel — two ways:

1. Ingress path with the bearer token (APIs and plain static):

   ```python
   ctx = browser.new_context(
       extraHTTPHeaders={"Authorization": f"Bearer {INGRESS_TOKEN}"}
   )
   page = ctx.new_page()
   page.goto(f"{INGRESS}/p/{PORT}/", wait_until="networkidle")
   page.screenshot(path="shots/ui.png")
   ```

   `PORT` must be in the profile's allowlist (otherwise 403). Absolute asset
   paths (`/assets/...`) lose the `/p/<port>` prefix — use option 2.
2. `PREVIEW` URL (root, no token) — best for SPA/dev servers with absolute
   asset paths and for `flutter run -d web-server`: `page.goto(PREVIEW)`.

Ask the user to expose the dev server:
`python devbox.py preview http://host.docker.internal:<port>` (host app) or a
container origin; the starter `devbox.py start --preview` prints the URL.

Notes:
- WebSockets are proxied: the bridge forwards the upgrade and, on upstream
  `101`, pipes bytes both ways — HMR/live-reload works through the same URL.
- Electron/desktop: run the app with `--remote-debugging-port=<p>
  --remote-allow-origins=*`, expose port `<p>` (allowlist), then drive it with
  Playwright `connect_over_cdp`. `GET <INGRESS>/p/<p>/json/version` returns
  `webSocketDebuggerUrl` pointing at `127.0.0.1` — rewrite its host to the
  tunnel and scheme to `wss`:
  `connect_over_cdp(f"wss://<tunnel-host>/p/<p>/devtools/browser/<uuid>",
  headers={"Authorization": f"Bearer {INGRESS_TOKEN}"})`.
- Keep screenshots in `/agent` and show them with `present_file`.

## Troubleshooting

| Symptom | Action |
|---|---|
| 502/503/520/521/523/530 | client retries itself; wait |
| persistent 530 >3 min | wait 2-3 min, retry `check` once, then ask the user |
| 401 after a Docker restart | INGRESS URL rotated; ask for the new one |
| `metadata.exit != 0` | exit 5, read `metadata.outputPath` if truncated |
| status `cancelling` | don't poll; start a new job |
| client killed by timeout | the job is alive on the devbox; `./mcp job <id>` |
| sandbox reset, jobs may still be open on the bridge | `./mcp resume` — re-fetches unfinished jobs from the state file |