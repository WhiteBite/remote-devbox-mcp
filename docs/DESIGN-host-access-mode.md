# DESIGN: Host-access mode — агент на хосте без контейнерной изоляции

Статус: частично реализовано (см. §8 — он отражает фактическое состояние;
разделы 1–7 — исходный замысел, местами расходится с реализацией).
Автор: дизайн-сессия 2026-12-02.

## 1. Постановка

Devbox сегодня строится вокруг одного контракта: агент исполняется внутри
toolbox-контейнера, выход за `/workspace` отвергается мостом. Это правильный
дефолт для девелопмент-задач.

Но есть второй класс задач, где контейнер не нужен и мешает:

- «подебажь интернет на моём ПК» — агенту нужны реальные `ping`, `tracert`,
  `Get-NetAdapter`, DNS/прокси-состояние хоста, а не контейнерный сетевой
  неймспейс;
- «поставь/удали программу» — winget/choco на хосте;
- «почисти память/диск» — реальный `%TEMP%`, кэши, корзина хоста;
- «посмотри, почему у меня не работает X» — процессы, службы, автозагрузка,
  журналы Windows хоста.

Все эти задачи по определению выполняются **на хосте**. Контейнерная
изоляция для них не ослабляется — она отсутствует, и это осознанное
решение оператора, а не деградация.

Отдельно: у части пользователей Docker Desktop может отсутствовать/не
работать. Host-mode является для них единственным рабочим рантаймом —
но не «degraded sandbox», а тот же host-access surface со своим честным
контрактом.

## 2. Модель поверхностей (agent surface)

Вводим явное понятие **agent surface** — где исполняется агент:

| Surface | Что это | Изоляция | Когда нужен |
|---------|---------|----------|-------------|
| `sandbox` | toolbox-контейнер через compose-стек (сегодняшнее поведение) | контейнер, `/workspace` | девелопмент проекта |
| `host` | host-MCP на Windows-хосте (расширенный runner) | нет; граница = политика команд | системные задачи на ПК оператора |
| `hybrid` | оба surface одновременно, агент видит оба набора тулов | смешанная | проект + «заодно почини сеть» |

Поле профиля: `agent_surface: auto | sandbox | host | hybrid`
(дефолт `auto`).

> **Статус: НЕ реализовано.** Лестница `agent_surface` осталась идеей —
> в коде её нет. Реализовано вместо неё: поле `host_access: off|diag|admin`
> (аддитивная поверхность поверх обычного стека, без переключения рантайма)
> и независимый `RUNTIME=host` в `.env` (degraded-режим моста без контейнера,
> см. home/README.md §15). Это разные механизмы: `host_access` — про машину
> оператора, `RUNTIME=host` — про то, где исполняется bash проекта.

### Правило `auto`

```
docker daemon доступен  -> sandbox (поведение как сегодня)
docker недоступен       -> host, если он разрешён профилем/настройкой;
                           иначе честный статус «docker отсутствует,
                           sandbox недоступен» без зависаний и crash-циклов
```

Ручной override всегда сильнее auto: оператор может зафиксировать `host`
даже при живом docker (типичный кейс отладки ПК) и наоборот.

## 3. Trust-тиры host-surface

Ключевое проектное решение: host-access — не один бинарный «полный shell»,
а лестница возможностей с разными контрактами подтверждения.

### Tier 1 — диагностика (read-only)

Предопределённые readonly-пробы и срезы состояния. Не произвольный shell,
а параметризованные тулы с валидацией аргументов (расширение сегодняшнего
runner-подхода):

- сеть: ping/tracert/DNS/прокси-состояние/adapter list/connections;
- диск и память: свободное место, топ потребителей RAM, размеры кэшей;
- процессы/службы/автозагрузка: списки, состояние, без управления;
- журналы: чтение event log по фильтрам, чтение файлов внутри allowlist-корней.

Контракт: включается одним переключателем host-mode, дополнительных
подтверждений не требует. Утечка через чтение файлов ограничивается
allowlist корней (по умолчанию — без доступа к `%USERPROFILE%` секретам,
browser-profile, ключам).

