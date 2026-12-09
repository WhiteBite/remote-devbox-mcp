# ARENA.md — входная точка для стороннего агента (arena.ai и подобные)

Это полная инструкция по подключению и работе. Живых значений (URL, токены)
в репозитории нет: пользователь передаёт их в сообщении вместе со ссылкой на
этот файл. Всё остальное агент берёт отсюда и из файлов, на которые есть ссылки.

Машиночитаемый агент-скилл: `skills/remote-devbox/SKILL.md`.
Канонический список тулов: `arena/TOOLS.md`.

Цепочка входных точек (читать по порядку): `ARENA.md` →
`skills/remote-devbox/SKILL.md` → `arena/AGENT_INSTRUCTIONS.md`.

## 0. К чему ты подключаешься

- **devbox на машине пользователя**: контейнер toolbox с проектом (`/workspace`)
   и тулчейнами; внутри opencode-mcp-bridge — 10 native тулов
   (read/write/edit/apply_patch/glob/grep/bash/todowrite/lsp и
   permission-gated webfetch) и 6 control (opencode_native_info,
   opencode_job_list, opencode_job_result, opencode_job_cancel,
   opencode_permissions_pending, opencode_permission_reply) с джоб-протоколом;
   канонический список — `arena/TOOLS.md`.
- **манифест окружения**: `devbox use` пишет `AGENTS.md` (профиль, тулчейны,
   режим, порты, команды раннера) в `/workspace/.devbox/AGENTS.md` — открой его
   тулом `read` моста; копия в `/agent/AGENTS.md` лежит вне корня моста, для неё
   нужен `bash cat`. Файл `.devbox/AGENTS.md` генерируется — не коммить и не
   править его; соседний `.devbox/sessions/` — журнал сессий (§1), другое дело.
- **ingress**: единственный публичный вход `<INGRESS>`; любой эндпоинт хоста =
  путь `<INGRESS>/p/<порт>/<путь>`. Код проекта: `/p/8787/mcp`.
- **твоя песочница**: изолирована; файлов проекта в ней нет — всё через мост.

## 1. Bootstrap

```bash
git clone --depth 1 https://github.com/WhiteBite/remote-devbox-mcp devbox
cd devbox/arena && chmod +x mcp     # после каждого снапшота песочницы бит слетает
```

В сообщении пользователя вместе со ссылкой на этот файл должны быть:
`INGRESS`, `BRIDGE_TOKEN`, при необходимости `HOST_TOKEN` и список доп.
эндпоинтов. Чего-то нет — спроси, не выдумывай.

```bash
cat > ~/.remote-devbox-mcp.conf <<EOF
MCP_URL=<INGRESS>/p/8787/mcp
MCP_TOKEN=<BRIDGE_TOKEN>
MCP_TIMEOUT=300
EOF
./mcp check        # ожидаешь opencode-mcp-bridge и список из 10 native + 6 control тулов (16)
```

Сразу после рукопожатия — восстановление памяти проекта (до любой работы,
через тул `bash` моста): `devbox-session bootstrap`. Это журнал сессий в
`.devbox/sessions/` самого проекта: последние чекпоинты, коммиты и dirty-файлы
с последнего рубежа. Разговоры не помнят друг друга — журнал помнит;
дисциплина чекпоинтов обязательна (AGENT_INSTRUCTIONS.md §0.5).

Конфиги сразу скопируй в свой **Workspace** (песочница сбрасывается, Workspace —
нет; восстановление на старте сессии — см. скилл «Persistence»).

Персистентные 530/1033: подожди 2–3 минуты (watchdog ротирует VLESS-сервер),
повтори `check` один раз; снова персистентно — остановись и сообщи пользователю.

## 2. Правила до любой работы

