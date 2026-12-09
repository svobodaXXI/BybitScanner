# CR-MONOLITH-GITHUB-DIAGNOSTIC-001 — Двусторонний мост

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-MONOLITH-GITHUB-DIAGNOSTIC-001",
  "title": "Двусторонний мост — изолированный протокол диагностики",
  "governance_type": "DESIGN_TO_IMPLEMENTATION_CHANGE_REQUEST",
  "status": "IN_PROGRESS",
  "revision": "1.4",
  "lifecycle_stage": "IMPLEMENT",
  "objective": "Сократить ручные PowerShell-шаги: запрос диагностики через GitHub → фиксированное read-only наблюдение → проверяемый коррелированный ответ.",
  "non_goals": [
    "Прямой SSH, произвольные команды, новый исполнитель релизов, торговые полномочия."
  ],
  "approved_scope": [
    "06.12.2026: фиксированная read-only операция paper_activity для обезличенных счётчиков PAPER (продолжение владельца «э»); merge, выпуск и приёмка отдельно.",
    "Офлайн прототип и интегрированный диагностический цикл: строгий протокол, независимые Ed25519 ключи, переиспользование observe(), durable journal, ограниченный GitHub transport и проверка повторной доставки. Подготовка изолированного host wiring и независимого issuer; реальная активация только после защитных ворот."
  ],
  "prohibited_scope": [
    "Любая активация VPS до отдельного разрешения и закрытия защитных ворот; публичный комментарий не является полномочием; LIVE, START, STOP, UPDATE, SQL и торговые мутации."
  ],
  "authoritative_references": [
    "AGENTS.md",
    "DOCUMENTS/WORKSTREAM_COORDINATION.md",
    "GitHub coordination #1077",
    "RISK-MONOLITH-01"
  ],
  "context_scope_paths": [
    "tools/github_status_reporter.py",
    "tools/vps_owner_control.py"
  ],
  "context_test_paths": [
    "tests/test_github_status_reporter.py"
  ],
  "external_reference_inspiration": [],
  "context_findings": [
    "Наблюдатель уже доставил первый отчёт в #1212; обратный маршрут существует; текущий формат не доказывает подлинность и не принимает запросы."
  ],
  "approved_decisions": [
    "Сначала изолированная диагностика, никаких runtime mutations; GitHub только транспорт; раздельный доверенный издатель запросов и подписант ответов; Ed25519 из существующей зависимости."
  ],
  "unresolved_decisions": [
    "Владелец поручил минимальную активацию при выполнении обязательных защитных ворот. Требуются CI, защищённая настройка ключей и issuer environment, доказательство доставки новым токеном, exact-SHA release и коррелированный реальный roundtrip."
  ],
  "acceptance_criteria": [
    "Изолированный signed roundtrip с точным request ID и digest; отклонение подмены, устаревания, неправильного назначения, неразрешённого действия и повтора до чтения API.",
    "После отдельной активации: настоящий запрос и проверяемый ответ без PowerShell владельца; до этого runtime acceptance pending."
  ],
  "verification_requirements": [
    "Existing PAPER maintenance CI includes protocol and observer regressions. No live IO in tests."
  ],
  "risks": [
    "RISK-MONOLITH-01 remains OPEN. Rotation, independent key pinning and replay/durable delivery evidence required before activation."
  ],
  "rollback_boundaries": [
    "Пока только неактивный код; existing observer, service files, owner monolith, trading unchanged."
  ],
  "implementation_phases": [
    {
      "id": "TASK",
      "status": "COMPLETED"
    },
    {
      "id": "SPEC",
      "status": "COMPLETED_HUMAN_APPROVED"
    },
    {
      "id": "CONTEXT",
      "status": "COMPLETED"
    },
    {
      "id": "IMPLEMENT",
      "status": "IN_PROGRESS"
    },
    {
      "id": "VERIFY",
      "status": "NOT_STARTED"
    },
    {
      "id": "RECORD",
      "status": "NOT_STARTED"
    }
  ],
  "current_phase": "IMPLEMENT",
  "current_checkpoint": "ISOLATED_HOST_WIRING_AND_ISSUER_CI_PENDING",
  "implementation_status": "IN_PROGRESS",
  "next_phase": "VERIFY",
  "next_phase_authorization": "OWNER_REQUESTED_MINIMAL_ACTIVATION_SUBJECT_TO_GATES",
  "related_commits": [
    {
      "phase": "BASELINE",
      "commit": "fa5925b6d75c644049e066ceb358373e82fcfc52"
    }
  ],
  "repository_sync": {
    "branch": "stable/adfb50b-forward",
    "baseline_local_head": "fa5925b6d75c644049e066ceb358373e82fcfc52",
    "status": "GITHUB_FIRST"
  },
  "amendment_history": [
    {
      "revision": "1.0",
      "reason": "Owner authorized development of the bidirectional bridge, not activation.",
      "date": "2026-11-22"
    },
    {
      "revision": "1.1",
      "reason": "Consolidate durable journal, bounded transport and authenticated cycle into one development delivery; runtime activation remains prohibited.",
      "date": "2026-11-22"
    }
  ]
}
```
<!-- CHANGE_REQUEST_METADATA_END -->

## Границы первого этапа

Транспорт GitHub не является доверенным. Запрос содержит только version, operation=observe, audience, request_id, issued_at, expires_at. Срок жизни не более 300 секунд; независимый доверенный issuer подписывает канонический формат. На VPS проверяется заранее доверенный публичный ключ; отдельно подписывается ответ, привязанный к полному digest запроса. Только существующий allowlist наблюдателя, не произвольный URL/команда. Не считать этот отчёт торговой authority или атомарным снимком DB.

В офлайн-прототипе доверенные ключи, часы, источник наблюдений и атомарная резервация передаются явно. Нет запускаемого процесса, runtime wiring, чтения токена или автоматического сетевого обращения. Тестовая резервация не доказывает долговечность. Следующий этап — реальный защищённый транспорт с независимым issuer, pinned keys, durable request/response ledger, bounded polling, rate limits, kill switch и отдельным owner opt-in; не подключать до закрытия RISK-MONOLITH-01. Этап релизов вызывает только существующий монолит после отдельной owner authority, не входит в этот PR.

## Единая поставка диагностического контура

Протокол #1230 объединяется с отдельным журналом подписанных запросов и ответов, атомарной записью до observe(), ограниченным опросом #1212 и восстановлением доставки после неопределённого POST. Повтор публикации возможен только теми же подписанными байтами; дедупликация по request ID и digest. При прерывании между резервированием и сохранением ответа повторное наблюдение запрещено; потерянный результат не выдаётся за доказанный. Просроченные ответы проверяются как исторические, не как текущий статус. Неотправленные ответы не удаляются. Тесты не используют реальные ключи, сеть или торговый runtime. Реальная активация, ротация токена, доверенный issuer, защищённый key/release pinning и гарантированный интервал запуска остаются отдельными защитными воротами.

## Минимальная активация (22.11.2026)

Отдельная ветка diagnostic-issuer создаётся **только из проверенного интегрированного релиза**, после review и merge. Запрос инициируется обновлением единственного файла .github/diagnostic-request.json (request_id, issued_at, expires_at). Workflow запускается только push в эту ветку, не issue_comment, не PR. Новый Issues-only токен наблюдателя не должен иметь Contents/Actions/Workflows write. Доверенная Contents-write сторона и защищённый GitHub Actions environment bybitscanner-diagnostic-issuer — независимый issuer; секрет DIAGNOSTIC_ISSUER_SEED только в environment, разрешённая deployment branch только diagnostic-issuer, без доступа из PR/других веток. Любой, кто может изменить код на доверенной ветке, входит в доверенную issuer boundary; не выдавать это за изоляцию от владельца репозитория. Проверить настройки и реальное срабатывание workflow, не считать GitHub-коннектор способным trigger до evidence.

Одноразовая настройка: независимые Ed25519 seed (issuer в environment, responder только VPS), public pins в .github/diagnostic-public.json (audience, issuer_public, responder_public), root-only 0700 каталог /etc/bybitscanner/github-diagnostic и 0600 config.json (enabled, release_sha, audience, issuer_public, responder_seed). Ни private seed, ни PAT не публиковать. Реальный VPS exact-SHA pin и отдельный durable journal: tools.github_diagnostic_runtime --initialize только впервые; отсутствующий/повреждённый прежний journal не восстанавливать автоматически. Включение только через tools.vps_owner_control -> tools.paper_maintenance github-diagnostic-enable. Таймер 30 секунд после завершения, один observe за цикл, GitHub endpoint фиксирован. Kill switch: root-controlled enabled=false, polling не выполняет IO; для отключения таймера root/systemd без затрагивания торговых служб. При смене release SHA наблюдение fail-closed до подтверждённого обновления pin. Автоматизация lifecycle key/release pin отложена. Принимается только настоящий signed roundtrip, в котором ответ проверен по заранее закреплённому public key и digest запроса; unsigned status не заменяет это. Состояние существующего observer не является доказательством закрытия RISK-MONOLITH-01.


## Продолжение существующего диагностического pin при UPDATE

Предлагаемое изменение после доказанного signed roundtrip: при штатной owner-authorized Gitless установке точного stable SHA использовать уже вызываемую из монолита подготовку units для ограниченного локального продолжения существующего opt-in. Не создавать нового исполнителя релизов. В root-only конфигурации атомарно менять исключительно release_sha, только если защищённые old.json/target.json, неизменённый target manifest, canonical STOP confirmation и полный installed-release verification доказывают прямой переход от прежнего pin. Проверить защищённый journal без его изменения, pinned sources и неизменность обоих диагностических unit-файлов в старом/новом manifest и на хосте. Использовать существующий release lock и journal lock. Disabled/unconfigured оставлять без изменений. Не активировать или перезапускать таймер, не менять ключи, token, audience или replay receipts. При неизвестности — pin не продвигать, диагностический контур остаётся fail-closed; ограниченный timeout и отдельный статус не меняют существующие PAPER readiness/STOP/START gates. Пропуск промежуточного pin и произвольные исключительные handoff не получают автоматической authority. Узкое исключение для доказанного deferred STOP описано ниже. Требуются CI и отдельное разрешение на merge/deploy; после первого штатного UPDATE — новый подписанный запрос и независимая проверка ответа с новым build SHA, без ручного repin. До этого эксплуатационная приёмка продолжения не доказана.

## Подписанное чтение исхода существующей owner-операции (предложение)

Следующий ограниченный шаг после доказанного roundtrip #1236: расширить тот же протокол V1 строго типизированной read-only операцией `owner_status`. Старый `observe` сохраняет прежнюю схему, подпись и работу с существующим журналом, без переподготовки ключей. Дополнительные поля только `owner_request_id` (32 hex), `owner_action` (фиксированный allowlist существующих verbs), `target_sha` (40 hex). Новый diagnostic request_id — независимый от UUID монолита. До обращения к systemd обязательны прежние signature/audience/TTL/durable reservation gates. Вызов только `systemctl show` существующего точного unit UUID через общий reader `tools.vps_owner_control`; сверяется полная identity Description (action и 40-character SHA), короткий SHA и неизвестный unit не доказывают исход. Снимок ответа: запрошенная identity, `state`, ограниченный `result`, `exit_code` (null при неизвестности/выполнении) и `postcheck`. FINISHED_OK для UPDATE/update-take-closed отдельно проверяется существующим read-only `verify_update`; при отсутствии доказательств postcheck BLOCKED. Актуализация 22.11.2026 (#640): для START/update-and-start — существующий read-only `verify_start`, `VERIFIED_PAPER_READY` только при доказанных текущих postconditions точного PAPER релиза; иначе BLOCKED. Для остальных успешных действий NOT_APPLICABLE. Ранее подписанные START receipts с NOT_APPLICABLE остаются читаемыми, но не доказывают готовность PAPER. Никаких произвольных команд, сырых stdout/stderr, origin, DB identity, секретов, журналов сделок, повторного submit/start/stop/reconcile. Дополнительные reader sources проверяются на точный защищённый release pin перед импортом. Новый запрос имеет собственную подпись и использует существующие ограничения, журнал, историческую проверку и доставку. Обновить только проверенные issuer/protocol blobs в доверенной ветке после согласованного merge; затем отдельно разрешённый ordinary UPDATE и signed UUID outcome на реальном хосте. RISK-MONOLITH-01 и owner-only acceptance сохраняются. UNPROVEN не даёт полномочий на повтор операции.


Подтверждение полного START переиспользует #1247/#1249: сверка точного установленного SHA, канонической PAPER readiness, сохранённых импульсных флагов фактического Backend (если явно заданы). Существующий `owner_status` остаётся read-only, без новой операции или права на START. Подписанный результат не разрешает повторный submit. До отдельного согласованного релиза и фактического signed roundtrip — runtime acceptance pending. Обновление доверенного verifier/issuer protocol после merge сохраняет ключи, audience, журнал и прежние NOT_APPLICABLE receipts.

## Защищённое продолжение после deferred STOP (28.11.2026)

Владелец разрешил разработку сохранения моста при доказанных исключительных переходах без ослабления защитных ворот. Первый ограниченный срез по #1291: тот же точный target и непосредственный predecessor, существующий STOP intent и все три канонические неизменяемые квитанции `deferred`, `continuation-invoked`, `completed` для known natural drain. Использовать существующий reader квитанций после полной проверки установленного релиза и проверки его защищённого blob. Отсутствующая, повреждённая или конфликтующая ordinary/deferred квитанция, иной SHA, изменённые units, недоказанный журнал или пропуск pin остаются отказом. Не синтезировать ordinary STOP confirmation; не выдавать новые полномочия STOP, release или trading. Остальные исключительные маршруты не включены в этот срез. Отдельная приёмка: CI позитивного и отрицательных сценариев, review, named PR merge и отдельно разрешённый релиз, затем подписанный observe без ручного repin. Исторический подтип квитанции перехода 9d88a1f8 → 64a30dea на VPS пока не подтверждён независимо. RISK-MONOLITH-01 остаётся OPEN. Отказ моста не меняет readiness PAPER.

## Продолжение после смены цели отложенного релиза (03.12.2026)

Инцидент #1291: a19c9a19 → отложенный 9ed4ceab → установленный e0996d39; штатный Close All, подтверждённая quiescence, FINISHED_OK/VERIFIED_PAPER_READY, но DIAGNOSTIC_PIN_STATUS=MISMATCH. Расширить только read-only проверку преемственности opt-in: непосредственный predecessor из защищённого old.json должен совпадать с прежним pin, successor — с установленным и полностью проверенным manifest. Переиспользовать protected STOP intent и deferred receipt прежней цели, точные парные unsealed-paused invoked/completed receipts с теми же predecessor/prior/successor, protected units.json, существующие lock, journal и pinned reader. Не принимать конфликтующий STOP или same-target continuation, неоднозначный prior, пропуск промежуточного установленного pin, отсутствующие или повреждённые квитанции. Не создавать новых квитанций, не изменять существующие lifecycle/STOP/START/trading gates, ключи, journal, units или токен. Проверка не требует PAPER STOP; merge/release/activation и реальное восстановление текущего VPS отдельно. CI позитивных/отрицательных сценариев и фактические host receipts/signed roundtrip необходимы до приёмки.

## Защищённое legacy PAUSED продолжение без deferred receipt (04.12.2026)

Инцидент #1291: f02a5ebc → прерванный fde324e5 → 9adb1cbd, UUID 4bd19e80a6f24daeb107c93f825e641a, FINISHED_OK/VERIFIED_PAPER_READY; PIN остался на непосредственном predecessor f02a5ebc. На VPS подтверждены обе unsealed-paused квитанции и отсутствие deferred. Канонический legacy PAUSED путь выдаёт эту пару без deferred; диагностический reader обязан принимать только точную защищённую пару при исходном STOP intent, отсутствии обычного подтверждения и конфликтующих квитанций, проверенном old/target/units, полном installed manifest и существующих locks/journal/pinned sources. Если deferred существует, проверять его как прежде; повреждённый deferred остаётся отказом. Никаких новых STOP/START полномочий, ослабления торговых защит, изменения ключей, токенов, units или журнала. Приёмка: регрессии legacy PAUSED и негативные проверки; текущий PIN восстанавливать отдельно с точной owner authority без остановки PAPER; после восстановления — независимый signed roundtrip и последующий штатный release continuity proof. Не считать CI эксплуатационной приёмкой.


## Обезличенная торговая диагностика PAPER (06.12.2026)

Продолжение владельца «э» после единственного названного следующего шага: автоматизировать передачу обезличенных счётчиков Admission, ордеров и сделок. Использовать отдельную подписанную операцию `paper_activity` существующего V1; запрос не задаёт счёт, интервал, SQL, путь или команду. Фиксированное часовое полуоткрытое окно, максимум 2000 решений Admission, явный признак truncation; счётчики PAPER_AUTO ALLOW/WAIT/прочие и три причины WAIT, LAST_ATTEMPT_TRADE_UNPROVEN, APPROVED, текущие активные ENTRY LIMIT, новые записи Robot trades и открытые PAPER-позиции. При недоказанной идентичности/недоступности возвращать только UNKNOWN, не нули. Точные сборка и интервал в подписанном отчёте; окна могут охватывать предыдущие релизы, счётчики не доказывают причинность. Только существующие методы SQLiteStore в одном read-only snapshot вне сериализованного торгового owner; bounded read, сверка build/DB/process по существующей health до и после. Исключить суммы, P&L, тикеры, ID, произвольные поля/ошибки; старые observe/owner_status и журнал/ключи/таймеры неизменны. Источник разрешения и граница работы: #1077 comment 7447725732. Только отдельная ветка/PR до CI и разрешённого merge/release; защищённую issuer-ветку обновлять отдельно только из проверенной поставки, не переиздавать запросы и не менять ключи. Реальный roundtrip и личная приёмка владельца обязательны.


## Ротация заполненного канала (08.12.2026)

#1212 достиг 2500 комментариев; GitHub API подтвердил HTTP 403 «Commenting is disabled on issues with more than 2500 comments». После продолжения владельца «э» подготовить фиксированного преемника #1653 только для подписанных запросов/ответов, а статусные отчёты вынести в #1654. #1212 сохраняется как архив. Это ручная проверяемая ротация адресов, не автоматическое создание задач или произвольный endpoint. Не менять ключи, audience, TTL, формат, allowlist, защищённый журнал и действующие replay/delivery gates. Старые pending receipts сохраняют существующие ID и подписанные байты. После review и отдельного merge/release синхронизировать только проверенные изменённые issuer/transport blobs в доверенной ветке diagnostic-issuer; затем получить новый коррелированный signed roundtrip и проверить обычный отчёт в #1654. Никаких новых торговых полномочий, остановок ради диагностики, сброса журнала или удаления старых комментариев. При следующем приближении к лимиту — отдельная контролируемая ротация, без изменения адреса входящим запросом. До реального доказательства доставки канал не считать восстановленным.
