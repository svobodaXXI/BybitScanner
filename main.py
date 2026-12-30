"""
main.py

Точка входа BybitScanner.

Текущий режим:

- получение актуальных Bybit USDT Linear Perpetual инструментов;
- ограниченный тестовый запуск через MAX_SYMBOLS;
- анализ выбранных инструментов;
- адаптация найденного сигнала;
- сохранение сигнала в памяти;
- Telegram production mode;
- компактный вывод в консоль.
"""

import config
import os
import time

from analyzer import analyze_symbol
from bybit_api import get_symbols
from config import MODE, MIN_SCORE, MAX_SYMBOLS

from signal_adapter import prepare_signal
from geometry.double_extremum import (
    attach_auxiliary_reversal, build_auxiliary_reversal_evidence,
)
from signal_memory import update_signal, record_telegram_delivery
from scanner_diary import record_scanner_diary_observation
from scanner_diary_factors import record_scanner_p0_factors
from telegram_labels import SCANNER_EMOJI
from notification import (
    send_message_to_recipients as send_message,
    send_signal,
)


# Owner pause 2026-12-30 (#1077): do not discover or publish either H&S family.
# Retain geometry, historical records and existing Robot lifecycle untouched.
HEAD_SHOULDERS_OBSERVATION_ENABLED = False


def build_scan_started_message(
    mode,
    min_score,
    symbol_count,
):
    """Build the Scanner-started notification announced before the scan loop."""

    return (
        f"{SCANNER_EMOJI} Сканер запущен\n"
        f"Mode: {mode}\n"
        f"Minimum Score: {min_score}\n"
        f"Symbols: {symbol_count}"
    )


def build_scan_finished_message(
    approved_pattern_count,
    sent_to_telegram_count,
    total_symbols_scanned,
    elapsed_minutes,
    elapsed_remainder,
    box_observation_count=0,
    horn_found_count=0,
    horn_sent_count=0,
    mirror_candidate_count=0,
):
    """Build the final Scanner notification from the admission-owned count."""

    return (
        "🏁 Сканирование завершено\n"
        f"Найдено сигналов: {approved_pattern_count}\n"
        f"Отправлено в Telegram: {sent_to_telegram_count}\n"
        + (f"Наблюдений коробки Икигаи: {box_observation_count}\n" if box_observation_count else "")
        + (f"Рупор (наблюдение): найдено {horn_found_count}, отправлено {horn_sent_count}\n"
           if horn_found_count else "")
        + (f"MIRROR (наблюдение): новых кандидатов {mirror_candidate_count}\n"
           if mirror_candidate_count else "")
        + f"Просканировано тикеров: {total_symbols_scanned}\n"
        f"Elapsed: "
        f"{elapsed_minutes:02d}:"
        f"{elapsed_remainder:02d}"
    )


def _wedge_auxiliary_reversal_evidence(symbol, timeframe, analysis_result, *, now_ms):
    """Use only the actual closed Wedge decision frame for optional context."""
    if timeframe not in ("1", "5"):
        return None
    try:
        frame = analysis_result.get("wedge_decision_candles")
        result = analysis_result.get("result") or {}
        source_time = result.get("scanner_source_candle_time_ms")
        if frame is None or len(frame) < 8 or type(source_time) is not int:
            return None
        records = frame.to_dict("records")
        if records[-1]["time"] != source_time:
            return None
        return build_auxiliary_reversal_evidence(
            symbol, timeframe, records, now_ms=now_ms,
        )
    except (TypeError, ValueError, AttributeError, KeyError, ArithmeticError):
        # Optional context cannot block Scanner signal delivery.
        return None