### Tier 2 — администрирование (mutating)

Параметризованные мутации, каждая — отдельный tool с typed-аргументами:

- пакеты: `winget install/uninstall/upgrade <id>` (id валидируется),
  choco аналогично;
- очистка: `%TEMP%` старше N дней, корзина, windows-update-кэш — с dry-run
  отчётом «что будет удалено» перед выполнением;
- службы: start/stop/restart конкретной службы по имени;
- сеть: flush DNS, reset адаптера, смена прокси-настройки.

Контракт: **per-action confirmation**. Запрос агента не исполняется сразу,
а становится pending-действием; оператор подтверждает в cockpit/Stitch UI
(для серии — «разрешить winget на эту сессию»). Каждое действие попадает
в audit с полным argv, результатом и откатной информацией, где возможно.

### Tier 3 — полный shell (опасный)

Произвольные команды на хосте. Контракт максимально жёсткий:

- выключен по умолчанию, включается отдельной осознанной настройкой
  (`host_shell_enabled: true` в профиле — не в UI одним кликом);
- сессионный grant с TTL (например 30 минут), продление только оператором;
- каждая команда в audit-журнале полностью (уже есть `rdm/runner/audit.py`);
- redline-политика не отключается никогда: deny-паттерны runner/policy.py
  (exec-векторы, download-and-execute, cmd-инъекции) применяются и к tier 3;
- никакого silent UAC: команды исполняются неэлеваированно; элевация — только
  через явный отдельный механизм с интерактивным UAC-окном у оператора
  (либо заранее подтверждённый elevated helper-сервис, см. открытые вопросы).

## 4. Архитектура исполнения

### 4.1 Что уже есть (фундамент)

- `rdm/runner/__main__.py` — host-MCP с argv-валидацией, type=path
  containment, background-pid ownership, audit;
- `rdm/runner/policy.py` — deny-паттерны exec-векторов, cmd-shim validation;
- exposure через auth-proxy (bearer) + ingress `/p/<port>/`, self-authed
  порты;
- procman уже управляет host-процессами (ui, watchdog, ingress-proxy);
- профильные поля `runner_commands`, `host_services`, `runner_port` —
  точка расширения уже заложена.

### 4.2 Что строим

```
                 ┌─────────────── Windows host ───────────────┐
                 │                                            │
  agent ──MCP──> │  auth-proxy (bearer, отдельный token)      │
   (через        │       │                                    │
    tunnel/      │       v                                    │
    ingress)     │  host-mcp (rdm.hostmcp)                    │
                 │   ├─ tier1 tools (diag, read-only)         │
                 │   ├─ tier2 tools (mutating)                │
                 │   │    └─ pending-approval queue ──> cockpit│
                 │   └─ tier3 shell (session grant, TTL)      │
                 │         └─ rdm.runner.policy (всегда)       │
                 │                                            │
                 │  audit.log (все тиры, redacted)            │
                 └────────────────────────────────────────────┘
```

- **host-mcp** — отдельный процесс от runner-mcp (runner остаётся
  project-scoped allowlist-командами; host-mcp — machine-scoped).
  Общий код policy/audit/childproc переиспользуется.
- **Отдельный bearer token** для host-surface, независимый от sandbox
  `MCP_BEARER_TOKEN`, с ротацией и revoke из cockpit. Компрометация
  sandbox-token не даёт host-доступа.
- **Отдельный порт** (профильное `host_mcp_port`, дефолт рядом с runner),
  в ingress заводится тем же `/p/<port>/` механизмом, но помечается в
  манифесте как host-surface, чтобы cockpit мог рисовать предупреждение.
- **Watchdog** покрывает host-mcp как и остальные сервисы; краш —
  рестарт без накопления zombie.

### 4.3 Независимость от docker

Host-surface не использует docker нигде: ни в рантайме, ни в прогоне
диагностики. При `agent_surface=host` compose-стек не поднимается вовсе
(ingress при этом — host-процесс cloudflared/binary или relay-fallback;
cloudflared имеет нативный Windows-бинарь, контейнер не обязателен).

