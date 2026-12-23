"""Native MT5 history: command-102 M1 fetch, 7-timeframe aggregation, cache, range.

The native broker returns M1 bars stamped in *broker wall-clock* seconds.  This
module keeps that clock while bucketing/aggregating (so D1/H4 bars align with
the broker day/session), then converts initial/realtime output rows to UTC by
subtracting the *current* ``server_offset_sec``.  Range rows stay in broker
seconds by design.

Known limitation: the native sync packet only exposes the current timezone
offset (minutes), not a historical DST table.  Every historical bar is therefore
converted with the current offset, exactly like the browser range/tick math; a
DST change in the past is not reconstructed.  Do not claim those hours are
calibrated UTC.

This module never reads credentials, never touches a socket directly, and never
writes to disk.  It only calls ``NativeSession.request(102, ...)`` through the
injected session and exposes pure in-memory callbacks for the actor thread.
"""
from __future__ import annotations

import calendar
import math
import queue
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

from mt5native import (
    bar_month_request,
    calendar_date_from_epoch,
    decode_bar_history,
)

# Order matches the chart's ``tfKeys`` / native timeframes.
TF_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}
TFS = tuple(TF_SECONDS)

MAX_INITIAL_LIMIT = 500
MAX_RANGE_LIMIT = 2000
DEFAULT_INITIAL_LIMIT = 300
DEFAULT_RANGE_LIMIT = 2000
MAX_RANGE_SLOTS = 2000
MAX_RANGE_MONTHS = 36
MAX_RAW_MONTHS = 2
MAX_CACHED_SYMBOLS = 16
MAX_FETCH_PAGES = 128
MAX_EMPTY_MONTHS = 3

# Stable error codes / texts from the local-terminal contract.
BARS_REQUEST = "BARS_REQUEST"
BARS_RANGE = "BARS_RANGE"
BARS_BUSY = "BARS_BUSY"
HISTORY_UNAVAILABLE = "HISTORY_UNAVAILABLE"
SYMBOL_CHANGED = "SYMBOL_CHANGED"

MSG_BARS_REQUEST = "Expected symbol/tf and limit 1..500 (range: 1..2000)"
MSG_RANGE_BAD = "Range must contain at most 2000 period slots in broker-server seconds"
MSG_RANGE_SLOTS = "Range must contain at most 2000 period slots in broker-server seconds"
MSG_RANGE_EXCEEDS_LIMIT = "Requested range exceeds limit; split it into smaller windows"
MSG_BUSY = "Wait for current bars/history response"
MSG_NOT_READY = "MT5 history is not ready for this range"
MSG_STARTS_LATER = "MT5 history starts later than the requested range"
MSG_SYMBOL_CHANGED = "Symbol changed while loading bars"
MSG_CLOSED = "History service is closed"
MSG_SYMBOL_MISMATCH = "Live bars only use the selected symbol"
MSG_BAD_SYMBOL = "Unknown bars symbol"
MSG_BAD_REQUEST_ID = "Expected a non-empty request_id of at most 80 characters"


class HistoryError(Exception):
    """Stable error with a machine-readable ``code`` (never a credential)."""

    def __init__(self, code: str, message: str = ""):
        self.code = str(code)
        self.message = str(message) if message else self.code
        super().__init__(self.message)

    def __repr__(self) -> str:  # keep logs free of raw payloads/accounts
        return f"{type(self).__name__}({self.code!r})"


@dataclass(frozen=True)
class BarsRequest:
    request_id: str
    symbol: str
    tf: str
    limit: int
    from_server: int | None = None
    to_server: int | None = None


@dataclass(frozen=True)
class BarsResult:
    request_id: str
    symbol: str
    tf: str
    bars: list[list]
    range: tuple[int, int] | None
    confirmed_empty: bool
    # Diagnostic only (frontend ignores it): true when an initial response was
    # shortened by the deadline/page cap before reaching ``limit``.
    partial: bool = False


@dataclass(frozen=True)
class LiveBar:
    tf: str
    row: list[float | int]
    version: int


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def _is_integral(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value) and value.is_integer()
    return False


def _volume_number(value: Any) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(number):
        return 0
    return int(number)


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return "timeout" in type(exc).__name__.lower()


def broker_to_utc(server_seconds: int, server_offset_sec: int) -> int:
    """Convert a broker-wall-clock second to a UTC second (current offset)."""
    return int(server_seconds) - int(server_offset_sec)


def utc_to_broker(utc_seconds: int, server_offset_sec: int) -> int:
    """Convert a UTC second to the broker-wall-clock second (current offset)."""
    return int(utc_seconds) + int(server_offset_sec)


