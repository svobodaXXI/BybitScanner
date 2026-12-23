"""Scanner -> Telegram OBSERVATION bridge for the Broadening Formation («Рупор»).

HORN-4 (DOCUMENTS/SCANNER_BROADENING_FORMATION_HORN_1.md, issue #504):
- detection reuses geometry.broadening.detect_broadening on the already fetched
  snapshot without its newest, possibly open candle;
- 4 confirmed alternating pivots = PRELIMINARY (shown, explicitly provisional),
  5+ = MATURE; no LONG/SHORT;
- observation only: no Robot candidate, no admission, no order, no Autopilot;
  the Telegram card carries only the TradingView link;
- Horn never suppresses or replaces Wedge/Triangle/Box/L-shape; a Wedge result
  on the same snapshot is stored next to the Horn for owner comparison;
- evidence is appended per event and fsynced immediately (detection, OHLC,
  delivery), never held only in memory until the end of the pass.
"""

import json
import os
import re
import time

import config
from geometry.broadening import detect_broadening
from geometry.broadening_chart import broadening_caption, render_broadening_chart
from notification import (
    archive_source_chart, build_tradingview_keyboard, get_telegram_chat_ids,
    get_telegram_owner_chat_id, send_photo,
)
from signal_memory import load_memory, save_memory

_SAFE_SYMBOL = re.compile(r"^[A-Z0-9]+$")
DEFAULT_EVIDENCE_DIR = os.path.join("runtime", "terminal", "horn_observations")  # gitignored runtime data
EVENTS_FILE = "events.jsonl"
PROGRESS_FILE = "progress.json"


def horn_observation_enabled():
    """Owner-paused by default; only an explicit 1 opts back in."""
    return os.environ.get("BYBITSCANNER_HORN_OBSERVATION", "0") == "1"


def evidence_root():
    return os.environ.get("BYBITSCANNER_HORN_EVIDENCE_DIR") or DEFAULT_EVIDENCE_DIR


def append_event(record, root=None):
    """Append one JSON line and fsync it, so it survives a stopped process."""
    root = root or evidence_root()
    os.makedirs(root, exist_ok=True)
    record = {"recorded_at_ms": int(time.time() * 1000), **record}
    with open(os.path.join(root, EVENTS_FILE), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write_progress(progress, root=None):
    """Atomically replace progress.json with the current Scanner pass counters."""
    root = root or evidence_root()
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, PROGRESS_FILE)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"updated_at_ms": int(time.time() * 1000), **progress}, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def read_progress(root=None):
    """Bounded, allow-listed LAST-WRITTEN Scanner snapshot, without PAPER owner/DB.

    Old or malformed progress files are not interpreted as completion.
    Nothing in this file proves the Scanner process is currently running:
    its timestamp and pass ID are part of the returned evidence.
    """
    path = os.path.join(root or evidence_root(), PROGRESS_FILE)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(8193)
    except FileNotFoundError:
        return None
    if len(raw) > 8192:
        raise ValueError("scanner progress exceeds bounded read")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("scanner progress malformed") from error
    if not isinstance(value, dict):
        raise ValueError("scanner progress not a record")
    fields = (
        "updated_at_ms", "symbols_done", "symbols_total",
        "timeframes_done", "timeframes_total",
        "horn_found", "horn_sent", "mirror_candidates",
        "sent_to_telegram", "errors",
    )
    if any(type(value.get(k)) is not int or value[k] < 0 for k in fields):
        raise ValueError("scanner progress counters invalid")
    # Historical dual-discovery snapshots remain readable as last-written
    # evidence. Current discovery has exactly one primary timeframe per symbol.
    symbols_total = value["symbols_total"]
    passes = 1 if value["timeframes_total"] == symbols_total else 2
    if not (value["symbols_done"] <= symbols_total <= 100000
            and value["timeframes_total"] == passes * symbols_total
            and value["timeframes_done"] <= value["timeframes_total"]
            and value["symbols_done"] * passes <= value["timeframes_done"]):
        raise ValueError("scanner progress counts inconsistent")
    status = value.get("status")
    if status not in ("RUNNING", "COMPLETE", "INTERRUPTED"):
        raise ValueError("scanner progress state unknown")
    if status == "COMPLETE" and (
        value["symbols_done"] != value["symbols_total"]
        or value["timeframes_done"] != value["timeframes_total"]
    ):
        raise ValueError("scanner COMPLETE proof inconsistent")
    pass_id = value.get("scan_pass_id")
    if not isinstance(pass_id, str) or not re.fullmatch(r"[0-9]{1,12}:[0-9]{1,24}", pass_id):
        raise ValueError("scanner pass identity invalid")
    symbol = value.get("symbol")
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{0,35}", symbol):
        raise ValueError("scanner progress symbol invalid")
    timeframe = value.get("timeframe")
    if timeframe not in (("", "5") if passes == 1 else ("", "1", "5")):
        raise ValueError("scanner progress timeframe invalid")
    # Never return unrecognized fields from a file: it might contain secrets,
    # error text, or local filesystem details. API output is a fixed schema.
    return {**{k: value[k] for k in fields}, "status": status,
            "scan_pass_id": pass_id, "symbol": symbol, "timeframe": timeframe}


