# BybitScanner VPS Manager — общий вход в серверный монолит

Три интерфейса одного владельческого механизма: Windows GUI, Windows PowerShell CLI и
консоль VPS (Termius/VDSina). Все изменяющие действия передаются серверному
`tools.vps_owner_control`; он запускает **существующий** `tools.paper_maintenance`
в отдельном transient systemd oneshot unit. Второго координатора торговых действий нет.

## Windows

### Запланированная миграция в «Командный центр»

После отдельного разрешения на установку, проверки всех необходимых команд
Робота и Сканера и установки совместимого EXE используется существующий
`tools/sync_owner_shortcuts.ps1` с явным флагом `-CommandCenter` и
`-RepoRoot`, указывающим именно на **торговую поставку PAPER**, не на рабочий
checkout разработчика. При раздельной установке на основном ПК это
`C:\BybitScanner-Paper-Release`, а не `C:\BybitScanner`.
Перед миграцией должны существовать совместимые штатные start/stop,
component и release launchers в этой поставке. Скрипт проверяет точные
старые START/STOP-ярлыки, их аргументы и Start In; он не устанавливает
или обновляет саму поставку. Он сохраняет название и значок `Запуск робота.lnk`, направляет его на
`%LOCALAPPDATA%\BybitScanner\VPSManager\BybitScanner-VPS-Manager.exe` без
аргументов запуска runtime, а прежние `BybitScanner VPS Manager.lnk` и
`Остановить робота.lnk` переносит в резервную папку `shortcut-backups`
рядом с EXE. Допускается прежний ярлык Manager на реально существующий EXE
в непосредственной папке `release-<40 hex>` этого же каталога установки,
без аргументов и с соответствующим Start In; этот EXE не удаляется.
Неизвестные/отсутствующие исходные ярлыки приводят к отказу до миграции.
В той же операции без перезаписи сохраняется локальная привязка
`%LOCALAPPDATA%\BybitScanner\VPSManager\paper-runtime-root.txt` (абсолютный
путь одной торговой поставки, UTF-8 без BOM). Она общая для версий GUI и
не зависит от его текущего каталога. Без неё локальные изменяющие команды
и предпроверка поставки отказывают, а не выбирают checkout автоматически.
Привязка не является торговым разрешением. Не редактировать её вручную.
Для ранее мигрировавших установок явный повтор `-CommandCenter -RepoRoot`
может восстановить отсутствующую привязку только по точным архивным
START/STOP-ярлыкам. `start_scanner.lnk` не мигрирует и не перепривязывается
при обычной синхронизации после cutover. Последующая обычная синхронизация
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

### Команды Робота и Сканера — отдельные от PAPER-ядра

«Остановить Робота» и «Выключить Автопилот» адресуются только выбранному
контуру. ПК вызывает `command_center_runtime.bat` с локальной конфигурацией,
VPS — существующий `vps_owner_control` с отдельным UUID и установленным
SHA, под прежним lifecycle lock. В обоих случаях используется один
канонический HTTP-обработчик PAPER, проверяются SHA, DB identity,
process instance и конечное состояние. Отказ остановки при OPEN Robot
сделках не вызывает Close All или STOP монолита. При неизвестном ответе
не повторять запрос. OFF не является остановкой Робота и не закрывает
позиции. «Включить PAPER_AUTO» использует тот же readiness/token gate, что и штатный
VPS START: отдельный owner token, PAPER account/DB, Scanner Running,
Admission и исправная защита; только OFF → PAPER_AUTO (уже включённый
режим не меняется). Явная команда не требует opt-in автоматического
включения при старте и не меняет этот флаг или ключи. Для VPS используется
существующий защищённый owner.env. Без authority или готовности — отказ.

«Закрыть все позиции Робота» вызывает только Robot Close All, с client
action ID от UUID заявки; проверяет результаты всех закрытий и отсутствие
RECONCILIATION_REQUIRED, не принимает HTTP 200 за доказательство. Ручные
позиции не входят в область команды. Это не остановка новых входов: при
необходимости сначала отдельно выключить Автопилот. При неизвестном ответе
не повторять запрос; проверять состояние, на VPS — исходный UUID. Реальная
торговая и визуальная приёмка отдельно.

