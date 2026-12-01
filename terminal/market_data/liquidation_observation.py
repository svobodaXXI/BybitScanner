"""Bounded, receive-time evidence for Bybit linear allLiquidation research.

The caller owns ACK/lease/connection validation and serializes access under
its existing ingress lock. No subscriptions, I/O, orders or completeness proof.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class LiquidationLease:
    symbol: str
    candidate_id: str
    revision: int
    generation: int


@dataclass(frozen=True, slots=True)
class ObservedLiquidation:
    timestamp_ms: int
    frame_timestamp_ms: int
    received_at_ms: int
    position_side: str
    forced_flow_side: str
    size: str
    bankruptcy_price: str


def _timestamp(value: object) -> bool:
    return type(value) is int and value > 0


def _positive_decimal_string(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 64:
        return False
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None:
        return False
    try:
        return Decimal(value) > 0
    except InvalidOperation:
        return False


class LiquidationObservation:
    """One ACK-bound candidate tape. Never evict silently or infer zero flow."""

    def __init__(self, lease: LiquidationLease, acknowledged_at_ms: int,
                 *, capacity: int = 2048):
        if (not isinstance(lease, LiquidationLease)
                or not isinstance(lease.symbol, str)
                or re.fullmatch(r"[A-Z0-9]+USDT", lease.symbol) is None
                or not isinstance(lease.candidate_id, str)
                or not lease.candidate_id
                or type(lease.revision) is not int or lease.revision < 0
                or type(lease.generation) is not int or lease.generation < 0
                or not _timestamp(acknowledged_at_ms)
                or type(capacity) is not int or not 1 <= capacity <= 8192):
            raise ValueError("invalid liquidation lease or capacity")
        self._lease = lease
        self._ack = acknowledged_at_ms
        self._capacity = capacity
        self._last = acknowledged_at_ms
        self._events: list[ObservedLiquidation] = []
        self._invalid_reason: str | None = None

    def invalidate(self, reason: str) -> None:
        if self._invalid_reason is None:
            self._invalid_reason = reason
        self._events.clear()

    def observe(self, lease: LiquidationLease, message: object,
                *, received_at_ms: int) -> bool:
        if self._invalid_reason is not None:
            return False
        if lease != self._lease:
            self.invalidate("LEASE_CHANGED")
            return False
        if (not _timestamp(received_at_ms) or received_at_ms < self._last
                or not isinstance(message, dict)
                or message.get("topic") != f"allLiquidation.{lease.symbol}"
                or message.get("type") != "snapshot"):
            self.invalidate("INVALID_FRAME")
            return False
        ts, data = message.get("ts"), message.get("data")
        if (not _timestamp(ts) or ts > received_at_ms
                or not isinstance(data, list) or not data):
            self.invalidate("INVALID_FRAME")
            return False
        if len(data) > self._capacity - len(self._events):
            self.invalidate("OVERFLOW")
            return False
        batch = []
        for row in data:
            if not isinstance(row, dict):
                self.invalidate("INVALID_EVENT")
                return False
            t, side = row.get("T"), row.get("S")
            size, price = row.get("v"), row.get("p")
            if (row.get("s") != lease.symbol or not _timestamp(t) or t > ts
                    or side not in ("Buy", "Sell")
                    or not _positive_decimal_string(size)
                    or not _positive_decimal_string(price)):
                self.invalidate("INVALID_EVENT")
                return False
            # Native S describes the LIQUIDATED POSITION, not taker flow.
            batch.append(ObservedLiquidation(
                t, ts, received_at_ms, side,
                "Sell" if side == "Buy" else "Buy", size, price,
            ))
        # No native event ID: preserve identical records; never deduplicate
        # or claim that all exchange liquidations were delivered.
        self._events.extend(batch)
        self._last = received_at_ms
        return True

    def snapshot(self, lease: LiquidationLease, *, start_ms: int,
                 decision_ms: int, connected_through_ms: int) -> dict:
        """Strict [start, decision) receive-time prefix; caller attests connection.

        Even an uninterrupted ACK-bound interval cannot prove completeness.
        The absence of observed events is UNKNOWN, not zero liquidations.
        """
        reason = self._invalid_reason
        if reason is None and (lease != self._lease
                or not _timestamp(start_ms) or not _timestamp(decision_ms)
                or not _timestamp(connected_through_ms)
                or not self._ack <= start_ms < decision_ms <= connected_through_ms
                or self._last > connected_through_ms):
            reason = "COVERAGE_UNPROVEN"
        events = () if reason else tuple(
            event for event in self._events
            if start_ms <= event.received_at_ms < decision_ms
        )
        return {
            "lease": self._lease, "acknowledged_at_ms": self._ack,
            "start_ms": start_ms, "decision_ms": decision_ms,
            "status": "OBSERVED_EVENTS" if events else "UNKNOWN",
            "reason": reason or (None if events else "NO_OBSERVED_EVENTS"),
            "events": events, "source_complete": False,
            "trading_authorized": False,
        }


class LiquidationSubscription:
    """One optional subscription request, tied to a passive lease and socket.

    The existing hub owns serialization, send/unsubscribe and transport health.
    This adapter never opens a socket, retries, or changes trade/book readiness.
    A replacement or reconnect requires a new instance and a fresh ACK.
    """

    def __init__(self, lease: LiquidationLease, socket: object,
                 requested_at_ms: int, *, capacity: int = 2048):
        if socket is None:
            raise ValueError("socket required")
        # Validate all lease/capacity inputs before a request can be emitted.
        LiquidationObservation(lease, requested_at_ms, capacity=capacity)
        self._lease = lease
        self._socket = socket
        self._requested_at_ms = requested_at_ms
        self._capacity = capacity
        self._request_id = "liq:" + uuid4().hex
        self._state = "NOT_SENT"
        self._tape: LiquidationObservation | None = None

    @property
    def topic(self) -> str:
        return f"allLiquidation.{self._lease.symbol}"

    def request_payload(self) -> dict | None:
        if self._state != "NOT_SENT":
            return None
        self._state = "ACK_PENDING"
        return {"op": "subscribe", "req_id": self._request_id,
                "args": [self.topic]}

    def _matches(self, lease: LiquidationLease, socket: object) -> bool:
        return lease == self._lease and socket is self._socket

    def acknowledge(self, lease: LiquidationLease, socket: object,
                    message: object, *, received_at_ms: int) -> bool:
        if (self._state != "ACK_PENDING" or not self._matches(lease, socket)
                or not isinstance(message, dict)
                or message.get("op") != "subscribe"
                or message.get("req_id") != self._request_id):
            return False
        if (message.get("success") is not True
                or not _timestamp(received_at_ms)
                or received_at_ms < self._requested_at_ms):
            self.invalidate("ACK_REJECTED_OR_INVALID")
            return False
        self._tape = LiquidationObservation(
            lease, received_at_ms, capacity=self._capacity)
        self._state = "ACKNOWLEDGED"
        return True

    def invalidate(self, reason: str) -> None:
        if self._state == "ACKNOWLEDGED" and self._tape is not None:
            self._tape.invalidate(reason)
        self._state = "INVALIDATED"

    def observe(self, lease: LiquidationLease, socket: object,
                message: object, *, received_at_ms: int) -> bool:
        if (self._state != "ACKNOWLEDGED" or self._tape is None
                or not self._matches(lease, socket)):
            return False
        return self._tape.observe(lease, message, received_at_ms=received_at_ms)

    def snapshot(self, lease: LiquidationLease, socket: object, *,
                 start_ms: int, decision_ms: int,
                 connected_through_ms: int) -> dict:
        if self._tape is not None and self._matches(lease, socket):
            return self._tape.snapshot(
                lease, start_ms=start_ms, decision_ms=decision_ms,
                connected_through_ms=connected_through_ms)
        return {
            "lease": self._lease, "acknowledged_at_ms": None,
            "start_ms": start_ms, "decision_ms": decision_ms,
            "status": "UNKNOWN",
            "reason": self._state if self._matches(lease, socket)
                      else "COVERAGE_UNPROVEN",
            "events": (), "source_complete": False,
            "trading_authorized": False,
        }
