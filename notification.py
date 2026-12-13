"""
notification.py

Формирование и отправка
торговых уведомлений.

Не содержит:

- анализа;
- расчётов;
- работы с Bybit.

Только:

- принимает результат;
- форматирует сообщение;
- отправляет текст и график в Telegram;
- добавляет ссылку TradingView.
"""

import os
import hashlib
from urllib.parse import urlencode, urlsplit, urlunsplit

from telegram_bot import (
    send_message,
    send_photo
)

from tradingview_bridge import (
    create_tradingview_url
)

from pattern_robot_integration import prepare_robot_handoff

from signal_archive import load_frozen_signal_geometry, record_original_signal
from signal_geometry_producer import build_box_geometry_snapshot, build_wedge_geometry_snapshot
from signal_geometry_snapshot import canonical_bytes, validate_snapshot
from robot_state_machine import HEAD_SHOULDERS_PATTERNS

from timeframe_format import format_timeframe_ru

import config
import metascalp_bridge
from telegram_labels import SCANNER_EMOJI


# Presentation-only Russian pattern labels for the unified Scanner caption
# (owner format, 2026-09-23): direction is carried by the arrow, not the
# name, so Falling/Rising Wedge share one non-directional label. Mirrored
# from chart_clean.py's chart-title pattern_names mapping, which keeps its
# own directional wording (kept as a separate copy since the two modules
# must not import each other).
PATTERN_LABELS_RU = {
    "Falling Wedge": "Клин",
    "Rising Wedge": "Клин",
    "Triangle Compression": "Треугольник",
    "Ascending Triangle": "Поджатие",
    "Descending Triangle": "Поджатие",
    "Head and Shoulders": "Голова и плечи",
    "Inverse Head and Shoulders": "Перевёрнутая голова и плечи",
    "No wedge": "Клин не найден",
    "Unknown": "Неизвестная структура",
}

# Owner format 2026-09-23: arrow instead of a textual direction word.
DIRECTION_ARROWS = {"LONG": "↑", "SHORT": "↓"}

# Owner format 2026-09-23: a wedge's arrow describes its geometry (the slope
# of its two trendlines) and never changes after breakout, unlike
# DIRECTION_ARROWS above, which follows the breakout direction. Mirrored
# from chart_clean.py's copy (kept separate since the two modules must not
# import each other).
WEDGE_GEOMETRY_ARROWS = {"Falling Wedge": "↘", "Rising Wedge": "↗"}

POTENTIAL_UNAVAILABLE_RU = "РАСЧЁТ НЕДОСТУПЕН"


def format_potential_percent(potential):
    """Presentation-only percent text; mirrors chart_clean.py's
    build_chart_title potential formatting (kept as a separate copy since
    the two modules must not import each other)."""
    potential = potential or {}
    signed_potential = potential.get("signed_percent")
    if potential.get("direction") == "SYMMETRIC":
        symmetric_percent = potential.get("percent")
        return (
            f"±{symmetric_percent:.2f}%"
            if symmetric_percent is not None
            else POTENTIAL_UNAVAILABLE_RU
        )
    if signed_potential is None:
        return POTENTIAL_UNAVAILABLE_RU
    return f"{signed_potential:+.2f}%"

# Presentation-only stage -> status-circle mapping, derived entirely from the
# existing Scanner confirmation/quality classification (confirmation.py's
# breakout/retest booleans and signal/quality.py's tier names) -- no new
# strategy semantics. See report for the full mapping rationale.
_MATURE_QUALITY_TIERS = {"B Setup", "A Setup", "Elite Setup"}

CIRCLE_FORMING = "🟢"
CIRCLE_MATURE_PRE_BREAKOUT = "🟡"
CIRCLE_POST_BREAKOUT_WAITING_RETEST = "🟠"
CIRCLE_POST_RETEST_LATE_ENTRY = "🔴"


