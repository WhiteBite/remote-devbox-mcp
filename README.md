# remote-devbox-mcp — твой комп как удалённый devbox для арена-агента

Агент (например, arena.ai в агентском режиме) не имеет своего железа для
сборок. Этот репозиторий соединяет его с **твоим** компом: у тебя крутится
контейнер с инструментами (без LLM), агент подключается к нему через исходящий
Cloudflare-туннель и правит код, собирает и тестирует у тебя.

Никаких сторонних агентов: на твоём компе — только исполнитель, на стороне
агента — только тонкий клиент, который его дёргает. В проверяемых числах:
мост отдаёт 16 тулов OpenCode (10 native + 6 control), клиент агента —
один файл на чистой стандартной библиотеке Python без единой зависимости,
а вход на машину — один исходящий туннель без проброса портов на роутере.

```mermaid
flowchart LR
  A["arena.ai — чужая песочница<br/>агент (LLM)<br/>нет JDK · нет файлов проекта"]
  C["твой комп — Windows + Docker<br/>toolbox: JDK 21 · Gradle<br/>твой проект · без LLM"]
  A <== "read / edit / bash — исходящий Cloudflare-туннель<br/>диффы и результаты тестов обратно" ==> C
```

Агент остаётся в облаке, а его работа уезжает на твой комп: файлы проекта,
компиляция и тесты — у тебя. Ниже — тот же прогон тестов: без моста песочница
не соберёт проект, с мостом сборка идёт на твоём компе.

![remote-devbox-mcp demo](assets/remote-devbox-mcp.png)

```bash
git clone https://github.com/WhiteBite/remote-devbox-mcp
cd remote-devbox-mcp && python -m pip install -r requirements.txt
cd home && copy .env.example .env   # заполнить PROJECT_DIR и токены
python devbox.py start <имя>        # профиль + стек + ingress + блок для агента
```

`copy` — это Windows; на macOS/Linux — `cp .env.example .env`. Профиль — копия
`projects/_template.json` в `~/.devbox/projects/<имя>.json`. Агенту пересылаешь
блок с `INGRESS` + токенами, который печатает `start`, — дальше он подключается
сам по инструкции из `ARENA.md`. Полный цикл — «Быстрый старт» ниже.

## Интерфейсы / Interfaces

| Интерфейс | Для кого | Точка входа | Что видно |
|-----------|----------|-------------|-----------|
| CLI | хост-оператор | `devbox.py` / `devbox.cmd` / готовый exe из Releases | команды: профиль, стек, ingress, doctor, cockpit |
| Tray + cockpit | человек без менеджера | `tray.cmd` → «Открыть cockpit» | автономное лицо devbox: живой поток логов (SSE), редактор профиля JSON, палитра команд (Ctrl+K), маскировка секретов |
| Вкладка Stitch hub | пользователь Stitch Manager | AI Hub → Devbox (`plugin.json`) | сегодня: зеркало наблюдения + кнопки lifecycle; control-плоскость в разработке |
| Arena-клиент | внешний агент | `arena/mcp` / stdio-адаптер | тулы моста: read/edit/bash и т.д. через туннель |
| MCP-шлюз (gateway) | внешний агент, по решению хозяина | `<INGRESS>/p/8794/mcp`, токен `GATEWAY_TOKEN` | локальные MCP-серверы хозяина, неймспейс `<server>__<tool>`, allowlist-политика профиля |
| Host-access (machine-mcp) | внешний агент, opt-in хозяина | `<INGRESS>/p/8801/mcp`, токен `HOSTMCP_TOKEN` | диагностика и администрирование самого ПК оператора (`host_*` тулы), тиры `diag`/`admin`, выключено по умолчанию |

