"""Read-only M5 projection of the committed native Box SIMULATION journal."""
from __future__ import annotations

from typing import Callable

from research.historical_market_replay import Candle
from research.simulator_v2.ikigai_observer import IkigaiObservation
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.session import VirtualReplaySession

M5 = 300_000


class BoxVisualReplay:
    def __init__(
        self, *, run_id: str, symbol: str, start_ms: int, end_ms: int,
        on_events: Callable[[list[dict[str, object]]], None] | None = None,
    ) -> None:
        self.run_id = run_id
        self.symbol = symbol
        self.start_ms = start_ms
        self.end_ms = end_ms
        self._on_events = on_events
        self._items: list[dict[str, object]] = []
        self._bar: list[Candle] = []
        self._seen_exchange_events = 0
        self._emitted = 0
        self._fills = 0
        self._event_order = {
            "CANDLE_CLOSED": 0, "BOX_ACCEPTED": 1, "ENTRY_SIGNAL": 2,
            "ENTRY_FILLED": 3, "EXIT_FILLED": 4,
        }

    def _trade_id(self, candidate_id: str) -> str:
        return f"SIMULATION:{self.run_id}:IKIGAI_BOX:{candidate_id}"

    def record_admitted_box(
        self, robot: ConnectedSimulationRobot, observation: IkigaiObservation,
    ) -> None:
        candidate_id = robot.current_candidate_id
        clock_ms = robot.virtual_clock_ms()
        if not candidate_id or observation.simulation_run_id != self.run_id \
                or observation.symbol != self.symbol \
                or observation.available_at_ms > clock_ms:
            raise ValueError("Box visual geometry lacks current campaign identity")
        # A pinned historical Admission (HistoricalBoxAdmission) is admitted
        # after the observation's original close; only the future is invalid.
        f = observation.formation
        self._items.append({
            "kind": "BOX_ACCEPTED", "time_ms": observation.available_at_ms,
            "trade_id": self._trade_id(candidate_id), "side": f.direction,
            "box_geometry": {
                "formation_id": observation.formation_id,
                "timeframe": observation.timeframe,
                "a_time_ms": observation.source_a_ms,
                "b_time_ms": observation.source_b_ms,
                "a_price": f.anchor_start_price, "b_price": f.anchor_end_price,
                "f1": f.fibonacci_1_0, "f1618": f.fibonacci_1_618,
                "f2618": f.fibonacci_2_618,
            },
        })

    def _publish(self) -> None:
        if self._on_events is None or self._emitted == len(self._items):
            return
        pending = sorted(
            self._items[self._emitted:],
            key=lambda item: (item["time_ms"], self._event_order[item["kind"]]),
        )
        frame = [
            {"source": "SIMULATION", "simulation_run_id": self.run_id,
             "sequence": self._emitted + index + 1, **item}
            for index, item in enumerate(pending)
        ]
        self._on_events(frame)
        self._emitted += len(frame)

    def record(
        self, session: VirtualReplaySession, robot: ConnectedSimulationRobot | None,
        minute: Candle,
    ) -> None:
        if not self.start_ms <= minute.start_ms < self.end_ms:
            return
        owners = robot.order_ownership(include_virtual_stop=True) if robot is not None else {}
        events = session.exchange.events
        for event in events[self._seen_exchange_events:]:
            owner = owners.get(event.order_id)
            if event.kind == "SUBMITTED" and owner is not None and owner[1] == "ENTRY":
                request = next((
                    item.entry for item in session.exchange.robot_limits
                    if item.entry.order_id == event.order_id
                ), None)
                if request is not None:
                    self._items.append({
                        "kind": "ENTRY_SIGNAL", "time_ms": event.virtual_time_ms,
                        "side": "LONG" if request.side == "BUY" else "SHORT",
                        "price": float(request.limit_price), "trade_id": self._trade_id(owner[0]),
                    })
        self._seen_exchange_events = len(events)

        for fill, event in zip(
            session.exchange.last_minute_fills,
            session.exchange.last_minute_order_events,
        ):
            owner = owners.get(event.order_id)
            if owner is None or owner[1] not in {"ENTRY", "EXIT"}:
                raise ValueError("Box visual fill lacks exact campaign ownership")
            candidate_id, role = owner
            is_entry = role == "ENTRY"
            self._items.append({
                "kind": "ENTRY_FILLED" if is_entry else "EXIT_FILLED",
                "time_ms": event.virtual_time_ms,
                "side": (
                    "LONG" if fill.side == "BUY" else "SHORT"
                ) if is_entry else (
                    "LONG" if fill.side == "SELL" else "SHORT"
                ),
                "price": float(fill.price), "trade_id": self._trade_id(candidate_id),
                **({} if is_entry else {
                    "reason": "STOP" if event.kind == "STOP_FILLED" else "TAKE",
                }),
            })
            self._fills += 1

        if minute.start_ms % M5 == 0:
            self._bar.clear()
        if minute.start_ms % M5 == 0 or self._bar:
            self._bar.append(minute)
            if len(self._bar) == 5:
                bars = self._bar
                self._items.append({
                    "kind": "CANDLE_CLOSED", "time_ms": bars[-1].end_ms,
                    "candle": {
                        "start_ms": bars[0].start_ms, "end_ms": bars[-1].end_ms,
                        "open": float(bars[0].open),
                        "high": float(max(item.high for item in bars)),
                        "low": float(min(item.low for item in bars)),
                        "close": float(bars[-1].close),
                        "volume": float(sum((item.volume for item in bars), 0)),
                    },
                })
                self._bar = []
                self._publish()

    def document(self, *, source_id: str, expected_fills: int) -> dict[str, object]:
        if self._fills != expected_fills:
            raise ValueError(
                f"Box replay marker count {self._fills} disagrees with "
                f"virtual account {expected_fills}"
            )
        self._publish()
        items = sorted(
            self._items,
            key=lambda item: (item["time_ms"], self._event_order[item["kind"]]),
        )
        return {
            "source": "SIMULATION", "simulation_run_id": self.run_id,
            "mode": "STRATEGY", "demo": False, "timeframe": "5m",
            "symbol": self.symbol,
            "market_data_source": "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M",
            "source_id": source_id,
            "events": [
                {"source": "SIMULATION", "simulation_run_id": self.run_id,
                 "sequence": index, **item}
                for index, item in enumerate(items, 1)
            ],
        }