def signal_stage_circle(result):
    """Map the existing Scanner confirmation/quality classification onto one
    of four presentation stages, without inventing new internal states.

    breakout + retest       -> POST-RETEST / LATE ENTRY  (🔴)
    breakout only           -> POST-BREAKOUT / WAITING RETEST (🟠)
    no breakout, mature     -> MATURE / NEAR APEX / PRE-BREAKOUT (🟡)
    no breakout, not mature -> FORMING (🟢)
    """

    confirmation = result.get("confirmation") or {}
    breakout = bool(confirmation.get("breakout", False))
    retest = bool(confirmation.get("retest", False))

    if breakout and retest:
        return CIRCLE_POST_RETEST_LATE_ENTRY
    if breakout:
        return CIRCLE_POST_BREAKOUT_WAITING_RETEST

    quality_tier = (result.get("quality") or {}).get("quality")
    if quality_tier in _MATURE_QUALITY_TIERS:
        return CIRCLE_MATURE_PRE_BREAKOUT
    return CIRCLE_FORMING


CHARTS_DIR = "charts"


def archive_source_chart(*, symbol, timeframe, pattern, text, chart_path,
                         formation_id=None, geometry=None, frozen_candles=None,
                         box_formation=None, geometry_snapshot=None):
    """Archive the exact original chart for identity-based Telegram navigation.

    Returns (callback token or None, PNG bytes or None). This is presentation
    state only; failures never alter Robot admission or Scanner decisions.
    Call only for real owner-deliverable signals, never synthetic TEST MODE.
    """
    try:
        with open(chart_path, "rb") as chart_file:
            image = chart_file.read()
    except OSError:
        return None, None
    if not image:
        return None, None
    # Image/text bytes can repeat even if the detector's frozen source
    # anchors change (for example when a chart file is reused). Binding only
    # those bytes to source_id would silently reopen the first immutable
    # archive for a later, different signal. Include the *validated frozen*
    # OHLC and rays in the deterministic handle; retries of the same source
    # still resolve to exactly one archived record.
    provisional_id = "source-original:" + "0" * 24
    if geometry_snapshot is not None:
        try:
            validate_snapshot(geometry_snapshot, candidate_id=geometry_snapshot["signal_id"],
                              symbol=symbol, timeframe=timeframe)
            frozen = {**geometry_snapshot, "signal_id": provisional_id}
        except (KeyError, ValueError, TypeError):
            return None, image
    else:
        frozen = (
            build_box_geometry_snapshot(
                provisional_id, symbol, timeframe, box_formation, frozen_candles,
            ) if box_formation is not None else build_wedge_geometry_snapshot(
                provisional_id, symbol, timeframe, geometry, frozen_candles,
            )
        )
    token_input = (
        f"{symbol}|{timeframe}|".encode("utf-8")
        + image + str(text).encode("utf-8")
    )
    if frozen is not None:
        token_input += b"\0frozen-geometry-v1\0" + canonical_bytes(frozen)
    token = hashlib.sha256(token_input).hexdigest()[:24]
    source_id = f"source-original:{token}"
    snapshot = {**frozen, "signal_id": source_id} if frozen is not None else None
    if not record_original_signal(
        source_id, symbol=symbol, timeframe=timeframe,
        pattern=pattern, text=text, image_bytes=image,
        geometry_snapshot=snapshot,
    ):
        return None, image
    if formation_id:
        record_original_signal(
            f"origin:{symbol}:{timeframe}:{formation_id}",
            symbol=symbol, timeframe=timeframe,
            pattern=pattern, text=text, image_bytes=image,
            reuse_image_from=source_id,
        )
    # An image can be archived when source geometry is invalid or unavailable.
    # Never give Telegram an exact handle that Editor cannot reopen.
    # A previous image-only archive must also remain immutable.
    return (token if load_frozen_signal_geometry(source_id) is not None else None), image



