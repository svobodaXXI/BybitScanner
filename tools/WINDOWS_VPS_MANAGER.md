# BybitScanner VPS Manager — общий вход в серверный монолит

Три интерфейса одного владельческого механизма: Windows GUI, Windows PowerShell CLI и
консоль VPS (Termius/VDSina). Все изменяющие действия передаются серверному
`tools.vps_owner_control`; он запускает **существующий** `tools.paper_maintenance`
в отдельном transient systemd oneshot unit. Второго координатора торговых действий нет.

## Windows

### Запланированная миграция в «Командный центр»

После отдельного разрешения на установку, проверки всех необходимых команд
Робота и Сканера и установки совместимого EXE используется существующий
`tools/sync_owner_shortcuts.ps1` с явным флагом `-CommandCenter`.
Он сохраняет название и значок `Запуск робота.lnk`, направляет его на
`%LOCALAPPDATA%\BybitScanner\VPSManager\BybitScanner-VPS-Manager.exe` без
аргументов запуска runtime, а прежние `BybitScanner VPS Manager.lnk` и
`Остановить робота.lnk` переносит в резервную папку `shortcut-backups`
рядом с EXE. Неизвестные/отсутствующие исходные ярлыки приводят к отказу до
миграции. `start_scanner.lnk` не мигрирует. Последующая обычная синхронизация
не возвращает старый автоматический ALL-запуск. Само открытие EXE не запускает
Робота. Флаг не является разрешением на запуск, установку или изменение
торгового контура; реальная миграция и визуальная приёмка отдельно.


`tools/Запустить VPS Manager.cmd` открывает Tkinter GUI; для CLI применяется
тот же `tools/windows_vps_manager.py`. Доступны пять прежних read-only диагностик,
а также отдельные подтверждаемые кнопки **Обновить EDITOR_ONLY**, **Запустить
PAPER-ядро**, **Остановить PAPER-ядро**, **Обновить и запустить PAPER** и запрос статуса.

```powershell
py -3 tools\windows_vps_manager.py --operation update --sha <approved-40-char-SHA>
py -3 tools\windows_vps_manager.py --operation start
py -3 tools\windows_vps_manager.py --operation status --request-id <request-id>
py -3 tools\windows_vps_manager.py --operation list
```

Для UPDATE нужен **точный разрешённый SHA**, для START/STOP SHA текущего
установленного релиза вычисляется на VPS посредством `verify_release`.
**Операционная норма SSH:** перед запуском GUI/CLI или ручной PowerShell-команды открыть [единый актуальный реестр SSH — приёмка 18.11.2026](../DOCUMENTS/WINDOWS_PC_VPS_ACCESS_RECOVERY_20261108.md) (самый верх документа). После серии `banner exchange timeout` владелец подтвердил `SSH_OK` при **включённом VPN** на основном ПК через обычный SSH **без `-F none`**. Ранний вариант с `-F none` и прежняя привязка VPN ON/OFF к конкретным адресам не должны подменять эту последнюю приёмку. Текущий GUI может использовать отличный от ручного PowerShell маршрут; не считать их эквивалентными без фактической проверки. SSH_OK сам по себе не разрешает серверный `submit`.
Имя Windows-устройства отображается в окне и записывается в описание операции.
Не угадывать PC/LAPTOP по неизвестному оборудованию: локальные имена различаются.

### Автоматическое определение маршрута и read-only preflight

**Реальное поведение исходного кода:** на основном ПК явно настроенный
SSH alias `bybitscanner-vps` имеет приоритет над автоматическим выбором
прямого адреса по Happ TUN. Read-only preflight через этот alias на ПК
подтверждён владельцем 16.12.2026: SSH exit 0, точный установленный SHA
`3f6b60bfffcfb06d39def5c2bef821a5e9beb80c`, PAPER Backend и Telegram готовы.
Это не приёмка GUI или новой release-операции. Без настроенного alias
сохраняется прежний выбор маршрута; ноутбук и явные CLI-параметры не меняются.
После ошибки SSH нет автоматического переключения маршрута или повторного submit.
Истина о приоритетах подключения находится в [реестре SSH](../DOCUMENTS/WINDOWS_PC_VPS_ACCESS_RECOVERY_20261108.md).
Не менять SSH config/ключи/VPN.
Неизвестный профиль продолжает требовать существующий SSH alias,
`BYBITSCANNER_VPS_SSH_TARGET` или явные `--host/--user/--key`; угадывать
IP/ключ запрещено. `origin` включает тип устройства и Windows hostname.