def _line(line, closed):
    """Boundary in window-index form plus the absolute time of its two anchors."""
    return {
        "slope": line["slope"],
        "intercept": line["intercept"],
        "anchor_index": line["anchor_index"],
        "anchor_time_ms": int(closed.iloc[line["anchor_index"]]["time"]),
        "anchor_price": line["anchor_price"],
        "second_index": line["second_index"],
        "second_time_ms": int(closed.iloc[line["second_index"]]["time"]),
        "second_price": line["second_price"],
    }


def _wedge_summary(wedge_result, candles):
    """The Wedge/Triangle geometry the Scanner already computed on this snapshot."""
    if not isinstance(wedge_result, dict):
        return None
    pattern = wedge_result.get("pattern")
    if pattern in (None, "", "No wedge", "Unknown"):
        return None
    geometry = wedge_result.get("geometry") or {}
    summary = {"pattern": pattern, "detected": wedge_result.get("detected")}
    try:
        start, end = int(geometry["start_index"]), int(geometry["end_index"])
        summary.update(
            start_time_ms=int(candles.iloc[start]["time"]),
            end_time_ms=int(candles.iloc[end]["time"]),
            upper_line={k: geometry["upper_line"].get(k) for k in ("slope", "intercept", "anchor_index", "second_index")},
            lower_line={k: geometry["lower_line"].get(k) for k in ("slope", "intercept", "anchor_index", "second_index")},
            line_index_base_time_ms=int(candles.iloc[0]["time"]),
        )
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        pass
    return summary


def observe_broadening(symbol, candles, *, timeframe, wedge_result=None, chart_dir="charts", root=None):
    """Detect a forming broadening on the closed prefix, persist evidence, render.

    Returns None when there is no current formation. The detection record and
    the exact OHLC the detector read are written before the chart, so a
    renderer failure never loses the observation.
    """
    if candles is None or len(candles) < 2:
        return None
    symbol, timeframe = str(symbol), str(timeframe).strip()
    if not _SAFE_SYMBOL.fullmatch(symbol) or not timeframe.isdecimal():
        raise ValueError("invalid Horn symbol or timeframe")
    closed = candles.iloc[:-1].reset_index(drop=True)
    formation = detect_broadening(closed)
    if formation is None:
        return None

    root = root or evidence_root()
    decision_ms = int(closed.iloc[formation.as_of_index]["time"])
    anchors = [
        {"time_ms": int(closed.iloc[index]["time"]), "side": side, "price": price}
        for index, side, price in formation.anchors
    ]
    start_ms = anchors[0]["time_ms"]
    identity = f"horn:{symbol}:{timeframe}:{start_ms}:{anchors[1]['time_ms']}"
    ohlc_path = os.path.join(root, "ohlc", f"{symbol}_{timeframe}_{decision_ms}.csv")
    os.makedirs(os.path.dirname(ohlc_path), exist_ok=True)
    closed.to_csv(ohlc_path, index=False)
    chart = os.path.join(chart_dir, "horn", f"{symbol}_{timeframe}_{start_ms}_{decision_ms}_{formation.stage}.png")
    observation = {
        "identity": identity,
        "symbol": symbol,
        "timeframe": timeframe,
        "stage": formation.stage,
        "decision_time_ms": decision_ms,
        "start_time_ms": start_ms,
        "anchors": anchors,
        "upper_line": _line(formation.upper_line, closed),
        "lower_line": _line(formation.lower_line, closed),
        "projection_at_decision": dict(zip(("upper", "lower"), formation.project(formation.as_of_index))),
        "diagnostics": formation.diagnostics,
        "wedge_on_same_snapshot": _wedge_summary(wedge_result, candles),
        "ohlc_path": ohlc_path,
        "ohlc_window_first_ms": int(closed.iloc[0]["time"]),
        "chart_path": chart,
    }
    append_event({"event": "horn_detected", **observation}, root)
    print(
        f"{symbol:<15} {timeframe}m HORN {formation.stage} anchors={len(anchors)} "
        f"start_ms={start_ms} decision_ms={decision_ms}"
        + (f" wedge={observation['wedge_on_same_snapshot']['pattern']}" if observation["wedge_on_same_snapshot"] else ""),
        flush=True,
    )
    os.makedirs(os.path.dirname(chart), exist_ok=True)
    render_broadening_chart(closed, formation, chart, symbol=symbol, timeframe=timeframe)
    observation["formation"] = formation
    # Owner Editor must reopen the exact CLOSED detector frame, never refetch
    # current symbol candles or infer geometry from the rendered PNG. Keep this
    # private in-process only: the durable event above contains paths/indices,
    # not a second unbounded candle serialization.
    observation["_frozen_geometry_candles"] = closed.copy(deep=True)
    return observation


