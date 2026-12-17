"""Read-only PAPER capital facts for SHADOW, never a trading allocator.

One Robot idea = one full RO. Manual working LIMITs are independent obligations.
Fill identity merges the filled and pending portions; ambiguous reductions are
unknown, never assigned to a convenient lot. Unresolved SHADOW selections stay
reserved across restart/OFF until a linked real idea proves terminal and flat, or
a durable source-terminal event of the same signal identity (A3-R3b sidecar store)
proves it ended while no physical obligation remains on its symbol.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
import threading
from decimal import Decimal, ROUND_CEILING
import sqlite3
from pathlib import Path
from typing import Iterable

from robot_state_machine import TRIANGLE_PATTERNS, HEAD_SHOULDERS_PATTERNS
from terminal.domain.models import Category, PositionKey, TradingAccountId
from terminal.persistence.sqlite_store import (
    PersistenceError, RobotAutoDecisionRecord, RobotCandidateRecord,
    RobotPristineTargetingProof, SQLiteStore,
)
from terminal.persistence.source_terminal_events import (
    SourceTerminalEventError, load_terminal_identities, source_terminal_events_path,
)

RO_USDT = 250
CAP_RO = 19
DEFERRED = ("per_asset_2_ro", "correlation", "cluster", "direction", "daily_loss")
# Mint only in canonical Admission or the bound native entry monitor.
# No legacy candidate acquires it by phase alone or by absence of an order.
TARGETING_CAPITAL_STAGE = "TARGETING_ONLY_V1"


class Unavailable(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class PortfolioReadSnapshot:
    """Account rows already read by one authoritative portfolio collection.

    This object is transaction-local evidence, never a cache.  The Box owner
    passes it straight to the risk collector before leaving the same
    ``BEGIN IMMEDIATE`` snapshot.
    """

    account: TradingAccountId
    paper_account: object
    rows: dict[str, tuple[dict, ...]]
    open_robot_trades: tuple


def _number(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise Unavailable("invalid monetary/quantity fact")
    return number


def _targeting_pristine(store, account, candidate, *, simulation_first_entry=False):
    """Only exact native unsubmitted targeting; never a STOP retry."""
    state = candidate.robot_state or {}
    pattern = candidate.signal_snapshot.get("pattern")
    direction = {**dict.fromkeys(TRIANGLE_PATTERNS | HEAD_SHOULDERS_PATTERNS), "Falling Wedge": "LONG",
                 "Rising Wedge": "SHORT"}
    if simulation_first_entry:
        import re

        account_allowed = (re.fullmatch(r"simulation:[0-9a-f]{32}", account.value) is not None
                           and store.in_robot_admission_transaction()
                           and pattern in {"Falling Wedge", "Rising Wedge"})
    else:
        account_allowed = account.value == "paper"
    if (not account_allowed or candidate.status != "APPROVED"
            or candidate.trading_account_id != account
            or state.get("pattern") != pattern
            or state.get("execution") not in (None, {})):
        return False
    attempt = store.get_robot_reentry_attempt_index(account, candidate.candidate_id)
    if pattern == "IKIGAI_BOX":
        # Only the standalone native first entry, never a linked legacy grid
        # or a later campaign attempt. Verify the full immutable handoff.
        snapshot = dict(candidate.signal_snapshot)
        source_id = snapshot.pop("source_box_candidate_id", None)
        identity = snapshot.get("identity")
        if (state.get("phase") != "BOX_ENTRY_READY"
                or state.get("execution_authorized") is not False
                or state.get("mirror_parent_candidate_id") is not None
                or not isinstance(source_id, str)
                or state.get("source_box_candidate_id") != source_id
                or not isinstance(identity, dict)
                or identity.get("direction") not in ("LONG", "SHORT")
                or state.get("direction") != identity["direction"]
                or attempt not in (None, 1)):
            return False
        source = store.get_robot_candidate(source_id)
        if (source is None or source.status != "BOX_PLAN_ONLY"
                or source.trading_account_id != account
                or source.symbol != candidate.symbol
                or source.signal_snapshot != snapshot
                or store.load_box_order_ownership(source_id)
                or store.load_robot_reentry_campaign_trades(account, candidate.candidate_id)):
            return False
        if attempt == 1 and store.get_robot_reentry_attempt_risk(
                account, candidate.candidate_id) is None:
            return False
    elif (pattern not in direction
            or state.get("direction") != direction[pattern]
            or state.get("phase") != "WAITING_BREAKOUT"):
        return False
    elif pattern in TRIANGLE_PATTERNS | HEAD_SHOULDERS_PATTERNS:
        if attempt is not None:
            return False
    else:
        risk = store.get_robot_reentry_attempt_risk(account, candidate.candidate_id)
        if (attempt != 1 or risk is None or not risk.is_finite() or risk <= 0
                or store.load_robot_reentry_campaign_trades(account, candidate.candidate_id)):
            return False
    return (store.prove_approved_candidate_never_traded(candidate)
            and store.get_protection_projection(PositionKey(
                account, Category.LINEAR, candidate.symbol, 0)) is None)


def _batch_pristine_targeting(
    account, candidate, proof: RobotPristineTargetingProof,
) -> bool:
    """Equivalent fast path for the strict never-mutated batch subset.

    Box keeps its canonical per-candidate proof because its source ownership
    also includes a latched-stop shadow outside the portfolio row bundle.
    """
    state = candidate.robot_state or {}
    pattern = candidate.signal_snapshot.get("pattern")
    direction = {**dict.fromkeys(TRIANGLE_PATTERNS | HEAD_SHOULDERS_PATTERNS),
                 "Falling Wedge": "LONG", "Rising Wedge": "SHORT"}
    if (account.value != "paper" or candidate.status != "APPROVED"
            or candidate.trading_account_id != account
            or state.get("pattern") != pattern
            or state.get("execution") not in (None, {})
            or pattern == "IKIGAI_BOX"):
        return False
    if (pattern not in direction
            or state.get("direction") != direction[pattern]
            or state.get("phase") != "WAITING_BREAKOUT"):
        return False
    if pattern in TRIANGLE_PATTERNS | HEAD_SHOULDERS_PATTERNS:
        return proof.attempt_index is None
    try:
        risk = (None if proof.reserved_risk_usdt is None
                else Decimal(proof.reserved_risk_usdt))
    except (ArithmeticError, ValueError, TypeError):
        return False
    return (proof.attempt_index == 1 and risk is not None
            and risk.is_finite() and risk > 0)


def _unreserved_targeting(
    store, account, candidate, *, verified_candidate=None,
    batch_proof: RobotPristineTargetingProof | None = None,
    simulation_first_entry=False,
):
    """Recheck only explicitly marked candidates; ambiguous legacy stays reserved."""
    state = candidate.robot_state or {}
    if state.get("entry_capital_stage") != {
            "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": candidate.snapshot_sha256}:
        return False
    # The native monitor has already loaded the complete APPROVED row inside
    # this exact WAL snapshot. Reuse it instead of reading and decoding the
    # same multi-KB candidate again. Other callers retain the original
    # authoritative lookup.
    full = (verified_candidate if verified_candidate is not None
            else store.get_robot_candidate(candidate.candidate_id))
    return (full is not None and full.snapshot_sha256 == candidate.snapshot_sha256
            and full.state_revision == candidate.state_revision
            and full.robot_state == candidate.robot_state
            and ((not simulation_first_entry and batch_proof is not None
                  and _batch_pristine_targeting(account, full, batch_proof))
                 or _targeting_pristine(store, account, full,
                                       simulation_first_entry=simulation_first_entry)))


def stage_native_wedge_targeting(store, account, record, *, now_ms):
    """Called only by the bound native Wedge monitor before entry work."""
    return _stage_native_targeting(store, account, record, now_ms=now_ms,
                                   patterns=("Falling Wedge", "Rising Wedge"))


def stage_native_box_targeting(store, account, record, *, now_ms):
    """Called only by the enabled standalone native Box monitor."""
    return _stage_native_targeting(store, account, record, now_ms=now_ms,
                                   patterns=("IKIGAI_BOX",))


def _stage_native_targeting(store, account, record, *, now_ms, patterns):
    """Keep campaign risk and symbol ownership; defer only proven unused RO.

    Under the same serialization as Admission, a failed proof leaves the
    prior reservation intact. The bound entry path must atomically recheck RO
    before creating any owned intent/order.
    """
    with store.robot_admission_transaction():
        current = store.get_robot_candidate(record.candidate_id)
        runtime = store.get_robot_runtime_state(account)
        if (runtime is None or runtime.mode != "ROBOT_RUNNING"
                or runtime.recovery_status != "READY" or current != record
                or current is None
                or current.signal_snapshot.get("pattern") not in patterns
                or "entry_capital_stage" in (current.robot_state or {})
                or not _targeting_pristine(store, account, current)
                or store.robot_symbol_quarantine_candidate_ids(account, current.symbol)):
            return None
        return store.save_robot_candidate_state(
            current.candidate_id, status="APPROVED", expected_revision=current.state_revision,
            updated_at_ms=now_ms, robot_state={
                **current.robot_state, "entry_capital_stage": {
                    "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": current.snapshot_sha256},
            })


def entry_capital_available(store, account, *, candidate_id, expected_revision):
    """Recheck actual exposure health and ownership inside the entry transaction.

    A resting intent is not open exposure. The existing campaign risk and
    ownership proofs still apply. The PAPER fill transaction alone decides
    whether the projected executed position fits 19 RO.
    """
    if account.value != "paper" or not store.in_robot_admission_transaction():
        return False
    record = store.get_robot_candidate(candidate_id)
    if (record is None or record.trading_account_id != account
            or record.status != "APPROVED" or record.state_revision != expected_revision):
        return False
    facts = collect_portfolio_facts(store, account, auto_decisions=(),
        robot_candidates=store.load_robot_candidates_for_portfolio(
            account, plan_only_status="BOX_PLAN_ONLY"))
    return _entry_capital_from_facts(record, facts)


def _entry_capital_from_facts(record, facts):
    """Same monetary/ownership predicate for execution and source selection."""
    if not paper_open_exposure_ready(facts):
        return False
    candidate_id = record.candidate_id
    reservations = facts["reservations"]
    own = [r for r in reservations if r["identity"] == "robot:" + candidate_id]
    if own:
        # A marked candidate that lost its pristine proof must not turn a
        # conservative accounting fallback into execution permission.
        return ("entry_capital_stage" not in (record.robot_state or {})
                and len(own) == 1 and own[0]["symbol"] == record.symbol.value
                and own[0]["ro"] == 1)
    if not any(r["candidate_id"] == candidate_id for r in facts.get("targeting_ideas", ())):
        return False
    return not any(r["symbol"] == record.symbol.value for r in reservations)


def paper_open_exposure_ready(facts):
    """Only proven actual open exposure, not virtual or resting commitments.

    Exactly at the cap is allowed for staging; the atomic PAPER fill gate
    owns the post-fill ceiling. An already over-cap or unknown account
    cannot stage new entries. Reservations still prove ownership and risk
    obligations, not available trading exposure.
    """
    if facts.get("available") is not True:
        return False
    value = facts.get("open_exposure_usdt")
    if not isinstance(value, str):
        return False
    try:
        return _number(value) <= Decimal(CAP_RO * RO_USDT)
    except (ValueError, ArithmeticError):
        return False



def select_native_monitor_candidates(
    records: Iterable[RobotCandidateRecord], facts: dict, *,
    near_entry: Iterable[tuple[str, int, str]] = (),
) -> tuple[str, ...]:
    """Order currently eligible source hosts, not orders or capital reservations.

    The caller supplies one consistent authoritative PAPER portfolio snapshot
    (not stored audit facts or a cross-transaction cache). Near-entry identities
    are independently proven by the native source owner for this exact
    candidate/revision/digest; stale or absent evidence cannot change priority.
    Return the ordered cohort, not a transport quota: the observer applies its
    own existing native scope and measured subscription capacity. At the exact
    exposure cap staging is still permitted by the canonical contract; the
    atomic fill gate alone decides the post-fill ceiling.
    """
    if not paper_open_exposure_ready(facts):
        return ()
    views = {}
    for view in (*facts.get("robot_ideas", ()), *facts.get("targeting_ideas", ())):
        key = view["candidate_id"]
        if key in views:
            return ()  # inconsistent snapshot
        views[key] = view
    priority = set(near_entry)
    eligible = []
    for record in records:
        if record.trading_account_id.value != "paper" or record.status != "APPROVED":
            continue
        view = views.get(record.candidate_id)
        if (view is None or view["symbol"] != record.symbol.value
                or view["status"] != record.status
                or view["revision"] != record.state_revision):
            continue
        if not _entry_capital_from_facts(record, facts):
            continue
        identity = (record.candidate_id, record.state_revision, record.snapshot_sha256)
        eligible.append((identity not in priority, record.approved_at_ms,
                         record.candidate_id))
    # No raw pattern score or speculative time-to-entry is comparable yet.
    return tuple(candidate_id for _, _, candidate_id in sorted(eligible))



class PreparedPortfolioVersion:
    """Retain a read-only connection as an exact SQLite version witness."""

    def __init__(self, connection, path, version):
        self.connection, self.path, self.version = connection, Path(path).resolve(), version
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            if self.connection is not None:
                self.connection.close()
                self.connection = None

    def current(self, store, changes):
        with self.lock:
            return (self.connection is not None
                    and store.path.resolve() == self.path
                    and store.in_robot_admission_transaction()
                    and store._connection.total_changes == changes
                    and not self.connection.in_transaction
                    and self.connection.execute("PRAGMA data_version").fetchone()[0] == self.version)


class PreparedNativePortfolio(PreparedPortfolioVersion):
    """One read-only connection owns the version witness until entry finishes."""

    def __init__(self, connection, path, version, approved, candidates):
        super().__init__(connection, path, version)
        self.approved, self.candidates = approved, candidates

    @contextmanager
    def bind(self, store):
        with self.lock:
            if hasattr(store, "_prepared_native_portfolio"):
                raise ValueError("nested native portfolio binding")
            store._prepared_native_portfolio = (self, store._connection.total_changes)
            try:
                yield
            finally:
                del store._prepared_native_portfolio


def read_native_monitor_selection(
    database_path: Path, records: Iterable[RobotCandidateRecord], *,
    near_entry: Iterable[tuple[str, int, str]] = (), on_prepared=None,
) -> tuple[str, ...]:
    """One off-owner query-only snapshot per cohort, never one per lease.

    Match the observer's records against the durable snapshot before applying
    the existing physical-capital proof. The result is a scheduling hint;
    execution still rechecks the owner transaction and fresh native receipt.
    No cache, schema initialization, write lock or runtime mutation.
    """
    if on_prepared is not None:
        on_prepared(None)
    requested = tuple(record for record in records
                      if record.trading_account_id.value == "paper"
                      and record.status == "APPROVED")
    if not requested:
        return ()
    account = TradingAccountId("paper")
    path = Path(database_path)
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True,
            timeout=1, isolation_level=None, check_same_thread=False,
        )
        prepared_rows = None
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            version = connection.execute("PRAGMA data_version").fetchone()[0]
            store = SQLiteStore(connection, path, 1000)
            with store.read_snapshot():
                runtime = store.get_robot_runtime_state(account)
                if (runtime is None or runtime.mode != "ROBOT_RUNNING"
                        or runtime.recovery_status != "READY"):
                    return ()
                current = {record.candidate_id: record for record in
                           store.load_robot_candidates_by_status(account, ("APPROVED",))}
                matching = tuple(record for record in requested
                                 if current.get(record.candidate_id) == record)
                if not matching:
                    return ()
                approved = tuple(current.values())
                # The legacy collector receives a projected snapshot, empty
                # outside Box lineage. A malformed linked MIRROR child without
                # source identity must not gain a canonical parent merely
                # because the compact path has its full APPROVED snapshot.
                # Preserve the original reader on this exceptional cohort.
                if any(record.signal_snapshot.get("pattern") == "IKIGAI_BOX"
                       and record.signal_snapshot.get("source_box_candidate_id") is None
                       and (record.robot_state or {}).get("mirror_parent_candidate_id")
                       for record in approved):
                    candidates = store.load_robot_candidates_for_portfolio(
                        account, plan_only_status="BOX_PLAN_ONLY")
                    facts = collect_portfolio_facts(
                        store, account, auto_decisions=(),
                        robot_candidates=candidates)
                    # Selection deliberately retains the legacy projection,
                    # but Admission requires the canonical full APPROVED rows.
                    # Never publish projected rows as that verified cohort.
                    if on_prepared is not None:
                        prepared_rows = approved, store.load_native_monitor_portfolio_candidates(
                            account, approved_candidates=approved,
                            plan_only_status="BOX_PLAN_ONLY")
                    return select_native_monitor_candidates(
                        matching, facts, near_entry=near_entry)
                candidates = store.load_native_monitor_portfolio_candidates(
                    account, approved_candidates=approved, plan_only_status="BOX_PLAN_ONLY")
                facts = collect_portfolio_facts(
                    store, account, auto_decisions=(),
                    robot_candidates=candidates,
                    _verified_robot_candidates=approved)
                prepared_rows = approved, candidates
                return select_native_monitor_candidates(
                    matching, facts, near_entry=near_entry)
        finally:
            if (on_prepared is not None and prepared_rows is not None
                    and not connection.in_transaction
                    and connection.execute("PRAGMA data_version").fetchone()[0] == version):
                on_prepared(PreparedNativePortfolio(connection, path, version, *prepared_rows))
            else:
                connection.close()
    except (OSError, sqlite3.Error, PersistenceError, ValueError, TypeError, KeyError):
        return ()


def collect_portfolio_facts(
    store: SQLiteStore, account: TradingAccountId, *,
    robot_candidates: Iterable[RobotCandidateRecord] | None = None,
    auto_decisions: Iterable[RobotAutoDecisionRecord] | None = None,
    _verified_robot_candidates: Iterable[RobotCandidateRecord] = (),
    _read_snapshot_out: list[PortfolioReadSnapshot] | None = None,
    _source_terminal_snapshot: tuple[frozenset, str] | None = None,
) -> dict:
    """Caller serializes this read with audit append. No PAPER writes or services.

    ``robot_candidates``/``auto_decisions`` may be rows the caller already read
    inside the same decision transaction; they are never a cache across transactions.
    """
    return _collect_account_portfolio_facts(
        store, account, robot_candidates=robot_candidates, auto_decisions=auto_decisions,
        _verified_robot_candidates=_verified_robot_candidates,
        _read_snapshot_out=_read_snapshot_out, _source_terminal_snapshot=_source_terminal_snapshot)


def collect_simulation_first_entry_portfolio_facts(store, account, *, _read_snapshot_out=None):
    """Same portfolio calculations, limited to a pristine run-private first entry.

    No caller-supplied rows, cached facts, or PAPER authority. Any prior
    exposure, command, ownership, or protection obligation is unsupported.
    """
    return _collect_account_portfolio_facts(
        store, account, _read_snapshot_out=_read_snapshot_out, simulation_first_entry=True)


def _collect_account_portfolio_facts(
    store, account, *, robot_candidates=None, auto_decisions=None,
    _verified_robot_candidates=(), _read_snapshot_out=None,
    _source_terminal_snapshot=None, simulation_first_entry=False,
):
    facts = {"available": False, "reference_capital_usdt": 5000,
             "ro_usdt": RO_USDT, "cap_ro": CAP_RO, "new_reserve_ro": 1,
             "deferred_controls": {name: "NOT_EVALUATED" for name in DEFERRED}}
    try:
        paper_account = store.get_paper_account(account)
        if simulation_first_entry:
            import re

            if (re.fullmatch(r"simulation:[0-9a-f]{32}", account.value) is None
                    or not store.in_robot_admission_transaction() or paper_account is None
                    or store.get_paper_account(TradingAccountId("paper")) is not None
                    or store.get_robot_runtime_state(TradingAccountId("paper")) is not None
                    or store.load_robot_candidates(TradingAccountId("paper"))):
                raise Unavailable("isolated SIMULATION account is unavailable")
        elif account.value != "paper" or paper_account is None:
            raise Unavailable("PAPER account is unavailable")
        # A persisted, potentially dispatched emergency close is NOT a bounded
        # 250-USDT RO. It might belong to an unprotected or replaced position.
        # Never certify aggregate portfolio capacity for unrelated candidates
        # merely because the original Robot candidate was invalidated.
        quarantine = store.robot_account_quarantines(account)
        facts["quarantined_symbols"] = sorted(quarantine)
        if quarantine:
            facts["unproven_emergency_candidates"] = [
                {"symbol": symbol, "candidate_ids": list(quarantine[symbol])}
                for symbol in sorted(quarantine)
            ]
            raise Unavailable("unproven emergency close prevents account risk attestation")
        rows = (store.load_simulation_first_entry_portfolio_rows(account)
                if simulation_first_entry else store.load_paper_portfolio_rows(account))
        candidates = {c.candidate_id: c for c in (
            store.load_robot_candidates(account) if robot_candidates is None else robot_candidates)}
        verified_rows = tuple(_verified_robot_candidates)
        verified = {c.candidate_id: c for c in verified_rows}
        if (len(verified) != len(verified_rows)
                or any(candidates.get(candidate_id) != candidate
                       for candidate_id, candidate in verified.items())):
            raise Unavailable("verified candidate snapshot is inconsistent")
        trades = store.load_open_robot_trades(account)
        if simulation_first_entry:
            sole = next(iter(candidates.values()), None)
            if (any(rows.values()) or trades or len(candidates) != 1
                    or sole.trading_account_id != account or sole.status != "APPROVED"
                    or sole.signal_snapshot.get("pattern") not in {"Falling Wedge", "Rising Wedge"}
                    or (sole.robot_state or {}).get("execution") not in (None, {})
                    or not store.prove_approved_candidate_never_traded(sole)
                    or store.get_protection_projection(PositionKey(
                        account, Category.LINEAR, sole.symbol, 0)) is not None
                    or store.load_unresolved_paper_protection_obligations(account)
                    or store.load_robot_auto_decisions(account)):
                raise Unavailable("SIMULATION first-entry ledger is not pristine")
        if _read_snapshot_out is not None:
            if _read_snapshot_out:
                raise ValueError("portfolio read snapshot output must be empty")
            _read_snapshot_out.append(PortfolioReadSnapshot(
                account=account, paper_account=paper_account, rows=rows,
                open_robot_trades=tuple(trades),
            ))
        orders = {o["order_id"]: o for o in rows["paper_limit_orders"]}
        commands = {c["command_id"]: c for c in rows["trading_commands"]}
        projections = {p["symbol"]: p for p in rows["position_projections"]}
        working_limits = [
            order for order in orders.values()
            if order["status"] in {"open", "partially_filled"}
        ]
        working_limit_symbols = {order["symbol"] for order in working_limits}
        terminal_command_states = {"filled", "cancelled", "amended", "rejected", "failed"}
        superseded_commands = []
        unresolved_commands = []
        for command in commands.values():
            if command["current_state"] in terminal_command_states:
                continue
            projection = projections.get(command["symbol"])
            superseded_by_flat = (
                command["command_kind"] == "create_market"
                and command["current_state"] == "submitting"
                and command["exchange_order_id"] is None
                and projection is not None
                and projection["side"] == "Flat"
                and _number(projection["quantity"]) == 0
                and _number(projection["engaged_notional"]) == 0
                and projection["sync_state"] == "synced"
                and int(projection["updated_at_ms"]) > int(command["updated_at_ms"])
                and command["symbol"] not in working_limit_symbols
            )
            summary = {
                "command_id": command["command_id"],
                "symbol": command["symbol"],
                "kind": command["command_kind"],
                "state": command["current_state"],
                "updated_at_ms": command["updated_at_ms"],
            }
            if superseded_by_flat:
                summary["proof"] = "later_synced_flat_zero_exposure"
                summary["proof_updated_at_ms"] = projection["updated_at_ms"]
                superseded_commands.append(summary)
            else:
                unresolved_commands.append(summary)
        facts["superseded_commands"] = sorted(
            superseded_commands,
            key=lambda item: (item["symbol"], item["updated_at_ms"], item["command_id"]),
        )
        unresolved_symbols = {command["symbol"] for command in unresolved_commands}
        facts["historical_flat_records"] = [
            {"symbol": position["symbol"], "sync_state": position["sync_state"],
             "version": position["version"], "updated_at_ms": position["updated_at_ms"],
             "proof": "flat_zero_quantity_zero_engaged_notional"}
            for position in projections.values()
            if (position["side"] == "Flat" and _number(position["quantity"]) == 0
                and _number(position["engaged_notional"]) == 0
                and position["sync_state"] != "synced"
                and position["symbol"] not in working_limit_symbols
                and position["symbol"] not in unresolved_symbols)
        ]
        if unresolved_commands:
            facts["unresolved_commands"] = sorted(
                unresolved_commands,
                key=lambda item: (item["symbol"], item["updated_at_ms"], item["command_id"]),
            )
            counts = {}
            for command in unresolved_commands:
                counts[command["symbol"]] = counts.get(command["symbol"], 0) + 1
            detail = ", ".join(f"{symbol} ({counts[symbol]})" for symbol in sorted(counts))
            raise Unavailable(
                "unfinished command lacks a later authoritative flat snapshot: " + detail
            )
        owners = {}
        reservations = {}
        symbols = set()
        marked_targeting = any(
            (candidate.robot_state or {}).get("entry_capital_stage") == {
                "stage": TARGETING_CAPITAL_STAGE,
                "snapshot_sha256": candidate.snapshot_sha256,
            }
            for candidate in candidates.values()
        )
        batch_proofs = ({proof.candidate_id: proof for proof in
                         store.load_pristine_targeting_proofs(account)}
                        if marked_targeting else {})

        # A Box plan and its handed-off Robot candidate are one physical idea
        # only when both immutable snapshot lineage and Robot state agree.
        # Never canonicalize merely because two candidate IDs look alike.
        handoffs = {}
        ambiguous_handoffs = set()
        for robot in candidates.values():
            source_id = robot.signal_snapshot.get("source_box_candidate_id")
            if not source_id:
                continue
            source = candidates.get(source_id)
            state = robot.robot_state or {}
            snapshot = dict(robot.signal_snapshot)
            snapshot.pop("source_box_candidate_id", None)
            if (source is None or source.status != "BOX_PLAN_ONLY"
                    or source.symbol.value != robot.symbol.value
                    or state.get("source_box_candidate_id") != source_id
                    or snapshot != source.signal_snapshot):
                continue
            if source_id in handoffs:
                ambiguous_handoffs.add(source_id)
            else:
                handoffs[source_id] = robot.candidate_id

        def canonical_owner(candidate_id):
            if candidate_id in ambiguous_handoffs:
                raise Unavailable("order ownership is ambiguous")
            candidate_id = handoffs.get(candidate_id, candidate_id)
            child = candidates.get(candidate_id)
            state = (child.robot_state or {}) if child is not None else {}
            parent_id = state.get("mirror_parent_candidate_id")
            if not isinstance(parent_id, str) or not parent_id.strip():
                return candidate_id
            parent = candidates.get(parent_id)
            if (
                parent is None
                or child is None
                or child.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                or child.robot_state.get("source_box_candidate_id")
                    != child.signal_snapshot.get("source_box_candidate_id")
                or parent.status != "APPROVED"
                or parent.symbol != child.symbol
                or parent.snapshot_sha256 != state.get("mirror_parent_snapshot_sha256")
                or str((parent.robot_state or {}).get("direction", "")).upper()
                    != str(state.get("mirror_parent_direction", "")).upper()
            ):
                # An invalid/stale link never releases capital fail-open.
                return candidate_id
            return parent_id

        def reserve(key, symbol, ro=1):
            previous = reservations.get(key)
            if previous is not None and previous["symbol"] != symbol:
                raise Unavailable("obligation identity crosses symbols")
            reservations[key] = {"identity": key, "symbol": symbol,
                                 "ro": max(ro, previous["ro"] if previous else 0)}
            symbols.add(symbol)

        def own(order_id, candidate_id):
            c = candidates.get(candidate_id)
            candidate_id = canonical_owner(candidate_id)
            if c is None or (order_id in owners and owners[order_id] != candidate_id):
                raise Unavailable("order ownership is ambiguous")
            order = orders.get(order_id)
            if order and order["symbol"] != c.symbol.value:
                raise Unavailable("order ownership crosses symbols")
            owners[order_id] = candidate_id

        targeting_ideas = []
        for c in candidates.values():
            if c.status in {"APPROVED", "OPEN"}:
                if _unreserved_targeting(
                        store, account, c, verified_candidate=verified.get(c.candidate_id),
                        batch_proof=batch_proofs.get(c.candidate_id),
                        simulation_first_entry=simulation_first_entry):
                    # Symbol ownership survives; only the monetary RO is deferred.
                    symbols.add(c.symbol.value)
                    targeting_ideas.append({"candidate_id": c.candidate_id, "symbol": c.symbol.value,
                                            "status": c.status, "revision": c.state_revision})
                else:
                    reserve("robot:" + canonical_owner(c.candidate_id), c.symbol.value)
            execution = (c.robot_state or {}).get("execution") or {}
            ids = list(execution.get("limit_order_ids") or []) + list(execution.get("market_order_ids") or [])
            if execution.get("limit_order_id"):
                ids.append(execution["limit_order_id"])
            intent = execution.get("late_market_intent") or {}
            if intent:
                command = commands.get(intent.get("command_id"))
                if command and command["symbol"] != c.symbol.value:
                    raise Unavailable("market command crosses symbols")
                if command and command["exchange_order_id"]:
                    ids.append(command["exchange_order_id"])
            for order_id in ids:
                own(order_id, c.candidate_id)
        for ownership in rows["box_order_ownership"]:
            own(ownership["order_id"], ownership["candidate_id"])
        for trade in trades:
            if trade.candidate_id not in candidates:
                raise Unavailable("trade has no candidate")
            reserve("robot:" + canonical_owner(trade.candidate_id), trade.symbol.value)

        def identity(order_id):
            return "robot:" + owners[order_id] if order_id in owners else "manual-order:" + order_id

        executions = {}
        for fill in rows["executions"]:
            executions.setdefault(fill["symbol"], []).append(fill)
        pending_symbols = set()
        for order in orders.values():
            qty, filled = _number(order["quantity"]), _number(order["filled_quantity"])
            if filled > qty or qty <= 0:
                raise Unavailable("invalid LIMIT quantities")
            if order["status"] in {"open", "partially_filled"}:
                if filled >= qty:
                    raise Unavailable("working LIMIT has no remainder")
                reserve(identity(order["order_id"]), order["symbol"])
                pending_symbols.add(order["symbol"])
                proven_fills = sum((_number(f["quantity"]) for f in executions.get(order["symbol"], [])
                                    if f["order_id"] == order["order_id"]), Decimal(0))
                if proven_fills != filled:
                    raise Unavailable("LIMIT filled quantity lacks matching executions")

        for symbol in set(executions) | set(projections):
            projection = projections.get(symbol)
            projected = _number(projection["quantity"]) if projection else Decimal(0)
            if projection and projected == 0:
                if projection["side"] != "Flat" or _number(projection["engaged_notional"]) != 0:
                    raise Unavailable("zero position projection is internally inconsistent")
            elif projection and projection["sync_state"] != "synced":
                raise Unavailable("position is not reconciled")
            if projected and projection["side"] not in {"Long", "Short"}:
                raise Unavailable("position side is invalid")
            signed_projected = -projected if projection and projection["side"] == "Short" else projected
            history = sorted(executions.get(symbol, []), key=lambda f: (f["exchange_timestamp_ms"], f["exec_id"]))
            if not history:
                if projected:
                    if symbol in symbols or symbol in pending_symbols:
                        raise Unavailable("position overlap cannot be proven without fills")
                    notional = _number(projection["engaged_notional"])
                    if notional <= 0:
                        raise Unavailable("manual position notional is unavailable")
                    reserve("manual-position:" + symbol, symbol,
                            max(1, int((notional / RO_USDT).to_integral_value(rounding=ROUND_CEILING))))
                continue
            # Same-side fills at one timestamp commute (e.g. four Box slots).
            # Opposing fills at a tied timestamp have no proven chronology.
            sides_by_time = {}
            for fill in history:
                sides_by_time.setdefault(fill["exchange_timestamp_ms"], set()).add(fill["side"])
            if any(len(sides) > 1 for sides in sides_by_time.values()):
                raise Unavailable("fill chronology is ambiguous")
            net, lots, ambiguous_allocation = Decimal(0), {}, False
            for fill in history:
                qty = _number(fill["quantity"])
                if qty <= 0 or fill["side"] not in {"Buy", "Sell"}:
                    raise Unavailable("invalid execution")
                delta = qty if fill["side"] == "Buy" else -qty
                key = identity(fill["order_id"])
                if fill["order_id"] in owners and candidates[owners[fill["order_id"]]].symbol.value != symbol:
                    raise Unavailable("execution ownership crosses symbols")
                if net == 0 or net * delta > 0:
                    lots[key] = lots.get(key, Decimal(0)) + qty
                elif qty >= abs(net):
                    remainder = qty - abs(net)
                    lots = {key: remainder} if remainder else {}
                    ambiguous_allocation = False
                elif len(lots) == 1 and not ambiguous_allocation:
                    only = next(iter(lots))
                    lots[only] -= qty
                else:
                    ambiguous_allocation = True
                    lots = {}
                net += delta
            if ambiguous_allocation:
                raise Unavailable("partial reduction has ambiguous idea allocation")
            if net != signed_projected:
                raise Unavailable("fills and position projection disagree")
            for key in lots:
                reserve(key, symbol)

        # Keep the existing reservation view for SHADOW and ownership.
        # The PAPER cap is actual position entry notional, with no pending
        # quantity included. Report resting notional separately, not margin:
        # PAPER has no verified leverage/margin model in this collector.
        open_exposure = Decimal(0)
        for position in projections.values():
            if position["category"] != "linear" or position["position_idx"] != 0:
                raise Unavailable("unsupported PAPER exposure scope")
            quantity = _number(position["quantity"])
            notional = _number(position["engaged_notional"])
            if quantity:
                average = _number(position["average_entry"])
                if average <= 0 or notional != quantity * average:
                    raise Unavailable("position entry notional is inconsistent")
                open_exposure += notional
        pending_notional = sum(
            (_number(o["quantity"]) - _number(o["filled_quantity"])) * _number(o["price"])
            for o in working_limits
        )
        facts["open_exposure_usdt"] = str(open_exposure)
        facts["open_exposure_ro"] = str(open_exposure / RO_USDT)
        facts["working_limit_remaining_notional_usdt"] = str(pending_notional)
        facts["paper_account_version"] = paper_account.version
        facts["working_limits"] = [
            {name: order[name] for name in ("order_id", "symbol", "side", "price", "quantity",
                                           "filled_quantity", "status", "updated_at_ms")}
            for order in working_limits
        ]
        facts["positions"] = [
            {name: position[name] for name in ("symbol", "side", "quantity", "engaged_notional",
                                              "sync_state", "version", "updated_at_ms")}
            for position in projections.values() if _number(position["quantity"]) > 0
        ]
        facts["robot_ideas"] = [
            {"candidate_id": c.candidate_id, "symbol": c.symbol.value,
             "status": c.status, "revision": c.state_revision}
            for c in candidates.values() if "robot:" + c.candidate_id in reservations
        ]
        if targeting_ideas:
            facts["targeting_ideas"] = targeting_ideas
        targeting_ids = {row["candidate_id"] for row in targeting_ideas}
        physical = set(reservations)
        physical_symbols = set(symbols)
        terminal_identities, facts["source_terminal_events"] = (
            _source_terminal_identities(store, account) if _source_terminal_snapshot is None
            else _source_terminal_snapshot)
        released = []
        # A long-lived PAPER DB may contain thousands of SHADOW ALLOW rows.
        # Do not rescan every Robot candidate for each historical decision on
        # every PAPER_AUTO arrival. Build the exact same candidate/Box handoff
        # matches once, preserving ambiguous multi-owner detection below.
        shadow_handoffs: dict[str, list] = {}
        for c in candidates.values():
            if c.status == "BOX_PLAN_ONLY":
                continue
            keys = {c.candidate_id}
            source_ref = c.signal_snapshot.get("source_box_candidate_id")
            if isinstance(source_ref, str):
                keys.add(source_ref)
            for ref in keys:
                shadow_handoffs.setdefault(ref, []).append(c)
        for decision in (store.load_robot_auto_decisions(account)
                         if auto_decisions is None else auto_decisions):
            if decision.mode != "SHADOW" or decision.outcome != "ALLOW":
                continue
            linked = shadow_handoffs.get(decision.candidate_ref, ())
            if len(linked) > 1:
                raise Unavailable("SHADOW selection has ambiguous real handoff")
            if linked:
                c = linked[0]
                key = "robot:" + canonical_owner(c.candidate_id)
                if key in physical:
                    continue  # virtual selection became this same physical idea
                if (c.candidate_id in targeting_ids
                        and c.snapshot_sha256 == decision.snapshot_sha256):
                    continue  # exact converted Triangle is inert, not a second virtual RO
                if c.status in {"CLOSED", "EXPIRED", "INVALIDATED"}:
                    if c.symbol.value in symbols:
                        raise Unavailable("terminal SHADOW handoff has unproven position overlap")
                    continue  # physical collector proved no remaining obligation
            if ((decision.candidate_ref, decision.snapshot_sha256) in terminal_identities
                    and decision.symbol.value not in physical_symbols):
                released.append({"candidate_ref": decision.candidate_ref,
                                 "snapshot_sha256": decision.snapshot_sha256,
                                 "symbol": decision.symbol.value})
                continue  # proven source-terminal event, no physical obligation on the symbol
            # No invented expiry or simulated fills; pure SHADOW has no proven release.
            reserve("shadow:" + decision.candidate_ref, decision.symbol.value)
        facts["released_shadow_reservations"] = sorted(
            released, key=lambda item: (item["candidate_ref"], item["snapshot_sha256"]))
        facts.update(available=True, occupied_ro=sum(r["ro"] for r in reservations.values()),
                     occupied_usdt=sum(r["ro"] for r in reservations.values()) * RO_USDT,
                     owned_symbols=sorted(symbols),
                     reservations=sorted(reservations.values(), key=lambda r: r["identity"]))
    except Unavailable as error:
        facts.update(available=False, data_error=str(error))
    except (PersistenceError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
        # Do not persist exception strings (paths/secrets) or pretend partial facts are complete.
        facts.update(available=False, data_error="PAPER portfolio facts are incomplete or inconsistent")
    return facts


def _source_terminal_identities(store: SQLiteStore, account: TradingAccountId):
    """All proven (candidate_ref, snapshot_sha256) of this account, or none at all.

    A missing, foreign, incomplete or inconsistent sidecar releases nothing: every
    virtual reservation is kept rather than a partially read subset released.
    """
    path = getattr(store, "path", None)
    if path is None:
        return frozenset(), "ABSENT"
    try:
        identities = load_terminal_identities(source_terminal_events_path(path), account.value)
    except SourceTerminalEventError:
        return frozenset(), "UNAVAILABLE"
    return (frozenset(), "ABSENT") if identities is None else (identities, "AVAILABLE")