Пункт **«Автопроверка VPS (только чтение)»** и CLI
`--operation preflight` выполняют **один фиксированный SSH-вызов**:
проверку целостности установленного Gitless релиза, четыре systemd units,
локальные Backend/Scanner/Autopilot/Telegram API. Никакого изменения PAPER
или отправки заявки `submit`. Даже `PREFLIGHT_OBSERVED_NOT_ACCEPTED`
означает лишь сбор данных, **не** Telegram-доставку, Robot/admission READY,
полный Scanner acceptance pass или завершение торговой операции. Для последней
используется существующий `status` с точным UUID. Отказы SSH и API
остаются BLOCKED/UNKNOWN, а не успешной приёмкой.

Codex Desktop работает в отдельном окружении: этот клиент не может автоматически
переключить Codex sandbox в обычный пользовательский PowerShell.
Нужна отдельная доказанная host execution boundary; не заявлять такое
переключение осуществлённым по этому изменению.

Применяется `BatchMode=yes`, `StrictHostKeyChecking=yes`: программа **не хранит**
секреты и не расшифровывает закрытые ключи. Для работы без повторной passphrase
на каждом новом SSH соединении заранее настроенный OS ssh-agent должен иметь
уже разблокированный ключ. При недоступном агенте авторизация не обходится.
Никакого автоматического изменения VPN/host key/SSH-конфига.

### Восстановление ssh-agent на ноутбуке без повторной отправки команд

Только профиль `C:\Users\SVOBODA21` и закреплённый маршрут
`root@83.217.213.181` с `bybitscanner_laptop`: при
`Permission denied (publickey)` read-only запрос допускает
ровно одну локальную попытку запустить остановленную службу
`ssh-agent` (только `Stopped/Manual`), проверить уже
загруженную identity по подтверждённому публичному fingerprint
и один раз повторить ту же read-only команду. При ошибке службы,
отсутствии identity или других SSH-отказах — `UNPROVEN`,
без обхода. Основной ПК, Happ/VPN, ключи, файлы ACL, sshd
и host-key policy не изменяются.

Перед разрешённым владельцем `submit update/start/stop/update-and-start`
на ноутбуке выполняется read-only запрос `tools.vps_owner_control list`
по тому же защищённому SSH-маршруту. При невозможности доказать его
успешное завершение — `SUBMISSION=NOT_SENT`. Сам `submit`
отправляется **не более одного раза**, при потерянном ответе
проверяется только `status` по исходному request ID. Никакого
дополнительного сервера, второго монолита или автоматической
торговой авторизации нет. Подтверждение интерфейса владельцем
и разрешение на VPS/PAPER остаются отдельными.

### Команды Робота — отдельные от PAPER-ядра

«Остановить Робота» и «Выключить Автопилот» адресуются только выбранному
контуру. ПК вызывает `command_center_runtime.bat` с локальной конфигурацией,
VPS — существующий `vps_owner_control` с отдельным UUID и установленным
SHA, под прежним lifecycle lock. В обоих случаях используется один
канонический HTTP-обработчик PAPER, проверяются SHA, DB identity,
process instance и конечное состояние. Отказ остановки при OPEN Robot
сделках не вызывает Close All или STOP монолита. При неизвестном ответе
не повторять запрос. OFF не является остановкой Робота и не закрывает
позиции. PAPER_AUTO и Close All не подключены этим изменением.

## VPS / смартфон

После установки совместимого серверного релиза из Termius или консоли VDSina:

```sh
cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python -m tools.vps_owner_control submit update <approved-40-char-SHA>
cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python -m tools.vps_owner_control list
cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python -m tools.vps_owner_control status <request-id>
```

SUBMISSION=ACCEPTED означает **только передачу**. Монолит продолжает работу
на VPS даже после обрыва SSH; результат определяется `STATUS=FINISHED_OK`
с кодом завершения или `STATUS=FAILED`. Идентификатор запроса связывает
системный unit, origin и журнал. Повторное обращение с тем же ID не запускает
операцию заново; после неизвестного ответа проверять только статус. Успешный
релиз дополнительно требует установленной runtime/HTTPS/UI приёмки.

Операции от имени root разрешены **только при явном выборе владельца** и
применяют штатные STOP/START/UPDATE монолита с его preflight, STOP receipts,
защитой PAPER DB, admission и STOP/TAKE. Менеджер не включает PAPER_AUTO, LIVE,
не пишет в SQLite и не делает альтернативных прямых systemctl restart/STOP.
Без одобренного конкретного релиза, работающего доверенного SSH маршрута или
подтверждённой quiescence — ожидаемый исход BLOCKED без обхода.

## Граница готовности

GitHub CI покрывает сборку Windows EXE и изолированные контракты запроса.
Реальный проход из GUI, PowerShell и Termius до VPS не считается доказанным
без отдельной приёмки на установленной версии. До разрешённого merge/deploy
этот интерфейс нельзя использовать для рабочего VPS.
