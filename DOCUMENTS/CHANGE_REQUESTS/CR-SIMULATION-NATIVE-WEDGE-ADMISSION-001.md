# CR-SIMULATION-NATIVE-WEDGE-ADMISSION-001 — Исторический Wedge → общий Admission → защищённый SIMULATION вход

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-SIMULATION-NATIVE-WEDGE-ADMISSION-001",
  "title": "Исторический Wedge → общий Admission → защищённый SIMULATION вход",
  "status": "BLOCKED",
  "revision": "1.0",
  "lifecycle_stage": "VERIFY",
  "objective": "На эпизоде SAGAUSDT доказать причинный вход и защиту через общие штатные решения Robot в отдельном SIMULATION ledger, либо первый оставшийся отказ; сохранить прежний PAPER путь.",
  "non_goals": [
    "Изменение торговых правил, коэффициентов риска, STOP/TAKE, LIVE, VPS, PAPER runtime, стратегия симулятора или новый исполнитель торговли."
  ],
  "approved_scope": [
    "Владелец 17.12.2026 поручил изолированный исторический прогон и запретил подделку живых квитанций, ослабление защит, merge и VPS.",
    "17.12.2026: владелец явно утвердил CR v1.0, HEAD cd0cd8c0e277efa8cd3d6637ce8c623d36c9dff5; реализация и исторический прогон без изменения PAPER, merge и VPS."
  ],
  "prohibited_scope": [
    "Подмена SIMULATION на paper, выставление фиктивного live READY/source receipt/REST ACK, переход к записи ордера без полного проверенного Admission, ручной SQL, внешние торговые API, изменение или обход текущих PAPER защит."
  ],
  "authoritative_references": [
    "AGENTS.md",
    "DOCUMENTS/SIMULATOR_V2_INTEGRATION_NOTE_20261109.md",
    "DOCUMENTS/PROJECT_CONTRACTS.md",
    "terminal/application/robot_admission.py",
    "robot_entry_limit.py",
    "terminal/market_data/passive_box_replay.py",
    "research/simulator_v2/robot_sandbox.py",
    "research/simulator_v2/wedge_historical_market.py",
    "research/simulator_v2/wedge_historical_admission.py",
    "GitHub PR #1803, comment 7811096591"
  ],
  "approved_decisions": [
    "Единственный SIMULATION ledger simulation:<run-id>; native policy, risk, ownership, STOP/TAKE; live gates fail closed; нет merge или VPS."
  ],
  "unresolved_decisions": [
    "SAGAUSDT: исходная M1 закрывается 1789760700000, approval 1789760691479 (−8521 ms). Native proven_pattern_entry None at approval, positive at decision. Нужна фактическая provenance original campaign либо другой кандидат с причинным подтверждением. Не переставлять historical approval, не создавать резерв задним числом. Отдельная SIMULATION portfolio/equity и executor интеграция не завершена."
  ],
  "acceptance_criteria": [
    "Исторический source-proof отдельного типа с pinned архивами, символом, snapshot hash, revision, run identity, causal cutoff; отклонение будущих событий, нарушенной последовательности/хэша, stale quote, отсутствующего подтверждения.",
    "PAPER entrypoint и live receipt validation остаются неизменными по поведению; исторический источник не принимается PAPER/LIVE ни при каких параметрах, SIMULATION не получает native live authorization.",
    "Штатная source-neutral policy проверяет геометрию, импульс, цену, риск, RR, портфель, ownership и reentry в текущей транзакции; общий защитный lifecycle, только виртуальный exchange; при отсутствии любой обязательной предпосылки — отказ до записи entry intent/ордера.",
    "Реальный pinned SAGAUSDT: журнал входного решения, изолированной резервации, ордера, виртуального исполнения и подтверждённых STOP/TAKE либо точный первый отказ; явно указаны исследовательские условия, не выдавать за actual historical PAPER или owner acceptance."
  ],
  "verification_requirements": [
    "Targeted positive/negative tests for SIMULATION, production PAPER regression on original valid/invalid receipt/quote, account isolation and no execution effect on rejection, no private API/network, causal virtual receipts and STOP/TAKE finalization. Actual archive replay and exact evidence."
  ],
  "risks": [
    "Account/source contract crosses production Admission and may alter PAPER behavior if shared logic extraction incorrect; require behavior parity and no permissive fallback. Archive publication clocks are not actual host receipt times; cannot prove external order queue, historical risk balance or a real fill."
  ],
  "rollback_boundaries": [
    "Until separately approved merge/release, changes only draft branch; unchanged deployed production, no remote trading mutation. Stop if code parity or isolation cannot be proven."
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
      "status": "PARTIAL_ACCOUNT_SOURCE_SEPARATION"
    },
    {
      "id": "VERIFY",
      "status": "BLOCKED_AT_ORIGINAL_CAMPAIGN"
    },
    {
      "id": "RECORD",
      "status": "NOT_STARTED"
    }
  ],
  "current_phase": "VERIFY",
  "current_checkpoint": "SAGA_SOURCE_CANDLE_NOT_CLOSED_AT_APPROVAL",
  "implementation_status": "PARTIAL_IMPLEMENTATION_VERIFIED_BLOCKED_BEFORE_CAMPAIGN",
  "next_phase": "RECORD",
  "next_phase_authorization": "REQUIRE_ACTUAL_HISTORICAL_CAMPAIGN_PROVENANCE_OR_NEW_CAUSAL_EPISODE",
  "related_commits": [
    "e94c37d38475dfa29855fa0d8bfc56743aff67f2"
  ],
  "amendment_history": [
    {
      "revision": "1.0",
      "reason": "Фактические блокеры native account/source на #1803; economics native preview positive.",
      "date": "2026-12-17"
    }
  ]
}
```
<!-- CHANGE_REQUEST_METADATA_END -->

## Доказательство необходимости

На SAGAUSDT, decision 1789761321647, архивный L2 1789761321572, u=18542538, seq=177701662485: bid 0.025514, ask 0.025517, ask depth 216, frozen boundary 0.025509747967479676. Вызвана оригинальная `_boundary_impulse_protection` на точной причинной ask: STOP 0.025134245, TAKE 0.02837297642276422800, net RR 6.834494745290381660881529055 при floor 2, loss/base 0.0004131457470. Tick 0.000001 — явное исследовательское предположение, не доказанные historical instrument terms. Это только read-only economics preview, не Admission и не ордер/исполнение. Исторический risk/portfolio и lineage не доказаны. #1803 зафиксировал COMMIT_RESERVATION_RUNTIME_NOT_READY и отсутствие native live receipt.

## Предлагаемая минимальная граница реализации

Разделить source/account-specific проверку и общую policy внутри текущего Admission/entry path. Оригинальный PAPER wrapper оставляет обязательными exact live receipts, PAPER runtime и coverage; никакого флага, который превращает архив в live proof. Для SIMULATION — отдельная точка входа с закрытой run-private accounting boundary, historical source proof, отдельной семантикой coverage и явными ограничениями портфеля; нельзя вызвать через PAPER executor. Переиспользовать общую проверку и durable ownership/risk transaction; не реализовывать параллельную стратегию. Выполнение только через существующий VirtualExchange/VirtualAccount и штатный STOP-first lifecycle. Без полного доказательства обязательных условий или корректного размера — отказ без side effect. Не менять формулы или thresholds. Минимальный diff определяет проверенный контекст; невозможность сохранить parity — блокер, а не повод снять защиту.

## Реализация и доказанный отказ (17.12.2026)

Разделены общие read-only preconditions Wedge Admission и PAPER wrapper; отдельный архивный proof привязан к SIMULATION account, source snapshot, revision, causal times и хэшам архивов. Live quote отклоняет этот тип. Native campaign proposal выполняется на исходном approval в rollback-only transaction. На SAGAUSDT native proven_pattern_entry не подтверждает закрытый источник: approval 1789760691479, close 1789760700000, delta −8521 ms. На времени импульса (1789761321647) proof уже положительный, но это не даёт ретроактивного права на первую попытку. Первое препятствие — SIMULATION_INITIAL_CAMPAIGN_UNPROVEN / SOURCE_CANDLE_NOT_CLOSED_AT_APPROVAL. Фактический PAPER campaign/approval provenance отсутствует в переданном архиве; не считать это доказанным дефектом live Scanner. На тестовой корректно закрытой формации общие ownership/lineage/reentry checks проходят, native campaign risk 4.55 USDT; portfolio collector всё ещё явно PAPER-only и отказывает. Вход/intent/STOP/TAKE не создавались; rollback не оставляет резерва. Полноценный SIMULATION Admission/executor не реализован. PAPER wrapper не получил нового разрешительного маршрута.