- `arena/AGENT_INSTRUCTIONS.md` — джоб-протокол, разрешения (`--auto`),
  exit-коды в `result.metadata.exit` (completed ≠ успех), таймауты вызовов
  ≥ 300 с для всего, что ждёт permission или долгий джоб, скретч `/agent`,
  мутации только внутри `/workspace`, секреты и `.env` не читать.
- `arena/SANDBOX_FACTS.md` — факты о твоей песочнице: root, apt, что не
  персистентно между ходами, таймауты bash, серверы только через start_process.

## 3. ТЗ

Задача приходит **от пользователя в чате** (файла-ТЗ нет). Читай её до любого
плана; не выдумывай задачу сам. Ожидай: цель, scope, критерии приёмки,
процедуру проверки, что не трогать.

## 4. Рабочий цикл

1. Карта/план из ТЗ → показать пользователю, дождаться согласия.
2. Правки пакетами: только файловые тулы моста (edit/apply_patch);
   никаких `cat > file` через bash.
3. Верификация пакета: analyze/test через bash моста; рестарт dev-серверов
   через host-MCP, если ТЗ его указывает; скриншоты до/после своим playwright
   (порты без своей авторизации требуют заголовок
   `Authorization: Bearer <INGRESS_TOKEN>`).
   Для UI: открой приложение своим playwright по `<INGRESS>/p/<порт>/` с
   `extraHTTPHeaders={"Authorization": "Bearer <INGRESS_TOKEN>"}`, либо по
   `PREVIEW`-URL (root, без токена) — детали и оговорки в
   `skills/remote-devbox/SKILL.md`.
4. Отчёт: git diff через bash моста, результаты тестов, скриншоты через
   present_file, отступления от ТЗ — явно.

## 5. Дополнительные эндпоинты

Шаблон: `<INGRESS>/p/<порт>/<путь>`. Набор портов проекта даёт пользователь
в сообщении или ТЗ; ingress rout'ит только порты из allowlist профиля
(остальные — 403). Порты со своим bearer-токеном (напр. супервайзер `:8792`):
конфиг отдельный (`MCP_CONF=~/.mcp-supervisor.conf`), вызовы через `call`,
а не `run` — там нет джоб-протокола.

Проекты с host-сборкой (напр. MidasAI: node_modules/.venv принадлежат хост-ОС):
сборки/тесты/dev-серверы идут через **runner** — третий конфиг
`~/.mcp-runner.conf`: `MCP_URL=<RUNNER_URL>` (строка из блока) и
`MCP_TOKEN=<HOST_TOKEN>` — токены моста и раннера НЕ взаимозаменяемы
(401 на эндпоинте = отправлен чужой токен); `runner_list` покажет
объявленные команды, вызов `run_<имя>` с аргументами строго по схеме
(path-аргументы относительные, без `..`). Bash моста в таких проектах —
только git и read-only; `pnpm install`/`pip install` в контейнере запрещены
(испортят хост-артефакты другой ОС).

Коды возврата клиента: 0 успех, 2 конфиг, 3 туннель, 4 разрешение, 5 джоб-ошибка (в т.ч. джоб, не завершившийся за отведённые опросы) — используй для ветвления в скриптах.

## 6. Матрица возможностей клиентов

| Клиент | Чтение | Мутации |
|---|---|---|
| arena-клиент `./mcp` | да | да — `--auto` сам отвечает на запрос разрешения |
| stdio-адаптер `arena/mcp-stdio-adapter.py` | да | да с `--trust` (авто-одобрение); `--readonly` отказывает |
| обычный MCP-клиент напрямую в `/p/8787/mcp` | да | только в режиме профиля `full` (авто-разрешение); в `standard` джоб висит в `awaiting_permission`; в `readonly` мутации отвергаются |
| обычный MCP-клиент в runner / supervisor | да | да — обычный MCP без джоб-протокола |

Мост отвечает на каждый вызов джобом (JobView), поэтому клиент, не умеющий
отвечать на разрешения, увидит зависший джоб, а не результат. Готовый конфиг
для OpenCode/Claude-класса — `arena/mcp-config.example.json`.

