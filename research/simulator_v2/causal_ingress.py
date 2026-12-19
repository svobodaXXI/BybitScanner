"""SIMULATION transport only; never a source of live receipt authority."""
from copy import deepcopy
from collections import deque

from terminal.market_data.impulse_observation import PublicTradeObservation
from research.simulator_v2.causal_timeline import MarketEvent
from research.simulator_v2.historical_orderbook import HistoricalBybitOrderBook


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
        self._failed = False

    def clock_ms(self):
        if self._tick < 0:
            raise RuntimeError("virtual clock not initialized")
        return (self._tick + 9) // 10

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
                if row["type"] == "snapshot":
                    self._book.clear()
                    self._epoch += 1
                elif row["type"] != "delta" or not self._book:
                    raise ValueError("missing book baseline")
                self._book.append((event.available_ms, row))
            else:
                self._sequence += 1
                frame = {"topic": f"publicTrade.{self.symbol}", "data": [{
                    "s": row["symbol"], "i": row["trdMatchID"],
                    "T": event.tick // 10, "S": row["side"],
                    "seq": self._sequence, "p": row["price"], "v": row["size"],
                }]}
                if not self._tape.observe(frame, received_at_ms=event.available_ms):
                    raise ValueError("trade ingress rejected")
            self._tick = event.tick
        except Exception:
            self._failed = True
            raise

    def virtual_book_snapshot(self):
        """Model a subscription snapshot from the current causal book only.

        This is not an original exchange message or a subscription ACK.
        Preserve the original update identity and expose its source time.
        """
        if self._failed or self._state is None:
            raise RuntimeError("causal book unavailable")
        state = self._state
        now = self.clock_ms()
        return {
            "topic": f"orderbook.200.{self.symbol}",
            "type": "snapshot", "ts": now, "cts": now,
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