Auto-детект docker: одна быстрая проверка daemon-pipe с таймаутом ≤ 2с,
кэшируется на время сессии стека; никаких docker-cli вызовов в горячих
путях команд (сегодняшние зависания probes — антипример, см. инцидент
2026-12-02).

### 4.4 Toggle UX

- Профиль: `agent_surface` + `host_shell_enabled` + allowlist-расширения.
- Cockpit/Stitch UI: переключатель surface с честными ярлыками
  «в контейнере (изолирован) / на этом ПК (без изоляции)» и красным
  подтверждением при переходе в host/hybrid.
- Текущий surface всегда виден в статус-баре агента (handoff block
  включает явную строку, где исполняется агент).
- Kill-switch: одна кнопка «отключить host-доступ» — останавливает
  host-mcp, рвёт token, снимает session grants.

## 5. Угроз-модель (кратко)

- Host-surface — полный контроль над ПК оператора в пределах тиров.
  Поэтому: никакого silent включения, отдельный token, audit всего,
  подтверждения мутаций, TTL на shell.
- Tunnel exposure: host-mcp доступен извне по туннелю — token единственная
  граница. Ротация/revoke обязательны, утечка = инцидент.
- Агент, работающий в host-mode, может читать секреты хоста — tier 1
  allowlist корней должен исключить browser-profiles, ключи, токены;
  file-read тулы валидируют containment как `type=path` в runner.
- Prompt-injection через содержимое хоста (файлы, вывод команд) — вне
  scope этого дизайна, но audit + redline deny-паттерны снижают blast radius.

## 6. Этапы реализации

1. **Этап 0 (уже сделано при инциденте)**: probes не зависают на мёртвом
   системном прокси — direct opener, урезанные таймауты.
2. **Этап 1 — фундамент**: `agent_surface` в профиле и валидации, auto-детект
   docker ≤ 2с, честные статусы без crash-циклов, cockpit отображает surface.
   При `host` — стек docker не поднимается, вместо него placeholder-status.
3. **Этап 2 — tier 1**: host-mcp процесс с диагностическими тулами,
   отдельный token/port, exposure через ingress, интеграция в watchdog
   и cockpit.
4. **Этап 3 — tier 2**: mutating-тулы с pending-approval очередью и
   подтверждением в cockpit; dry-run для деструктивных.
5. **Этап 4 — tier 3**: session-grant shell с TTL, полный аудит,
   kill-switch; сопровождается обновлением ARENA.md/AGENT_INSTRUCTIONS.
6. **Этап 5 — hybrid** и polish: одновременная работа обоих surfaces,
   namespace разделение тулов (`host.*` vs project).

## 7. Решения по открытым вопросам (2026-12-02, с владельцем)

1. **Подтверждения — без своей очереди.** Дублирующая pending-approval очередь
   в cockpit отменена: mutating-действия подтверждаются родным окном агента
   (opencode/Claude Code сами спрашивают «allow this tool?»). Защита владельца
   ПК — не подтверждения, а жёсткая форма тулов: каждый тул фиксированная
   операция с regex-валидированными аргументами, произвольного shell нет,
   deny-политика не отключается.
2. **Элевация — ничего не делать.** Процесс неэлеваирован; когда действие
   требует admin, у оператора появляется штатное окно UAC, и он жмёт сам.
   Elevated helper-service — осознанно отклонён как бесследный вектор.
3. **Endpoint — отдельный.** host-mcp живёт на своём порту (дефолт 8801,
   backend +1) со штатным HOST_TOKEN self-authed host-сервисов; revoke/
   ротация не затрагивают sandbox.
4. **Платформа — Windows-only в v1.** Масштабирование: тулы опираются на
   winget/sc/PowerShell — при портировании выносится OS-адаптер
   (`windows.py`/`linux.py`/`darwin.py` реализации одной операции);
   сетевые пробы почти общие, службы/журналы/пакеты платформенные.

## 8. Статус реализации (фактическое состояние)

Реализовано (host-mcp v1 + UX/docs/cockpit-волна):