def get_telegram_chat_ids():
    """Return configured Telegram recipients in stable, deduplicated order."""

    configured = getattr(
        config,
        "TELEGRAM_CHAT_IDS",
        None
    )

    if isinstance(configured, (str, int)):
        configured = (configured,)

    recipients = []
    seen = set()

    for value in configured or ():
        if value is None:
            continue

        chat_id = str(value).strip()

        if not chat_id or chat_id in seen:
            continue

        seen.add(chat_id)
        recipients.append(chat_id)

    if recipients:
        return tuple(recipients)

    legacy_chat_id = str(
        getattr(config, "TELEGRAM_CHAT_ID", "")
    ).strip()

    if legacy_chat_id:
        return (legacy_chat_id,)

    return ()


def get_telegram_owner_chat_id():
    """Return the legacy single-recipient ID used as Scanner OWNER."""

    return str(
        getattr(config, "TELEGRAM_CHAT_ID", "")
    ).strip()


def _telegram_delivery_ok(response):
    return bool(
        isinstance(response, dict)
        and response.get("ok", False)
    )


def format_symbol_for_telegram(symbol):
    """Format a symbol for the Telegram card without changing its identity."""

    symbol = str(symbol)

    if symbol.endswith("USDT"):
        return symbol[:-4]

    return symbol


ROBOT_CANDIDATE_FAILURE_WARNING = (
    "⚠️ Робот: кандидат {symbol} {timeframe} не создан. "
    "Сигнал доставлен без Robot-кнопки."
)


def warn_owner_robot_candidate_failed(owner_chat_id, symbol, timeframe):
    """Tell only the owner that a signal has no Robot button; never retried."""

    text = ROBOT_CANDIDATE_FAILURE_WARNING.format(
        symbol=format_symbol_for_telegram(symbol),
        timeframe=format_timeframe_ru(timeframe),
    )

    try:
        response = send_message(
            config.TELEGRAM_TOKEN,
            owner_chat_id,
            text
        )

        if not _telegram_delivery_ok(response):
            print(
                f"[ROBOT CANDIDATE WARNING ERROR] "
                f"chat_id={owner_chat_id} response={response}"
            )

    except Exception as error:
        print(
            f"[ROBOT CANDIDATE WARNING ERROR] "
            f"chat_id={owner_chat_id} error={error}"
        )


def send_message_to_recipients(text, reply_markup=None):
    """Send one message to every configured recipient without fail-fast."""

    recipients = get_telegram_chat_ids()

    if not recipients:
        print("[TELEGRAM ERROR] No recipients configured")
        return False

    all_delivered = True

    for chat_id in recipients:
        try:
            response = send_message(
                config.TELEGRAM_TOKEN,
                chat_id,
                text,
                reply_markup=reply_markup
            )

            if not _telegram_delivery_ok(response):
                all_delivered = False
                print(
                    f"[TELEGRAM MESSAGE ERROR] "
                    f"chat_id={chat_id} response={response}"
                )

        except Exception as error:
            all_delivered = False
            print(
                f"[TELEGRAM MESSAGE ERROR] "
                f"chat_id={chat_id} error={error}"
            )

    return all_delivered


