# Архив: Telegram на VPS — сетевое доказательство 30.10.2026

**HISTORICAL / SUPERSEDED — НЕ использовать как инструкцию восстановления или доказательство текущего состояния.**

Действующий маршрут: VPS → существующий Cloudflare Worker `bybitscanner-gateway` → Telegram Bot API напрямую. Каноническая инструкция: [deploy/telegram_gateway/README.md](../deploy/telegram_gateway/README.md).

Маршрут через Vercel исключён [PR #964](https://github.com/svobodaXXI/BybitScanner/pull/964) 09.11.2026. Владелец [19.11.2026](https://github.com/svobodaXXI/BybitScanner/issues/684#issuecomment-6998160892) подтвердил отказ от Vercel; [production evidence](https://github.com/svobodaXXI/BybitScanner/issues/684#issuecomment-6998764374) показало прямые обращения Worker к Telegram. Не восстанавливать старую цепочку, не диагностировать текущую недоступность через Vercel и не считать старый HTTP 402 текущей причиной.

## Исторический результат 30.10.2026

- VPS на `d1329214ad2efe8d862114d39eca2077b6df467f`: PAPER DB integrity OK, позиции FLAT/synced, pending/obligations 0, торговые сервисы остановлены.
- На тогдашнем маршруте владелец подтвердил GET `/health` с VPS, получение текста «Gateway test» и PNG «Gateway PNG test». Inline-кнопки/callback и полный Scanner/PAPER E2E этим не доказаны.
- Старый SOCKS на `127.0.0.1:10809` был недоступен. Это историческое состояние, не текущий результат проверки.
- На 30.10.2026 зафиксировано попадание Gateway shared secret на скриншот; владелец тогда отказался от ротации. Не считать риск устранённым без отдельного подтверждения.

Исходный исторический отчёт сохранён в Git-истории этого файла. Устаревшие команды и инструкции исключены из текущей версии; действующие auth, secret handling, single-consumer, owner approvals, PAPER/LIVE и STOP/TAKE контракты сохраняются. Никакой новый деплой, отправка, перезапуск или торговое действие не разрешены этой архивной записью.