## Приложение. Шаблон передачи задачи (для пользователя)

```
Репозиторий: https://github.com/WhiteBite/remote-devbox-mcp
Скилл + инструкция: https://github.com/WhiteBite/remote-devbox-mcp/blob/main/skills/remote-devbox/SKILL.md , https://github.com/WhiteBite/remote-devbox-mcp/blob/main/ARENA.md
INGRESS=https://<актуальный>.trycloudflare.com   # или PUBLIC_URL при именованном туннеле
BRIDGE_TOKEN=<MCP_BEARER_TOKEN из home/.env>  # /p/8787/mcp — код: read/edit/write/bash
INGRESS_TOKEN=<INGRESS_TOKEN из home/.env>    # UI и прочие порты (Authorization: Bearer)
UI=<INGRESS>/p/<порт>/                        # UI приложения для playwright (Bearer INGRESS_TOKEN)
PREVIEW=<preview-URL>                         # если поднят preview-туннель
RUNNER_URL=<INGRESS>/p/<порт раннера>/mcp     # MCP_URL для ~/.mcp-runner.conf (только если есть runner)
HOST_TOKEN=<MCP_PUBLIC_TOKEN из home/.env>    # MCP_TOKEN для RUNNER_URL
GATEWAY_URL=<INGRESS>/p/8794/mcp              # шлюз MCP хозяина (только если exposed_mcps непустой)
GATEWAY_TOKEN=<GATEWAY_TOKEN из home/.env>    # Bearer для GATEWAY_URL (env DEVBOX_GATEWAY_TOKEN у клиента)
HOST_MCP_URL=<INGRESS>/p/8801/mcp             # host-access: реальный ПК оператора, tier=diag|admin (только если host_access включён)
HOSTMCP_TOKEN=<HOSTMCP_TOKEN из home/.env>    # Bearer для HOST_MCP_URL (отдельный от HOST_TOKEN токен)
```

Реестр эндпоинтов: GET <INGRESS>/p/9000/manifest.json с заголовком Authorization: Bearer <INGRESS_TOKEN> — машиночитаемый список эндпоинтов, портов и команд раннера; не перечисляй порты вручную.