«Запустить Робота»/«Запустить Сканер» выбирают отдельные Runtime Intent
ROBOT/SCANNER. На ПК сохраняется штатный bootstrap из start_robot_runtime.bat;
на VPS отдельная команда требует уже работающий идентифицированный PAPER
backend (не поднимает другую компоненту, Telegram или весь Монолит).
При выключенном ядре применяется отдельная штатная команда запуска Монолита.

Пауза/продолжение/остановка Сканера обращаются к существующим Scanner
контролам. Продолжение допустимо только из PAUSED, не превращается в START.
STOP подтверждает STOPPED и завершение дочерней работы по read-only
worker_quiescent с ограниченным ожиданием; не останавливает Робота и backend.

Обе панели наблюдаются независимо каждые 30 секунд, даже во время команды.
Данные старше 60 секунд или от изменённого SSH-маршрута сбрасываются в UNKNOWN.
Завершение команды аннулирует наблюдение только её контура; запоздалый
ответ, начатый до завершения, не восстанавливает старое состояние.

На ПК «Git / локальные изменения» раздельно читает HEAD, ветку (или DETACHED)
и porcelain-статус рабочего checkout C:\BybitScanner и привязанной PAPER
поставки (если она отдельная). Предпроверка точного SHA проверяет только
привязанную PAPER поставку, уже доступный локальный commit и его ancestry
при известном origin. Все локальные изменяющие команды используют
только привязанный корень и показывают его в подтверждении; если штатный
launcher отсутствует, перехода в рабочий checkout нет. Нет fetch, записи индекса, merge или запуска процессов runtime.
Это не доказательство допустимости поставки. Кнопки update/update-and-start
передают точный SHA только после отдельного подтверждения владельца в
`windows_release.bat` (локальная конфигурация штатного Windows runtime).
Координатор проверяет чистое рабочее дерево, canonical origin, detached или
stable, ancestry к только что загруженному stable и отсутствие требуемых
изменений зависимостей до STOP. Использует существующий RuntimeShutdown,
read-only доказательство отсутствия слушателей и durable quiescence,
fast-forward с --no-overwrite-ignore. При отказе остановки нет merge, Close All
или повторов; при отказе после STOP не запускает ядро. EDITOR_ONLY оставляет
ядро остановленным. update-and-start вызывает bootstrap из нового SHA с
проверкой PAPER, DB, build SHA и неизменного process instance до и после
intent ALL; не включает PAPER_AUTO отдельно. Windows CLI start/stop/component
и поставка разделяют неблокирующий lifecycle lock текущего пользователя.
Прямые ручные Git/HTTP/запуски вне этих entrypoints не входят в этот lock:
не выполнять их конкурентно с поставкой. Неизвестный результат не повторять.

Две панели получают приватное наблюдение через loopback GET и доверенный SSH,
используя существующий coarse reporter; его публичный JSON не расширяется.
Проверяется неизменность build/DB/process instance до и после чтений, Telegram
должен относиться к той же PAPER DB. Общий индикатор сравнивает только свежие
наблюдаемые DB/process и отпечаток публичного bot ID успешного getUpdates.
Никакие токены, chat ID или идентификаторы не показываются в журнале GUI.
Gateway добавляет этот отпечаток только после успешного upstream poll; старый
Gateway или старый VPS дают UNKNOWN, а не ложное доказательство разделения.
Один bot ID на двух контурах — конфликт, не разрешение на запуск. До
одновременного запуска владелец должен отдельно подтвердить два разных
фактически настроенных бота/маршрута, независимые DB и локальные Telegram
offset/state; не копировать состояние между машинами и не сбрасывать/replay
Telegram очередь автоматически. Индикатор не является предварительным
запретом запуска и не заменяет приёмку. Секреты и Gateway deployment отдельно.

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
защитой PAPER DB, admission и STOP/TAKE. Менеджер не включает PAPER_AUTO автоматически или LIVE,
не пишет в SQLite и не делает альтернативных прямых systemctl restart/STOP.
Без одобренного конкретного релиза, работающего доверенного SSH маршрута или
подтверждённой quiescence — ожидаемый исход BLOCKED без обхода.

## Граница готовности

GitHub CI покрывает сборку Windows EXE и изолированные контракты запроса.
Реальный проход из GUI, PowerShell и Termius до VPS не считается доказанным
без отдельной приёмки на установленной версии. До разрешённого merge/deploy
этот интерфейс нельзя использовать для рабочего VPS.


### Offline PAPER STOP after an unclean Windows shutdown

