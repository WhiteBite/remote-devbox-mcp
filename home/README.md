# Часть «дом» — установка на твой компьютер

## 0. Ежедневный запуск (ранбук)

Все команды из папки `home\`. Проект = профиль `<имя>.json`; ищется в
`$RDM_PROJECTS_DIR` → `~/.devbox/projects/` → `..\projects\` (шаблон и примеры
в репо, личные профили держи вне репо).

```powershell
cd D:\Sources\WhiteBite\remote-devbox-mcp\home

# применяет профиль, поднимает стек и ingress, печатает готовый блок агенту:
.\devbox.cmd start <имя>
# пошагово вместо одной команды: .\devbox.cmd use <имя> -> docker compose up -d -> .\devbox.py ingress start
docker compose ps          # ждём: toolbox healthy, vpn healthy.
                           # Первый старт профиля = установка тулчейнов в
                           # /opt/tools (несколько минут), дальше — кэш
.\devbox.py ingress start  # один раз за сессию машины
docker compose logs cloudflared-ingress | Select-String trycloudflare  # -> INGRESS
# MCP_URL    = <INGRESS>/p/8787/mcp   токен MCP_BEARER_TOKEN
# supervisor = <INGRESS>/p/8792/mcp   токен MCP_PUBLIC_TOKEN
# всё прочее на хосте: <INGRESS>/p/<порт>/<путь> (см. §11)

# опционально, только для flutter-web с абсолютными ассетами:
docker compose --profile preview up -d
#   URL: docker compose logs cloudflared-preview | Select-String trycloudflare
```

Тулчейны: спек в профиле (`TOOLCHAIN="java21 flutter:3.44.9"`) entrypoint
идемпотентно ставит в `/opt/tools` (volume rdm-tools): первая установка платная,
повторные старты и смены проекта бесплатны, пересборки образа не нужно.
Git-идентичность агента в контейнере: `GIT_NAME`/`GIT_EMAIL` из профиля.
Постоянный скретч агента между сессиями: `/agent` (volume rdm-agent).

Закрыть доступ наружу: `docker compose stop cloudflared-ingress
cloudflared-preview` (или `down` — весь стек). Host-сервисы профиля:
`.\devbox.cmd stop-host`; ingress: `.\devbox.py ingress stop`.

Смена проекта: `.\devbox.cmd use <имя>` (туннели выживают, URL не меняется).

Нужны только Docker Desktop и доступ в интернет. Входящие порты на роутере не
требуются: туннель соединяется наружу сам.

Docker нужен только контейнерному рантайму toolbox (код проекта в песочнице).
Host-access (§10.5) работает и без Docker Desktop: это host-процессы, а не
контейнеры — диагностика и администрирование ПК доступны на машине, где
docker отсутствует или остановлен (альтернативные рантаймы — `RUNTIME` в `.env`).

## 1. Клонировать репозиторий

```powershell
git clone <URL-репозитория> C:\Users\<ты>\remote-devbox-mcp
cd C:\Users\<ты>\remote-devbox-mcp\home
```

Все команды ниже выполняются из папки `home\`. Её структура:

```
home\
├── devbox.py / devbox.cmd / devbox.ps1   ядро и шимы
├── rdm\                                 core-пакет (Python)
├── docker-compose.yml
├── .env.example
├── SECURITY.md
└── docker\
    └── toolbox.Dockerfile
```

## 2. Сделать .env

```powershell
copy .env.example .env
notepad .env
```

Заполнить:

```
PROJECT_DIR=C:/Users/<ты>/dev/backend     # папка проекта, прямые слеши
MCP_BEARER_TOKEN=<64 hex>
```

Если провайдер рвёт Cloudflare-туннели (DPI) — дополнительно впиши
`VLESS_SUB_URL` (ссылка на VLESS-подписку): туннели пойдут через встроенный
VPN-сайдкар (сервис `vpn`, sing-box в TUN-режиме). Пусто = прямой режим.

Токен сгенерировать так:

```powershell
-join ((1..64) | % { '{0:x}' -f (Get-Random -Max 16) })
```

Тулчейны задаёт профиль проекта (`TOOLCHAIN="java21 flutter:3.44.9"`):
entrypoint идемпотентно ставит их в `/opt/tools` (volume rdm-tools) — первая
установка платная, дальше кэш, пересборки образа не нужно. Всё, чего в спеке
нет, агент доустанавливает сам в `/opt/tools` через bash.

## 3. Собрать и поднять

```powershell
docker compose build
docker compose up -d
docker compose ps
```

Первый старт профиля ставит тулчейны в `/opt/tools` (java ~1 мин, flutter
~3–5 мин с прогревом Dart SDK) — контейнер становится healthy после установки.
Базовый образ — `node:22-bookworm-slim`; если установка падает на внешних
источниках (Adoptium API, github) — проверь их доступность.

## 4. Проверить

```powershell
# сервис жив? (порт наружу не публикуется, смотрим изнутри контейнера)
docker compose exec toolbox curl -fsS http://127.0.0.1:8787/healthz

