"""SIMULATION transport only; never a source of live receipt authority."""
from copy import deepcopy
from collections import deque

from terminal.market_data.impulse_observation import PublicTradeObservation
from research.simulator_v2.causal_timeline import MarketEvent
from research.simulator_v2.historical_orderbook import (
    HistoricalBybitOrderBook, pinned_l2_source_sha256,
)


class CausalIngress:
    """Publish one event at a time; modeled receipts and trade sequences."""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self._tick = -1
        self._sequence = 0
        self._book = deque(maxlen=1024)
        self._tape = PublicTradeObservation(symbol)
        self._tape.enable_certification_buffer()
        self._epoch = 0
        self._reconstructor = HistoricalBybitOrderBook(symbol=symbol, depth=200)
        self._state = None
        self._book_source_sha256 = None
        self._failed = False
        self._lease = None
        self._acks = {}
        self._lease_book = deque(maxlen=1024)
        self._lease_epoch = 0
        self._lease_tape = None
        self._promotion_ms = None

    def clock_ms(self):
        if self._tick < 0:
            raise RuntimeError("virtual clock not initialized")
        return (self._tick + 9) // 10

    @property
    def current_book_state(self):
        """Latest immutable reconstructed L2 state; never OHLC or fill evidence."""
        return self._state

    @property
    def current_book_generation(self) -> int:
        """Modeled subscription generation of the current reconstructed state."""
        return self._epoch

    @property
    def continuity_failed(self) -> bool:
        return self._failed

    @property
    def current_pinned_book_sha256(self) -> str | None:
        """All reconstructed frames in this generation came from one pinned file.

        This does not certify exchange capture completeness or live receipt time.
        """
        return None if self._failed else self._book_source_sha256

    def advance_decision_cut(self, cut_ms: int) -> None:
        """Advance to the first provable integer cut after one complete ms bucket."""
        if self._failed or self._tick < 0:
            raise RuntimeError("causal ingress is unavailable")
        expected = self._tick // 10 + 1
        if type(cut_ms) is not int or cut_ms != expected:
            raise ValueError("decision cut must immediately follow the completed event bucket")
        # The cut is a clock phase, not a fabricated market event.  Retain one
        # 100us tick before the next integer millisecond so a later event in
        # the completed bucket is rejected while the next millisecond remains valid.
        self._tick = cut_ms * 10 - 1

    def _advance_empty_interval(self, cut_ms: int) -> None:
        """Advance only after the replay cursor proves the interval empty."""
        if self._failed or self._tick < 0:
            raise RuntimeError("causal ingress is unavailable")
        if type(cut_ms) is not int or cut_ms < self.clock_ms():
            raise ValueError("invalid empty interval cut")
        self._tick = max(self._tick, cut_ms * 10 - 1)

    def publish(self, event: MarketEvent):
        if self._failed:
            raise RuntimeError("causal ingress blocked")
        try:
            if event.tick < self._tick:
                raise ValueError("causal clock regression")
            row = deepcopy(event.payload)
            if event.channel == "L2":
                if row["topic"] != f"orderbook.200.{self.symbol}" or row["ts"] * 10 != event.tick:
                    raise ValueError("foreign book or timestamp")
                state = self._reconstructor.apply(row)
                if len(state.bids) > 200 or len(state.asks) > 200:
                    raise ValueError("historical L200 depth exceeded")
                self._state = state
                source = pinned_l2_source_sha256(event)
                if row["type"] == "snapshot":
                    self._book.clear()
                    self._epoch += 1
                    self._book_source_sha256 = source
                elif row["type"] != "delta" or not self._book:
                    raise ValueError("missing book baseline")
                elif source != self._book_source_sha256:
                    # An unpinned or foreign delta invalidates provenance until
                    # the next actual pinned snapshot, not just the next delta.
                    self._book_source_sha256 = None
                self._book.append((event.available_ms, row))
                if self._lease is not None and self._lease_book:
                    if row["type"] == "snapshot":
                        self._lease_book.clear()
                        self._lease_epoch += 1
                    self._lease_book.append((event.available_ms, row))
                elif (self._lease is not None and self._promotion_ms is not None
                      and state.engine_at_ms >= self._promotion_ms):
                    self._lease_epoch += 1
                    self._lease_book.append((event.available_ms, self.virtual_book_snapshot()))
            else:
                self._sequence += 1
                frame = {"topic": f"publicTrade.{self.symbol}", "data": [{
                    "s": row["symbol"], "i": row["trdMatchID"],
                    "T": event.tick // 10, "S": row["side"],
                    "seq": self._sequence, "p": row["price"], "v": row["size"],
                }]}
                if not self._tape.observe(frame, received_at_ms=event.available_ms):
                    raise ValueError("trade ingress rejected")
                if self._lease_tape is not None and not self._lease_tape.observe(
                        frame, received_at_ms=event.available_ms):
                    raise ValueError("virtual subscription trade rejected")
            self._tick = event.tick
        except Exception:
            self._failed = True
            raise

    def open_subscription(self):
        """Create a modeled passive trade lease, without historical backfill."""
        if self._failed:
            raise RuntimeError("causal ingress blocked")
        if self._lease is not None:
            return self._lease
        now = self.clock_ms()
        self._lease = object()
        self._lease_tape = PublicTradeObservation(self.symbol)
        self._lease_tape.enable_certification_buffer()
        self._acks = {f"publicTrade.{self.symbol}": {
            "generation": self._lease_tape.snapshot()["generation"],
            "received_at_ms": now,
        }}
        return self._lease

    def promote_subscription(self, lease):
        if self._failed or lease is None or lease is not self._lease:
            return False
        if self._lease_book:
            return True
        if self._promotion_ms is None:
            now = self.clock_ms()
            self._promotion_ms = now
            self._acks[f"orderbook.200.{self.symbol}"] = {
                "generation": self._lease_tape.snapshot()["generation"],
                "received_at_ms": now,
            }
        return True

    def subscription_snapshot(self, lease):
        if self._failed or lease is None or lease is not self._lease or not self._lease_book:
            return None
        return {
            "book_frames": tuple(self._lease_book),
            "tape": self._lease_tape.snapshot(),
            "subscription_acks": deepcopy(self._acks),
            "book_epoch": self._lease_epoch,
            "namespace": "SIMULATION",
            "receipt_provenance": "MODELED",
            "trade_sequence_provenance": "MODELED",
        }

    def close_subscription(self, lease):
        if lease is None or lease is not self._lease:
            return False
        self._lease = None
        self._lease_tape = None
        self._lease_book.clear()
        self._acks.clear()
        self._promotion_ms = None
        return True

    def virtual_book_snapshot(self):
        """Model a subscription snapshot from the current causal book only.

        This is not an original exchange message or a subscription ACK.
        Preserve the original update identity and expose its source time.
        """
        if self._failed or self._state is None:
            raise RuntimeError("causal book unavailable")
        state = self._state
        return {
            "topic": f"orderbook.200.{self.symbol}",
            "type": "snapshot", "ts": state.available_at_ms, "cts": state.engine_at_ms,
            "data": {
                "s": self.symbol, "u": state.update_id, "seq": state.sequence,
                "b": [[str(p), str(q)] for p, q in state.bids],
                "a": [[str(p), str(q)] for p, q in state.asks],
            },
            "simulation_provenance": {
                "kind": "MODELED_SUBSCRIPTION_SNAPSHOT",
                "source_ts": state.available_at_ms,
                "source_cts": state.engine_at_ms,
            },
        }

    def snapshot(self):
        """Detached diagnostic view; not a cursor input."""
        return deepcopy(self._observer_snapshot())

    def _observer_snapshot(self):
        """Private read-only observer view; preserve ingress row identity."""
        if self._failed:
            raise RuntimeError("causal ingress blocked")
        return {
            "book_frames": tuple(self._book),
            "tape": self._tape.snapshot(),
            "subscription_acks": {},
            "book_epoch": self._epoch,
            "namespace": "SIMULATION",
            "receipt_provenance": "MODELED",
            "trade_sequence_provenance": "MODELED",
        }