Gateway — четвёртая поверхность доступа после CLI, cockpit'а и вкладки hub:
хозяин сам решает, какие из его локальных MCP-серверов (из opencode-конфигов)
подключать удалённому агенту, и публикует их через отдельный streamable-HTTP
шлюз с собственным токеном. Состав, режимы (`readonly`/`full`) и allowlist'ы
задаются только в профиле хозяина (`exposed_mcps`), видны в манифесте
`/p/9000/manifest.json`; серверы `stitch-manager`/`lgm`/`ssh`/`playwright` и
мета-тулы не экспортируются никогда. Детали — раздел «MCP хозяина (gateway)»
в `ARENA.md`.

Host-access — пятая, опциональная поверхность (по умолчанию `off`): отдельный
MCP на машине оператора с тулами `host_*` — диагностика сети/диска/процессов/
служб (тир `diag`) и мутации вроде winget, очистки `%TEMP%` и управления службами
(тир `admin`). По умолчанию произвольного shell нет: каждый тул — фиксированная
операция с валидированными аргументами. Tier-3 shell (`host_shell_*`) — только
явный persistent opt-in оператора (`host_shell_enabled=true` в профиле при
`host_access=admin`), живёт внутри TTL-гранта с полным аудитом argv и отзывается
kill-switch'ем. Отдельный токен `HOSTMCP_TOKEN`,
hash-chain аудит в `%LOCALAPPDATA%\rdm-hostmcp\audit.log`, при элевации
admin-тир degrade'ится в diag. Включение: `python home/devbox.py host-access
enable diag` (или `admin` на время задачи), выключение — `host-access disable`
(kill-switch есть и в трее). Подробности — `home/README.md` §10.5.

## Быстрый старт / Quickstart

```bash
git clone https://github.com/WhiteBite/remote-devbox-mcp
cd remote-devbox-mcp
python -m pip install -r requirements.txt   # host-зависимости: psutil, mcp
cd home
copy .env.example .env           # заполнить PROJECT_DIR и токены
python devbox.py start <имя>     # профиль + стек + ingress + блок для агента
```

Либо одной строкой через PyPI (bootstrapper разворачивает checkout в
`~/.devbox/dist/` и проксирует все команды в `devbox.py`):

```bash
pip install remote-devbox-mcp
remote-devbox start <имя>        # первый запуск сам склонирует и поставит зависимости
```

Через UI (без консоли): `tray.cmd` → «Открыть cockpit» — cockpit поднимется сам
и напечатает одноразовый URL с bootstrap-токеном; браузер откроется автоматически.

Профиль ищется в `$RDM_PROJECTS_DIR` → `~/.devbox/projects/` → `projects/`
репо: скопируй `projects/_template.json` в `~/.devbox/projects/<имя>.json`,
заполни и подставь `<имя>` выше.

Публичный вход: `docker compose logs cloudflared-ingress | Select-String trycloudflare`.
Дальше агенту отдаётся `INGRESS` + токены — полный цикл в `ARENA.md`.
Docker нужен только контейнерному рантайму toolbox; host-access — host-процессы
и работает без Docker Desktop (альтернативные рантаймы — `RUNTIME` в `.env`).
Проверка окружения (pytest/ruff) — в разделе «Разработка».

## Примеры / Examples

Агент работает на твоём компе через тулы моста; эти сниппеты — его повседневность.

**Тесты проекта идут на твоём железе, не в песочнице агента:**

```bash
# агент → bash-тул моста; JDK/Gradle живут в /opt/tools контейнера
./gradlew test --tests 'com.example.SomeTest'
```

**Память между разговорами — журнал в самом проекте.** Разговоры агента не
помнят друг друга, поэтому в toolbox вшит zero-dep CLI `devbox-session`:
чекпоинты лежат в `<проект>/.devbox/sessions/` (index.jsonl + markdown),
git-состояние захватывается автоматически, журнал можно коммитить вместе
с репо — контекст переживает смену диалога, модели и самого агента:

```bash
devbox-session bootstrap     # первое действие сессии: последние чекпоинты,
                             # коммиты и dirty-файлы с прошлого рубежа
devbox-session checkpoint --summary "починили сборку" \
  --done "обновил gradle wrapper;тесты зелёные" --next "прогнать e2e"
