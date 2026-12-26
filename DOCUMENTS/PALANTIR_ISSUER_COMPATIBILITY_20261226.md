# Палантир — совместимость доверенного issuer (26.12.2026)

## Проверено в GitHub

- Feature branch `feature/palantir-query-diagnostics`: `tools/github_diagnostic_protocol.py` допускает подписанный `palantir_box_summary`; `tools/github_diagnostic_issuer.py` разрешает выпуск только фиксированного `palantir_box_summary` дополнительно к `paper_activity`; профильный CI успешен на `b653e640`.
- Отдельная действующая ветка `diagnostic-issuer`: `tools/github_diagnostic_issuer.py` допускает явный `operation` только `paper_activity`; её `tools/github_diagnostic_protocol.py` не содержит `palantir_box_summary`. Один лишь перенос allowlist не даст рабочего запроса.
- Workflow `.github/workflows/github-diagnostic-issuer.yml` запускается только при push в `diagnostic-issuer` с изменением `.github/diagnostic-request.json`; среда `bybitscanner-diagnostic-issuer` имеет отдельный секрет подписи. Feature branch не получает эту подпись автоматически.
- На момент проверки не подтверждены: развёрнутый VPS/PC diagnostic reader с новым обработчиком, доверенный installed SHA, защищённый ключ/секрет, и фактический подписанный ответ. CI не является приёмкой runtime.

## Минимальный маршрут без побочных эффектов

1. Сверить точные изменения `github_diagnostic_protocol.py` и `github_diagnostic_issuer.py` между ветками; отдельно проверить отсутствие несовместимых изменений текущих `observe`, `paper_activity`, `owner_status`.
2. В отдельном адресном PR подготовить согласованное обновление **обоих** модулей в `diagnostic-issuer`; не копировать целиком чужую ветку и не переносить trading/runtime-файлы.
3. До публикации запросов подтвердить тестами: подпись `palantir_box_summary`, запрет произвольного `operation`/SQL, верификация ответа и replay protection.
4. Реальный запрос возможен только после отдельного разрешения владельца на изменение доверенной ветки и проверки доступности авторизованного reader с установленным совместимым release. Не запускать runtime, не активировать сервисы, не публиковать запросы и не менять PAPER/LIVE authority на основании этого документа.

## Принцип данных

Только существующий `robot_candidates` и `SQLiteStore.summarize_recent_robot_auto_decisions` в проверенном read-only snapshot; без новых таблиц, параллельного дневника, подсчёта позиций или PnL.