- `home/rdm/hostmcp/__main__.py` — MCP-сервер, тиры diag/admin из HOSTMCP_TIER;
  diag: system_info, disk_usage, processes, services, net_summary, net_test,
  net_listeners, **file_read** (чтение файлов реализовано — корректируя
  исходный план «file-read в следующих этапах»); admin:
  package_search/install/remove (winget), clean_temp (dry-run по умолчанию),
  service_control (sc.exe);
- профиль: `host_access: off|diag|admin` (дефолт off), `host_mcp_port`
  (дефолт 8801), валидация R42–R45. Поле называется **`host_access`, а не
  `agent_surface`** — лестница agent_surface (sandbox/host/hybrid) из §2
  НЕ реализована и остаётся идеей;
- wiring: `ports.with_hostmcp_service` добавляет bearer host-service,
  порт self-authed и protected; cli `_with_runner` прокидывает HOSTMCP_TIER;
  frozen-режим — подкоманда `hostmcp` в `_embedded`;
- авторизация — **отдельный токен `HOSTMCP_TOKEN`** (bearer, независимый от
  umbrella `HOST_TOKEN` раннера/host-сервисов), ротируется вместе с
  остальными; enable-flow — команда плагина `host_access_enable` + поле
  профиля, disable/kill-switch — `host_access` обратно в `off` (plugin
  kill-switch `host_access_kill` гасит процесс сессионно);
- манифест (секция `host_access`, token=HOSTMCP_TOKEN) и handoff
  (AGENTS.md агента + chat_block строки `HOST_MCP_URL`/`HOSTMCP_TOKEN`)
  рекламируют tier, endpoint, список тулов и предупреждение об отсутствии
  изоляции; `connection_payload` несёт endpoint `host-access`;
- cockpit: плитка host-access в hero (tier-бейдж off/diag/admin, живая
  проба портов: auth-proxy + backend через `_probe_ports` статуса),
  секция host_access в structured-представлении манифеста, источник логов
  `hostmcp` в log river;
- трей: индикатор текущего тира в меню + kill-switch пункт «Выключить
  host-access» (вызывает `devbox.py host-access disable`);
- аудит каждого вызова (hash-chain, формат runner), redact секретов:
  путь **переезжает** из `%TEMP%\rdm-hostmcp\audit.log` в
  `%LOCALAPPDATA%\rdm-hostmcp\audit.log`; cockpit читает оба (LOCALAPPDATA
  приоритетно, TEMP — фолбэк для старых логов);
- агент-facing документация: ARENA.md §8, SKILL.md (host-access rules),
  arena/AGENT_INSTRUCTIONS.md §1.5 + таблица ошибок (UAC-таймаут, winget
  missing, bad gateway на /p/8801);
- тесты: `tests/unit/test_hostmcp.py` — tier split, инъекции валидации,
  wiring, манифест/handoff.

В работе (параллельная волна, не финализировано): CLI `devbox.py
host-access enable diag|admin / disable / status` как первичный путь
включения/kill-switch (сейчас enable — правка профиля + `use`); tier 3
shell — в реализации, статус не финализирован (см. решение 1: без shell
модель целостнее).

Не сделано / открыто: pending-approval очередь (отменена решением 1),
allowlist корней для file_read, OS-адаптеры (Windows-only), hybrid-режим
как явная лестница surface, auto-детект docker с честным статусом
«sandbox недоступен» из §2.

~~Бывшие открытые вопросы (закрыты выше)~~

### Исходные формулировки

1. Элевация: нужен ли вообще elevated-путь для tier 2 (winget часто требует
   admin)? Варианты: интерактивный UAC у оператора / предустановленный
   elevated helper-service с тем же approval-протоколом / отказ от elevated
   действий в v1.
2. Per-action confirmation транспорт: cockpit-only или дублирование в
   Stitch Manager approvals (там уже есть security-guard approval plane
   и категория host_execution)?
3. Должен ли host-mode быть доступен через тот же MCP-entrypoint, что и
   sandbox (один URL, multiplexing по токену), или строго отдельный
   endpoint — вопрос ergonomics против чёткости границы.
4. Linux/mac поддержка host-mode: дизайн tier-1 тулов изначально
   Windows-специфичен; абстракция ОС либо явное «Windows-only в v1».