```

**Превью живого dev-сервера агенту** — второй туннель на порт из allowlist
профиля, без правок профиля для портов внутри `port_ranges`:

```bash
flutter run -d web-server --web-hostname 0.0.0.0 --web-port 8788
# агент открывает <INGRESS>/p/8788/ — ingress сам переписывает base href
```

**Оператор переключает проект одной командой** — URL туннеля при этом не меняется:

```powershell
python home/devbox.py use mi-shop    # профиль + стек + ingress перечитаны
python home/devbox.py doctor         # дрейф «профиль ↔ реальность», порты, секреты
```

**Реестр эндпоинтов машинно** — агент не угадывает порты, а читает манифест:

```bash
curl <INGRESS>/p/9000/manifest.json -H "Authorization: Bearer <INGRESS_TOKEN>"
```

## Cockpit — лицо devbox для человека

`devbox cockpit` (`python devbox.py cockpit`, из кода — `devbox.py`) поднимает
локальный cockpit — автономный UI, через который хост-оператор видит и ведёт
devbox без консоли. Это полноценное лицо продукта для тех, кто не использует
Stitch Manager: вход из трея («Открыть cockpit») или по одноразовому URL с
bootstrap-токеном, который команда печатает и открывает в браузере.

Что внутри:
- **Живая река логов** — SSE-поток (`/api/events`) с группировкой по источникам
  (host / ingress / watchdog / runner), фильтр по подстроке, индикатор живости;
- **Редактор профиля JSON** — загрузка/сохранение профилей проектов прямо в UI;
- **Палитра команд** — Ctrl+K: переходы к секциям и команды управления;
- **Наблюдение за агентом** — тулы, джобы, разрешения, diff последних правок;
- **Маскировка секретов** — всё, что попадает в логи и события, проходит через
  `rdm/redact.py`.

Сервер слушает только `127.0.0.1` и **никогда не роутится через ingress**:
cockpit-порт защищён профилем (R35) и doctor'ом, `allow <cockpit-порт>`
отказывает. `ui` — внутренняя скрытая подкоманда (spawn от procman),
открывать её руками не нужно.

## Как плагин Stitch

Корень репозитория — это ещё и пакет сервис-плагина [Stitch Manager](https://github.com/StitchWB/Stitch-Manager)
(`plugin.json`, `stitch.plugin/v2`). Сегодня вкладка **Devbox** в AI Hub — это
декларативная страница: зеркало наблюдения (статусы стека, профили, джобы,
разрешения, события агентских вызовов, логи) плюс кнопки lifecycle (поднять/
остановить стек, сменить профиль, doctor, ingress up/down, ротация токенов).
Control-плоскость с parity по cockpit (живая лента, редактор профиля, очередь
действий) готовится. Обёртка `stitch_devbox/` импортирует `rdm` in-process и
переиспользует сборщики данных cockpit; состояние и секреты остаются в
`.env`/профилях devbox. Cockpit при этом остаётся автономным лицом для
пользователей без менеджера. Установка: карточка в community-каталоге Stitch
(git-source) или `python -m stitch_plugin_tools dev-install <repo> --link`
для разработки.

## Что внутри

```
┌─ home/  → ставится на ТВОЙ комп (Windows + Docker Desktop)
│   docker-compose.yml             toolbox + встроенный VPN (VLESS) + туннели cloudflared
│   docker/toolbox.Dockerfile      образ: мост к 10 нативным тулам OpenCode (стеково-нейтральный)
│   docker/toolchain.sh            идемпотентная установка TOOLCHAIN в /opt/tools (volume)
│   docker/toolchains/            java21.sh, flutter.sh — опциональные тулчейны
│   docker/devbox-session.mjs      журнал сессий агента в .devbox/sessions/ (zero-dep, вшит в образ)
│   docker/vpn.Dockerfile          sing-box TUN-сайдкар: туннели едут через VLESS,
│   docker/vpn-entrypoint.sh       подписка → конфиг sing-box, пробинг и ротация серверов
│   docker/gitleaks.toml           конфиг фонового скана секретов проекта
│   .env.example                   → скопировать в .env, заполнить PROJECT_DIR и токен
│   devbox.py / devbox.cmd / devbox.ps1   ядро (Python): профили, host-сервисы, ingress, doctor
│   tray.py                        трей-пульт (requirements-tray.txt), запуск через tray.cmd
│   rdm/                           core-пакет: cli, profiles, render, envfile, ports, procman,
│                                  hostos, docker, netprobe, freeze, tokens, tunnels, doctor,
│                                  watchdog, proxy/ (ingress), runner/ (host-MCP),
│                                  ui/ (cockpit-сервер: loopback HTTP + SSE),
│                                  events/ (metadata-only JSONL событий агентских вызовов),
│                                  redact.py (маскировка секретов в аудит-логе и событиях)
│   ui-static/                     статика cockpit (index.html, app.js, style.css)
│   host/runner-mcp.py             шим к rdm.runner (host-MCP команд проекта)
│   README.md                      подробный ранбук по установке и эксплуатации
│   SECURITY.md                    что запрещено монтировать, про изоляцию честно
│
├─ projects/ → шаблон и санитизированные примеры профилей, JSON
│   _template.json
│   личные профили — вне репо: ~/.devbox/projects/ или $RDM_PROJECTS_DIR
│
├─ arena/ → сторона агента (скачивает сам, ничего ставить не нужно)
│   mcp_client.py             MCP-клиент на чистом Python (stdlib, 3.10+)
│   mcp                       обёртка: ./mcp run --auto edit '{...}'
│   mcp.conf.example          → ~/.remote-devbox-mcp.conf (URL + токен)
│   mcp-stdio-adapter.py      мост как обычный MCP-сервер по stdio (--trust / --readonly)
│   mcp-config.example.json   готовый MCP-конфиг для OpenCode/Claude-класса
│   opencode-plugin/          опциональный OpenCode-плагин (пример)
│   AGENT_INSTRUCTIONS.md     правила, по которым агент работает с твоим компом
│   TOOLS.md                  канонический список тулов моста (10 native + 6 control)
│   SANDBOX_FACTS.md          замеренные факты о песочнице агента
│
├─ skills/remote-devbox/SKILL.md   агент-скилл (arena.ai и подобные MCP-клиенты)
├─ scripts/                   build_exe.py + entrypoints frozen-сборки
├─ .github/workflows/         tests, build (exe по тегу v*), rdk-audit
├─ docs/, llms.txt            AEO/LLM-артефакты, генерируются из .discoverability/
├─ start.cmd / tray.cmd       лончеры из корня репо (делегируют в home/)
└─ ARENA.md                   полная инструкция для стороннего агента
```

## Разделение труда

- **Devbox (твой комп):** код проекта, компиляция, тесты, LSP, запуск
  приложения. Тулчейны (JDK 21, Flutter нужного тега) ставятся в `/opt/tools`
  по спеку `TOOLCHAIN` профиля проекта и кэшируются между проектами; прочее
  агент доустанавливает сам.
- **Песочница агента:** вспомогательные тулы — playwright + chromium,
  codegraph, конвертеры — агент ставит у себя через bash и дёргает локально,
  в devbox-образ они не попадают (`arena/SANDBOX_FACTS.md`).

## Установка без Python (готовый exe)

Сборки — в [Releases](https://github.com/WhiteBite/remote-devbox-mcp/releases):
`devbox-windows-x64.zip` / `devbox-linux-x64.zip`. Распакуй, `home\.env.example`
скопируй в `home\.env` и заполни — дальше как в quickstart, только вместо
`python devbox.py` — `home\devbox.exe` (в Windows есть и `devbox-tray.exe` —
трей-пульт без консоли). Артефакт повторяет layout репозитория (`home/` +
`projects/`), поэтому compose-проект и volumes общие с исходниковым запуском.
Локальная сборка: `python scripts/build_exe.py` (pyinstaller — в
requirements-dev.txt); CI собирает то же самое по тегу `v*`. Из исходников те же
действия доступны из корня репо: `start.cmd` (то же, что `home\devbox.cmd start`)
и `tray.cmd`.

## Порядок действий

1. **Ты:** клонируй репозиторий, перейди в `home/`, сделай `.env` из
   `.env.example` (токены) и выполни `.\devbox.cmd use <имя>` +
   `docker compose up -d` (профиль: `$RDM_PROJECTS_DIR` → `~/.devbox/projects/`
   → `..\projects\`).
2. **Ты:** возьми публичный URL входа —
   `docker compose logs cloudflared-ingress | Select-String trycloudflare`.
3. **Ты:** пришли агенту INGRESS-URL и токены и ссылку на репозиторий.
4. **Агент:** скачает папку `arena/`, запишет конфиги (`/p/8787/mcp` для кода,
   `/p/<порт>/mcp` для host-MCP), выполнит `./mcp check` и покажет ответ твоего
   контейнера. Дальше правит код уже у тебя.

## Агенту

Точка входа — [ARENA.md](ARENA.md): полная инструкция по подключению и работе
(bootstrap, правила, рабочий цикл, шаблон сообщения-передачи для пользователя).
Задачу агент получает в чате.
Готовый агент-скилл: [skills/remote-devbox/SKILL.md](skills/remote-devbox/SKILL.md).

Читай `arena/AGENT_INSTRUCTIONS.md` — там протокол джобов и разрешений, имена
тулов, коды возврата и обязательства (диагностика после правки, git-дисциплина,
секреты не читать). Быстрый старт:

```bash
git clone --depth 1 https://github.com/WhiteBite/remote-devbox-mcp
cd remote-devbox-mcp
cp arena/mcp.conf.example ~/.remote-devbox-mcp.conf   # вписать URL и токен
cd arena && chmod +x mcp && ./mcp check
```

Клиентам OpenCode/Claude-класса — готовый конфиг
[arena/mcp-config.example.json](arena/mcp-config.example.json): runner и
supervisor как `remote`-серверы (`Authorization: Bearer {env:MCP_PUBLIC_TOKEN}`),
мост — через stdio-адаптер `arena/mcp-stdio-adapter.py` с `--trust`
(одобряет мутации; `--readonly` — отказывает). Соответствие имён токенов:
`MCP_TOKEN` конфига арены = `MCP_BEARER_TOKEN` из `home/.env` (мост),
`HOST_TOKEN` = `MCP_PUBLIC_TOKEN` (runner и host-сервисы со своей авторизацией),
`INGRESS_TOKEN` закрывает весь HTTP `/p/<порт>`, включая `/p/9000/manifest.json`.
Stdio-only клиенты (Codex-класс):
`npx mcp-remote <url> --header "Authorization: Bearer <token>"`.

Локальный OpenCode: скилл — в `~/.config/opencode/skills/remote-devbox/` (или
`.opencode/skills/` проекта), опциональный плагин
[arena/opencode-plugin/](arena/opencode-plugin/README.md) — env-инъекция и
регистрация моста через SDK (`client.mcp.add`). `.well-known/opencode` — канал
анонса дефолтных MCP-серверов; bearer-токен в нём размещать нельзя: файл
публичный.

## Безопасность

Токен даёт доступ к папке проекта через туннель — фактически удалённый shell
внутри контейнера. Подробности и что нельзя монтировать — `home/SECURITY.md`.
Не публикуй URL, а по завершении работы поменяй `MCP_BEARER_TOKEN` в `.env`
и выполни `docker compose up -d`. Остановить всё одной командой:
`docker compose down`.

## Разработка / Development

```bash
python -m pip install -r requirements-dev.txt   # host deps + pytest, ruff, pyinstaller
python -m pytest                                 # tests/unit, tests/integration, tests/e2e
python -m ruff check home arena tests            # линт (конфиг в pyproject.toml)
python scripts/build_exe.py                      # локальная frozen-сборка в dist/
```

`tests/unit/test_docs_sync.py` сверяет exit-коды в `ARENA.md` с константами
`arena/mcp_client.py` — правка одной стороны без другой валит тест.

## Статус / Status

Активная разработка. Host-часть покрыта pytest-сьютом (unit/integration/e2e), CI гоняет
`python -m pytest` и rdk-audit (discoverability 96/100). Профили проектов —
`projects/*.json` (в репо — шаблон и примеры, личные — в `~/.devbox/projects`
или `$RDM_PROJECTS_DIR`); ядро — `home/rdm/`.

## Лицензия

MIT — см. [LICENSE](LICENSE). JSON-LD-описание репозитория — [docs/jsonld.jsonld](docs/jsonld.jsonld).

## Для кого это / Who is it for

Для разработчика с Windows-машиной и Docker Desktop, который хочет, чтобы
внешний кодинг-агент (arena.ai, Claude, Codex и другие MCP-клиенты) собирал,
тестировал и правил код **на его собственном железе**, а не в одноразовой
облачной песочнице без доступа к реальному проекту. Класс клиента имеет
значение: чтение работает у всех, мутации — через arena-клиент (`--auto`),
stdio-адаптер (`--trust`) или режим профиля `full`; матрица возможностей —
`ARENA.md`.

## Сценарии / Use cases

- Агент билдит и гоняет тесты большого проекта (Java/Gradle, Flutter/web) на
  твоём компе: у него CPU, RAM и кэш сборки, которых нет ни у какой песочницы.
- Работа с приватным кодом, который нельзя выгружать в облако: код не
  покидает твою машину, наружу идут только запросы инструментов через туннель.
- Preview запущенного приложения для визуальной проверки агентом: второй
  туннель отдаёт dev-сервер (`docker compose --profile preview up -d`).
- Host-MCP для Windows-native стеков: команды профиля (`$RunnerCommands`)
  выполняются на хосте без shell, аргументы валидируются, каждый вызов —
  в аудит-логе.
- Host-access: агент диагностирует и администрирует сам ПК оператора
  («подебажь интернет», «поставь программу», «почисти диск») — opt-in тиры
  `diag`/`admin`, без shell, с аудитом и kill-switch.
- Смена проекта одной командой (`.\devbox.cmd use <имя>`): профиль задаёт
  папку, тулчейны, права; туннель и URL при этом не меняются.
- Read-only аудит и оценки: режим `readonly` запрещает мутации, агент только
  читает и запускает диагностику.

## Почему так, а не иначе / Why choose this

- Никакой сторонней исполнительной стороны: на твоём компе только контейнер-
  исполнитель, на стороне агента — тонкий Python-клиент из `arena/` (stdlib,
  ставить ничего не нужно).
- Outbound-only: входящие порты на роутере не открываются; если DPI провайдера
  рвёт Cloudflare-туннель, встроенный VLESS-сайдкар (sing-box) это обходит.
- Профили проектов вместо ручных конфигов: `TOOLCHAIN`, `$Mode`
  (`readonly | standard | full`), `$AllowedPorts`, `$DenyMounts` — fail-closed
  механика, а не обещания (см. `home/SECURITY.md`).
- Тулчейны кэшируются между проектами в volume `/opt/tools`: первая установка
  платная, пересборки образа не нужно.

## Примеры

Поднять devbox под свой проект (из папки `home\`, PowerShell):

```powershell
copy .env.example .env      # заполнить PROJECT_DIR и токены
.\devbox.cmd use <имя>     # профиль: ~/.devbox/projects/<имя>.json (или projects/ репо)
docker compose up -d
docker compose logs cloudflared-ingress | Select-String trycloudflare
```

Проверить доступность и поработать с кодом (сторона агента, bash):

```bash
cp arena/mcp.conf.example ~/.remote-devbox-mcp.conf   # вписать MCP_URL и MCP_TOKEN
cd arena && ./mcp check
./mcp run read '{"filePath":"src/Main.java","offset":1,"limit":80}'
./mcp run --auto bash '{"command":"./gradlew test"}'
```
