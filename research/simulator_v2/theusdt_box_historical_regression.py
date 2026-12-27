import ast
import contextlib
import csv
import hashlib
import io
import sys
import traceback
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from types import SimpleNamespace

import requests
from research.historical_market_replay import Candle
from terminal.market_data.instrument_registry import InstrumentRegistry

sys.stderr = sys.stdout

# Historical market execution after a forced candidate handoff is NOT PAPER_AUTO.
# Fail closed by default: callers must explicitly opt in to the narrow
# execution-only regression. This switch never authorizes or emulates admission.
_MODE = sys.argv[1:]
if _MODE not in (["--execution-only"], ["--auto-admission-audit"]):
    raise SystemExit(
        "HISTORICAL_PAPER_AUTO_PARITY_UNPROVEN: choose --auto-admission-audit "
        "to replay Scanner -> PAPER_AUTO decisions without trading, or "
        "--execution-only for forced post-admission exchange regression"
    )
sys.argv = [sys.argv[0]]
if _MODE == ["--execution-only"]:
    print("EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY", flush=True)
else:
    print("AUTO_ADMISSION_AUDIT_ONLY_NO_TRADE_PARITY", flush=True)


def ms(day, hour=0, minute=0):
    return int(datetime(2026, 11, day, hour, minute,
                        tzinfo=timezone.utc).timestamp() * 1000)

symbol = "THEUSDT"
root = Path("historical-data") / symbol
source = Path("research/simulator_v2/rareusdt_box_catchup_l2_scenario.py")
csv_path = root / "THEUSDT_kline_1m_2026-11-27_2026-11-30.csv"

