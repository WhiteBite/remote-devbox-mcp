# TOOLS.md — канонический список тулов моста

Это единственный канонический список инструментов opencode-mcp-bridge.
`tools/list` возвращает 10 native + 6 control тулов (16). Аргументы и
поведение — `arena/AGENT_INSTRUCTIONS.md` §2-§3, схемы — `./mcp schema <имя>`.

| Тул | Kind | Назначение |
|---|---|---|
| `read` | native | чтение файла (`filePath`, `offset` с единицы, `limit`) |
| `write` | native | перезапись файла целиком |
| `edit` | native | точечная замена (`oldString`/`newString`) |
| `apply_patch` | native | патч-блок несколькими файлами за один вызов |
| `glob` | native | поиск имён файлов по шаблону |
| `grep` | native | ripgrep по содержимому |
| `bash` | native | команды на devbox (только `command`) |
| `webfetch` | native | загрузка URL; permission-gated |
| `todowrite` | native | рабочий список агента |
| `lsp` | native | языковые операции (`hover`, `findReferences`, …) |
| `opencode_native_info` | control | информация о мосте и окружении |
| `opencode_job_list` | control | список джобов |
| `opencode_job_result` | control | состояние/результат джоба (`wait_seconds` до 50) |
| `opencode_job_cancel` | control | отмена джоба |
| `opencode_permissions_pending` | control | ожидающие решения запросы разрешений |
| `opencode_permission_reply` | control | ответить на запрос разрешения джоба |

Примечание: `webfetch` — permission-gated; по умолчанию уходит в
`awaiting_permission`, как мутации.

## Не-тул: devbox-session — журнал сессий (вызывается через bash)

`devbox-session` — НЕ тул моста, а zero-dep CLI, вшитый в toolbox-образ:
агент зовёт его обычным `bash` (`bash devbox-session bootstrap`). Журнал
чекпоинтов живёт в `<проект>/.devbox/sessions/` (index.jsonl + markdown),
переживает смену разговора/модели/агента и путешествует вместе с репо.
Команды: `bootstrap` (дайджест для старта сессии — вызывать до любой
работы), `checkpoint` (записать рубеж; git-состояние захватывается само),
`list`, `lint`. Дисциплина — `arena/AGENT_INSTRUCTIONS.md` §0.5.

## Условные тулы: host-access (host\_\*), отдельный MCP на машине оператора

Эти тулы **не входят** в 16 тулов моста и существуют только когда оператор
включил host-access в профиле (`python home/devbox.py host-access enable diag|admin`)
— отдельный streamable-http MCP на `<INGRESS>/p/<host_mcp_port>/mcp` (порт по
умолчанию 8801) с собственным bearer `HOSTMCP_TOKEN`. Список живых тулов — в
секции `host_access` манифеста `/p/9000/manifest.json`; вызовы — обычный MCP
`call` через отдельный конфиг, без джоб-протокола. Операционные правила (UAC,
dry-run, запрет ретрай-лупов, kill-switch) — `arena/AGENT_INSTRUCTIONS.md` §1.5,
они обязательны.

Тир `diag` (read-only, 9 тулов):

| Тул | Назначение |
|---|---|
| `host_system_info` | сводка о машине: ОС, uptime, память, CPU |
| `host_disk_usage` | занятость дисков |
| `host_processes` | топ процессов (top, name_filter) |
| `host_services` | службы Windows (name_filter, state) |
| `host_net_summary` | сводка сетевого состояния хоста |
| `host_net_test` | ping/TCP-проверка цели (target, count) |
| `host_net_listeners` | слушающие порты хоста |
| `host_file_read` | чтение файла с хоста из узкого allowlist (drivers\\etc, проект, audit-логи) |
| `host_package_search` | поиск пакета в официальном source winget (read-only) |

Тир `admin` добавляет (4 тула; каждый считается shell-equivalent):

| Тул | Назначение |
|---|---|
| `host_package_install` | установка пакета winget по точному id; может поднять UAC |
| `host_package_remove` | удаление пакета winget по точному id |
| `host_clean_temp` | очистка %TEMP% старше N дней; workflow — всегда сначала dry_run=true |
| `host_service_control` | start/stop/restart службы; критические службы отклоняются denylist'ом |

Тир 3 `shell` (только если оператор явно поставил `host_shell_enabled=true`
в профиле при `host_access=admin`; 3 тула):

| Тул | Назначение |
|---|---|
| `host_shell_open` | открыть session grant на произвольное argv-исполнение; TTL 1–60 минут |
| `host_shell_exec` | выполнить executable+args по grant_id; полный аудит argv |
| `host_shell_close` | досрочно отозвать grant |

По умолчанию полного shell нет: каждый тул — фиксированная операция с
валидированными аргументами, а tier-3 требует явного opt-in оператора и
живёт только внутри TTL-гранта. Если поверхность выключена (off или
kill-switch), тулов нет вовсе — исчезнувший endpoint не обходится
(AGENT_INSTRUCTIONS §1.5, §8).