def format_signal(
    result,
    test_mode=False
):
    """
    Преобразует результат анализа
    в сообщение для Telegram.
    """

    if not result:
        return None

    pattern = result.get(
        "pattern",
        "Unknown"
    )

    pattern_label = PATTERN_LABELS_RU.get(
        pattern,
        pattern
    )
    if pattern in HEAD_SHOULDERS_PATTERNS:
        from geometry.head_shoulders import head_shoulders_measured_projection
        geometry = result["geometry"]
        projection = head_shoulders_measured_projection(
            result, result["scanner_source_candle_time_ms"] + 300000,
        )
        if projection is None:
            return None
        potential = 100 * (projection["geometric_target"] /
                           projection["neckline_price"] - 1)
        arrow = DIRECTION_ARROWS[geometry["direction"]]
        marker = "\n🧪 TEST MODE" if test_mode else ""
        return (f"{SCANNER_EMOJI} Сканер: {result['symbol']}\n"
                f"{arrow} {pattern_label} ({potential:+.2f}%)\n"
                f"{format_timeframe_ru(result['timeframe'])}{marker}\n"
                f"Выраженность головы: {geometry['head_prominence_fraction']:.1%}; "
                f"разница плеч: {geometry['shoulder_mismatch_fraction']:.1%}")

    score = result.get(
        "final_score",
        result.get(
            "score",
            0
        )
    )

    symbol = result.get(
        "symbol",
        "UNKNOWN"
    )


    timeframe_label = format_timeframe_ru(
        result.get(
            "timeframe",
            getattr(config, "TIMEFRAME", "1"),
        )
    )

    if pattern in WEDGE_GEOMETRY_ARROWS:
        # A wedge's own slope, not the (possibly not-yet-happened) breakout
        # direction: fixed for the pattern and never changes after breakout.
        arrow = WEDGE_GEOMETRY_ARROWS[pattern]
    elif pattern in ("Ascending Triangle", "Descending Triangle"):
        # The pattern has one permitted targeting side, not a confirmed entry.
        arrow = "↑" if pattern == "Ascending Triangle" else "↓"
    else:
        confirmation = result.get("confirmation") or {}
        arrow = DIRECTION_ARROWS.get(confirmation.get("direction"), "")
    potential_text = format_potential_percent(result.get("potential"))
    pattern_line = f"{arrow} {pattern_label} ({potential_text})".strip()

    test_marker = (
        "\n🧪 TEST MODE"
        if test_mode
        else ""
    )

    message = f"""
{SCANNER_EMOJI} Сканер: {symbol}
{pattern_line}
{timeframe_label}{test_marker}
Баллы: {score}
"""

    return message.strip()



def _owner_workspace_button(mode, symbol, timeframe, signal_id=None):
    """Direct Mini App for owner-only private signal cards.

    Never embed credentials or degrade an invalid configured origin into an
    unauthenticated URL. Without a configured origin, retain the old callback
    so existing installations still have a working handoff.
    """
    from workspace_ready_link import workspace_link

    base = (os.environ.get("BYBITSCANNER_TERMINAL_HTTPS_URL") or
            os.environ.get("BYBITSCANNER_WORKSPACE_URL") or "").strip()
    if base:
        try:
            parts = urlsplit(base)
            if parts.path not in ("", "/", "/login") or parts.query or parts.fragment:
                raise ValueError("Unexpected public workspace URL path")
            url = workspace_link(
                urlunsplit((parts.scheme, parts.netloc, "/login", "", "")),
                mode, symbol, timeframe,
                signal_id=signal_id,
            )
            label = {"EDITOR": "✏️ Редактор", "TERMINAL": "🖥 Терминал",
                     "AUTOPILOT": "🤖 Робот"}[mode]
            return {"text": label, "web_app": {"url": url}}
        except ValueError:
            # Do not expose an unsafe URL. The callback path will verify HTTPS
            # independently before offering a link.
            pass
    # Preserve the immutable signal identity even when only a callback can be
    # delivered; a 24-hex source handle fits Telegram's 64-byte callback limit.
    if mode in ("EDITOR", "TERMINAL", "AUTOPILOT") and isinstance(signal_id, str):
        import re
        match = re.fullmatch(r"(source-original|mirror-origin):([0-9a-f]{24})", signal_id)
        if match:
            source_kind = "S" if match.group(1) == "source-original" else "M"
            return {"text": {"EDITOR": "✏️ Редактор", "TERMINAL": "🖥 Терминал",
                             "AUTOPILOT": "🤖 Робот"}[mode],
                    "callback_data": f"workspace:{mode}:{source_kind}:{match.group(2)}"}
    label = {"EDITOR": "✏️ Редактор", "TERMINAL": "🖥 Терминал",
             "AUTOPILOT": "🤖 Робот"}[mode]
    return {"text": label,
            "callback_data": f"workspace:{mode}:{symbol}:{timeframe}"}


