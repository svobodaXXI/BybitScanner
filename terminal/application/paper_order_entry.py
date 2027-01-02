"""Shared PAPER and isolated SIMULATION limit creation; no runtime or adapter."""
from __future__ import annotations

import hashlib
import time

from terminal.api.models import (
    CommandResultStatus, LimitCommandRequest, PaperLimitMutationResult, TimeInForce,
)
from terminal.application.paper_context import PaperCommandContextProvider
from terminal.application.pretrade_guard import (
    NotionalIntent, OrderKind, PreTradeIntent, WorkingVolumeIntent,
)
from terminal.domain.models import OrderId, Symbol


def _fingerprint(*values: str) -> str:
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()


def create_account_limit(
    *, store, guard, account_id, paper_account_id, request: LimitCommandRequest, context_provider: PaperCommandContextProvider,
    robot_entry: bool = False, admission_transaction: bool = False,
    created_at_ms: int | None = None,
) -> PaperLimitMutationResult:
    symbol = request.symbol.strip().upper()
    if request.time_in_force is not TimeInForce.GTC:
        raise ValueError("PAPER Limit supports GTC only")
    context = context_provider.context_for(symbol)
    volume = (
        NotionalIntent(request.volume.amount)
        if request.volume.unit.value == "usdt"
        else WorkingVolumeIntent(request.volume.amount, context.one_wv_usdt)
    )
    decision = guard.evaluate(
        PreTradeIntent(
            symbol, request.side, OrderKind.LIMIT, volume,
            request.sizing_reference_price, request.limit_price,
        ),
        context.pretrade,
    )
    if not decision.admitted:
        code = decision.reason_code.value if decision.reason_code else "blocked"
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.BLOCKED, code, None,
        )
    admitted = decision.request
    assert admitted is not None and admitted.normalized_limit_price is not None
    if not robot_entry and store.robot_symbol_quarantine_candidate_ids(
        paper_account_id, Symbol(symbol),
    ):
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.BLOCKED,
            "robot_symbol_quarantined", None,
        )
    fingerprint = _fingerprint(
        symbol, request.side.value, str(request.volume.amount), request.volume.unit.value,
        str(admitted.normalized_limit_price), request.time_in_force.value,
    )
    order_id = OrderId(f"paper-limit-{admitted.identity.order_link_id}")
    order, created = store.create_paper_limit(
        client_action_id=request.client_action_id.value,
        request_fingerprint=fingerprint,
        order_id=order_id,
        order_link_id=admitted.identity.order_link_id,
        trading_account_id=account_id,
        symbol=Symbol(symbol), side=request.side,
        price=admitted.normalized_limit_price,
        quantity=admitted.final_quantity,
        created_at_ms=(int(time.time() * 1000) if created_at_ms is None else created_at_ms),
        robot_entry=robot_entry,
        **({"admission_transaction": True} if admission_transaction else {}),
    )
    return PaperLimitMutationResult(
        request.client_action_id.value, CommandResultStatus.COMPLETED,
        "created" if created else "duplicate_action", order.order_id.value,
    )
