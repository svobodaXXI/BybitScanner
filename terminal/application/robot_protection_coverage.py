"""Read-only native protection coverage obligations for a single account.

Shared by the PAPER owner and isolated replay. These roles describe durable
work requiring coverage; they do not prove that the feed or owner is healthy.
"""
from terminal.application.robot_breakout_monitor import INACTIVE_LIMIT_STATUSES
from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore


def robot_protection_coverage_roles(
    store: SQLiteStore, account: TradingAccountId,
) -> dict[str, str]:
    """Read highest-severity lifecycle role using only this account ledger."""
    # Only OPEN/APPROVED rows matter; skip snapshots and finished history (hot path).
    candidates = store.load_active_robot_candidate_states(account)
    roles = {
        candidate.symbol.value: "EXPOSURE"
        for candidate in candidates
        if candidate.status == "OPEN"
    }
    unresolved = store.load_unresolved_paper_protection_obligations(
        account,
    )
    for obligation in unresolved:
        roles[obligation.symbol.value] = "OBLIGATION"

    # ENTRY_PENDING starts at the durable resting-LIMIT ownership boundary: a
    # linked entry LIMIT that is still active or already (partly) filled. Before
    # that nothing can fill, so pre-LIMIT book traffic is not protection-critical;
    # RobotProtectionCoverageManager.arm_entry_coverage() covers the symbol
    # before the LIMIT is created and hands over to this durable role.
    for candidate in candidates:
        if candidate.status != "APPROVED" or candidate.robot_state is None:
            continue
        phase = candidate.robot_state.get("phase")
        execution = candidate.robot_state.get("execution") or {}
        # This lightweight projection deliberately has no signal_snapshot.
        # Keep coverage for the durable Triangle entry phase and mode.
        if phase in ("TRIANGLE_IMPULSE_ENTRY", "WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY"):
            if (phase, execution.get("entry_mode")) not in (
                    ("HEAD_SHOULDERS_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_LIMIT_V1"),
                    ("TRIANGLE_IMPULSE_ENTRY", "TRIANGLE_IMPULSE_LIMIT_V1"),
                    ("WEDGE_IMPULSE_ENTRY", "WEDGE_IMPULSE_LIMIT_V1"),
                    ("L_SHAPE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_LIMIT_V1"),
                    ("MIRROR_IMPULSE_ENTRY", "MIRROR_IMPULSE_LIMIT_V1")):
                continue
            order_ids = (execution.get("limit_order_id"),)
        elif phase == "RETEST_DETECTED" or (
            phase in ("WAITING_RETEST", "L_SHAPE_WAITING_RETEST")
            and execution.get("entry_mode") == "IMPULSE_EARLY_LIMIT"
        ):
            order_ids = (execution.get("limit_order_id"),)
        elif phase == "BOX_ENTRY_READY":
            source_id = execution.get("source_box_candidate_id")
            if not isinstance(source_id, str) or not source_id.strip():
                source_id = candidate.robot_state.get("source_box_candidate_id")
            order_ids = ()
            if isinstance(source_id, str) and source_id.strip():
                try:
                    box_proof = store.prove_box_owned_position(source_id.strip())
                except Exception:
                    box_proof = None
                if box_proof is not None and box_proof.remaining_quantity > 0:
                    roles[candidate.symbol.value] = "EXPOSURE"
                    continue
                ownership = store.load_box_order_ownership(source_id.strip())
                order_ids = tuple(
                    owner.order_id.value
                    for owner in ownership
                    if owner.role == "ENTRY"
                )
            if not order_ids:
                # Backward-compatible recovery for pre-OFR-5 Box
                # candidates that durably linked the four entry LIMIT ids
                # directly in execution state before slot ownership existed.
                raw_order_ids = execution.get("limit_order_ids")
                if isinstance(raw_order_ids, (tuple, list)):
                    order_ids = tuple(raw_order_ids)
        else:
            continue
        for order_id in order_ids:
            if not isinstance(order_id, str) or not order_id.strip():
                continue
            order = store.get_paper_limit(order_id, account)
            if order is not None and (
                order.status not in INACTIVE_LIMIT_STATUSES
                or order.filled_quantity > 0
            ):
                roles.setdefault(candidate.symbol.value, "ENTRY_PENDING")
                break
    return dict(sorted(roles.items()))

