# CR-SIMULATION-NATIVE-WEDGE-ADMISSION-001 — Исторический Wedge → общий Admission → защищённый SIMULATION вход

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-SIMULATION-NATIVE-WEDGE-ADMISSION-001",
  "title": "Исторический Wedge → общий Admission → защищённый SIMULATION вход",
  "status": "AWAITING_APPROVAL",
  "revision": "1.0",
  "lifecycle_stage": "SPEC",
  "objective": "На эпизоде SAGAUSDT доказать причинный вход и защиту через общие штатные решения Robot в отдельном SIMULATION ledger, либо первый оставшийся отказ; сохранить прежний PAPER путь.",
  "non_goals": [
    "Изменение торговых правил, коэффициентов риска, STOP/TAKE, LIVE, VPS, PAPER runtime, стратегия симулятора или новый исполнитель торговли."
  ],
  "approved_scope": [
    "Владелец 17.12.2026 поручил изолированный исторический прогон и запретил подделку живых квитанций, ослабление защит, merge и VPS. Разрешена подготовка спецификации; предложенный ниже production refactor ещё не утверждён."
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
    "Утвердить точное разделение account/source boundary в production Robot/Admission и сохранение идентичности PAPER. Явные инструментальные/портфельные условия прогона не выдавать за фактический исторический PAPER портфель."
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
      "status": "AWAITING_HUMAN_APPROVAL"
    },
    {
      "id": "CONTEXT",
      "status": "NOT_STARTED"
    },
    {
      "id": "IMPLEMENT",
      "status": "NOT_STARTED"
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
  "current_phase": "SPEC",
  "current_checkpoint": "PROPOSED_SOURCE_ACCOUNT_SEPARATION",
  "implementation_status": "NOT_STARTED_NOT_AUTHORIZED",
  "next_phase": "CONTEXT",
  "next_phase_authorization": "EXPLICIT_OWNER_APPROVAL_OF_REVISION_1_0",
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
