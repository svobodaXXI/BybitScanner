"""Bounded, checksum-pinned public Bybit trade tape for read-only Robot flow replay.

Optional input for the existing SIMULATION Wedge run. Does not infer trade
aggressor side from candles and never downloads or changes the raw archive.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
from pathlib import Path
from datetime import datetime, timezone

from robot_entry_flow_evidence import TakerPrint, normalize_bybit_taker_print
from research.simulator_v2.history import MINUTE_MS
from research.simulator_v2.trade_archive import MAX_ARCHIVE_BYTES, MAX_RECORDS
from research.simulator_v2.trade_range import TradeDayProof, _ordered_proofs

MAX_FOCUSED_PRINTS = 200_000
DAY_MS = 1440 * MINUTE_MS


def pinned_taker_minutes(
    *, archive_dir: Path, symbol: str, proofs: tuple[TradeDayProof, ...],
    start_ms: int, end_ms: int, latest_closed_boundary_ms: int,
) -> dict[int, tuple[TakerPrint, ...]]:
    """Load only selected completed M1 intervals, with a strict memory budget.

    The caller must provide the exact raw compressed files matching the
    immutable, already verified M1 manifest. Whole-day raw checksums are
    checked before any replay evidence is returned. Archives can be in
    reverse chronological order; sort by (timestamp, trade_id) only inside
    each minute. Timestamp ties are not proof of exchange execution order.
    """
    _, proof_start_ms, proof_end_ms = _ordered_proofs(
        proofs, symbol=symbol,
        latest_closed_boundary_ms=latest_closed_boundary_ms,
    )
    if (type(start_ms) is not int or type(end_ms) is not int
            or start_ms < proof_start_ms or not start_ms < end_ms <= proof_end_ms
            or start_ms % MINUTE_MS or end_ms % MINUTE_MS):
        raise ValueError("focused trade window must be completed pinned M1")
    if (not isinstance(archive_dir, Path) or archive_dir.is_symlink()
            or not archive_dir.is_dir()):
        raise ValueError("explicit safe local trade archive directory required")

    # Preflight all required selected days. Never replay on a partial or
    # different source; only the selected days are read.
    sources: list[Path] = []
    for i, proof in enumerate(proofs):
        day_start_ms = proof_start_ms + i * DAY_MS
        if day_start_ms >= end_ms or day_start_ms + DAY_MS <= start_ms:
            continue
        path = archive_dir / f"{symbol}{proof.utc_day.isoformat()}.csv.gz"
        _verify_pinned_taker_file(path, proof.raw_archive_sha256)
        sources.append(path)

    minutes = _read_pinned_taker_minutes(
        sources, symbol=symbol, start_ms=start_ms, end_ms=end_ms,
    )
    expected = range(start_ms, end_ms, MINUTE_MS)
    if any(minute not in minutes for minute in expected):
        raise ValueError("raw taker tape has missing minutes in the pinned M1 range")
    return {
        minute: tuple(sorted(minutes[minute], key=lambda p: (p.event_ms, p.trade_id)))
        for minute in expected
    }


def _verify_pinned_taker_file(path: Path, sha256: str) -> None:
    if (path.is_symlink() or not path.is_file()
            or not 0 < path.stat().st_size <= MAX_ARCHIVE_BYTES):
        raise ValueError("missing or unsafe pinned raw trade archive")
    if (not isinstance(sha256, str) or len(sha256) != 64
            or any(c not in "0123456789abcdef" for c in sha256)):
        raise ValueError("explicit raw taker SHA-256 required")
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    if sha.hexdigest() != sha256:
        raise ValueError("pinned raw trade archive SHA-256 mismatch")


def _read_pinned_taker_minutes(
    sources: list[Path], *, symbol: str, start_ms: int, end_ms: int,
    day_start_ms: int | None = None,
) -> dict[int, list[TakerPrint]]:
    minutes: dict[int, list[TakerPrint]] = {}
    total = 0
    seen: set[str] = set()
    for path in sources:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"timestamp", "symbol", "trdMatchID", "price", "size", "side"}
            if (not reader.fieldnames
                    or len(reader.fieldnames) != len(set(reader.fieldnames))
                    or not required.issubset(reader.fieldnames)):
                raise ValueError("pinned Bybit trade archive lacks actual taker side")
            count = 0
            for row in reader:
                count += 1
                if count > MAX_RECORDS:
                    raise ValueError("pinned public trade archive row limit exceeded")
                # Parse only rows in the focused window; input is an already
                # hash-verified original used for the derived M1 cache.
                try:
                    from decimal import Decimal
                    stamp = Decimal(str(row["timestamp"]))
                    if not stamp.is_finite() or stamp < 0:
                        raise ValueError("invalid pinned trade timestamp")
                    ts_ms = int(stamp * 1000)
                except (ArithmeticError, ValueError, TypeError) as exc:
                    raise ValueError("invalid pinned trade timestamp") from exc
                if day_start_ms is not None and (
                    row["symbol"] != symbol or not day_start_ms <= ts_ms < day_start_ms + DAY_MS
                ):
                    raise ValueError("foreign symbol or UTC day in pinned taker archive")
                if not start_ms <= ts_ms < end_ms:
                    continue
                trade = normalize_bybit_taker_print(row, layout="PUBLIC_TRADE_ARCHIVE")
                if trade.symbol != symbol or trade.trade_id in seen:
                    raise ValueError("foreign or duplicated pinned taker print")
                seen.add(trade.trade_id)
                total += 1
                if total > MAX_FOCUSED_PRINTS:
                    raise ValueError("focused taker tape exceeds bounded memory budget")
                minute = ts_ms // MINUTE_MS * MINUTE_MS
                minutes.setdefault(minute, []).append(trade)

    return minutes


def pinned_taker_window(
    path: Path, *, symbol: str, sha256: str, start_ms: int, end_ms: int,
) -> tuple[TakerPrint, ...]:
    """Original prints in one exact event-time window, independent of derived M1.

    Sparse/empty windows are observations, not proof of no trades on the
    exchange. No receive-time, live coverage or synthetic candles are inferred.
    The existing complete-minute adapter retains its strict default contract.
    """
    if (not isinstance(path, Path) or path.parent.is_symlink()
            or not isinstance(symbol, str) or not symbol.isascii()
            or not symbol.isalnum() or not symbol.endswith("USDT")
            or type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms < end_ms
            or start_ms // DAY_MS != (end_ms - 1) // DAY_MS):
        raise ValueError("one exact UTC-day taker window required")
    day = datetime.fromtimestamp(start_ms // 1000, timezone.utc).date()
    if path.name != f"{symbol}{day.isoformat()}.csv.gz":
        raise ValueError("pinned taker archive name mismatch")
    _verify_pinned_taker_file(path, sha256)
    minutes = _read_pinned_taker_minutes(
        [path], symbol=symbol, start_ms=start_ms, end_ms=end_ms,
        day_start_ms=start_ms // DAY_MS * DAY_MS,
    )
    return tuple(sorted(
        (p for bucket in minutes.values() for p in bucket),
        key=lambda p: (p.event_ms, p.trade_id),
    ))


def iter_pinned_taker_events(
    path: Path, *, symbol: str, sha256: str, start_ms: int, end_ms: int,
):
    """Exact archive ticks, stable source order on ties; no live receipt claim."""
    from research.simulator_v2.causal_timeline import MarketEvent, trade_tick

    if type(start_ms) is not int or type(end_ms) is not int or not (
        0 <= start_ms < end_ms and start_ms // DAY_MS == (end_ms - 1) // DAY_MS
    ):
        raise ValueError("one exact UTC-day taker window required")
    day = datetime.fromtimestamp(start_ms // 1000, timezone.utc).date()
    if path.name != f"{symbol}{day.isoformat()}.csv.gz":
        raise ValueError("pinned taker archive name mismatch")
    _verify_pinned_taker_file(path, sha256)
    events = []
    seen = set()
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", "symbol", "trdMatchID", "price", "size", "side"}
        if (not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames))
                or not required.issubset(reader.fieldnames)):
            raise ValueError("invalid taker archive fields")
        for count, row in enumerate(reader, 1):
            if count > MAX_RECORDS:
                raise ValueError("taker archive row limit exceeded")
            tick = trade_tick(row["timestamp"])
            if row["symbol"] != symbol or tick // (DAY_MS * 10) != start_ms // DAY_MS:
                raise ValueError("foreign symbol or UTC day")
            if not start_ms * 10 <= tick < end_ms * 10:
                continue
            trade = normalize_bybit_taker_print(row, layout="PUBLIC_TRADE_ARCHIVE")
            if trade.symbol != symbol or trade.trade_id in seen:
                raise ValueError("foreign or duplicated taker print")
            seen.add(trade.trade_id)
            events.append(MarketEvent(tick, "TRADE", row))
            if len(events) > MAX_FOCUSED_PRINTS:
                raise ValueError("focused taker tape exceeds bounded memory budget")
    yield from sorted(events, key=lambda event: event.tick)
