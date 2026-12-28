# Code Unlimited

![CI](https://github.com/Arkan-AAA/code-unlimited/actions/workflows/ci.yml/badge.svg)

Автоматическое восстановление бесплатного лимита [OpenCode](https://opencode.ai) CLI и OpenCode Desktop на Linux и Windows: одна команда, без root/администратора, без WSL и TUN-интерфейсов.

Когда бесплатный лимит моделей в OpenCode заканчивается, Code Unlimited:
1. замечает ошибку лимита в логе/базе OpenCode;
2. переподключает WARP-туннель через [usque](https://github.com/Diniboy1123/usque) (rootless, режим HTTP-прокси) — Cloudflare выдаёт новый IPv6 `/64` на каждое подключение;
3. направляет трафик `opencode.ai` через локальный edge-proxy на IPv6-адрес Cloudflare, чтобы туннель ушёл с нового IPv6 `/64`, — лимит снова доступен;
4. сам отправляет `continue` в чаты, которые остановились на ошибке лимита.

Всё это делает один фоновый демон. Ваши чаты, настройки OpenCode и сам OpenCode не удаляются и не переустанавливаются.

Демон также сам лечит туннель: следит за доступностью egress, переподключает `usque` после повторных неудачных проверок и перерегистрирует WARP-идентичность при TLS-несовпадении ключа endpoint. Реакция на лимит — до ~3 секунд.

## Установка

**Linux** (x86_64 или arm64, нужен `python3 >= 3.10` и `curl`):

```bash
curl -fsSL https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.sh | bash
```

**Windows** (10/11, x64 или arm64, PowerShell 5.1+; Python ставить не нужно — установщик кладёт свой embeddable Python 3.13.9):

```powershell
irm https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.ps1 | iex
```

Установщик:
- проверит, что нужные порты свободны, и не тронет чужую старую установку `opencode-unlimited`;
- поставит закреплённые версии: `usque 5.0.0` (сверяется по SHA-256), OpenCode (официальная сборка с `opencode.ai`, если своего ещё нет), на Windows — embeddable Python 3.13.9 (SHA-256);
- поставит шимы `opencode` и `code-unlimited`, настроит PATH/автозапуск;
- запишет proxy-окружение (`HTTP_PROXY`, `HTTPS_PROXY`, `http_proxy`, `https_proxy`, `NO_PROXY`, `no_proxy`) в секцию `env` файла `~/.config/opencode/service.json` (или `$OPENCODE_CONFIG_DIR/service.json`; на Windows — `%USERPROFILE%\.config\opencode\service.json`), сохранив остальные поля и ключи `env`, включая пароль сервиса, а прежние значения — для удаления; если фоновый сервис OpenCode уже запущен, перезапустит его, чтобы новый `env` применился;
- запустит демон, зарегистрирует WARP и проверит, что egress действительно идёт через IPv6 WARP (`code-unlimited doctor`).

Затем **откройте новый терминал** и запустите:

```bash
opencode
```

Выберите бесплатную модель — готово. Если бесплатный лимит закончится, Code Unlimited сам ротирует адрес и продолжит чат.

Пользуетесь **OpenCode Desktop**? Просто откройте приложение — если оно уже было открыто во время установки, перезапустите его один раз. Автопродолжение работает и для чатов, созданных в Desktop.

## Команды

```
code-unlimited run [args...]   запустить OpenCode через прокси в обход PATH-шимов
code-unlimited status          показать статус демона (JSON)
code-unlimited hop             вручную сменить WARP-адрес (ротация)
code-unlimited doctor          диагностика: демон, порты, IPv6 WARP, шимы, PATH, автозапуск, service env
code-unlimited start|stop|restart   управление фоновым демоном
code-unlimited uninstall       удалить code-unlimited (OpenCode и чаты остаются)
code-unlimited version         версия
```

### Если что-то пошло не так

- `code-unlimited doctor` — показывает, что именно не так, и что делать.
- Логи:
  - `~/.local/share/code-unlimited/guard/guard.log` — демон, ротации, авто-продолжение;
  - `~/.local/share/code-unlimited/guard/usque.log` — usque;
  - `~/.local/share/code-unlimited/router/edge-proxy.log` — локальный прокси (по умолчанию только старт и ошибки; каждый `CONNECT` пишется при `CU_EDGE_TRACE=1`).
- Если `doctor` пишет, что `opencode` в PATH резолвится не в наш шим (частая ситуация на Windows, где машинный `opencode.exe` может идти раньше пользовательского PATH, или на Linux с системным OpenCode), используйте гарантированный вход:

  ```
  code-unlimited run
  ```

  Он запускает настоящий OpenCode через прокси и не зависит от того, какой `opencode` первым нашёлся в PATH.
- Если WARP не может зарегистрироваться или все выданные `/64` заняты — демон подождёт и повторит; `hop` крутит туннель вручную.
- Если провайдер блокирует QUIC или TLS SNI `consumer-masque.cloudflareclient.com`, демон автоматически переключает usque на HTTP/2 (`--http2 -s cloudflare.com`) и запоминает это в `guard/state.json`; после переключения usque больше не возвращается на QUIC сам.

## Как это работает

```
opencode / code-unlimited run
        │  HTTPS_PROXY=http://127.0.0.1:40000
        ▼
  edge-proxy (localhost:40000)   ── CONNECT opencode.ai → [IPv6 Cloudflare]:443
        ▼
  usque http-proxy (localhost:40001) ── WARP-туннель (rootless)
        ▼
  OpenCode API (egress IPv6 из выданного WARP /64)

code-unlimited daemon (localhost:40009 — control API: /status, /hop, /shutdown)
  ├─ следит за логом и базой OpenCode (ошибки лимита)
  ├─ при лимите: переподключает WARP-туннель → новый IPv6 /64 (регистрация — только если конфига нет или туннель не поднялся)
  ├─ следит за egress и сам лечит туннель: переподключает usque, при блокировке QUIC/SNI переводит его на HTTP/2, при TLS-несовпадении ключа endpoint перерегистрирует WARP-идентичность
  ├─ помнит «сожжённые» /64 в state.json, при занятости всех — ждёт суточный сброс (~01:05 UTC)
  └─ после ротации отправляет `continue` в зависшие чаты (SQLite OpenCode)
```

- OpenCode Desktop и CLI V2 используют общий фоновый сервис `opencode serve --service`; `env` из `service.json` применяется при запуске сервиса, поэтому запросы и Desktop, и CLI идут через локальный edge-proxy.
- Всё пользовательское — в `~/.local/share/code-unlimited` и `~/.config/code-unlimited`; шимы и бинарники — в `~/.local/bin`.
- Файлы Rune Desktop (`opencode.sqlite`: окна, вкладки, черновики Desktop) не изменяются; чистка черновиков выполняется только в CLI-базе `~/.local/share/opencode/drafts.sqlite`.
- На Linux автозапуск — systemd user unit `code-unlimited.service` (fallback — `~/.config/autostart`).
- На Windows автозапуск — `code-unlimited.vbs` в папке Startup текущего пользователя; системный PATH не меняется.
- Состояние guard'а: `guard/state.json` (текущий IPv6, счётчик ротаций, чёрный список `/64`).
- `code-unlimited status` показывает в том числе `egress_ok`, `last_tunnel_error`, `usque_transport`, `repairs`, `repair_failures`, `reregistrations` и `last_repair`.

## Ограничения

- Это не VPN и не прокси для всего трафика: проксируется только OpenCode — CLI через шим `opencode` или `code-unlimited run`, Desktop — через общий фоновый сервис OpenCode (его `env`).
- Всё держится на бесплатном лимите OpenCode и на пуле адресов Cloudflare WARP. Если лимит закончился, а свободных WARP `/64` нет, придётся подождать (обычно до суточного сброса, ~01:05 UTC). Логика «сколько ждать и какие адреса считать занятыми» подобрана по поведению OpenCode на момент релиза и может измениться на стороне сервиса.
- Проект не связан с OpenCode и Cloudflare. [usque](https://github.com/Diniboy1123/usque) — сторонний инструмент; его Windows-сборка официально не тестировалась upstream.
- Обслуживаются OpenCode CLI и OpenCode Desktop на Linux и Windows: оба используют общий фоновый сервис и `env` из `service.json`. Поддерживаются официальные сборки (stable/beta/dev/next), которые используют `service.json` и `opencode.db`; кастомные каналы и изолированные серверы Desktop (`service-local.json`, `opencode-<channel>.db`) не поддерживаются. База Rune Desktop (`opencode.sqlite`) и черновики Desktop не изменяются; чистка черновиков выполняется только в CLI-базе `~/.local/share/opencode/drafts.sqlite`.
- На Windows неподписанные `usque.exe`/`opencode.exe` могут вызвать предупреждение SmartScreen/Defender — это ожидаемо для скачанных с GitHub/официального сайта бинарников.
- Один пользователь на машине, без root/администратора.

## Удаление

```bash
code-unlimited uninstall
```

или без установленного пакета:

```bash
# Linux
curl -fsSL https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.sh | bash -s -- --uninstall
```

```powershell
# Windows
$env:CU_UNINSTALL = "1"; irm https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.ps1 | iex
```

Удаляются только файлы, созданные установщиком: демон и автозапуск, шимы, `app/`, `python/` (Windows), скачанный установщиком OpenCode, `usque`, состояние и конфиг, добавленные записи PATH. Ваш OpenCode (если он был установлен отдельно), его настройки, база и чаты остаются на месте. Если установщик вытеснял ваш собственный `~/.local/bin/opencode`, он будет восстановлен.

Если Code Unlimited настраивал окружение фонового сервиса OpenCode, удаление вернёт в `service.json` только записанные им proxy-ключи (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` в обоих регистрах), не перетирая значения, которые вы изменили вручную, и остановит запущенный сервис OpenCode. Если восстановить файл не удалось (например, он занят или повреждён), `~/.config/code-unlimited/config.json` с резервной записью сохраняется для ручного восстановления.

## Флаги установщика

Общие для `install.sh` и `install.ps1`:

| Флаг | Что делает |
| --- | --- |
| `--version vX.Y.Z` | поставить конкретный релиз (по умолчанию последний) |
| `--no-autostart` | не настраивать автозапуск (systemd / Startup) |
| `--no-path` | не менять PATH и rc-файлы |
| `--uninstall` | удалить code-unlimited |

Примеры:

```bash
curl -fsSL https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.sh | bash -s -- --version v0.1.3 --no-autostart
```

Для тестовых/изолированных установок поддерживаются переменные окружения `CU_HOME`, `CU_DATA_HOME`, `CU_CONFIG_HOME`, `CU_BIN_DIR`, `CU_OPENCODE_DATA`, `CU_LISTEN_PORT`, `CU_USQUE_PORT`, `CU_CONTROL_PORT`, `CU_REAL_BIN`, `CU_VERSION` (и `CU_NO_AUTOSTART=1`, `CU_NO_PATH=1`, `CU_UNINSTALL=1` для `install.ps1`).

## Разработка

```
app/code_unlimited/   пакет (stdlib-only Python >= 3.10)
install.sh            установщик Linux (bash + python3)
install.ps1           установщик Windows (PowerShell 5.1+)
tests/                юнит-тесты (unittest, без сети)
.github/workflows/    CI (ubuntu + windows) и сборка релиза по тегу v*
```

```bash
PYTHONPATH=app python3 -m unittest discover -s tests -v
```

Лицензия: [MIT](LICENSE).
