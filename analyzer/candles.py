"""
analyzer.candles

Работа со свечами.

Отвечает только за:
- загрузку OHLC данных;
- проверку количества свечей.
"""


from bybit_api import get_candles


def load_candles(
    symbol,
    timeframe,
    limit,
    minimum=50
):
    """
    Загружает свечи и проверяет достаточность данных.
    """

    df = get_candles(
        symbol,
        timeframe,
        limit
    )


    if df is None:

        return None


    if len(df) < minimum:

        return None


    return df

# One bounded public-data lookahead, local to the existing Scanner pass.
# No geometry, notification, persistence or Robot callback runs in the worker.
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
import time


_M5_MS = 300_000
_PREFETCH_MAX_AGE_MS = 2_000
_active_lookahead = ContextVar("scanner_candle_lookahead", default=None)


def _clock_ms():
    return time.time_ns() // 1_000_000


class ScannerCandleLookahead:
    def __init__(self):
        self.next_symbol = None
        self.pending = None
        self.executor = None
        self.source = None
        self.disabled = False

    def _fetch(self, symbol, limit):
        # Reuse the independent, bounded public reader and canonical OHLC
        # parser; never share the ordinary Scanner/Robot HTTP session.
        from bybit_api import PublicRadarSource
        if self.source is None:
            self.source = PublicRadarSource()
        started = _clock_ms()
        frame = self.source.candles(symbol, "5", limit)
        return started, _clock_ms(), frame

    @staticmethod
    def _usable(sample, cutoff):
        started, finished, frame = sample
        bucket = cutoff // _M5_MS * _M5_MS
        if not (0 <= cutoff - started <= _PREFETCH_MAX_AGE_MS
                and started <= finished
                and started // _M5_MS == finished // _M5_MS == cutoff // _M5_MS):
            return False
        # A fresh open bar and the immediately preceding closed bar must
        # both exist. Every existing auxiliary observer can retain its
        # ordinary closed-prefix convention. Missing/gapped or old sources
        # take the original synchronous path instead of guessing freshness.
        return (frame is not None and len(frame) >= 50
                and tuple(frame["time"].iloc[-2:]) == (bucket - _M5_MS, bucket))

    def load(self, symbol, timeframe, limit, cutoff, fallback):
        if timeframe != "5":
            return fallback(symbol, timeframe, limit)
        frame = None
        if self.pending is not None:
            wanted, count, future = self.pending
            self.pending = None
            try:
                sample = future.result()
                if sample[2] is None or sample[2].empty:
                    # Do not keep duplicating failed requests during an outage
                    # or public-reader backoff. Preserve ordinary fallback.
                    self.disabled = True
                elif (wanted, count) == (symbol, limit) and self._usable(sample, cutoff):
                    frame = sample[2]
            except Exception:
                self.disabled = True
        if frame is None:
            frame = fallback(symbol, timeframe, limit)
        next_symbol, self.next_symbol = self.next_symbol, None
        if next_symbol is not None and not self.disabled:
            try:
                if self.executor is None:
                    self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scanner-m5")
                self.pending = (next_symbol, limit,
                                self.executor.submit(self._fetch, next_symbol, limit))
            except Exception:
                self.disabled = True
        return frame

    def close(self):
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=True)
        if self.source is not None:
            self.source.close()


@contextmanager
def scanner_candle_lookahead():
    state = ScannerCandleLookahead()
    token = _active_lookahead.set(state)
    try:
        yield
    finally:
        _active_lookahead.reset(token)
        state.close()


def scanner_prefetch_next(symbol):
    state = _active_lookahead.get()
    if state is not None:
        state.next_symbol = symbol


def load_scanner_candles(symbol, timeframe, limit, cutoff, *, fallback):
    state = _active_lookahead.get()
    if state is None:
        return fallback(symbol, timeframe, limit)
    return state.load(symbol, timeframe, limit, cutoff, fallback)
