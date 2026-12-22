# CR-LOCAL-INTERRUPTED-STOP-RECOVERY-001 — Штатное восстановление прерванного STOP на Windows

Status: IMPLEMENTED_OWNER_APPROVED (патч разрешён и принят владельцем в рабочем дереве, без commit)  
Baseline: `main` @ `7c869a821976650c2048fc1abcdf170865aa5751` (правки незакоммичены)  
Scope: PAPER Robot v0.1, owner STOP-инструмент `tools.stop_robot_runtime` на Windows-хосте владельца. LIVE, MIRROR, VPS/deploy, runtime start/stop — вне полномочий CR.

## Objective

Дать штатный (без ручных one-shot квитанций release-координатора) путь завершения прерванного STOP: durable эпоха `ROBOT_STOPPED/RECONCILIATION_REQUIRED` с причиной ровно `_INTERRUPTED_STOP_SYNC_REASON` (15-секундный read timeout ответа `synchronize-pending-entries`, см. `DOCUMENTS/RUNTIME_KNOWN_FAILURE_FAST_PATH.md:387`). Повторный запуск обычного owner STOP (`python -m tools.stop_robot_runtime all`) теперь сам завершает такой STOP вместо блокировки «Robot state … requires the PAPER backend».

## Decision

Reuse-first, минимальный патч. Новая ветка `_run` `elif state == STOPPED_REQUIRED` вызывает `_recover_interrupted_stop()`, который:

1. Читает полный durable эпоха (`read_robot_runtime_epoch`: mode, recovery_status, reason, version, updated_at_ms) и принимает только `ROBOT_STOPPED/RECONCILIATION_REQUIRED` с `reason == _INTERRUPTED_STOP_SYNC_REASON`. Любая другая причина REQUIRED — прежний fail closed.
2. Повторяет существующие owner-гейты: `_require_scanner_stopped()`, `_require_autopilot_off()` (в `_run` до ветки уже пройдены freeze autopilot / scanner stop и identity-пробы).
3. НЕ реплеит потерянный POST как факт: заново вызывает канонический `POST /api/robot/synchronize-pending-entries` и требует от самого бэкенда affirmative-доказательство: `status 200`, `ok is True`, и оба поля `unresolved_candidate_ids` и `still_pending_protection` присутствуют, строго типа `list` и ровно `[]`. Отсутствие ключа, `None`, неверный тип или непустой список — fail closed «runtime kept alive», durable состояние не меняется.
4. Только после этого вызывает существующий `complete_interrupted_stop_after_sync_failure(expected_epoch=epoch)`, который сам через `complete_interrupted_robot_stop(expected_version, expected_updated_at_ms)` проверяет неизменность эпоха и атомарно переводит в `ROBOT_STOPPED/ROBOT_STOPPED` при `reason=None`.
5. Постусловие в `_run`: повторное чтение durable состояния обязано дать `ROBOT_STOPPED/ROBOT_STOPPED`, иначе блокировка. Далее штатные protection-quiescence и shutdown Backend/Telegram.

## Границы полномочий (явные non-goals)

- Никаких новых STOP/START-полномочий, replay неоднозначных мутаций, Market-ордеров, отмены protection.
- Не ослабляются: STOP-отказ при OPEN Robot ownership, known-drain продолжения, dual-orphan handoff, legacy exact-PID fallback, идентичность PAPER БД.
- `continue_interrupted_stop_after_sync_failure` (release-координатор с one-shot квитанциями) не изменён и остаётся отдельным маршрутом; его инвариент «synchronize POST never sent again» сохранён.
- Нет commit/push/deploy/runtime/LIVE/MIRROR действий; приёмка — регрессионные тесты плюс будущее owner-подтверждение (по AGENTS.md owner-only acceptance).

## Fail-closed контракт

- Причина эпоха ≠ `_INTERRUPTED_STOP_SYNC_REASON` → блок, сверка не вызывается.
- Эпох изменился (другой version/updated_at) → `complete_interrupted_stop_after_sync_failure` отклонит.
- Тайм-аут/недоступность/отказ сверки, неполная форма ответа, непустые списки → блок без durable mutation.
- Completion без постусловия `ROBOT_STOPPED/ROBOT_STOPPED` → блок.

## Verification (выполнено, venv `C:\BybitScanner\venv`)

- `tests/test_stop_robot_runtime.py::InterruptedStopRecoveryTests` — 8 тестов + 6 сабтестов, все pass: успешное восстановление после доказанной сверкой безопасности (шаг `robot:interrupted-stop-completed`, без `robot:stop`); отказ при неточной причине; fail closed на непустых `unresolved`/`still_pending_protection`; fail closed на отсутствии/`None`/строке/словаре полей; fail closed на неизвестном исходе сверки; блокировка недоказанного completion; юнит `read_robot_runtime_epoch`.
- Весь `tests/test_stop_robot_runtime.py` — 142 passed; ровно 11 предсуществующих падений `LegacyPaperQuiescenceTests` (подтверждены на чистом baseline через `git stash`, к патчу не относятся).
- `tests/test_robot_control.py` — 57 passed + 4 сабтеста (канонический `complete_interrupted_stop_after_sync_failure` не затронут).

## Известные ограничения Windows

- `tests/test_paper_interrupted_stop_recovery.py` не коллектируется на Windows (импорт `fcntl` из VPS-модуля `tools.vps_gitless_release_activate`) — предсуществующее состояние; VPS release-маршрут этого CR не касается.
- Legacy exact-PID fallback и SQLite writer barrier существуют только на Windows (issue #627); новая ветка ими не пользуется и их поведение не меняет.
- Сверка использует `MUTATION_TIMEOUT_S = 15` с одной попыткой: повторный тайм-аут остаётся блокировкой до следующего owner-запуска (by design, no retry of ambiguous mutation).

## Facework

- `task start` PASS: TASK `20261222T025835Z-07c88e17c80b`, scope = changed paths (ветка `monolith/p0-stopped-recovery` опубликована на origin с разрешения владельца перед start — иначе фасад блокируется отсутствием origin mirror).
- `task finish` FAIL (2026-12-22): единственный failed check — `focused-test:test_stop_robot_runtime.py`; в изолированной verification-worktree ровно те же 11 предсуществующих тестов `LegacyPaperQuiescenceTests` падают с `PermissionError [WinError 32]` на cleanup временных sqlite (на baseline в основном worktree те же 11 падают assertion-ошибками). К патчу CR относящиеся 8 тестов `InterruptedStopRecoveryTests` (включая 6 новых сабтестов) в этом же прогоне проходят. PASS-чек фасада требует зелёный модуль целиком — без ремонта этих внесенных дефектов (вне полномочий CR) квитанция невозможна.

## Changed paths

- `tools/stop_robot_runtime.py` — `read_robot_runtime_epoch`, `robot_epoch` callback, `_recover_interrupted_stop`, ветка в `_run`, константа `STOPPED_REQUIRED`.
- `tests/test_stop_robot_runtime.py` — `FakeRuntime` (sync reply/epoch), класс `InterruptedStopRecoveryTests`.