Актуальный INGRESS: `docker compose logs cloudflared-ingress | Select-String trycloudflare`
из папки `home\` на машине пользователя.

## 7. MCP хозяина (gateway)

Четвёртая поверхность (в блоке передачи — строка `GATEWAY_TOKEN=...`): шлюз,
через который пользователь разрешает тебе подключать **его собственные**
локальные MCP-серверы (те, что живут в его opencode-конфигах) поверх туннеля,
не отдавая всю машину. Отдельный streamable-HTTP сервер `devbox-gateway`,
эндпоинт `<INGRESS>/p/<gw>/mcp` (порт по умолчанию 8794, сам сервер слушает
8795; переопределяется полем `gateway_port` профиля), авторизация — четвёртый
ротационный токен `GATEWAY_TOKEN` из `home/.env` (`issue-tokens` ротирует его
вместе с остальными).

- Имена тулов неймспейсятся: `<server>__<tool>` (например `codegraph__explore`).
  Состав того, что открыто, читай из манифеста: секция `exposed_mcps` в
  `/p/9000/manifest.json` — сервер, режим и allowlist тулов. Не угадывай.
- Режимы P1: `readonly` (только чтение/диагностика из allowlist) и `full`.
  Approval-flow в P1 нет: мутации проходят только там, где они явно вписаны в
  allowlist сервера в режиме `full`.
- Default-deny набор серверов не экспортируется никогда: `stitch-manager`,
  `lgm`, `ssh`, `playwright`; мета-тулы (`execute_any`, `list_mcp_commands` и
  подобные) закрыты жёстко, независимо от allowlist.
- В v1 шлюз рассчитан на одного удалённого агента: сессии изолированы друг от
  друга (у каждой свои дети-процессы серверов), но конфигурация общая.
- SSE-поток уведомлений не резюмируется: после обрыва — новая сессия
  (`initialize` заново), а не догон пропущенных событий.
- Политика редактируется **только владельцем машины** в профиле
  (`exposed_mcps`: name/mode/tool_allow) — не агентом и не правкой снапшота;
  состав серверов снапшотится с пинами при сохранении политики, дрейф
  конфигов владелец пересохраняет сам.

## 8. Host access (реальный ПК оператора)

Пятая поверхность, присутствует только когда пользователь включил её в
профиле (`host_access: diag|admin`) — в блоке передачи строки
`HOST_MCP_URL=` и `HOSTMCP_TOKEN=`. Это MCP-сервер диагностики и
администрирования **самого ПК оператора** — НЕ контейнера проекта. Эндпоинт
`<INGRESS>/p/<порт>/mcp` (порт по умолчанию 8801), авторизация — отдельный
токен `HOSTMCP_TOKEN` (не путать с `HOST_TOKEN` раннера: они не
взаимозаменяемы, 401 = перепутан токен).

Четыре разные вещи, которые легко перепутать:

| Поверхность | Что это | Когда использовать |
|---|---|---|
| bridge/toolbox (`/p/8787/mcp`) | проект в контейнере: `read/edit/write/bash` в `/workspace` | вся работа с кодом проекта — дефолт |
| runner (`run_<имя>`, HOST_TOKEN) | host-команды, **объявленные профилем проекта** (сборка/тесты/dev-серверы Windows-native стеков) | только что профиль объявил |
| host-access (`host_*`, HOSTMCP_TOKEN) | диагностика/администрирование машины оператора: сеть, диск, процессы, службы, пакеты, очистка | задачи вида «почини интернет», «поставь программу», «почисти диск» |
| `RUNTIME=host` | режим, в котором **bash проекта** работает без контейнера | не поверхность и не feature для агента — degraded-режим рантайма, опасен |

Правила host-access:

- `host_*` тулы — только для задач машины (сеть/диск/процессы/службы/
  пакеты/очистка). Никогда не используй их как замену generic-shell и не
  делай через них работу с проектом — для проекта есть bridge.
- Тиры: `diag` = только чтение/диагностика (`host_system_info`,
  `host_disk_usage`, `host_processes`, `host_services`, `host_net_summary`,
  `host_net_test`, `host_net_listeners`, `host_file_read`,
  `host_package_search`); `admin` = diag +
  мутации (`host_package_install`, `host_package_remove`,
  `host_clean_temp`, `host_service_control`). Тир 3 `shell`
  (`host_shell_open`, `host_shell_exec`, `host_shell_close`) существует
  только при явном `host_shell_enabled=true` в профиле оператора — работа
  через одноразовый TTL-грант, запрошенный `host_shell_open`. Тир и точный
  список тулов — в секции `host_access` манифеста `/p/9000/manifest.json`.
- Перед `host_package_install` всегда `host_package_search` — ставить по
  точному id пакета, не угадывать.
- `host_clean_temp` — сначала обязательно `dry_run=true` и отчёт
  пользователю, что будет удалено; выполнение только после этого.
- Мутации могут поднять у оператора окно UAC: команда может висеть или
  упасть по таймауту, пока он жмёт кнопку. **Не ретрай-лупи**: один
  таймаут/отказ — стоп и репорт пользователю («действие ждёт подтверждения
  UAC на твоём ПК»).
- Это обычный MCP без джоб-протокола: вызовы через `call` с отдельным
  конфигом (`MCP_TOKEN=<HOSTMCP_TOKEN>`), как runner/supervisor.
- Пользователь может выключить поверхность в любой момент (kill-switch):
  исчезновение endpoint'а — не сбой туннеля, спроси, а не обходи.