try:
    registry = InstrumentRegistry(requests.Session())
    registry.refresh()
    instrument = registry.get(symbol)
    if instrument is None:
        raise ValueError("THEUSDT instrument metadata unavailable")

    tick = instrument.tick_size
    step = instrument.quantity_step
    minimum = instrument.min_order_quantity

    candles = []
    previous = None
    with csv_path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != [
            "timestamp", "open", "high", "low", "close", "volume", "turnover"
        ]:
            raise ValueError("Unexpected official M1 schema")
        for row in reader:
            t = int(row["timestamp"])
            if not ms(28) <= t < ms(29, 9):
                continue
            if previous is not None and t != previous + 60000:
                raise ValueError(f"M1 gap after {previous}")
            candles.append(Candle(
                start_ms=t, interval_ms=60000,
                open=Decimal(row["open"]),
                high=Decimal(row["high"]),
                low=Decimal(row["low"]),
                close=Decimal(row["close"]),
                volume=Decimal(row["volume"]),
            ))
            previous = t

    if len(candles) != 1980 or candles[0].start_ms != ms(28):
        raise ValueError(f"Incomplete official M1: {len(candles)}")

    price = next(c.close for c in candles if c.end_ms == ms(29, 6, 5))
    quantity = (Decimal("100") / price / step).to_integral_value(
        rounding=ROUND_DOWN
    ) * step
    # Four equal native BOX orders, each aligned to the exchange step.
    grid_step = step * 4
    quantity = (quantity / grid_step).to_integral_value(
        rounding=ROUND_DOWN
    ) * grid_step
    if quantity / 4 < minimum:
        raise ValueError("Research BOX slot below instrument minimum")

    if _MODE == ["--auto-admission-audit"]:
        if (
            hashlib.sha256(csv_path.read_bytes()).hexdigest()
            != "c92298067811e9f5437ea3887e7ee6a2e1361241f3c45f7ee65c2e0fb5c70fbd"
            or tick != Decimal("0.00001")
            or quantity != Decimal("3024")
        ):
            raise ValueError("THEUSDT_AUTO_AUDIT_ARCHIVE_OR_INSTRUMENT_CHANGED")
        # This is the first causal admission slice, NOT a trade simulation.
        # It deliberately does not supply a protection HEALTHY witness or
        # MARKET preflight. Unknown evidence remains WAIT; no virtual orders.
        import json
        from collections import Counter
        from research.simulator_v2.session import VirtualReplaySession
        from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
        from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
        from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
        from research.simulator_v2.protection_ingress import HistoricalProtectionIngress

        session = VirtualReplaySession(
            simulation_run_id="theusdt-paper-auto-observation",
            symbol=symbol, initial_balance=Decimal("1000"),
            ikigai_scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
            execution_mode="HISTORICAL_L2",
        )
        terms = BoxSimulationRiskTerms(
            tick_size=tick, working_quantity=quantity,
            quantity_step=step, minimum_quantity=minimum,
            maximum_notional_usdt=Decimal("1000"),
            maximum_loss_usdt=Decimal("300"),
            entry_fee_rate=Decimal("0.0006"),
            exit_fee_rate=Decimal("0.0006"),
            adverse_stop_slippage_per_unit=Decimal("0"),
            additional_cost_allowance_usdt=Decimal("0"),
        )
        # Reuse the native historical venue. Apply each original L200 frame
        # BEFORE closing the matching M1; the Scanner must never see future L2.
        # Missing original subscription/ingress transport metrics still cannot
        # certify protection health or authorize an execution.
        from research.simulator_v2.historical_orderbook import (
            iter_pinned_orderbook_events, HistoricalBybitOrderBook,
        )
        pin = "c62dee895804ef27325141c2f29a671c805328ad60ac91119d81d5bceeb2d11f"
        l2_source = iter_pinned_orderbook_events(
            root / "2026-11-29_THEUSDT_ob200.data.zip",
            symbol=symbol, depth=200, sha256=pin,
            end_exclusive_ms=ms(29, 9),
        )
        reconstructor = HistoricalBybitOrderBook(symbol=symbol, depth=200)
        next_event = next(l2_source, None)
        first_l2_ms = next_event.available_ms if next_event is not None else None
        last_book = None
        event_count = 0
        # Count completed SIMULATION owner handoffs, NOT protection-owner health.
        ingress_clock = [0]
        venue_ingress = HistoricalProtectionIngress(lambda: ingress_clock[0])
        venue_l2_deliveries = 0
        policy_l2_deliveries = 0
        modeled_generation = 0
        l2_arrivals = []
        decisions = []
        robot = None

        def deliver_book(state, generation):
            # In this no-trade audit the native quote owner must see the
            # same causal book after the venue, with no possible close port.
            if robot is None:
                raise RuntimeError("HISTORICAL_QUOTE_OWNER_NOT_INITIALIZED")
            if session.exchange.on_historical_book(state) is not None:
                raise RuntimeError("AUTO_AUDIT_UNAUTHORIZED_VENUE_FILL")
            robot.advance_historical_event_clock(state.available_at_ms)
            if robot.observe_historical_protection_book(
                state, source_generation=generation,
            ) is not None:
                raise RuntimeError("AUTO_AUDIT_UNEXPECTED_PROTECTION_OBLIGATION")

        try:
            for candle in candles:
                # The historical venue refuses L2 at or beyond this close.
                # A frame on the boundary belongs to the NEXT M1 interval.
                while next_event is not None and next_event.available_ms < candle.end_ms:
                    state = reconstructor.apply(next_event.payload)
                    ingress_clock[0] = state.available_at_ms
                    # Replay baseline revision, not original WS reconnect evidence.
                    if next_event.payload["type"] == "snapshot":
                        modeled_generation += 1
                    venue_ingress.enqueue(
                        f"venue-l2-{event_count}",
                        lambda state=state, generation=modeled_generation: deliver_book(
                            state, generation,
                        ),
                    )
                    venue_ingress.drain()
                    venue_l2_deliveries += 1
                    policy_l2_deliveries += 1
                    last_book = state
                    event_count += 1
                    next_event = next(l2_source, None)
                session.step(candle)
                if robot is None:
                    robot = ConnectedSimulationRobot(
                        session, tick_size=tick, terms=terms,
                    )
                    robot.arm_historical_paper_auto()
                arrivals = robot.observe_closed_box_paper_auto()
                decisions.extend(arrivals)
                for formation_id, _, _ in arrivals:
                    age_ms = (
                        candle.end_ms - last_book.available_at_ms
                        if last_book is not None
                        and last_book.available_at_ms < candle.end_ms
                        else None
                    )
                    status = (
                        "BEFORE_ARCHIVE_L2" if (
                            first_l2_ms is not None
                            and candle.end_ms < first_l2_ms
                        ) else "NO_PROVEN_L2" if age_ms is None
                        else "L2_STALE" if age_ms > 2000
                        else "L2_FRESH"
                    )
                    l2_arrivals.append({
                        "formation_id": formation_id,
                        "at_ms": candle.end_ms,
                        "l2_age_ms": age_ms,
                        "l2_within_2000ms": status == "L2_FRESH",
                        "source_status": status,
                    })
            # Complete the source integrity scan without handing future
            # events to the venue after the replay's last closed candle.
            while next_event is not None:
                reconstructor.apply(next_event.payload)
                event_count += 1
                next_event = next(l2_source, None)
            if (venue_ingress.continuity_failed
                    or venue_l2_deliveries > event_count
                    or policy_l2_deliveries != venue_l2_deliveries):
                raise RuntimeError("HISTORICAL_VENUE_OWNER_CONTINUITY_FAILED")
            counts = Counter(outcome for _, outcome, _ in decisions)
            reasons = Counter(
                reason for _, outcome, reason in decisions
                if outcome in ("WAIT", "REJECT")
            )
            from terminal.application.robot_autopilot import OUTCOME_ALLOW
            if (counts.get(OUTCOME_ALLOW, 0)
                    or session.account.fills
                    or session.exchange.events
                    or session.exchange.robot_limits
                    or session.exchange.robot_markets
                    or session.exchange.robot_stop is not None):
                raise RuntimeError("AUTO_AUDIT_UNAUTHORIZED_EXECUTION")
            print(json.dumps({
                "contour": "HISTORICAL_SCANNER_TO_PAPER_AUTO_ADMISSION_AUDIT",
                "namespace": "SIMULATION",
                "not_trade_parity": True,
                "protection_evidence": "UNAVAILABLE",
                "market_preflight": "UNAVAILABLE",
                "closed_m1": len(candles),
                "official_m1_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
                "auto_outcomes": dict(sorted(counts.items())),
                "auto_reason_codes": dict(sorted(reasons.items())),
                "l2_archive_frames_validated": event_count,
                "first_l2_ms": first_l2_ms,
                "l2_arrival_status_counts": dict(sorted(Counter(
                    item["source_status"] for item in l2_arrivals
                ).items())),
                "l2_arrival_evidence": l2_arrivals,
                "l2_is_not_protection_health": True,
                "l2_delivered_to_native_exchange": True,
                "l2_bounded_simulation_venue_deliveries": venue_l2_deliveries,
                "native_protection_quote_policy_connected": True,
                "native_protection_quote_policy_l2_deliveries": policy_l2_deliveries,
                "native_protection_owner_connected": False,  # close execution unconnected
                "native_protection_close_port": "UNAVAILABLE",
                "source_refusals": [
                    {"formation_id": fid, "reason": why}
                    for fid, outcome, why in decisions
                    if outcome == "SOURCE_REFUSED"
                ][:20],
                "durable_auto_decisions": robot._store.count_robot_auto_decisions(
                    robot.account_id),
                "fills": len(session.account.fills),
                "venue_events": len(session.exchange.events),
            }, sort_keys=True))
        finally:
            if robot is not None:
                robot.close()
        sys.exit(0)

    tree = ast.parse(source.read_text(encoding="utf-8-sig"))

    class Adapt(ast.NodeTransformer):
        def __init__(self):
            self.chunks = 0
            self.quantity = 0
            self.source_label = 0

        def visit_If(self, node):
            if any(
                isinstance(child, ast.Assign)
                and isinstance(child.value, ast.Call)
                and isinstance(child.value.func, ast.Name)
                and child.value.func.id == "import_local_trade_range"
                for child in node.orelse
            ):
                self.chunks += 1
                return ast.copy_location(
                    ast.Assign(
                        targets=[ast.Name(id="chunks", ctx=ast.Store())],
                        value=ast.Name(id="_THE_CHUNKS", ctx=ast.Load()),
                    ), node
                )
            return self.generic_visit(node)

        def visit_Assign(self, node):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
                names = [
                    x.id for x in node.targets[0].elts
                    if isinstance(x, ast.Name)
                ]
                if names == ["tick", "quantity"] and isinstance(node.value, ast.Tuple):
                    values = [getattr(x, "value", None) for x in node.value.elts]
                    if values == ["0.000001", "18692"]:
                        self.quantity += 1
                        node.value = ast.Tuple(
                            elts=[
                                ast.Name(id="_THE_TICK", ctx=ast.Load()),
                                ast.Name(id="_THE_QUANTITY", ctx=ast.Load()),
                            ],
                            ctx=ast.Load(),
                        )
            return self.generic_visit(node)

        def visit_Constant(self, node):
            if node.value == "TRADE_DERIVED_M1":
                self.source_label += 1
                return ast.copy_location(
                    ast.Constant("BYBIT_OFFICIAL_LOCAL_CSV"), node
                )
            return node

    adapter = Adapt()
    tree = ast.fix_missing_locations(adapter.visit(tree))
    if (adapter.chunks, adapter.quantity, adapter.source_label) != (1, 1, 1):
        raise ValueError(
            f"Driver structure changed: {adapter.chunks}, "
            f"{adapter.quantity}, {adapter.source_label}"
        )

    namespace = {
        "__name__": "the_offline_box_replay",
        "__file__": str(source),
        "_THE_CHUNKS": (SimpleNamespace(candles=tuple(candles)),),
        "_THE_TICK": str(tick),
        "_THE_QUANTITY": str(quantity),
    }

    exec(compile(tree, str(source), "exec"), namespace)

    original_merge = namespace["merge_market_events"]

    def after_first_book(books, trades, *, tie_first):
        initialized = False
        skipped = 0
        for event in original_merge(books, trades, tie_first=tie_first):
            if not initialized:
                if event.channel == "TRADE":
                    skipped += 1
                    continue
                if event.channel != "L2":
                    raise ValueError("Unexpected historical channel")
                initialized = True
                print("FIRST_L2_MS", event.tick // 10, flush=True)
                print("PRE_L2_TRADES_EXCLUDED", skipped, flush=True)
            yield event
        if not initialized:
            raise ValueError("No historical L2 available")

    namespace["merge_market_events"] = after_first_book



    namespace.update({
        "SYMBOL": symbol,
        "DAY": datetime(2026, 11, 29).date(),
        "TRADE_SHA":
            "37ed43266d8e644e4baf275e40450e00e022d0f88313e5c980568de26e3ab5d3",
        "BOOK_SHA":
            "c62dee895804ef27325141c2f29a671c805328ad60ac91119d81d5bceeb2d11f",
        "DAY_START_MS": ms(29),
        "LATEST_CLOSED_BOUNDARY_MS": ms(30),
        "END": ms(29, 9),
        "ADMISSION_M1_MS": ms(29, 6, 5),
        "DECISION_MS": ms(29, 6, 5),
        "APPROVED_MS": ms(29, 6, 5),
        "FORMATION_ID": "5m:SHORT:1795924800000:1795926300000",
    })

    print("THEUSDT BOX 2026-11-29 06:05 UTC", flush=True)
    print("OFFICIAL_M1_SHA256", hashlib.sha256(csv_path.read_bytes()).hexdigest())
    print("RESEARCH_QUANTITY", quantity, "TICK", tick, flush=True)

    sys.argv = [str(source), str(root), "--episode", "RAREUSDT"]
    namespace["main"]()

except SystemExit:
    raise
except BaseException:
    traceback.print_exc(file=sys.stdout)
    sys.exit(1)