def build_tradingview_keyboard(
    symbol,
    timeframe,
    include_review_actions=True,
    robot_candidate_id=None,
    robot_status_button=False,
    signal_id=None,
    editor_available=True,
    autopilot_available=True,
):
    """Telegram inline keyboard for TradingView and read-only owner navigation."""

    tradingview_url = (
        create_tradingview_url(
            symbol,
            timeframe
        )
    )

    symbol = str(symbol)
    timeframe = str(timeframe)

    keyboard = [
        [
            {
                "text":
                    "\U0001F4C8 TradingView",

                "url":
                    tradingview_url
            }
        ]
    ]

    # TG-METASCALP-2: owner-only; the local Telegram listener opens a new
    # MetaScalp order book for this exact signal symbol.
    metascalp_callback = (
        metascalp_bridge.callback_data(symbol)
        if include_review_actions
        else None
    )

    if metascalp_callback:
        keyboard[0].append(
            {
                "text": "📊 MetaScalp",
                "callback_data": metascalp_callback,
            }
        )

    # The Robot automatically selects its own candidates. The owner's button
    # is view-only navigation and must never approve or create a candidate.
    tf = {"1": "1m", "5": "5m", "15": "15m", "60": "1h", "D": "1d"}.get(timeframe, timeframe)
    if (include_review_actions and autopilot_available
            and tf in ("15s", "1m", "5m", "15m", "1h", "1d")):
        keyboard.append([_owner_workspace_button("AUTOPILOT", symbol, tf, signal_id=signal_id)])

    # Owner callback targets the listener on the PC, not the phone browser.
    # The listener prepares the local UI; HTTPS/QR are delivered separately.
    if include_review_actions:
        if tf in ("15s", "1m", "5m", "15m", "1h", "1d"):
            # A MIRROR source without verified immutable Editor geometry must
            # never offer a symbol-only Editor button leading to live candles.
            buttons = []
            if editor_available:
                buttons.append(_owner_workspace_button("EDITOR", symbol, tf, signal_id=signal_id))
            buttons.append(_owner_workspace_button("TERMINAL", symbol, tf, signal_id=signal_id))
            keyboard.append(buttons)

    return {
        "inline_keyboard": keyboard
    }


