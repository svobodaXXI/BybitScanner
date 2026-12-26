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
if sys.argv[1:] != ["--execution-only"]:
    raise SystemExit(
        "HISTORICAL_PAPER_AUTO_PARITY_UNPROVEN: the pinned BOX candidate uses "
        "a fixed admission boundary; pass --execution-only only to test "
        "post-admission virtual execution, not trading-strategy parity"
    )
sys.argv = [sys.argv[0]]
print("EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY", flush=True)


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

except BaseException:
    traceback.print_exc(file=sys.stdout)
    sys.exit(1)
