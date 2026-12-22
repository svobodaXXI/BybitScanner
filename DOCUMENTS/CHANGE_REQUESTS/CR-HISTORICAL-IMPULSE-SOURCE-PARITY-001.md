# CR-HISTORICAL-IMPULSE-SOURCE-PARITY-001

Harness: 20261222T202842Z-eed922432f89

## Проблема

`ModeledRecentREST` (SIMULATION flow) не поддерживает `/v5/market/kline`, поэтому
read-only сертификация источника импульса падает с `SOURCE_ATTEMPT_ERROR`
вместо воспроизводимого диагностического факта.

## Изменение (минимальный патч)

- `ModeledRecentREST` обслуживает `/v5/market/kline` из проверенных
  `HistoryChunk.candles` с отсечением формирующейся минуты по виртуальному
  времени (`clock_ms // 60_000 * 60_000`). Все payload помечаются
  `simulation_provenance: MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT`.
  `SimulationFlowDriver` принимает опциональный `history=`.
- Запрет ложной сертификации modeled REST-фактов как независимых биржевых
  доказательств — оба пути: `certified_snapshot` и
  `join_box_l200_certified_prints` возвращают `None` при наличии маркера
  provenance в recent/kline ответах (`_modeled_rest_facts`).
- Нативный L2-вход (recent-trade exact overlap, `join_box_recent_prints`
  с `simulation_account`) сохранён без изменений.

## Тесты

`tests/test_historical_impulse_source_parity.py` — причинность/происхождение
данных (closed-M1 отсечение по виртуальному времени, provenance, чужой
символ недоступен) и отсутствие ложной сертификации в обоих путях.

## Вне scope

commit/push/merge, runtime, VPS, LIVE, MIRROR. Owner acceptance отдельно.