def send_signal(
    result,
    test_mode=False,
    *,
    chart_path=None,
):
    """
    Отправляет сигнал в Telegram.

    Если для символа существует сохранённый
    график, он отправляется после текста.

    Под графиком добавляется кнопка
    открытия текущего символа в TradingView.
    """

    if not config.TELEGRAM_ENABLED:
        return False

    message = format_signal(
        result,
        test_mode=test_mode
    )

    if not message:
        return False

    symbol = result.get(
        "symbol"
    )

    if not symbol:
        return False

    timeframe = str(
        result.get(
            "timeframe",
            getattr(
                config,
                "TIMEFRAME",
                "5"
            )
        )
    )

    chart_path = chart_path or os.path.join(
        CHARTS_DIR,
        (f"{symbol}_analysis.png" if timeframe == "5"
         else f"{symbol}_{timeframe}_analysis.png")
    )
    hs = result.get("pattern") in HEAD_SHOULDERS_PATTERNS

    if not os.path.exists(
        chart_path
    ):
        print(
            f"[TELEGRAM] Chart not found: "
            f"{chart_path}"
        )
        # A text-only message is not a completed Scanner signal card.
        # Preserve a failed delivery result for the bounded retry path.
        return False

    owner_chat_id = get_telegram_owner_chat_id()
    # A transient pandas DataFrame is used only by immutable presentation
    # archive; never persist it in the durable Robot candidate JSON.
    handoff_payload = {key: value for key, value in result.items()
                       if key != "_frozen_geometry_candles"}
    handoff = prepare_robot_handoff(
        handoff_payload,
        timeframe=timeframe,
        enabled=bool(owner_chat_id) and not test_mode,
        **({"candidate_id": result["geometry_snapshot"]["signal_id"]} if hs else {}),
    )
    robot_candidate_id = handoff.candidate_id
    robot_candidate_failed = handoff.persistence_failed

    if ((hs or result.get("pattern") in ("Ascending Triangle", "Descending Triangle"))
            and not test_mode and not robot_candidate_id):
        # Compression is trading-only: never publish an orphan card without
        # the durable candidate that the owner would be shown.
        print(f"[NATIVE PATTERN HANDOFF FAILED] {symbol} {timeframe}m")
        return False

    # Persist the existing Robot handoff before synchronous Telegram I/O.
    # The missing-chart guard above still prevents orphan cards/handoffs.
    if not hs:
        all_delivered = send_message_to_recipients(message)

    source_token, archived_image = archive_source_chart(
        symbol=symbol, timeframe=timeframe, pattern=result.get("pattern", ""),
        text=message, chart_path=chart_path,
        formation_id=result.get("scanner_formation_id"),
        geometry=result.get("geometry"),
        frozen_candles=result.get("_frozen_geometry_candles"),
        **({"geometry_snapshot": result["geometry_snapshot"]} if hs else {}),
    ) if owner_chat_id and not test_mode else (None, None)
    if hs:
        if not test_mode and not source_token:
            return False  # no orphan H&S card without exact Editor evidence
        all_delivered = send_message_to_recipients(message)
    owner_photo_response = None

    for chat_id in get_telegram_chat_ids():
        try:
            is_owner = (
                bool(owner_chat_id)
                and chat_id == owner_chat_id
            )
            reply_markup = (
                build_tradingview_keyboard(
                    symbol,
                    timeframe,
                    include_review_actions=is_owner,
                    robot_candidate_id=(
                        robot_candidate_id
                        if is_owner
                        else None
                    ),
                    signal_id=(f"source-original:{source_token}" if is_owner and source_token else None),
                    autopilot_available=not robot_candidate_failed,
                )
            )

            response = send_photo(
                config.TELEGRAM_TOKEN,
                chat_id,
                chart_path,
                reply_markup=reply_markup
            )

            if not _telegram_delivery_ok(response):
                all_delivered = False
                print(
                    f"[TELEGRAM PHOTO ERROR] "
                    f"chat_id={chat_id} response={response}"
                )
            elif is_owner:
                owner_photo_response = response

        except Exception as error:
            all_delivered = False
            print(
                f"[TELEGRAM PHOTO ERROR] "
                f"chat_id={chat_id} error={error}"
            )

    if robot_candidate_id and archived_image and owner_photo_response is not None:
        # A Robot candidate repost links its Editor to the candidate archive,
        # not the source-original handle on the first Telegram card. Freeze
        # that same validated detector evidence under the candidate identity,
        # or the repost would open an Editor without its original rays.
        frozen_source = (
            load_frozen_signal_geometry(f"source-original:{source_token}")
            if source_token else None
        )
        candidate_geometry = (
            {**frozen_source, "signal_id": robot_candidate_id}
            if frozen_source is not None else None
        )
        record_original_signal(
            robot_candidate_id, symbol=symbol, timeframe=timeframe,
            pattern=result.get("pattern", ""), text=message,
            image_bytes=archived_image, photo_response=owner_photo_response,
            geometry_snapshot=candidate_geometry,
            reuse_image_from=(f"source-original:{source_token}" if source_token else None),
            # Keep the original Editor identity alongside the candidate copy.
            # A duplicate must reopen the same reviewed frozen source, not
            # create an independent per-candidate correction history.
            source_formation_ids=(
                [f"source-original:{source_token}"] if frozen_source is not None else None
            ),
        )

    # After the ordinary card/photo delivery, tell the owner (only) why the
    # Robot button is missing. The warning never affects delivery status.
    if robot_candidate_failed:
        warn_owner_robot_candidate_failed(owner_chat_id, symbol, timeframe)

    return all_delivered