def _normalize_m1(bars: list[dict]) -> list[dict]:
    """Sort by time and keep the *later decoded* row for duplicate stamps."""
    by_time: dict[int, dict] = {}
    for bar in bars or []:
        if not isinstance(bar, dict):
            continue
        try:
            stamp = int(bar["time"])
            opened = float(bar["open"])
            high = float(bar["high"])
            low = float(bar["low"])
            close = float(bar["close"])
            volume = _volume_number(bar.get("tick_volume", 0))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (opened, high, low, close)):
            continue
        by_time[stamp] = {
            "time": stamp,
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
            "tick_volume": volume,
        }
    return [by_time[stamp] for stamp in sorted(by_time)]


def _aggregate_page(m1_bars: list[dict], period: int) -> dict[int, list]:
    """Aggregate sorted M1 rows into broker bucket rows.

    Each target row is ``[bucket, open, high, low, close, volume, first_m1,
    last_m1]``; the last two fields let pages with split buckets merge without
    double counting volume.
    """
    target: dict[int, list] = {}
    for bar in m1_bars:
        stamp = int(bar["time"])
        bucket = (stamp // period) * period
        opened = float(bar["open"])
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])
        volume = _volume_number(bar.get("tick_volume", 0))
        row = target.get(bucket)
        if row is None:
            target[bucket] = [bucket, opened, high, low, close, volume, stamp, stamp]
        else:
            if high > row[2]:
                row[2] = high
            if low < row[3]:
                row[3] = low
            row[4] = close
            row[5] += volume
            row[7] = stamp
    return target


def aggregate_m1(
    m1_bars: list[dict],
    tf: str,
    *,
    server_offset_sec: int = 0,
    utc: bool = True,
) -> list[list]:
    """Aggregate M1 broker-clock bars to one timeframe.

    Returns rows ``[time, open, high, low, close, tick_volume]`` sorted by
    bucket.  With ``utc=True`` (initial/live contract) the bucket is converted
    with the supplied current offset; with ``utc=False`` it stays broker time.
    """
    period = TF_SECONDS.get(tf)
    if period is None:
        raise ValueError("unsupported timeframe")
    rows = _aggregate_page(_normalize_m1(m1_bars), period)
    offset = int(server_offset_sec)
    result: list[list] = []
    for bucket in sorted(rows):
        row = rows[bucket]
        out_time = bucket - offset if utc else bucket
        result.append([
            int(out_time),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            _volume_number(row[5]),
        ])
    return result


def _merge_rows(target: dict[int, list], incoming: dict[int, list]) -> None:
    """Merge bucket rows using their M1 coverage intervals (no double count)."""
    for bucket, new in incoming.items():
        old = target.get(bucket)
        if old is None:
            target[bucket] = list(new)
            continue
        new_first, new_last = new[6], new[7]
        old_first, old_last = old[6], old[7]
        if new_last < old_first:
            # Incoming covers strictly older M1 rows of the same bucket.
            target[bucket] = [
                bucket, new[1], max(new[2], old[2]), min(new[3], old[3]),
                old[4], new[5] + old[5], new_first, old_last,
            ]
        elif new_first > old_last:
            # Incoming covers strictly newer M1 rows of the same bucket.
            target[bucket] = [
                bucket, old[1], max(new[2], old[2]), min(new[3], old[3]),
                new[4], new[5] + old[5], old_first, new_last,
            ]
        # Overlapping pages keep the already-merged coverage (deduplicates a
        # repeated fetch without inventing or double-counting volume).


def _month_start(seconds: int) -> int:
    tm = time.gmtime(int(seconds))
    return int(calendar.timegm((tm.tm_year, tm.tm_mon, 1, 0, 0, 0)))


def _month_span(start: int, end: int) -> int:
    y1, m1, _ = calendar_date_from_epoch(int(start))
    y2, m2, _ = calendar_date_from_epoch(int(end))
    return (y2 - y1) * 12 + (m2 - m1) + 1


# ---------------------------------------------------------------------------
# Internal state
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _PageEntry:
    day: int
    bars: list[dict]


class _LiveBarBuilder:
    """One timeframe's current bar, seeded from history before publishing."""

    __slots__ = (
        "tf", "period", "seeded", "bucket", "open", "high", "low", "close",
        "volume", "version", "last_ms", "last_price",
    )

    def __init__(self, tf: str, period: int):
        self.tf = tf
        self.period = period
        self.seeded = False
        self.bucket = 0
        self.open = 0.0
        self.high = 0.0
        self.low = 0.0
        self.close = 0.0
        self.volume = 0
        self.version = 0
        self.last_ms: int | None = None
        self.last_price: float | None = None

    def seed(self, bucket: int, opened: float, high: float, low: float,
             close: float, volume: int) -> None:
        self.bucket = int(bucket)
        self.open = float(opened)
        self.high = float(high)
        self.low = float(low)
        self.close = float(close)
        self.volume = _volume_number(volume)
        self.seeded = True
        self.last_ms = None
        self.last_price = None
        self.version += 1

    def new_from_price(self, bucket: int, price: float) -> None:
        self.bucket = int(bucket)
        self.open = price
        self.high = price
        self.low = price
        self.close = price
        self.volume = 1
        self.seeded = True
        self.version += 1

    def new_from_bar(self, bucket: int, row: list, price: float) -> None:
        self.bucket = int(bucket)
        self.open = float(row[1])
        self.high = max(float(row[2]), price)
        self.low = min(float(row[3]), price)
        self.close = price
        self.volume = _volume_number(row[5]) + 1
        self.seeded = True
        self.version += 1

    def update(self, price: float) -> None:
        if price > self.high:
            self.high = price
        if price < self.low:
            self.low = price
        self.close = price
        self.volume += 1
        self.version += 1

    def row_utc(self, server_offset_sec: int) -> list[float | int]:
        return [
            int(self.bucket - int(server_offset_sec)),
            float(self.open),
            float(self.high),
            float(self.low),
            float(self.close),
            _volume_number(self.volume),
        ]