def observe_mirror_symbol(symbol, mirror_inputs):
    """Discover MIRROR on M5; M1 candles are auxiliary retest evidence only."""
    from analyzer.candles import load_candles
    from mirror_scanner import closed_rows, observe_mirror_levels, send_mirror_notifications

    inputs = mirror_inputs.get("5")
    if inputs is None:
        return 0, 0, 0
    fine = None
    try:
        candles = load_candles(symbol, "1", config.CANDLE_LIMIT)
        if candles is not None:
            fine = closed_rows(candles.iloc[:-1], "1")
    except Exception:
        fine = None

    found = 0
    try:
        summary = observe_mirror_levels(
            symbol, inputs["candles"], timeframe="5",
            wedge_result=inputs["wedge_result"],
            horn_observation=inputs["horn_observation"],
            l_shape_observation=inputs["l_shape_observation"],
            fine_candles=fine,
        )
        if summary:
            found = summary["new_candidates"]
            sent = send_mirror_notifications(
                symbol, "5", test_mode=config.TELEGRAM_TEST_MODE,
            )
            return found, sent, 0
    except Exception as mirror_error:
        print(f"{symbol:<15} 5m MIRROR ERROR: {mirror_error}", flush=True)
        return found, 0, 1
    return 0, 0, 0


def run_scan_pass(
    *,
    box_plan_preparer=None,
    control_checkpoint=None,
    robot_candidate_observer=None,
    progress_observer=None,
):
    """Run one Scanner pass; observers receive persisted candidates and progress."""
    from pattern_robot_integration import robot_candidate_observer as observe
    from telegram_gateway_client import scanner_delivery_budget
    from analyzer.candles import scanner_candle_lookahead

    with observe(robot_candidate_observer), scanner_delivery_budget(), scanner_candle_lookahead():
        return _run_scan_pass(
            box_plan_preparer=box_plan_preparer,
            control_checkpoint=control_checkpoint,
            progress_observer=progress_observer,
        )