If Windows lost power with the Robot durable epoch still RUNNING, normal STOP
and EDITOR_ONLY release remain fail-closed. Do not start the backend just to
repair the epoch, manually modify SQLite or kill unrelated processes.

For an explicitly owner-approved recovery, use the verified compatible source
checkout's `python -m tools.windows_offline_stop` with the **actual installed
PAPER root**, its owner environment and these mandatory parameters:

- `--root`: absolute installed PAPER root (not the editor checkout).
- `--expected-build-sha`: exact clean installed build identity.
- `--expected-database-identity`: expected PAPER database identity.
- `--expected-robot-version` and `--expected-robot-updated-ms`: exact observed stale epoch.

Without `--execute` the utility only proves the recovery predicates. It reserves
the existing lifecycle lock and both exclusive loopback ports; checks the
process census and uses the existing SQLiteStore shutdown predicate with a
writer reservation. The database must already exist with the current schema.
The canonical predicate can refuse evidence which passed a legacy quiescence
probe, including ambiguous APPROVED candidates. An offline recovery is not a
Close All, does not disable Autopilot or alter candidates/orders, and cannot
clear RECONCILIATION_REQUIRED. No runtime is started. Only after separate owner
approval may the exact command run with `--execute` to atomically restore Robot
and Scanner STOPPED. On any refusal or ambiguous result, inspect the durable
epoch again; never retry the mutation blindly. Then independently re-prove
normal release admission. This tool is not an implicit part of release update.


### Последние журналы ПК

Кнопка «Последние журналы» в контуре ПК показывает до 35 последних сохранённых
инцидентов из существующих стандартных архивов PAPER/Robot в явно привязанной
торговой поставке, включая вариант с БД в корне. Это исторические записи, не
текущая готовность, не полный консольный stdout/stderr и не доказательство
эффективной конфигурации работающего процесса. Нестандартные пути архивов не
угадываются. Отсутствие архива или валидных записей не означает отсутствие
ошибок. GUI выводит только фиксированные категории, время и ограниченные
числовые метрики; не копирует исходные сообщения, секреты, идентификаторы или
трассировки. VPS journalctl остаётся без изменений. Никаких запусков, новых
писателей журналов, серверных запросов или изменений торгового состояния.

### Эстафета ПК ↔ VPS и журнал сеанса

Зелёная рамка показывает машину с доказанным ROBOT_RUNNING/READY; кружочек —
независимый выбор машины для ручных команд. Перенос работы не меняет кружочек.
При устаревшем или неизвестном наблюдении зелёная рамка снимается; отсутствие
рамки само по себе не доказывает остановку. Кнопка «Переключить» между маркерами
показывает стрелку от работающей машины к другой только при свежем доказанном
RUNNING/READY на одной машине и полном durable STOPPED на другой.
Общий UNKNOWN/UNAVAILABLE не доказывает STOP. Для обеих установок требуются
совместимые версии с локальным read-only probe; старые версии, совпадающие DB
identity, недоказанный SHA, занятый lifecycle lock, активные listener/owner или
неразрешённая торговая работа блокируют направление. Обычные кнопки не меняются.
После одного явного подтверждения GUI закрепляет маршруты, повторно читает оба
epoch, вызывает штатный полный STOP (без Close All), проверяет его успешный
результат и новый STOPPED epoch, повторно проверяет назначение и исходный контур,
лишь затем вызывает штатный START для ALL. VPS — один сохранённый UUID,
команда не переотправляется при потере ответа. После START проверяются оба
контура. Нет копирования БД, изменения Gateway, дополнительной команды
PAPER_AUTO или автоматического rollback START. Штатные START semantics
не меняются (в том числе различия в Autopilot ПК/VPS). При отказе/неясном
исходе — только новое наблюдение и решение владельца. GUI сериализует свои
команды; это не распределённая блокировка между всеми внешними операторами.
Не запускать другие owner-контроллеры одновременно с эстафетой. Реальная
приёмка на ПК/VPS отдельно.

В «Диагностика» → «Скопировать журнал сеанса» копируются время UTC, выбранный
контур, статические названия нажатых кнопок, подтверждения/отмены, фазы,
классы результатов и известные UUID. Буфер ограничен 2000 записями с явным
счётчиком утраченных старых записей, сбрасывается при закрытии приложения.
Нет сырых ответов API, путей, содержимого полей ввода, буфера обмена, токенов
или других секретов; журнал только локальный и по запросу владельца.