class _SymbolStore:
    def __init__(self) -> None:
        self.pages: "OrderedDict[tuple[int, int], _PageEntry]" = OrderedDict()
        self.tf_bars: dict[str, dict[int, list]] = {tf: {} for tf in TFS}
        self.live: dict[str, _LiveBarBuilder] = {}
        self.warm_to: int | None = None
        self.warm_start: int | None = None
        self.oldest_seen: int | None = None


@dataclass
class _ExplicitJob:
    req: BarsRequest
    plan:"_Plan"
    future: Future
    cancel_event: threading.Event
    cancel_reason: str = SYMBOL_CHANGED


@dataclass
class _PrefetchJob:
    symbol: str
    abort: threading.Event


@dataclass(frozen=True)
class _Plan:
    symbol: str
    tf: str
    period: int
    limit: int
    ranged: bool
    from_server: int | None
    to_server: int | None
    aligned_from: int | None
    bucket_end_exclusive: int | None


class _Abort(Exception):
    def __init__(self, code: str = HISTORY_UNAVAILABLE, message: str = MSG_NOT_READY):
        self.code = code
        self.message = message
        super().__init__(message)


class _DeadlineReached(Exception):
    pass


class _FutureCancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class HistoryService:
    def __init__(self, session: Any, *, clock: Callable[[], float] = time.time,
                 max_live_bars: int = 3000, initial_deadline_sec: float = 8.0):
        self._session = session
        self._clock = clock
        self._max_live_bars = max(1, int(max_live_bars))
        self._initial_deadline_sec = float(initial_deadline_sec)
        self._lock = threading.RLock()
        self._stores: "OrderedDict[str, _SymbolStore]" = OrderedDict()
        self._symbol: str | None = None
        self._offset_sec: int | None = None
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._started = False
        self._closed = False
        self._stop = threading.Event()
        self._active_job: _ExplicitJob | None = None
        self._prefetch_symbols: set[str] = set()
        self._prefetch_event = threading.Event()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._started or self._closed:
                return
            self._started = True
            self._worker = threading.Thread(
                target=self._run, name="native-history", daemon=True)
            self._worker.start()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            self._prefetch_event.set()
            active = self._active_job
            self._active_job = None
            if active is not None:
                active.cancel_reason = HISTORY_UNAVAILABLE
                active.cancel_event.set()
            pending: list[Any] = []
            while True:
                try:
                    pending.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self._queue.put_nowait(None)
            except Exception:
                pass
        if active is not None:
            self._fail(active.future, HistoryError(HISTORY_UNAVAILABLE, MSG_CLOSED))
        for item in pending:
            if isinstance(item, _ExplicitJob):
                self._fail(item.future, HistoryError(HISTORY_UNAVAILABLE, MSG_CLOSED))
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            if item is None or self._stop.is_set():
                return
            if isinstance(item, _ExplicitJob):
                self._run_explicit(item)
            elif isinstance(item, _PrefetchJob):
                self._run_prefetch(item)

    def _run_explicit(self, job: _ExplicitJob) -> None:
        try:
            if job.plan.ranged:
                result = self._build_range(job)
            else:
                result = self._build_initial(job)
            self._succeed(job.future, result)
        except HistoryError as exc:
            self._fail(job.future, exc)
        except _FutureCancelled:
            pass
        except _Abort as exc:
            if exc.code == "PREFETCH_ABORTED":
                pass
            else:
                self._fail(job.future, HistoryError(exc.code, exc.message))
        except _DeadlineReached:
            self._fail(job.future, HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY))
        except Exception:
            # Never leak exception text: it can carry wire details or account data.
            self._fail(job.future, HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY))
        finally:
            with self._lock:
                if self._active_job is job:
                    self._active_job = None

    def _run_prefetch(self, job: _PrefetchJob) -> None:
        try:
            self._warm_symbol(job.symbol, job.abort)
        except Exception:
            pass
        finally:
            with self._lock:
                self._prefetch_symbols.discard(job.symbol)

    def _succeed(self, future: Future, result: BarsResult) -> None:
        if future.cancelled() or future.done():
            return
        try:
            future.set_result(result)
        except Exception:
            pass

    def _fail(self, future: Future, error: HistoryError) -> None:
        if future.cancelled() or future.done():
            return
        try:
            future.set_exception(error)
        except Exception:
            pass

    # -- session context -----------------------------------------------------

    @staticmethod
    def _snap_get(snapshot: Any, key: str) -> Any:
        if snapshot is None:
            return None
        if isinstance(snapshot, dict):
            return snapshot.get(key)
        return getattr(snapshot, key, None)

    def _snapshot(self) -> Any:
        getter = getattr(self._session, "snapshot", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                pass
        state = getattr(self._session, "state", None)
        if isinstance(state, dict):
            return state
        return None

    def _session_state(self) -> dict:
        state = getattr(self._session, "state", None)
        return state if isinstance(state, dict) else {}

    def _read_offset(self) -> int | None:
        snapshot = self._snapshot()
        value = self._snap_get(snapshot, "server_offset_sec")
        if _is_integral(value):
            return int(value)
        minutes = self._snap_get(snapshot, "server_timezone_minutes")
        if _is_integral(minutes):
            return int(round(float(minutes) * 60))
        state = self._session_state()
        value = state.get("server_offset_sec")
        if _is_integral(value):
            return int(value)
        minutes = state.get("server_timezone_minutes")
        if _is_integral(minutes):
            return int(round(float(minutes) * 60))
        for name in ("server_offset_sec", "server_timezone_minutes"):
            attr = getattr(self._session, name, None)
            if callable(attr):
                try:
                    attr = attr()
                except Exception:
                    attr = None
            if _is_integral(attr):
                if name == "server_timezone_minutes":
                    return int(round(float(attr) * 60))
                return int(attr)
        return None

    def _refresh_offset(self) -> int | None:
        value = self._read_offset()
        with self._lock:
            old = self._offset_sec
            if value is not None:
                self._offset_sec = value
            current = self._offset_sec
            if old is not None and value is not None and old != value:
                for store in self._stores.values():
                    store.live.clear()
        return current

    def _symbol_from_session(self) -> str | None:
        snapshot = self._snapshot()
        for key in ("selected_symbol", "symbol", "current_symbol"):
            value = self._snap_get(snapshot, key)
            if isinstance(value, str) and value:
                return value
        state = self._session_state()
        for key in ("selected_symbol", "symbol", "current_symbol"):
            value = state.get(key)
            if isinstance(value, str) and value:
                return value
        for name in ("selected_symbol", "current_symbol", "symbol"):
            value = getattr(self._session, name, None)
            if callable(value):
                try:
                    value = value()
                except Exception:
                    value = None
            if isinstance(value, str) and value:
                return value
        return None

    def _symbol_known(self, name: str) -> bool:
        finder = getattr(self._session, "find_symbol", None)
        if callable(finder):
            try:
                return bool(finder(name))
            except Exception:
                return False
        state = self._session_state()
        symbols = state.get("symbols")
        if isinstance(symbols, list) and symbols:
            for row in symbols:
                if isinstance(row, dict) and row.get("name") == name:
                    return True
                if getattr(row, "name", None) == name:
                    return True
            return False
        snapshot = self._snapshot()
        symbols = self._snap_get(snapshot, "symbols")
        if isinstance(symbols, list) and symbols:
            for row in symbols:
                if isinstance(row, dict) and row.get("name") == name:
                    return True
                if getattr(row, "name", None) == name:
                    return True
            return False
        return True  # session cannot enumerate; the gateway validates symbols

    def _current_symbol(self, adopt: str | None = None, ranged: bool = False) -> str | None:
        with self._lock:
            current = self._symbol
        if current:
            return current
        current = self._symbol_from_session()
        if not current and adopt and not ranged:
            current = adopt
        if current:
            with self._lock:
                if self._symbol is None:
                    self._symbol = current
                    self._store_locked(current)
        return current

    # -- symbol / cache ------------------------------------------------------

    def set_symbol(self, symbol: str) -> None:
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("symbol must be a non-empty string")
        with self._lock:
            old = self._symbol
            changed = old is not None and old != symbol
            if changed:
                old_store = self._stores.get(old)
                if old_store is not None:
                    old_store.live.clear()
            self._symbol = symbol
            store = self._store_locked(symbol)
            if changed:
                store.live.clear()
        if changed:
            self.cancel_bars_for_symbol_change(SYMBOL_CHANGED)
        self._refresh_offset()

    def _store_locked(self, symbol: str) -> _SymbolStore:
        store = self._stores.get(symbol)
        if store is None:
            store = _SymbolStore()
            self._stores[symbol] = store
        self._stores.move_to_end(symbol)
        while len(self._stores) > MAX_CACHED_SYMBOLS:
            victim = None
            for name in self._stores:
                if name != symbol and name != self._symbol:
                    victim = name
                    break
            if victim is None:
                break
            self._stores.pop(victim)
        return store

    def _earliest_seen(self, symbol: str) -> int | None:
        with self._lock:
            store = self._stores.get(symbol)
            return store.oldest_seen if store is not None else None

    def _evict_pages_locked(self, store: _SymbolStore) -> None:
        while len(store.pages) > MAX_RAW_MONTHS:
            oldest_key = min(store.pages)
            del store.pages[oldest_key]

    def _merge_page_locked(self, store: _SymbolStore, bars: list[dict],
                           aggs: dict[str, dict[int, list]]) -> None:
        if bars:
            first = int(bars[0]["time"])
            if store.oldest_seen is None or first < store.oldest_seen:
                store.oldest_seen = first
        for tf in TFS:
            cache = store.tf_bars[tf]
            incoming = aggs.get(tf)
            if incoming:
                _merge_rows(cache, incoming)
            if len(cache) > self._max_live_bars:
                for bucket in sorted(cache)[: len(cache) - self._max_live_bars]:
                    cache.pop(bucket, None)

    def _update_warm(self, symbol: str, lower: int, upper: int) -> None:
        if lower > upper:
            lower, upper = upper, lower
        with self._lock:
            store = self._store_locked(symbol)
            if store.warm_to is None or store.warm_start is None:
                store.warm_to, store.warm_start = int(lower), int(upper)
                return
            lo, hi = store.warm_to, store.warm_start
            if upper >= lo and lower <= hi:
                store.warm_to = min(lo, int(lower))
                store.warm_start = max(hi, int(upper))
            elif upper > hi:
                store.warm_to, store.warm_start = int(lower), int(upper)
            # A disjoint older fetch does not extend the recent coverage.

    def _initial_satisfied(self, symbol: str, tf: str, limit: int) -> bool:
        with self._lock:
            store = self._stores.get(symbol)
            if store is None or store.warm_to is None or store.warm_start is None:
                return False
            lo, hi = store.warm_to, store.warm_start
            cache = store.tf_bars.get(tf, {})
            count = 0
            for bucket in cache:
                if lo <= bucket <= hi:
                    count += 1
                    if count >= limit:
                        return True
            return False

    def _coverage_rows(self, symbol: str, tf: str, limit: int) -> list[list]:
        with self._lock:
            store = self._stores.get(symbol)
            if store is None or store.warm_to is None or store.warm_start is None:
                return []
            lo, hi = store.warm_to, store.warm_start
            cache = store.tf_bars.get(tf, {})
            keys = sorted(bucket for bucket in cache if lo <= bucket <= hi)
            return [list(cache[bucket][:6]) for bucket in keys[-limit:]]

    # -- request validation --------------------------------------------------

    def _validate(self, req: Any) -> _Plan:
        if not isinstance(req, BarsRequest):
            raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)
        request_id = req.request_id
        if not isinstance(request_id, str) or not request_id or len(request_id) > 80:
            raise HistoryError(BARS_REQUEST, MSG_BAD_REQUEST_ID)
        symbol = req.symbol
        if not isinstance(symbol, str) or not symbol or len(symbol) > 80:
            raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)
        tf = req.tf
        period = TF_SECONDS.get(tf) if isinstance(tf, str) else None
        if period is None:
            raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)

        ranged = req.from_server is not None or req.to_server is not None
        limit_raw = req.limit
        if limit_raw is None:
            limit_raw = DEFAULT_RANGE_LIMIT if ranged else DEFAULT_INITIAL_LIMIT
        if not _is_integral(limit_raw):
            raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)
        limit = int(limit_raw)
        if ranged:
            if limit < 1 or limit > MAX_RANGE_LIMIT:
                raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)
        else:
            if limit < 1 or limit > MAX_INITIAL_LIMIT:
                raise HistoryError(BARS_REQUEST, MSG_BARS_REQUEST)

        aligned_from = None
        bucket_end = None
        from_server = None
        to_server = None
        if ranged:
            if req.from_server is None or req.to_server is None:
                raise HistoryError(BARS_RANGE, MSG_RANGE_BAD)
            if not _is_integral(req.from_server) or not _is_integral(req.to_server):
                raise HistoryError(BARS_RANGE, MSG_RANGE_BAD)
            from_server = int(req.from_server)
            to_server = int(req.to_server)
            if from_server < 1 or to_server < from_server or to_server > 32535215999:
                raise HistoryError(BARS_RANGE, MSG_RANGE_BAD)
            if (to_server - from_server) // period + 1 > MAX_RANGE_SLOTS:
                raise HistoryError(BARS_RANGE, MSG_RANGE_SLOTS)
            aligned_from = from_server - from_server % period
            bucket_end = to_server - to_server % period + period

        current = self._current_symbol(adopt=symbol, ranged=ranged)
        if not ranged:
            if current is None or symbol != current:
                raise HistoryError(BARS_REQUEST, MSG_SYMBOL_MISMATCH)
        elif current != symbol:
            if not self._symbol_known(symbol):
                raise HistoryError(BARS_REQUEST, MSG_BAD_SYMBOL)

        return _Plan(
            symbol=symbol, tf=tf, period=period, limit=limit, ranged=ranged,
            from_server=from_server, to_server=to_server,
            aligned_from=aligned_from, bucket_end_exclusive=bucket_end,
        )

    def submit_bars(self, req: BarsRequest) -> Future:
        with self._lock:
            if self._closed:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_CLOSED)
        plan = self._validate(req)
        self.start()
        job = _ExplicitJob(req=req, plan=plan, future=Future(),
                           cancel_event=threading.Event())
        with self._lock:
            if self._closed:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_CLOSED)
            active = self._active_job
            if active is not None:
                if (active.future.cancelled() or active.future.done()
                        or active.cancel_event.is_set()):
                    self._active_job = None
                else:
                    raise HistoryError(BARS_BUSY, MSG_BUSY)
            self._active_job = job
            # An explicit bars job preempts optional prefetch work.
            self._prefetch_event.set()
            self._prefetch_event = threading.Event()
        self._queue.put(job)
        return job.future

    def cancel_bars_for_symbol_change(self, reason: str = SYMBOL_CHANGED) -> None:
        with self._lock:
            job = self._active_job
            if job is not None:
                job.cancel_reason = reason
                job.cancel_event.set()
                self._active_job = None
            self._prefetch_event.set()
            self._prefetch_event = threading.Event()

    def prefetch(self, symbol: str) -> None:
        if not isinstance(symbol, str) or not symbol:
            return
        with self._lock:
            if self._closed or symbol in self._prefetch_symbols:
                return
            self._prefetch_symbols.add(symbol)
            event = self._prefetch_event
        self.start()
        self._queue.put(_PrefetchJob(symbol=symbol, abort=event))

    # -- worker helpers ------------------------------------------------------

    def _check_job(self, job: _ExplicitJob | None,
                   abort_event: threading.Event | None = None) -> None:
        if job is not None:
            if job.future.cancelled():
                raise _FutureCancelled()
            if self._stop.is_set():
                raise _Abort(HISTORY_UNAVAILABLE, MSG_CLOSED)
            if job.cancel_event.is_set():
                code = job.cancel_reason or SYMBOL_CHANGED
                message = MSG_SYMBOL_CHANGED if code == SYMBOL_CHANGED else MSG_NOT_READY
                raise _Abort(code, message)
        elif self._stop.is_set():
            raise _Abort(HISTORY_UNAVAILABLE, MSG_CLOSED)
        if abort_event is not None and abort_event.is_set():
            raise _Abort("PREFETCH_ABORTED", "")

    def _get_page(self, symbol: str, cursor: int, deadline: float,
                  job: _ExplicitJob | None = None,
                  abort_event: threading.Event | None = None) -> list[dict]:
        self._check_job(job, abort_event)
        try:
            year, month, day = calendar_date_from_epoch(int(cursor))
        except (ValueError, OverflowError):
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
        key = (year, month)

        with self._lock:
            store = self._store_locked(symbol)
            entry = store.pages.get(key)
            if entry is not None and entry.day == day:
                bars = entry.bars
                store.pages.move_to_end(key)
                hit = True
            else:
                bars = []
                hit = False

        if not hit:
            self._check_job(job, abort_event)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise _DeadlineReached()
            timeout = max(0.05, min(30.0, float(remaining)))
            try:
                payload = bar_month_request(symbol, year, month, day)
            except Exception:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            try:
                body = self._session.request(102, payload, timeout=timeout)
            except Exception as exc:
                if _is_timeout(exc):
                    raise _DeadlineReached()
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            try:
                groups = decode_bar_history(body, 1_000_000)
            except Exception:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            collected: list[dict] = []
            matched = False
            for group in groups or []:
                if not isinstance(group, dict):
                    continue
                if group.get("symbol") != symbol:
                    continue
                matched = True
                collected.extend(group.get("bars") or [])
            if groups and not matched:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            try:
                bars = _normalize_m1(collected)
            except Exception:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            self._check_job(job, abort_event)
            with self._lock:
                store = self._store_locked(symbol)
                store.pages[key] = _PageEntry(day=day, bars=bars)
                store.pages.move_to_end(key)
                self._evict_pages_locked(store)

        aggs = {tf: _aggregate_page(bars, period) for tf, period in TF_SECONDS.items()} if bars else {}
        with self._lock:
            store = self._store_locked(symbol)
            self._merge_page_locked(store, bars, aggs)
        self._check_job(job, abort_event)
        return bars

    def _warm_symbol(self, symbol: str, event: threading.Event) -> None:
        offset = self._refresh_offset()
        if offset is None:
            return
        now_broker = int(self._clock()) + offset
        deadline = self._clock() + max(10.0, self._initial_deadline_sec * 4)
        cursor = now_broker
        pages = 0
        while True:
            self._check_job(None, event)
            if self._clock() >= deadline or pages >= MAX_FETCH_PAGES:
                return
            if self._initial_satisfied(symbol, "1d", MAX_INITIAL_LIMIT):
                return
            try:
                bars = self._get_page(symbol, cursor, deadline, abort_event=event)
            except _DeadlineReached:
                return
            pages += 1
            if not bars:
                return
            try:
                month_start = _month_start(cursor)
            except (ValueError, OverflowError):
                return
            first = int(bars[0]["time"])
            lower = min(month_start, first)
            self._update_warm(symbol, lower, now_broker)
            if lower <= 0:
                return
            cursor = lower - 1

    # -- initial bars --------------------------------------------------------

    def _build_initial(self, job: _ExplicitJob) -> BarsResult:
        req = job.req
        plan = job.plan
        offset = self._refresh_offset()
        if offset is None:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
        now_broker = int(self._clock()) + offset
        deadline = self._clock() + self._initial_deadline_sec
        cursor = now_broker
        pages = 0
        empty_streak = 0
        saw_bars = False
        timed_out = False

        while True:
            self._check_job(job)
            if self._clock() >= deadline:
                timed_out = True
                break
            if pages >= MAX_FETCH_PAGES:
                timed_out = True
                break
            try:
                bars = self._get_page(job=job, symbol=plan.symbol, cursor=cursor,
                                      deadline=deadline)
            except _DeadlineReached:
                timed_out = True
                break
            pages += 1
            if bars:
                saw_bars = True
                empty_streak = 0
                try:
                    month_start = _month_start(cursor)
                except (ValueError, OverflowError):
                    raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
                first = int(bars[0]["time"])
                lower = min(month_start, first)
                self._update_warm(plan.symbol, lower, now_broker)
                if self._initial_satisfied(plan.symbol, plan.tf, plan.limit):
                    break
                if lower <= 0:
                    break
                cursor = lower - 1
            else:
                if self._initial_satisfied(plan.symbol, plan.tf, plan.limit):
                    break
                empty_streak += 1
                if not saw_bars and empty_streak < MAX_EMPTY_MONTHS:
                    try:
                        cursor = _month_start(cursor) - 1
                    except (ValueError, OverflowError):
                        break
                    if cursor <= 0:
                        break
                    continue
                break

        broker_rows = self._coverage_rows(plan.symbol, plan.tf, plan.limit)
        if not broker_rows:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
        out_rows = [
            [
                int(row[0]) - offset,
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                _volume_number(row[5]),
            ]
            for row in broker_rows
        ]
        partial = bool(timed_out and len(out_rows) < plan.limit)
        self._seed_live(plan.symbol, plan.tf, out_rows, offset)
        return BarsResult(
            request_id=req.request_id,
            symbol=plan.symbol,
            tf=plan.tf,
            bars=out_rows,
            range=None,
            confirmed_empty=False,
            partial=partial,
        )

    # -- range bars ----------------------------------------------------------

    def _build_range(self, job: _ExplicitJob) -> BarsResult:
        req = job.req
        plan = job.plan
        symbol = plan.symbol
        tf = plan.tf
        period = plan.period
        limit = plan.limit
        from_server = int(plan.from_server)
        to_server = int(plan.to_server)
        aligned_from = int(plan.aligned_from)
        bucket_end = int(plan.bucket_end_exclusive)

        try:
            months = _month_span(aligned_from, to_server)
        except (ValueError, OverflowError):
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
        if months > MAX_RANGE_MONTHS:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_RANGE_EXCEEDS_LIMIT)

        offset = self._refresh_offset()
        now_broker = int(self._clock()) + offset if offset is not None else None
        if now_broker is not None and aligned_from > now_broker:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)

        deadline = self._clock() + self._initial_deadline_sec
        cursor = bucket_end - 1
        local: dict[int, list] = {}
        pages = 0
        covered = False
        saw_bars = False

        while True:
            self._check_job(job)
            if self._clock() >= deadline or pages >= MAX_FETCH_PAGES:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            try:
                bars = self._get_page(job=job, symbol=symbol, cursor=cursor,
                                      deadline=deadline)
            except _DeadlineReached:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            pages += 1
            if not bars:
                if now_broker is not None and cursor > now_broker:
                    # The requested end lies in the future; skip whole future
                    # months until history/current time is reachable.
                    try:
                        cursor = _month_start(cursor) - 1
                    except (ValueError, OverflowError):
                        raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
                    if cursor <= 0:
                        raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
                    continue
                if cursor >= aligned_from:
                    earliest = self._earliest_seen(symbol)
                    if saw_bars or (earliest is not None and aligned_from < earliest):
                        raise HistoryError(HISTORY_UNAVAILABLE, MSG_STARTS_LATER)
                    raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
                covered = True
                break

            saw_bars = True
            page_target = _aggregate_page(bars, period)
            _merge_rows(local, page_target)
            try:
                month_start = _month_start(cursor)
            except (ValueError, OverflowError):
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            first = int(bars[0]["time"])
            lower = min(month_start, first)
            if lower <= aligned_from:
                covered = True
                break
            if lower <= 0:
                raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
            cursor = lower - 1

        if not covered:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_NOT_READY)
        rows: list[list] = []
        for bucket in sorted(local):
            if bucket < aligned_from or bucket > to_server:
                continue
            row = local[bucket]
            rows.append([
                int(bucket),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                _volume_number(row[5]),
            ])
        if len(rows) > MAX_RANGE_LIMIT or len(rows) > limit:
            raise HistoryError(HISTORY_UNAVAILABLE, MSG_RANGE_EXCEEDS_LIMIT)
        return BarsResult(
            request_id=req.request_id,
            symbol=symbol,
            tf=tf,
            bars=rows,
            range=(from_server, to_server),
            confirmed_empty=not rows,
            partial=False,
        )

    # -- live bars -----------------------------------------------------------

    def _seed_live(self, symbol: str, tf: str, utc_rows: list[list],
                   offset: int) -> None:
        period = TF_SECONDS.get(tf)
        if period is None or not utc_rows:
            return
        try:
            now_broker = int(self._clock()) + int(offset)
        except Exception:
            return
        current_bucket = (now_broker // period) * period
        with self._lock:
            store = self._store_locked(symbol)
            seed = None
            last = utc_rows[-1]
            try:
                last_bucket = int(last[0]) + int(offset)
            except Exception:
                last_bucket = None
            if last_bucket == current_bucket:
                seed = ([last_bucket, last[1], last[2], last[3], last[4], last[5]])
            if seed is None:
                cached = store.tf_bars.get(tf, {}).get(current_bucket)
                if cached is not None:
                    seed = list(cached)
            if seed is None:
                # No history covers the current bucket: stay unseeded.  The
                # frontend must never receive an incomplete bar that would
                # overwrite the historical candle at the same timestamp.
                return
            builder = store.live.get(tf)
            if builder is None:
                builder = _LiveBarBuilder(tf, period)
                store.live[tf] = builder
            builder.seed(seed[0], seed[1], seed[2], seed[3], seed[4], seed[5])

    def on_quote(self, symbol: str, bid: float | None, ask: float | None,
                 broker_time_ms: int) -> None:
        if not isinstance(symbol, str) or not symbol:
            return
        try:
            ms = int(broker_time_ms)
        except (TypeError, ValueError):
            return
        if ms <= 0:
            return
        price = bid if bid is not None else ask
        if price is None:
            return
        try:
            price = float(price)
        except (TypeError, ValueError):
            return
        if not math.isfinite(price):
            return
        broker_sec = ms // 1000
        with self._lock:
            if self._closed or symbol != self._symbol:
                return
            offset = self._offset_sec
            if offset is None:
                return
            store = self._stores.get(symbol)
            if store is None:
                return
            for tf, period in TF_SECONDS.items():
                builder = store.live.get(tf)
                if builder is None or not builder.seeded:
                    continue
                if builder.last_ms is not None:
                    if ms < builder.last_ms:
                        continue
                    if ms == builder.last_ms and price == builder.last_price:
                        continue
                bucket = (broker_sec // period) * period
                if bucket < builder.bucket:
                    continue
                if bucket > builder.bucket:
                    cached = store.tf_bars.get(tf, {}).get(bucket)
                    if cached is not None:
                        builder.new_from_bar(bucket, cached, price)
                    else:
                        builder.new_from_price(bucket, price)
                else:
                    builder.update(price)
                builder.last_ms = ms
                builder.last_price = price

    def live_bars(self) -> dict[str, LiveBar]:
        with self._lock:
            symbol = self._symbol
            if symbol is None:
                return {}
            offset = self._offset_sec
            if offset is None:
                return {}
            store = self._stores.get(symbol)
            if store is None:
                return {}
            result: dict[str, LiveBar] = {}
            for tf, builder in store.live.items():
                if not builder.seeded:
                    continue
                result[tf] = LiveBar(
                    tf=tf,
                    row=builder.row_utc(offset),
                    version=builder.version,
                )
            return result

    # -- introspection helpers (used by tests / gateway diagnostics) ---------

    def cached_bar_count(self, symbol: str, tf: str) -> int:
        with self._lock:
            store = self._stores.get(symbol)
            if store is None:
                return 0
            return len(store.tf_bars.get(tf, {}))

    def warm_span(self, symbol: str) -> tuple[int, int] | None:
        with self._lock:
            store = self._stores.get(symbol)
            if store is None or store.warm_to is None or store.warm_start is None:
                return None
            return int(store.warm_to), int(store.warm_start)

    def current_symbol(self) -> str | None:
        with self._lock:
            return self._symbol