def _run_scan_pass(*, box_plan_preparer=None, control_checkpoint=None, progress_observer=None):
    """Run exactly one Scanner scan pass over all discovered symbols.

    Extracted from main() as a reusable, throttled-repeatable unit (mirroring
    Freqtrade's Worker._process_running() pattern) so terminal/runtime's
    ScannerControlRuntime can invoke it repeatedly while RUNNING, instead of
    main() only ever being a one-shot script. Behavior is unchanged.
    """

    scan_started_at = time.perf_counter()
    approved_pattern_count = 0
    sent_to_telegram_count = 0
    box_observation_count = 0
    horn_found_count = 0
    horn_sent_count = 0
    head_shoulders_found_count = 0
    head_shoulders_sent_count = 0
    error_count = 0

    head_shoulders_scan = None
    if HEAD_SHOULDERS_OBSERVATION_ENABLED:
        from head_shoulders_scanner import HeadShouldersScan
        head_shoulders_scan = HeadShouldersScan(test_mode=config.TELEGRAM_TEST_MODE)

    symbols = get_symbols()

    if MAX_SYMBOLS is not None:
        symbols = symbols[:MAX_SYMBOLS]

    # Issue #504: progress is visible during the pass (console line flushed per
    # symbol/timeframe and progress.json on disk), never only at the end.
    from horn_scanner import (
        horn_observation_enabled,
        observe_broadening,
        send_broadening_observation,
        write_progress,
    )

    horn_enabled = horn_observation_enabled()

    from mirror_scanner import mirror_observation_enabled

    mirror_enabled = mirror_observation_enabled()
    mirror_candidate_count = 0

    # #449: a symbol is complete only after M5 discovery and MIRROR finish.
    # Auxiliary M1 candles do not count as an independent discovery pass.
    completed_symbols = 0
    completed_timeframes = 0
    scan_pass_id = f"{os.getpid()}:{time.time_ns()}"

    def report_progress(position, symbol, timeframe, *, status="RUNNING",
                        log=True, notify=True):
        progress = {
            "scan_pass_id": scan_pass_id,
            "status": status,
            "symbols_done": completed_symbols,
            "symbols_total": len(symbols),
            "timeframes_done": completed_timeframes,
            "timeframes_total": len(symbols),
            "symbol": symbol,
            "timeframe": timeframe,
            "horn_found": horn_found_count,
            "horn_sent": horn_sent_count,
            "head_shoulders_found": head_shoulders_found_count,
            "head_shoulders_sent": head_shoulders_sent_count,
            "mirror_candidates": mirror_candidate_count,
            "sent_to_telegram": sent_to_telegram_count,
            "errors": error_count,
        }
        if log:
            print(
                f"[SCAN PROGRESS] {position}/{len(symbols)} {symbol} {timeframe}m "
                f"horn_found={horn_found_count} horn_sent={horn_sent_count} "
                f"telegram_sent={sent_to_telegram_count} errors={error_count}",
                flush=True,
            )
        try:
            write_progress(progress)
        except Exception as progress_error:
            print(f"[SCAN PROGRESS WRITE ERROR] {progress_error}", flush=True)
        if notify and progress_observer is not None:
            progress_observer(progress)

    # Reset a prior COMPLETE file before the new pass. Do not send this
    # administrative snapshot to the parent: its first-progress heartbeat
    # must still mean an actual symbol/timeframe has been attempted.
    report_progress(0, "", "", log=False, notify=False)

    print("=" * 60)
    print("BybitScanner")
    print("=" * 60)

    print(f"Mode              : {MODE}")
    print(f"Minimum Score     : {MIN_SCORE}")
    print(f"Symbols           : {len(symbols)}")
    print(
        "Telegram Test     : "
        f"{config.TELEGRAM_TEST_MODE}"
    )

    print("=" * 60)
    print()

    try:
        send_message(
            build_scan_started_message(
                MODE,
                MIN_SCORE,
                len(symbols),
            )
        )
    except Exception as e:
        print(
            "[TELEGRAM SCAN START ERROR]",
            e
        )

    from analyzer.candles import scanner_prefetch_next

    for position, symbol in enumerate(symbols, 1):
        # Owner 30.11.2026: M5 alone discovers new patterns. M1 remains
        # auxiliary data for MIRROR and downstream trade management.
        mirror_inputs = {}
        for timeframe in ("5",):
            if control_checkpoint is not None and not control_checkpoint():
                report_progress(position, symbol, timeframe, status="INTERRUPTED",
                                log=False, notify=False)
                if head_shoulders_scan is not None:
                    head_shoulders_scan.flush()
                print("[SCANNER] current pass stopped by owner")
                return
            horn = l_shape = None
            try:
                # Keep MIRROR's existing auxiliary fetch sequence unchanged.
                # Only one next M5 request may overlap this symbol's analysis.
                if not mirror_enabled:
                    scanner_prefetch_next(symbols[position] if position < len(symbols) else None)
                analysis_result = analyze_symbol(symbol, timeframe=timeframe)

                if not analysis_result:
                    print(f"{symbol:<15} {timeframe}m NO RESULT")
                    continue

                # L-shape is a normal owner-visible Telegram signal, even when
                # no Wedge exists. Its failure must not affect existing delivery.
                if analysis_result.get("data") is not None:
                    try:
                        from l_shape_scanner import (
                            observe_l_shape,
                            send_l_shape_observation,
                        )

                        l_shape = observe_l_shape(
                            symbol, analysis_result["data"], timeframe=timeframe,
                        )
                        if l_shape and send_l_shape_observation(
                            symbol, l_shape, timeframe=timeframe,
                            test_mode=config.TELEGRAM_TEST_MODE,
                        ):
                            sent_to_telegram_count += 1
                            print(f"{symbol:<15} {timeframe}m L-SHAPE observation SENT")
                    except Exception as observation_error:
                        error_count += 1
                        print(f"{symbol:<15} {timeframe}m L-SHAPE ERROR: {observation_error}")

                # Independent H&S on the same fetched M5 candles. No Wedge
                # result, new REST request or candle-derived entry is required.
                if head_shoulders_scan is not None and analysis_result.get("data") is not None:
                    try:
                        found, sent = head_shoulders_scan.process(
                            symbol, analysis_result["data"], timeframe=timeframe,
                            now_ms=int(time.time() * 1000),
                        )
                        head_shoulders_found_count += found
                        head_shoulders_sent_count += sent
                        approved_pattern_count += found
                        sent_to_telegram_count += sent
                    except Exception as hs_error:
                        error_count += 1
                        print(f"{symbol:<15} {timeframe}m H&S ERROR: {hs_error}")

                # Closed Double Top/Bottom is an auxiliary argument only.
                # No independent Robot candidate, STOP-reentry or order.
                # Scan only the already fetched CLOSED source prefix. An old
                # confirmation is stale and never becomes a new host argument.
                reversal_now_ms = int(time.time() * 1000)
                reversal_evidence = _wedge_auxiliary_reversal_evidence(
                    symbol, timeframe, analysis_result, now_ms=reversal_now_ms,
                )

                # Broadening («Рупор») is observation only: chart + evidence,
                # no Robot/admission/orders. It runs next to Wedge and never
                # suppresses it; its failure must not affect other delivery.
                if horn_enabled and analysis_result.get("data") is not None:
                    try:
                        horn = observe_broadening(
                            symbol, analysis_result["data"], timeframe=timeframe,
                            wedge_result=analysis_result.get("result"),
                        )
                        if horn:
                            horn_found_count += 1
                            if send_broadening_observation(
                                symbol, horn, timeframe=timeframe,
                                test_mode=config.TELEGRAM_TEST_MODE,
                            ):
                                horn_sent_count += 1
                                sent_to_telegram_count += 1
                                print(f"{symbol:<15} {timeframe}m HORN observation SENT", flush=True)
                    except Exception as horn_error:
                        error_count += 1
                        print(f"{symbol:<15} {timeframe}m HORN ERROR: {horn_error}", flush=True)

                if mirror_enabled and analysis_result.get("data") is not None:
                    mirror_inputs[timeframe] = {
                        "candles": analysis_result["data"],
                        "wedge_result": analysis_result.get("result"),
                        "horn_observation": horn,
                        "l_shape_observation": l_shape,
                    }

                # Experimental Box observations are explicitly opt-in and use
                # the same fetched OHLC snapshot even when no Wedge exists.
                # A CONFIRMED Box is only frozen as BOX_PLAN_ONLY for the owner's
                # 🤖 Робот tap; the Scanner itself never admits it into the Robot.
                if (
                    os.environ.get("BYBITSCANNER_IKIGAI_BOX_SIGNALS") == "1"
                    and analysis_result.get("data") is not None
                ):
                    # The confirmed-formation sender is stateless, so it runs on
                    # every pass and the very first one can already report Boxes
                    # that formed before the Scanner started.
                    try:
                        from ikigai_box_scanner import send_ikigai_box_observation

                        box_sent = send_ikigai_box_observation(
                            symbol,
                            analysis_result["data"],
                            timeframe=timeframe,
                            test_mode=config.TELEGRAM_TEST_MODE,
                            robot_plan_preparer=box_plan_preparer,
                        )
                        if box_sent:
                            box_observation_count += 1
                            sent_to_telegram_count += 1
                            print(f"{symbol:<15} {timeframe}m IKIGAI BOX observation SENT")
                    except Exception as box_error:
                        # An experimental pattern must not suppress the existing
                        # Wedge Scanner signal on the same market.
                        error_count += 1
                        print(f"{symbol:<15} {timeframe}m IKIGAI BOX ERROR: {box_error}")

                    # WATCH is an additional early-observation mode, never a
                    # replacement: its process-local cursor deliberately only
                    # bootstraps on the first pass and emits from the next closed
                    # candle on. A WATCH card for an A/B pair the confirmed sender
                    # already delivered is suppressed by the shared signal_memory
                    # identity, so no second mechanism is needed here.
                    if os.environ.get("BYBITSCANNER_IKIGAI_BOX_WATCH") == "1":
                        try:
                            from ikigai_box_watch_stream import process_ikigai_box_watches

                            watch_sent = process_ikigai_box_watches(
                                symbol,
                                analysis_result["data"],
                                timeframe=timeframe,
                                test_mode=config.TELEGRAM_TEST_MODE,
                            )
                            if watch_sent:
                                box_observation_count += 1
                                sent_to_telegram_count += 1
                                print(f"{symbol:<15} {timeframe}m IKIGAI BOX WATCH observation SENT")
                        except Exception as watch_error:
                            error_count += 1
                            print(f"{symbol:<15} {timeframe}m IKIGAI BOX WATCH ERROR: {watch_error}")

                # Preserve the ordinary result and its chart. A second family
                # shares the complete signal/admission/delivery pipeline.
                envelopes = [analysis_result]
                for family_key in ("ascending_result", "descending_result"):
                    compression_result = analysis_result.get(family_key)
                    if compression_result is not None:
                        points = compression_result["geometry"]["candidate_points"]
                        envelopes.append({**analysis_result, "result": compression_result,
                                          "highs": points["upper"], "lows": points["lower"]})
                for candidate_envelope in envelopes:
                    analysis = candidate_envelope.get("result")

                    if not analysis:
                        print(f"{symbol:<15} {timeframe}m no wedge")
                        continue

                    pattern = analysis.get("pattern")

                    score = analysis.get(
                        "final_score",
                        analysis.get("score", 0)
                    )

                    if pattern in (None, "", "No wedge", "Unknown"):
                        print(f"{symbol:<15} {timeframe}m no wedge")
                        continue

                    ascending = pattern in ("Ascending Triangle", "Descending Triangle")
                    if ascending:
                        from pattern_robot_integration import is_robot_executable_signal
                        # No observation-only publication. Do not mark the signal
                        # delivered or store it in memory without a native adapter.
                        if (not analysis.get("scanner_formation_id")
                                or not is_robot_executable_signal({**analysis, "symbol": symbol}, timeframe=timeframe)):
                            print(f"{symbol:<15} {timeframe}m COMPRESSION ROBOT HANDOFF UNAVAILABLE")
                            continue

                    signal_decision = analysis.get("signal") or {}

                    # Trading Diary is an opt-in observational sink. Its failure must not
                    # change Scanner admission, notifications, or any trading behavior.
                    try:
                        diary_observed_at_ms = int(time.time() * 1000)
                        diary_result = record_scanner_diary_observation(
                            symbol=symbol,
                            analysis_result=candidate_envelope,
                            timeframe=timeframe,
                            scanner_mode=MODE,
                            observed_at_ms=diary_observed_at_ms,
                        )
                        if (
                            diary_result.setup_instance_id is not None
                            and diary_result.decision_event_id is not None
                        ):
                            record_scanner_p0_factors(
                                setup_instance_id=diary_result.setup_instance_id,
                                decision_event_id=diary_result.decision_event_id,
                                analysis=analysis,
                                observed_at_ms=diary_observed_at_ms,
                            )
                    except Exception as diary_error:
                        print(
                            f"{symbol:<15} {timeframe}m TRADING DIARY ERROR: "
                            f"{str(diary_error)[:80]}"
                        )

                    if not signal_decision.get("approved", False):
                        telegram_sent = False

                        if config.TELEGRAM_TEST_MODE and not ascending:
                            telegram_sent = send_signal(
                                {
                                    **analysis,
                                    "symbol": symbol,
                                    "final_score": score
                                },
                                test_mode=True
                            )

                        print(
                            f"{symbol:<15} {timeframe}m "
                            f"{pattern:<20} "
                            f"score={score} "
                            f"signal=REJECTED "
                            f"telegram="
                            f"{'TEST' if telegram_sent else 'NO'}"
                        )
                        continue

                    approved_pattern_count += 1

                    signal = prepare_signal(
                        symbol,
                        analysis
                    )

                    if not signal:
                        print(
                            f"{symbol:<15} {timeframe}m SIGNAL ADAPTER ERROR"
                        )
                        continue

                    status = update_signal(
                        signal
                    )

                    telegram_sent = False

                    telegram_payload = {
                        **analysis,
                        "_frozen_geometry_candles": candidate_envelope.get(
                            "wedge_decision_candles", candidate_envelope.get("data")
                        ),
                        "symbol": symbol,
                        "final_score": signal["score"]
                    }
                    if reversal_evidence is not None and not ascending:
                        # Host stays the Wedge signal. Only validated
                        # source/timeframe/direction evidence is attached; no
                        # second candidate or change to STOP/TAKE/risk.
                        telegram_payload = attach_auxiliary_reversal(
                            {**telegram_payload, "timeframe": timeframe},
                            reversal_evidence, now_ms=reversal_now_ms,
                        )

                    if ascending and (config.TELEGRAM_TEST_MODE or status in ("NEW", "STRENGTHENING")):
                        # Render only after the legacy card was sent: both use
                        # the existing chart path and exact same closed frame.
                        from analyzer.charts import create_chart
                        try:
                            create_chart(candidate_envelope["wedge_decision_candles"],
                                         candidate_envelope["highs"], candidate_envelope["lows"],
                                         symbol, analysis)
                        except Exception:
                            # update_signal has already recorded NEW. A failed
                            # render must not consume this candidate forever.
                            if not config.TELEGRAM_TEST_MODE:
                                record_telegram_delivery(signal, False)
                            raise

                    if config.TELEGRAM_TEST_MODE:
                        telegram_sent = send_signal(
                            telegram_payload,
                            test_mode=True
                        )

                    elif status in (
                        "NEW",
                        "STRENGTHENING"
                    ):
                        telegram_sent = send_signal(
                            telegram_payload
                        )
                        # The old update_signal() persisted NEW before Telegram
                        # delivery; if Gateway failed, unchanged scores became
                        # STABLE and the missed chart was never retried.
                        record_telegram_delivery(signal, telegram_sent)

                    if telegram_sent:
                        sent_to_telegram_count += 1

                    print(
                        f"{symbol:<15} {timeframe}m "
                        f"{pattern:<20} "
                        f"score={score} "
                        f"signal={status} "
                        f"telegram="
                        f"{'SENT' if telegram_sent else 'NO'}"
                    )

            except Exception as e:
                error_count += 1
                error_text = str(e)

                if len(error_text) > 45:
                    error_text = error_text[:42] + "..."

                print(
                    f"{symbol:<15} {timeframe}m "
                    f"ERROR: {error_text}"
                )

            finally:
                completed_timeframes += 1

        if mirror_inputs:
            # Keep the in-pass heartbeat without claiming symbol completion.
            report_progress(position, symbol, "5")
            if control_checkpoint is not None and not control_checkpoint():
                report_progress(position, symbol, "5", status="INTERRUPTED",
                                log=False, notify=False)
                if head_shoulders_scan is not None:
                    head_shoulders_scan.flush()
                print("[SCANNER] current pass stopped by owner")
                return
            found, sent, failed = observe_mirror_symbol(symbol, mirror_inputs)
            mirror_candidate_count += found
            sent_to_telegram_count += sent
            error_count += failed

        # Report completed discovery only after the auxiliary MIRROR step.
        completed_symbols = position
        report_progress(position, symbol, "5",
                        status="COMPLETE" if position == len(symbols) else "RUNNING")

    if head_shoulders_scan is not None:
        head_shoulders_scan.flush()

    if not symbols:
        report_progress(0, "", "", status="COMPLETE", log=False, notify=False)

    print(f"Найдено паттернов: {approved_pattern_count}")
    if box_observation_count:
        print(f"Наблюдений коробки Икигаи: {box_observation_count}")
    if horn_found_count:
        print(f"Рупор (наблюдение): найдено {horn_found_count}, отправлено {horn_sent_count}")
    if head_shoulders_found_count or head_shoulders_sent_count:
        print(f"Голова и плечи: найдено {head_shoulders_found_count}, отправлено {head_shoulders_sent_count}")
    print(f"Отправлено в Telegram: {sent_to_telegram_count}")
    print(f"Просканировано тикеров: {len(symbols)}")

    elapsed_seconds = (
        time.perf_counter()
        - scan_started_at
    )

    elapsed_minutes = int(
        elapsed_seconds // 60
    )

    elapsed_remainder = int(
        elapsed_seconds % 60
    )

    print()
    print("=" * 60)
    print("Scan finished")
    print(
        f"Elapsed: "
        f"{elapsed_minutes:02d}:"
        f"{elapsed_remainder:02d}"
    )
    print("=" * 60)

    try:
        send_message(
            build_scan_finished_message(
                approved_pattern_count,
                sent_to_telegram_count,
                len(symbols),
                elapsed_minutes,
                elapsed_remainder,
                box_observation_count=box_observation_count,
                horn_found_count=horn_found_count,
                horn_sent_count=horn_sent_count,
                mirror_candidate_count=mirror_candidate_count,
            )
        )
    except Exception as e:
        print(
            "[TELEGRAM SCAN FINISH ERROR]",
            e
        )


def main():
    run_scan_pass()


if __name__ == "__main__":
    main()