def send_broadening_observation(symbol, observation, *, timeframe, test_mode=False, root=None):
    """Send the chart once per formation identity and stage.

    The first sighting (PRELIMINARY or MATURE) is delivered; a later upgrade to
    MATURE is delivered once more. Per-recipient delivery is remembered in the
    namespaced signal-memory key, so a failed recipient stays retryable and no
    card is sent twice. Every result is appended to the evidence log.
    """
    if not getattr(config, "TELEGRAM_ENABLED", False) or not observation:
        return False
    recipients = get_telegram_chat_ids()
    if not recipients:
        return False
    key, stage = observation["identity"], observation["stage"]
    memory = load_memory()
    seen = memory.get(key, {}) if not test_mode else {}
    delivered = {s: set(ids) for s, ids in (seen.get("stages_delivered") or {}).items()}
    already = delivered.get(stage, set())

    caption = broadening_caption(symbol, timeframe, observation["formation"])
    if test_mode:
        caption += "\n🧪 TEST MODE"
    owner_id = get_telegram_owner_chat_id()
    source_token = None
    if owner_id and not test_mode:
        frozen = observation.get("_frozen_geometry_candles")
        geometry = None
        if hasattr(frozen, "itertuples"):
            try:
                geometry = {
                    side + "_line": {
                        "model": "anchor",
                        "anchor_index": int(observation[side + "_line"]["anchor_index"]),
                        "second_index": int(observation[side + "_line"]["second_index"]),
                        "anchor_price": float(observation[side + "_line"]["anchor_price"]),
                        "second_price": float(observation[side + "_line"]["second_price"]),
                    }
                    for side in ("upper", "lower")
                }
            except (KeyError, TypeError, ValueError, OverflowError):
                geometry = None
        source_token, _ = archive_source_chart(
            symbol=symbol, timeframe=timeframe, pattern="Broadening",
            text=caption, chart_path=observation["chart_path"],
            formation_id=observation.get("identity"),
            geometry=geometry, frozen_candles=frozen,
        )

    all_ok, sent_new = True, False
    for chat_id in recipients:
        if chat_id in already:
            continue
        result = {"event": "horn_delivery", "identity": key, "stage": stage,
                  "chat_id": str(chat_id), "test_mode": bool(test_mode)}
        try:
            is_owner = bool(owner_id and chat_id == owner_id)
            markup = build_tradingview_keyboard(
                symbol, timeframe, include_review_actions=is_owner,
                signal_id=(f"source-original:{source_token}" if is_owner and source_token else None),
            )
            if is_owner and not source_token:
                # No exact verified OHLC/rays means no Editor action: a
                # symbol-only link would misleadingly show today's candles.
                markup["inline_keyboard"] = [
                    [button for button in row if button.get("text") != "✏️ Редактор"]
                    for row in markup["inline_keyboard"]
                ]
                markup["inline_keyboard"] = [row for row in markup["inline_keyboard"] if row]
            if is_owner and source_token:
                markup["inline_keyboard"].insert(0, [{
                    "text": "↩️ К сигналу",
                    "callback_data": f"signal:source:{source_token}",
                }])
            response = send_photo(config.TELEGRAM_TOKEN, chat_id, observation["chart_path"],
                                  caption=caption, reply_markup=markup)
            receipt = response.get("result") if isinstance(response, dict) else None
            message_id = receipt.get("message_id") if isinstance(receipt, dict) else None
            ok = (isinstance(response, dict) and response.get("ok") is True
                  and type(message_id) is int and message_id > 0)
            result.update(ok=ok, message_id=message_id if ok else None)
        except Exception as error:
            ok = False
            result.update(ok=False, error=type(error).__name__)
        append_event(result, root)
        if not ok:
            all_ok = False
            continue
        sent_new = True
        if not test_mode:
            already = already | {chat_id}
            delivered[stage] = already
            memory[key] = {
                "pattern": "Broadening",
                "stages_delivered": {s: sorted(ids) for s, ids in delivered.items()},
            }
            save_memory(memory)
    return all_ok and sent_new