# публичный URL входа
docker compose logs cloudflared-ingress | Select-String trycloudflare
```

`<INGRESS>/p/8787/mcp` + токен из `.env` — это всё, что нужно агенту для кода;
остальные эндпоинты — тем же ingress (см. §11).

## 5. Сменить проект

Одна команда:

```powershell
.\devbox.cmd use <имя>     # профиль: $RDM_PROJECTS_DIR -> ~/.devbox/projects -> ..\projects
```

`use` печатает каталог, из которого взят профиль (строка `профиль <имя> ← <каталог>`),
и валидирует его R1–R45 fail-fast. Добавить свой профиль: скопируй
`..\projects\_template.json` в `~/.devbox/projects/<имя>.json` и заполни; свой
каталог профилей — через `RDM_PROJECTS_DIR` в окружении.

Профиль задаёт PROJECT_DIR, TOOLCHAIN, GIT_*, PREVIEW_ORIGIN, UI-порт приложения
(`ui_port`) и host-сервисы; блок `start` печатает готовый `UI=<INGRESS>/p/<порт>/`.
Туннели выживают, URL не меняется; тулчейны берутся из кэша `/opt/tools`,
 недостающие ставятся один раз. Языковой сервер выбирается по расширению
(`jdtls` для `.java`, `dart` для `.dart`) — при наличии тулчейна в спеке.

## 6. Остановить

```powershell
docker compose down          # туннель закроется, доступ извне пропадёт
```

## 7. Preview для агента (виджетбук, запущенное приложение)
Агент проверяет UI своим playwright из своей песочницы: приложение
поднимается на devbox и отдаётся наружу вторым URL туннеля.

Быстрый вариант (без домена, второй trycloudflare-туннель):

```powershell
# 1. Приложение на devbox (агент поднимет его сам через мост, либо ты руками):
docker compose exec toolbox flutter run -d web-server --web-hostname 0.0.0.0 --web-port 8788

# 2. Второй туннель на порт 8788 (по умолчанию выключен):
docker compose --profile preview up -d
docker compose logs cloudflared-preview | Select-String trycloudflare
```

Полученный `https://yyyyy.trycloudflare.com` пришли агенту. Токена на нём
нет — кто знает URL, тот видит приложение; после проверки выключи:
`docker compose stop cloudflared-preview`.

Постоянный вариант (свой домен на Cloudflare): именованный туннель
(`TUNNEL_TOKEN` + `PUBLIC_URL` в `.env`, см. §13) — один hostname на ingress,
preview идёт тем же путём `/p/<порт>/`.

## 8. Оценка скриншотов агентом (профиль shots)

Агент может визуально оценивать скриншоты/статику проекта, не монтируя ничего
лишнего: любой статический сервер на хосте сразу виден через ingress:

```powershell
python -m http.server 8791 --bind 127.0.0.1 --directory <папка со скриншотами>
# агент: <INGRESS>/p/8791/<путь> + Authorization: Bearer <INGRESS_TOKEN>
```

Контейнеры и туннели под это не поднимаются вовсе (см. §11). URL защищён
токеном; предрелизный UI не публиковать дальше сессии оценки.

## 9. Выдача агенту доступа к проекту

**Смена проекта** — `.\devbox.cmd use <имя>` (профиль из `$RDM_PROJECTS_DIR` /
`~/.devbox/projects/` / `..\projects\`).
`opencode.json` проекта автоматически экранируется shadow-монтом (воркер не
поднимает MCP-серверы проекта), тулчейны — спек `TOOLCHAIN` профиля в
`/opt/tools` (volume, кэш между проектами).

**Уровень доступа** задаётся правилами разрешений OpenCode в `.env`
(`OPENCODE_MCP_PERMISSIONS`). По умолчанию мутации требуют разрешения на каждый
джоб; `--auto` у клиента агента — твоё явное доверие агенту внутри workspace.
Read-only сессия (оценки, аудит):

```
OPENCODE_MCP_PERMISSIONS={"edit":"deny","write":"deny","apply_patch":"deny","bash":"deny","webfetch":"deny"}
```

**Страховка**: токен ротируется правкой `.env` + `up -d`; после сессии доступ
наружу закрывается `docker compose stop cloudflared-ingress` (или `down`);
правки агента откатываются git'ом проекта (держи агента в ветке/worktree).
Это сетевой аналог правил `permission` локального OpenCode: граница
workspace + ask/allow на тулы.

## 10. Локальные MCP и host-команды наружу

Два механизма, оба через ingress без отдельных туннелей:

- **Bearer-сервисы профиля** (`$HostServices`, напр. project-supervisor):
  сервис слушает Port+1 без авторизации, auth-proxy на Port проверяет
  `MCP_PUBLIC_TOKEN`; агент ходит `/p/<Port>/mcp` со своим токеном.
- **runner-mcp** (`$RunnerCommands`): универсальный host-MCP для команд
  проекта (Windows-native стеки). Команды = argv-массивы без
  shell, аргументы агента по схеме (path валидируется), background-процессы
  с pid-файлом, каждый вызов в аудит-логе `%TEMP%\rdm-runner\audit.log`.
  Агент: `MCP_CONF=~/.mcp-runner.conf ./mcp call run_<имя> ...`.

Ingress rout'ит только порты из `$AllowedPorts` профиля + SELF_AUTHED
(bridge, bearer-сервисы, runner-auth-proxy); всё остальное — 403 даже с
верным токеном (fail-closed).

Третий механизм — **шлюз MCP хозяина** (gateway): если в профиле задан
блок `exposed_mcps`, devbox поднимает отдельный streamable-HTTP сервер
`devbox-gateway` на порту `GatewayPort` (по умолчанию 8794; сам сервер
слушает 8795 за своим auth-proxy, оба порта защищены от ingress-обхода).
Эндпоинт `/p/<gw>/mcp`, авторизация — четвёртый токен `GATEWAY_TOKEN`
(`issue-tokens` ротирует его вместе с остальными). Хозяин публикует агенту
свои локальные MCP-серверы из opencode-конфигов: имена тулов неймспейсятся
`<server>__<tool>`, режимы `readonly`/`full`, allowlist на сервер;
`stitch-manager`/`lgm`/`ssh`/`playwright` и мета-тулы закрыты жёстко.
Состав политики виден агенту в манифесте (`exposed_mcps`). Подробности:
раздел «MCP хозяина (gateway)» в `ARENA.md`.

## 10.5 Host-access: диагностика и администрирование ПК

Отдельная поверхность для задач вида «подебажь интернет», «поставь программу»,
«почисти диск» — там, где агенту нужен не контейнер проекта, а **сам твой ПК**.
Это осознанно неизолированный доступ: тулы `host_*` работают с реальной
машиной (сеть, диск, процессы, службы, пакеты winget, очистка `%TEMP%`).

Терминология — четыре разные вещи, которые легко перепутать:

| Термин | Что это | Изоляция |
|---|---|---|
| bridge/toolbox | проект в контейнере `/workspace` (read/edit/bash) — дефолтная работа агента | контейнер |
| runner | host-команды, объявленные профилем проекта (`run_<имя>`, сборки/тесты Windows-native стеков) | argv-allowlist профиля |
| host-access (machine-mcp) | диагностика/администрирование самого ПК (`host_*` тулы, порт 8801) | нет — только форма тулов и тир |
| `RUNTIME=host` | bash **проекта** без контейнера (degraded-рантайм, см. §15) — не поверхность и не feature | нет, опасен |

Тиры (`host_access` в профиле, дефолт `off`):

- `off` — поверхность не поднимается вовсе;
- `diag` — read-only диагностика: system_info, disk_usage, processes,
  services, net_summary/net_test/net_listeners, file_read. Рекомендуемый
  рабочий режим, если host-access нужен постоянно;
- `admin` — diag + мутации: package_search/install/remove (winget),
  clean_temp (dry-run по умолчанию), service_control (sc.exe). Включай
  **на время конкретной админ-задачи** и возвращайся к `diag`/`off` после
  неё — постоянный admin без необходимости расширяет blast radius зря.

Tier-3 shell — отдельный persistent opt-in: `host_shell_enabled=true` в
профиле (действует только при `host_access=admin`) добавляет тулы
`host_shell_open/exec/close` — произвольное argv-исполнение внутри
TTL-гранта (1–60 минут). Runner redline-policy не отключается даже внутри
гранта, каждая команда пишется в аудит с полным argv, restart/kill-switch
отзывает все grants. Без этого флага произвольного shell нет вовсе.

Включение — команда `host-access` (правит профиль и применяет его, это
основной путь):

**Перед включением `admin` — осознанное подтверждение.** Admin-тир даёт
внешнему агенту мутации на этом ПК без контейнерной изоляции: установка и
удаление программ через winget (инсталляторы выполняют произвольный код на
машине), очистка `%TEMP%`, управление службами Windows (sc.exe). Часть
действий поднимает окно UAC — его подтверждаешь лично ты, silent-элевации
нет и не будет. Каждый вызов пишется в tamper-evident аудит
`%LOCALAPPDATA%\rdm-hostmcp\audit.log`. Отзыв в любой момент — kill-switch
`host-access disable` (CLI, трей или cockpit): гасит процессы и ротирует
токен. Включай admin на время конкретной задачи и возвращайся в diag/off
после неё. Cockpit показывает тот же текст в диалоге подтверждения.

```powershell
python home/devbox.py host-access enable diag    # или admin — на время админ-задачи
python home/devbox.py host-access status         # текущий тир активного профиля
python home/devbox.py host-access disable        # kill-switch: выключает поверхность
```

Можно и вручную: выставить в `projects/<имя>.json` поле `"host_access": "diag"`
(или `"admin"`; опционально `"host_mcp_port": 8801` — дефолт 8801, backend на
порт+1) и применить `.\devbox.cmd use <имя>`. Тот же kill-switch есть в трее
(пункт «Выключить host-access») и в cockpit.

Авторизация — отдельный токен `HOSTMCP_TOKEN` (не `HOST_TOKEN` раннера и не
токены моста; ротируется `issue-tokens` вместе с остальными). Агент получает
`HOST_MCP_URL`/`HOSTMCP_TOKEN` строками в чат-блоке; манифест рекламирует
секцию `host_access` с тиром и точным списком тулов. Элевации нет: процесс
неэлеваирован, действие требующее admin поднимает у тебя штатное окно UAC —
его жмёшь ты сам. Аудит каждого вызова (hash-chain, формат раннера):
`%LOCALAPPDATA%\rdm-hostmcp\audit.log` (логи старых версий — в
`%TEMP%\rdm-hostmcp\audit.log`). Kill-switch: `python home/devbox.py
host-access disable` (или пункт трея «Выключить host-access») — эквивалент
ручной правки `host_access: "off"` + `use` заново; watchdog не воскресит
поверхность при `off`.

## 11. Ingress: один вход на все эндпоинты

Профили preview/gallery/shots добавляют по контейнеру-туннелю на эндпоинт и
требуют ручного поднятия + передачи нового URL. Ingress убирает и то и другое:
один постоянный туннель (`cloudflared-ingress`, поднимается обычной `up -d`)
ведёт на `ingress-proxy` на хосте, который роутит по пути:

```
<INGRESS>/p/<порт>/<путь>  ->  127.0.0.1:<порт>/<путь>   (префикс срезается)
```

Новый эндпоинт = просто запущенный сервис на loopback-порту (supervisor op,
`python -m http.server`, dev-сервер и т.п.). URL детерминированный, агент
вычисляет его сам, контейнеры не плодятся, никто никого не ждёт.

Порт открывается явным `allowed_ports` либо попаданием в `port_ranges` (диапазоны-потолки
профиля); `port_deny` — точный список всегда закрытых портов. Новый сервис на любом порту
диапазона виден без правок профиля, вне диапазона — 403 (fail-closed). HTML-ответы под
префиксом: ingress переписывает `<base href>` на `/p/<порт>/` (только length-framed, без gzip),
поэтому Flutter web грузит ассеты без `--base-href`; chunked HTML и корне-абсолютные пути
(Vite/React) — нет.

Примеры:
- галерея: `<INGRESS>/p/48765/docs/review/index.html`
- виджетбук: `<INGRESS>/p/48080/`
- supervisor MCP: `<INGRESS>/p/8792/mcp` (порт в SELF_AUTHED_PORTS: авторизует
  нижний auth-proxy своим MCP_PUBLIC_TOKEN, ingress-токен не подставляется)

Авторизация: Bearer `INGRESS_TOKEN` на каждый запрос для портов без своей
авторизации. Ограничение: веб-приложения с абсолютными путями ассетов
(flutter web без `--base-href`) под префиксом теряют ассеты — для них либо
сборка с `--base-href /p/<порт>/`, либо старый выделенный туннель-профиль.

Стоп: `devbox.py ingress stop` (только записанный pid, сверяя cmdline).

## 12. Эксплуатация: start/preview/doctor/watch/info/share/issue-tokens/cockpit

- `start [<имя>] [--preview]` — поднять всё и напечатать готовый блок для агента
  (репо + скилл + INGRESS + токены + PREVIEW); `--preview` поднимает preview-туннель.
- `preview <origin>` — вывести dev-сервер root-URL без токена (для playwright).
- `allow <порт> [--ui]` — открыть порт агентy через ingress (добавляет в `allowed_ports` профиля и перезапускает ingress); `--ui` ещё и делает его UI-портом (`UI=` в блоке).
- `doctor` — проверка всей цепи PASS/FAIL с хинтами; exit-code для скриптов.
- `watch` — watchdog-цикл: флап туннеля → auto-recreate ingress, смерть
  host-сервисов/раннера → рестарт с бэкoff; логи `%TEMP%\rdm-watchdog\`.
- `info` — дамп состояния + маскированный чат-блок для агента.
- `share` — только чат-блок с полными текущими значениями.
- `issue-tokens` — ротация четырёх токенов + рестарт цепи + чат-блок.
  Каденция: на каждую новую сессию агента; revocation = stop-host + ingress stop.
- **Gateway lifecycle**: шлюз стартует вместе с `use`/`start`, только когда в
  профиле `exposed_mcps` непустой и в `.env` задан `GATEWAY_TOKEN`; пустой
  `exposed_mcps` или снятие токена — gateway останавливается. `stop-host` и
  `down` гасят его всегда; `issue-tokens` перезапускает с новым токеном;
  watchdog поднимает его обратно после смерти процесса. Doctor пробует порт
  шлюза (`gateway listen <порт>`). Approvals-флоу нет — только allowlist-политика.
- `cockpit` — поднимает локальный UI (127.0.0.1, наружу не роутится) и печатает
  одноразовый URL; процесс принадлежит procman и переживает выход из трея.
- `use` дополнительно: валидация профиля R1–R45 fail-fast; рендер
  `OPENCODE_MCP_PERMISSIONS` из `$Mode` (readonly/standard/full); gitleaks
  скан секретов проекта в фоне (отчёт `%TEMP%\rdm-host\gitleaks-<profile>.json`,
  doctor показывает WARN/PASS; `SKIP_GITLEAKS=1` отключает);
  refs тулчейнов в `/opt/tools/refs/` для registry.json с refcount;
  эмиссия `/agent/AGENTS.md` (agent-consumable манифест окружения).

**Трей-пульт** (опционально, Windows): `python -m pip install -r requirements-tray.txt`,
затем `tray.cmd` (или `pythonw home\tray.py`). Даёт статус-иконку (healthy/problems),
«скопировать блок агенту» одним кликом, старт/стоп по профилям, ротацию токенов,
открытие INGRESS/Preview/логов, doctor и переключатель watchdog. Логика не дублируется —
трей вызывает `devbox.py`.

## 13. Стабильный URL (именованный туннель)

Quick-туннель даёт новый hostname при каждом пересоздании контейнера. Если
домашний IP меняется — это НЕ проблема: именованный туннель исходит с твоей
машины наружу, домен указывает CNAME на туннель, а не на IP.

1. CF Dashboard → Zero Trust → Networks → Tunnels → Create tunnel (Cloudflared),
   скопируй токен.
2. В том же туннеле: Public hostname → `devbox.<твой-домен>` → service
   `HTTP` → `host.docker.internal:8799` (дашборд сам создаст CNAME).
3. В `.env`: `TUNNEL_TOKEN=<токен туннеля>` (длинная строка `eyJ...`),
   `PUBLIC_URL=https://devbox.<твой-домен>`. Затем `.\devbox.cmd use <профиль>`
   (отрендерит `TUNNEL_TAIL` из токена) и
   `docker compose up -d --force-recreate cloudflared-ingress`.
4. Все эндпоинты навсегда: `https://devbox.<домен>/p/<порт>/...`
   (MCP `/p/8787/mcp`, супервайзер `/p/8792/mcp`, галерея `/p/47765`, …).
   Конфиг агента больше никогда не меняется. `doctor` проверяет цепь по этому URL.

Без `TUNNEL_TOKEN` всё работает как раньше через trycloudflare (URL дрейфует).

## 14. Если что-то не так

| Симптом | Что делать |
|---|---|
| `healthz` не отвечает | `docker compose logs toolbox` — мост сверяет версию Bun (нужна 1.3.14) и коммит upstream, зафиксированный `BRIDGE_COMMIT` в Dockerfile |
| 401 у агента | токен в `.env` и в `~/.remote-devbox-mcp.conf` у агента должны совпадать |
| URL каждый раз новый | это быстрый туннель; для постоянного создай именованный и впиши `TUNNEL_TOKEN` |
| в логах cloudflared частые `Lost connection with the edge`, агент ловит 530/1033 | DPI провайдера рвёт соединения с краем Cloudflare — см. раздел ниже |
| сборка/тест обрываются по времени | подними `JOB_TIMEOUT_SECONDS` (максимум 3600) |

## 15. Если Cloudflare-туннель рвёт DPI провайдера

Симптомы: в `docker compose logs cloudflared` каждые 10–60 с
`Lost connection with the edge` / `connection with edge closed`, снаружи
периодические 530/1033. На российских линиях это известная проблема
([cloudflare/cloudflared#1456](https://github.com/cloudflare/cloudflared/issues/1456)):
вмешательство в соединения с диапазоном края Cloudflare `198.41.128.0/17`.

**Основное решение встроено в стек:** сервис `egress` — Cloudflare WARP
(официальный клиент, ставится из pkg.cloudflareclient.com), и туннели
cloudflared делят его сетевое пространство
(`network_mode: container:rdm-egress`). Наружу уходит WARP-трафик, край
Cloudflare провайдер не видит. Замер на линии, где прямой режим давал 1 успех
из 10: через WARP 22/22 запроса 200, включая MCP-рукопожатие.

Особенности WARP-сайдкара:
- Регистрация анонимная и происходит на первом старте; ключи лежат в volume
  `rdm-egress-state`. Ни аккаунта, ни подписки, ни сроков.
- Если регистрация не прошла (провайдер режет `api.cloudflareclient.com`) —
  `docker compose logs egress`, там причина. Второй эндпоинт
  (`zero-trust-client.cloudflareclient.com`) обычно доступен.
- Своя VLESS-подписка осталась как альтернатива: `--profile vless up -d` плюс
  `EGRESS_CONTAINER=rdm-vpn` в `.env`.
- Если сайдкар пересоздался — туннели пересоздать следом, они держат жёсткую
  ссылку на netns: `docker compose up -d --force-recreate cloudflared-ingress`
  (и `cloudflared-preview`, если профиль preview поднят).

**Если WARP зарегистрировать нечем** (провайдер режет и `api.cloudflareclient.com`,
и прокси нет) — переключи публичный вход на relay: `INGRESS_MODE=relay` в `.env`.
Это localtunnel в контейнере `relay`: без аккаунта и регистрации, тот же
ingress-proxy на выходе. Адрес случайный на каждый старт; `RELAY_SUBDOMAIN=<имя>`
делает его постоянным, если имя свободно. URL попадает в блок агенту и в
`devbox.py url`. Проверено на линии, где Cloudflare-туннель не держится:
manifest 200 и MCP-рукопожатие 200 через relay.

Обратная ситуация — именованный туннель (`PUBLIC_URL`) жив, а localtunnel
флапает (lt теряет субдомен/сессию, `RELAY_URL` и manifest уезжают на мёртвый
адрес): `INGRESS_MODE=manual` в `.env` — INGRESS сразу становится `PUBLIC_URL`,
relay не поднимается и watchdog его не трогает; стоящий контейнер гасится
`docker compose --profile relay stop relay`. lt остаётся планом Б для линий
без рабочего Cloudflare.

**Чем поднимать toolbox — `RUNTIME` в `.env`** (пусто/docker — умолчание):
- `docker` — контейнерный стек: изоляция в `/workspace`, deny-mounts,
  egress-обёртка туннелей. Единственный режим с полной моделью безопасности.
- `podman` — тот же compose-стек через `podman` CLI (rootless; Docker Desktop
  не нужен). Experimental — на дев-машине e2e не прогнан.
- `wsl` — мост внутри WSL2-дистрибутива (`WSL_DISTRO` или первый
  не-docker-desktop): Docker Desktop не нужен, bash-тул и тулчейны остаются
  настоящим Linux, localhostForwarding отдаёт :8787 на Windows. Experimental.
- `host` — мост процессом на хосте (нужны node/npm/git на PATH; bun приезжает
  бандлом в npm-зависимости `@oven/bun-*`; `~/.devbox/bridge` собирается из
  пин-коммита при первом `use`, шаг install также прогревает bun-transpile
  кэш — без него upstream-таймаут воркера в 30s убивал бы первый старт).
  Туннели — `cloudflared`/`lt` процессами через procman. Windows e2e
  подтверждён: initialize/tools/list/bash-job работают. **Degraded**:
  файловые тулы моста всё ещё заперты в `OPENCODE_MCP_ROOT`, но `bash`
  исполняется от твоего юзера — нет deny-mounts, видны `.env`, соседние репы,
  все loopback-порты. Только для доверенных агентов/сессий.
  Windows-специфика (подтверждено e2e-разведкой): `bash`-тула выполняет
  **PowerShell** (pwsh), а не POSIX-bash — `ls -1`, `export`, `&&`-цепочки
  POSIX-стиля ломаются; для русского текста нужен
  `[Console]::OutputEncoding=[Text.Encoding]::UTF8`. `USERPROFILE` воркера
  подменён на `~/.devbox/state/home` — `~/.ssh`/`~/.aws` по тильде не видны,
  но по абсолютному пути читаемы. Внимание: членство юзера в `docker-users`
  даёт агенту `docker run -v C:\…` — фактический эскалейт до SYSTEM.
- `auto` — лесенка docker → podman → wsl → host по факту доступности
  (`docker info` → `podman info` → `wsl -l -q` → host). Смена — restart="stack":
  перезапуски `devbox.py use <имя>` пересоздадут поверхность в новом рантайме.

deny_mounts работают в любом рантайме: в docker это маунты /dev/null+tmpfs, в
host/wsl — permission-glob'ы в `OPENCODE_MCP_PERMISSIONS` (файловые тулы
откажут в read/write/edit/glob/grep по запрещённым путям).

**План Б — альтернативный туннель** (если подписки нет и VLESS не вариант).
Порты проброшены на `127.0.0.1` (8787 — MCP, 8788 — preview):

- `ssh -R` на свой VPS + reverse-proxy (Caddy/nginx) — самый стабильный,
  SSH DPI не трогает:
  ```bash
  ssh -N -R 19000:localhost:8787 -R 19001:localhost:8788 \
      -o ServerAliveInterval=30 -o ServerAliveCountMax=3 user@твой-vps
  ```
- localhost.run — без аккаунта, URL сразу: `ssh -R 80:localhost:8787 nokey@localhost.run`
- pinggy.io — без аккаунта: `ssh -p 443 -R0:localhost:8787 a.pinggy.io`
- Tailscale funnel — нужен аккаунт: `tailscale funnel 8787`

Агенту вместо trycloudflare-URL просто отдаётся URL альтернативного туннеля;
токен и порядок работы не меняются.

**Эксперимент 2026-09-11, результат отрицательный.** zapret (winws, desync-профиль
ALT) с расширенными списками (`argotunnel.com`/`trycloudflare.com` в hostlist,
`198.41.128.0/17` в ipset) и cloudflared, запущенным прямо на хосте (чтобы
WinDivert видел трафик): соединения всё равно рвались каждые 40–60 с,
внешние запросы 10/10 → 530. Вмешательство происходит в живую сессию, а desync
обманывает DPI только на старте рукопожатия — этот путь закрыт.

**Не кладите `opencode.json` с MCP-серверами в workspace девбокса.** Бридж
публикует наружу только нативные тулы OpenCode (MCP-серверы проекта фильтруются
и не видны агенту), но OpenCode-воркер пытается их поднять внутри контейнера:
готовность моста деградирует с ~30 с до минут и дольше (замерено на тестовом
`opencode.json` с `server-everything`). MCP-конфиги проекта —
для хостового OpenCode/Kiro, не для девбокса.
