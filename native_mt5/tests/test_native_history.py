"""Offline tests for native_history (no broker, no sockets, no .env)."""
import calendar
import struct
import threading
import unittest
from unittest import mock

import native_history as nh
from native_history import (
    BarsRequest,
    HistoryError,
    HistoryService,
    TF_SECONDS,
    TFS,
    aggregate_m1,
    broker_to_utc,
)


class FakeClock:
    def __init__(self, value):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


class RequestTimeout(Exception):
    pass


class FakeSession:
    """Only the NativeSession surface history needs; records every request."""

    def __init__(self, pages, *, offset_minutes=180, selected_symbol="XAUUSD",
                 symbols=None, clock=None, tick_after=0.0, block_event=None,
                 entered_event=None, timeout_months=None):
        self.pages = pages
        self.offset_minutes = offset_minutes
        self.symbols = list(symbols or [selected_symbol])
        self.state = {
            "selected_symbol": selected_symbol,
            "symbols": list(self.symbols),
            "server_timezone_minutes": offset_minutes,
        }
        self.clock = clock
        self.tick_after = tick_after
        self.block_event = block_event
        self.entered_event = entered_event
        self.timeout_months = set(timeout_months or [])
        self.calls = []
        self._lock = threading.Lock()

    def snapshot(self):
        return {
            "selected_symbol": self.state.get("selected_symbol"),
            "symbols": list(self.symbols),
            "server_timezone_minutes": self.offset_minutes,
        }

    def find_symbol(self, name):
        for row in self.symbols:
            if isinstance(row, dict) and row.get("name") == name:
                return row
            if isinstance(row, str) and row == name:
                return {"name": row}
        return None

    def request(self, command, payload, timeout=30.0):
        if command != 102:
            raise AssertionError("history must only request command 102")
        raw_symbol = payload[1:65].decode("utf-16-le").split("\x00", 1)[0]
        token = struct.unpack_from("<H", payload, 67)[0]
        year = 1970 + (token >> 9)
        month = (token >> 5) & 0x0F
        day = token & 0x1F
        with self._lock:
            self.calls.append((raw_symbol, year, month, day, timeout))
        if self.entered_event is not None:
            self.entered_event.set()
        if self.block_event is not None:
            if not self.block_event.wait(5.0):
                raise RequestTimeout()
        if self.clock is not None and self.tick_after:
            self.clock.advance(self.tick_after)
        if (year, month) in self.timeout_months:
            raise RequestTimeout()
        value = self.pages.get((raw_symbol, year, month))
        if value is None:
            value = self.pages.get((year, month), [])
        if callable(value):
            value = value(year, month, day, raw_symbol)
        if isinstance(value, BaseException):
            raise value
        return [{"symbol": raw_symbol, "bars": list(value)}]


def broker(y, m, d, h=0, mi=0, s=0):
    return int(calendar.timegm((y, m, d, h, mi, s)))


def make_bars(start, count, step=60, base=100.0, volume=10):
    rows = []
    for index in range(count):
        opened = base + index * 0.01
        rows.append({
            "time": start + index * step,
            "open": opened,
            "high": opened + 0.5,
            "low": opened - 0.5,
            "close": opened + 0.2,
            "tick_volume": volume + index,
        })
    return rows


def expected_buckets(m1, period, *, offset=0, utc=True):
    buckets = {}
    for bar in sorted(m1, key=lambda row: row["time"]):
        stamp = int(bar["time"])
        bucket = (stamp // period) * period
        row = buckets.get(bucket)
        if row is None:
            buckets[bucket] = [
                float(bar["open"]),
                float(bar["high"]), float(bar["low"]), float(bar["close"]),
                int(bar["tick_volume"]),
            ]
        else:
            row[1] = max(row[1], float(bar["high"]))
            row[2] = min(row[2], float(bar["low"]))
            row[3] = float(bar["close"])
            row[4] += int(bar["tick_volume"])
    result = []
    for bucket in sorted(buckets):
        row = buckets[bucket]
        stamp = bucket - offset if utc else bucket
        result.append([int(stamp), row[0], row[1], row[2], row[3], row[4]])
    return result


def month_daily_pages(start_year, start_month, end_year, end_month, days=28):
    pages = {}
    y, m = start_year, start_month
    while (y, m) <= (end_year, end_month):
        rows = []
        for d in range(1, days + 1):
            stamp = broker(y, m, d)
            rows.append({
                "time": stamp,
                "open": 100.0 + d,
                "high": 100.0 + d + 0.5,
                "low": 100.0 + d - 0.5,
                "close": 100.0 + d + 0.2,
                "tick_volume": 100 + d,
            })
        pages[(y, m)] = rows
        m += 1
        if m > 12:
            m = 1
            y += 1
    return pages


class HistoryTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(
            nh, "decode_bar_history",
            side_effect=lambda body, max_bars=1_000_000: body,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def service(self, session, clock=None, deadline=8.0, max_live_bars=3000):
        svc = HistoryService(
            session,
            clock=clock or (lambda: 0.0),
            initial_deadline_sec=deadline,
            max_live_bars=max_live_bars,
        )
        self.addCleanup(svc.close)
        return svc


class AggregateTests(unittest.TestCase):
    def test_seven_timeframes_use_broker_wall_clock_buckets(self):
        offset = 10800  # +180 minutes
        start = broker(2024, 1, 31, 23, 55)
        m1 = make_bars(start, 31, base=100.0)
        for tf, period in TF_SECONDS.items():
            rows = aggregate_m1(m1, tf, server_offset_sec=offset, utc=True)
            self.assertEqual(
                rows,
                expected_buckets(m1, period, offset=offset, utc=True),
                tf,
            )
            self.assertEqual([row[0] for row in rows],
                             sorted(row[0] for row in rows))
        # Explicit broker-day / 4-hour boundaries crossing the month edge.
        day = aggregate_m1(m1, "1d", server_offset_sec=offset)
        self.assertEqual([row[0] for row in day], [
            broker(2024, 1, 31) - offset,
            broker(2024, 2, 1) - offset,
        ])
        h4 = aggregate_m1(m1, "4h", server_offset_sec=offset)
        self.assertEqual([row[0] for row in h4], [
            broker(2024, 1, 31, 20) - offset,
            broker(2024, 2, 1, 0) - offset,
        ])
        h1 = aggregate_m1(m1, "1h", server_offset_sec=offset)
        self.assertEqual([row[0] for row in h1], [
            broker(2024, 1, 31, 23) - offset,
            broker(2024, 2, 1, 0) - offset,
        ])
        # Broker wall bucketing is not UTC bucketing.
        self.assertNotEqual(h4[0][0], broker(2024, 1, 31, 20))
        self.assertEqual(h4[0][0], broker(2024, 2, 1, 0) - offset - 4 * 3600)

    def test_current_offset_applies_uniformly_to_old_and_new_history(self):
        offset = 10800
        winter = [{
            "time": broker(2024, 1, 15), "open": 1, "high": 2, "low": 0.5,
            "close": 1.5, "tick_volume": 3,
        }]
        summer = [{
            "time": broker(2024, 7, 15), "open": 1, "high": 2, "low": 0.5,
            "close": 1.5, "tick_volume": 3,
        }]
        for fixture, date in ((winter, (2024, 1, 15)), (summer, (2024, 7, 15))):
            row = aggregate_m1(fixture, "1d", server_offset_sec=offset)[0]
            self.assertEqual(row[0], broker(*date) - offset)
            self.assertEqual(row[0], broker_to_utc(broker(*date), offset))

    def test_duplicate_timestamps_keep_later_value_and_unordered_input(self):
        start = broker(2024, 3, 4, 12, 0)
        first = {
            "time": start, "open": 1.0, "high": 2.0, "low": 0.5,
            "close": 1.5, "tick_volume": 10,
        }
        later = {
            "time": start, "open": 10.0, "high": 12.0, "low": 9.0,
            "close": 11.0, "tick_volume": 7,
        }
        other = {
            "time": start + 60, "open": 100.0, "high": 101.0, "low": 99.0,
            "close": 100.5, "tick_volume": 5,
        }
        rows = aggregate_m1([other, first, later], "1m")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1:], [10.0, 12.0, 9.0, 11.0, 7])
        self.assertEqual(rows[1][0], start + 60)
        five = aggregate_m1([other, first, later], "5m")
        self.assertEqual(len(five), 1)
        self.assertEqual(five[0][1:], [10.0, 101.0, 9.0, 100.5, 12])
        self.assertEqual(five[0][0], start - start % 300)

    def test_gaps_and_weekend_are_not_fabricated(self):
        friday = broker(2024, 3, 1, 23, 58)
        monday = broker(2024, 3, 4, 0, 1)
        bars = [
            {"time": friday, "open": 1, "high": 2, "low": 0.5,
             "close": 1.5, "tick_volume": 1},
            {"time": friday + 60, "open": 1.5, "high": 2.5, "low": 1,
             "close": 2, "tick_volume": 2},
            {"time": monday, "open": 2, "high": 3, "low": 1.5,
             "close": 2.5, "tick_volume": 3},
        ]
        daily = aggregate_m1(bars, "1d")
        self.assertEqual([row[0] for row in daily], [
            broker(2024, 3, 1), broker(2024, 3, 4),
        ])
        self.assertEqual(len(aggregate_m1(bars, "1m")), 3)
        h4 = aggregate_m1(bars, "4h")
        self.assertEqual([row[0] for row in h4], [
            broker(2024, 3, 1, 20), broker(2024, 3, 4, 0),
        ])

    def test_aggregate_rejects_unknown_timeframe(self):
        with self.assertRaises(ValueError):
            aggregate_m1([], "2m")


class InitialBarsTests(HistoryTestCase):
    def test_initial_500_daily_bars_paginates_once_per_month_and_caches(self):
        offset = 0
        pages = month_daily_pages(2022, 4, 2024, 3)
        clock = FakeClock(broker(2024, 3, 28, 12))
        session = FakeSession(pages, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")

        future = svc.submit_bars(BarsRequest("req-1", "XAUUSD", "1d", 500))
        result = future.result(timeout=5)
        self.assertEqual(result.request_id, "req-1")
        self.assertEqual(result.tf, "1d")
        self.assertEqual(len(result.bars), 500)
        self.assertIsNone(result.range)
        self.assertFalse(result.confirmed_empty)
        self.assertFalse(result.partial)
        self.assertEqual(len(session.calls), 18)
        months = [(call[1], call[2]) for call in session.calls]
        self.assertEqual(len(months), len(set(months)))
        self.assertEqual(months[0], (2024, 3))
        self.assertEqual(months[-1], (2022, 10))

        fetched = []
        year, month = 2024, 3
        for _ in range(18):
            fetched.extend(pages[(year, month)])
            month -= 1
            if month == 0:
                month = 12
                year -= 1
        expected = expected_buckets(fetched, 86400, offset=offset)[-500:]
        self.assertEqual(result.bars, expected)
        self.assertEqual([row[0] for row in result.bars],
                         sorted(row[0] for row in result.bars))

        # Same request again: everything needed is in the derived cache.
        second = svc.submit_bars(BarsRequest("req-2", "XAUUSD", "1d", 500))
        result2 = second.result(timeout=5)
        self.assertEqual(result2.bars, expected)
        self.assertEqual(len(session.calls), 18)
        self.assertEqual(svc.cached_bar_count("XAUUSD", "1d"), 504)

        # Another timeframe reuses the same fetched months / derived cache.
        third = svc.submit_bars(BarsRequest("req-3", "XAUUSD", "1m", 500))
        result3 = third.result(timeout=5)
        self.assertEqual(len(result3.bars), 500)
        self.assertEqual(len(session.calls), 18)
        expected_m1 = sorted(fetched, key=lambda row: row["time"])[-500:]
        self.assertEqual(result3.bars, [
            [int(row["time"]), float(row["open"]), float(row["high"]),
             float(row["low"]), float(row["close"]), int(row["tick_volume"])]
            for row in expected_m1
        ])

    def test_initial_fewer_bars_than_limit_never_pads(self):
        offset = 10800
        clock = FakeClock(broker(2024, 3, 15, 12) - offset)
        start = broker(2024, 3, 15, 10, 0)
        bars = make_bars(start, 5)
        session = FakeSession({(2024, 3): bars}, offset_minutes=180, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(
            BarsRequest("few", "XAUUSD", "1m", 500)).result(timeout=5)
        self.assertEqual(len(result.bars), 5)
        self.assertFalse(result.partial)
        self.assertEqual(
            result.bars,
            expected_buckets(bars, 60, offset=offset)[-500:],
        )
        self.assertEqual(len(session.calls), 2)  # current month + empty older

    def test_initial_no_history_is_history_unavailable(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession({}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest("empty", "XAUUSD", "1m", 10))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)
        self.assertEqual(caught.exception.message, nh.MSG_NOT_READY)

    def test_initial_cache_bound_is_respected(self):
        clock = FakeClock(broker(2024, 3, 15, 14))
        start = broker(2024, 3, 15, 10, 0)
        bars = make_bars(start, 200)
        session = FakeSession({(2024, 3): bars}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock, max_live_bars=120)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(
            BarsRequest("bounded", "XAUUSD", "1m", 500)).result(timeout=5)
        self.assertEqual(len(result.bars), 120)
        self.assertFalse(result.partial)
        self.assertEqual(result.bars, expected_buckets(bars, 60)[-120:])

    def test_initial_deadline_returns_partial_available_bars(self):
        pages = month_daily_pages(2022, 4, 2024, 3)
        clock = FakeClock(broker(2024, 3, 28, 12))
        session = FakeSession(pages, offset_minutes=0, clock=clock, tick_after=3.0)
        svc = self.service(session, clock=clock, deadline=5.0)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(
            BarsRequest("deadline", "XAUUSD", "1d", 500)).result(timeout=5)
        self.assertTrue(result.partial)
        self.assertLess(len(result.bars), 500)
        self.assertGreater(len(result.bars), 0)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([row[0] for row in result.bars],
                         sorted(row[0] for row in result.bars))

    def test_initial_timeout_before_any_bar_raises_unavailable(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession(
            {}, offset_minutes=0, clock=clock,
            timeout_months={(2024, 3), (2024, 2), (2024, 1)},
        )
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest("timeout", "XAUUSD", "1m", 10))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)
        self.assertEqual(caught.exception.message, nh.MSG_NOT_READY)

    def test_initial_requires_known_server_offset(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession({}, offset_minutes=None, clock=clock)
        session.state.pop("server_timezone_minutes", None)
        session.snapshot = lambda: {"selected_symbol": "XAUUSD"}
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest("offset", "XAUUSD", "1m", 10))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)

    def test_initial_symbol_mismatch_and_bad_fields_are_rejected_sync(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession({}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("EURUSD")
        cases = [
            BarsRequest("r", "XAUUSD", "1m", 5),
            BarsRequest("r", "EURUSD", "2m", 5),
            BarsRequest("r", "EURUSD", "1m", 0),
            BarsRequest("r", "EURUSD", "1m", 501),
            BarsRequest("r", "EURUSD", "1m", 1.5),
            BarsRequest("", "EURUSD", "1m", 5),
        ]
        for request in cases:
            with self.assertRaises(HistoryError) as caught:
                svc.submit_bars(request)
            self.assertEqual(caught.exception.code, nh.BARS_REQUEST)

    def test_initial_all_seven_timeframes_and_live_seeding(self):
        offset = 10800
        broker_now = broker(2024, 3, 15, 23, 59, 30)
        clock = FakeClock(broker_now - offset)
        m1 = make_bars(broker(2024, 3, 15), 1440)
        session = FakeSession({(2024, 3): m1}, offset_minutes=180, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        for tf in TFS:
            result = svc.submit_bars(
                BarsRequest("r-" + tf, "XAUUSD", tf, 500)).result(timeout=5)
            expected = expected_buckets(
                m1, TF_SECONDS[tf], offset=offset)[-500:]
            self.assertEqual(result.bars, expected, tf)
            self.assertEqual(result.range, None)
            self.assertEqual(
                [row[0] for row in result.bars],
                sorted(row[0] for row in result.bars),
            )
        live = svc.live_bars()
        self.assertEqual(set(live), set(TFS))
        for tf in TFS:
            expected = expected_buckets(
                m1, TF_SECONDS[tf], offset=offset)[-1]
            self.assertEqual(live[tf].row, expected, tf)
            self.assertGreaterEqual(live[tf].version, 1)


class RangeBarsTests(HistoryTestCase):
    def _dense_march(self):
        return make_bars(broker(2024, 3, 4), 2 * 1440)

    def test_range_outputs_broker_seconds_and_raw_range(self):
        offset = 10800
        bars = self._dense_march()
        clock = FakeClock(broker(2024, 3, 6, 12) - offset)
        session = FakeSession({(2024, 3): bars}, offset_minutes=180, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        from_server = broker(2024, 3, 4, 1, 30)
        to_server = broker(2024, 3, 5, 5, 0)
        result = svc.submit_bars(BarsRequest(
            "range", "XAUUSD", "1h", 2000, from_server, to_server,
        )).result(timeout=5)
        aligned_from = broker(2024, 3, 4, 1, 0)
        self.assertEqual(result.range, (from_server, to_server))
        self.assertFalse(result.confirmed_empty)
        self.assertFalse(result.partial)
        expected = [
            row for row in expected_buckets(bars, 3600, utc=False)
            if aligned_from <= row[0] <= to_server
        ]
        self.assertEqual(result.bars, expected)
        self.assertEqual(result.bars[0][0], aligned_from)
        self.assertEqual(result.bars[0][0], from_server - from_server % 3600)
        # Range rows stay in broker seconds (not UTC).
        self.assertNotEqual(result.bars[0][0], aligned_from - offset)
        self.assertEqual(svc.live_bars(), {})

    def test_range_known_empty_weekend_confirms_empty(self):
        friday = make_bars(broker(2024, 3, 1), 1440)
        monday = make_bars(broker(2024, 3, 4), 1440)
        bars = friday + monday
        clock = FakeClock(broker(2024, 3, 5, 12))
        session = FakeSession({(2024, 3): bars}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(BarsRequest(
            "weekend", "XAUUSD", "1h", 2000,
            broker(2024, 3, 2), broker(2024, 3, 3, 23, 59),
        )).result(timeout=5)
        self.assertEqual(result.bars, [])
        self.assertTrue(result.confirmed_empty)
        self.assertEqual(result.range, (
            broker(2024, 3, 2), broker(2024, 3, 3, 23, 59)))
        self.assertEqual(len(session.calls), 1)

    def test_range_count_over_limit_is_an_error_not_truncation(self):
        bars = self._dense_march()
        clock = FakeClock(broker(2024, 3, 6, 12))
        session = FakeSession({(2024, 3): bars}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest(
            "over", "XAUUSD", "1h", 5,
            broker(2024, 3, 4), broker(2024, 3, 4, 9),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)
        self.assertEqual(caught.exception.message, nh.MSG_RANGE_EXCEEDS_LIMIT)

    def test_range_before_history_and_unknown_history_texts(self):
        bars = self._dense_march()
        clock = FakeClock(broker(2024, 3, 6, 12))
        session = FakeSession({(2024, 3): bars}, offset_minutes=0, clock=clock)

        # Unknown history boundary: conservative "not ready".
        fresh = self.service(session, clock=clock)
        fresh.set_symbol("XAUUSD")
        future = fresh.submit_bars(BarsRequest(
            "unknown", "XAUUSD", "1h", 2000,
            broker(2024, 1, 2), broker(2024, 1, 3),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.message, nh.MSG_NOT_READY)

        # Once some history is known, an older range is "starts later".
        known = self.service(session, clock=clock)
        known.set_symbol("XAUUSD")
        known.submit_bars(BarsRequest("seed", "XAUUSD", "1m", 5)).result(timeout=5)
        future = known.submit_bars(BarsRequest(
            "older", "XAUUSD", "1h", 2000,
            broker(2024, 1, 2), broker(2024, 1, 3),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)
        self.assertEqual(caught.exception.message, nh.MSG_STARTS_LATER)

    def test_range_month_cap_and_future_range(self):
        clock = FakeClock(broker(2024, 6, 1, 12))
        session = FakeSession({}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest(
            "months", "XAUUSD", "1d", 2000,
            broker(2020, 1, 1), broker(2023, 6, 1),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.message, nh.MSG_RANGE_EXCEEDS_LIMIT)
        self.assertEqual(session.calls, [])

        future = svc.submit_bars(BarsRequest(
            "future", "XAUUSD", "1d", 2000,
            broker(2024, 7, 1), broker(2024, 7, 2),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.message, nh.MSG_NOT_READY)

    def test_range_deadline_is_not_ready(self):
        pages = month_daily_pages(2024, 1, 2024, 3)
        clock = FakeClock(broker(2024, 4, 1, 12))
        session = FakeSession(pages, offset_minutes=0, clock=clock, tick_after=3.0)
        svc = self.service(session, clock=clock, deadline=5.0)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest(
            "deadline-range", "XAUUSD", "1d", 2000,
            broker(2024, 1, 1), broker(2024, 3, 28),
        ))
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)
        self.assertEqual(caught.exception.message, nh.MSG_NOT_READY)
        self.assertEqual(len(session.calls), 2)

    def test_range_validation_errors(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession(
            {}, offset_minutes=0, clock=clock,
            symbols=["XAUUSD", "EURUSD"],
        )
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        range_bad = [
            BarsRequest("r", "XAUUSD", "1m", 2000, 1000, None),
            BarsRequest("r", "XAUUSD", "1m", 2000, 0, 60),
            BarsRequest("r", "XAUUSD", "1m", 2000, 120, 60),
            BarsRequest("r", "XAUUSD", "1m", 2000, 60.5, 120),
            BarsRequest("r", "XAUUSD", "1m", 2000, 1000, 1000 + 2000 * 60),
            BarsRequest("r", "XAUUSD", "1m", 2000, 1000, 32535216000),
        ]
        for request in range_bad:
            with self.assertRaises(HistoryError) as caught:
                svc.submit_bars(request)
            self.assertEqual(caught.exception.code, nh.BARS_RANGE)
        request_bad = [
            BarsRequest("r", "XAUUSD", "1m", 0, 60, 120),
            BarsRequest("r", "XAUUSD", "1m", 2001, 60, 120),
            BarsRequest("r", "XAUUSD", "3m", 10, 60, 120),
        ]
        for request in request_bad:
            with self.assertRaises(HistoryError) as caught:
                svc.submit_bars(request)
            self.assertEqual(caught.exception.code, nh.BARS_REQUEST)

    def test_range_other_known_symbol_is_allowed(self):
        bars = self._dense_march()
        clock = FakeClock(broker(2024, 3, 6, 12))
        session = FakeSession(
            {("EURUSD", 2024, 3): bars}, offset_minutes=0, clock=clock,
            symbols=["XAUUSD", "EURUSD"],
        )
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(BarsRequest(
            "other", "EURUSD", "1h", 2000,
            broker(2024, 3, 4), broker(2024, 3, 4, 5),
        )).result(timeout=5)
        self.assertEqual(result.symbol, "EURUSD")
        self.assertEqual(len(result.bars), 6)
        self.assertEqual(session.calls[0][0], "EURUSD")


class LiveBarTests(HistoryTestCase):
    def _live_setup(self):
        offset = 10800
        broker_now = broker(2024, 3, 15, 12, 0, 0)
        clock = FakeClock(broker_now - offset)
        start = broker_now - 5 * 60
        m1 = make_bars(start, 6)  # 11:55..12:00 broker
        session = FakeSession({(2024, 3): m1}, offset_minutes=180, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        result = svc.submit_bars(
            BarsRequest("live", "XAUUSD", "1m", 5)).result(timeout=5)
        return svc, session, clock, offset, broker_now, result

    def test_seed_then_same_bucket_update_bid_fallback_and_new_bucket(self):
        svc, _session, _clock, offset, broker_now, result = self._live_setup()
        live = svc.live_bars()
        self.assertEqual(set(live), {"1m"})
        self.assertEqual(live["1m"].row, result.bars[-1])
        self.assertEqual(live["1m"].row[0], broker_now - offset)
        seed_volume = live["1m"].row[5]
        version = live["1m"].version

        # bid preferred; same bucket updates high/low/close and volume.
        svc.on_quote("XAUUSD", 101.0, 102.0, broker_now * 1000 + 10_000)
        row = svc.live_bars()["1m"].row
        self.assertEqual(row[4], 101.0)
        self.assertEqual(row[5], seed_volume + 1)
        self.assertGreater(svc.live_bars()["1m"].version, version)
        self.assertEqual(row[0], broker_now - offset)

        # Missing bid falls back to ask.
        version = svc.live_bars()["1m"].version
        svc.on_quote("XAUUSD", None, 103.5, broker_now * 1000 + 20_000)
        row = svc.live_bars()["1m"].row
        self.assertEqual(row[4], 103.5)
        self.assertEqual(row[5], seed_volume + 2)
        self.assertGreater(svc.live_bars()["1m"].version, version)

        # Duplicate quote (same millisecond and price) does not advance.
        version = svc.live_bars()["1m"].version
        row_before = list(svc.live_bars()["1m"].row)
        svc.on_quote("XAUUSD", None, 103.5, broker_now * 1000 + 20_000)
        self.assertEqual(svc.live_bars()["1m"].row, row_before)
        self.assertEqual(svc.live_bars()["1m"].version, version)

        # A newer bucket starts a fresh bar and converts to UTC.
        next_ms = (broker_now + 60) * 1000 + 5_000
        svc.on_quote("XAUUSD", 104.0, 104.5, next_ms)
        row = svc.live_bars()["1m"].row
        self.assertEqual(row, [broker_now + 60 - offset, 104.0, 104.0, 104.0, 104.0, 1])

        # Stale buckets and other symbols are ignored.
        before = svc.live_bars()["1m"]
        svc.on_quote("XAUUSD", 90.0, 91.0, broker_now * 1000 + 30_000)
        svc.on_quote("EURUSD", 90.0, 91.0, next_ms + 60_000)
        after = svc.live_bars()["1m"]
        self.assertEqual(after.row, before.row)
        self.assertEqual(after.version, before.version)

    def test_unseeded_and_previous_bucket_history_do_not_publish(self):
        offset = 10800
        clock = FakeClock(broker(2024, 3, 15, 12) - offset)
        # Last M1 is 11:55, but "now" is 12:00, so the current bucket has no
        # history and must stay unseeded.
        m1 = make_bars(broker(2024, 3, 15, 11, 55), 1)
        session = FakeSession({(2024, 3): m1}, offset_minutes=180, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        svc.on_quote("XAUUSD", 100.0, 101.0, broker(2024, 3, 15, 12) * 1000)
        self.assertEqual(svc.live_bars(), {})
        result = svc.submit_bars(
            BarsRequest("prev", "XAUUSD", "1m", 3)).result(timeout=5)
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(svc.live_bars(), {})
        svc.on_quote("XAUUSD", 100.0, 101.0, broker(2024, 3, 15, 12) * 1000 + 1000)
        self.assertEqual(svc.live_bars(), {})

    def test_switching_symbol_drops_old_live_bars(self):
        svc, session, _clock, _offset, _broker_now, _result = self._live_setup()
        self.assertIn("1m", svc.live_bars())
        session.symbols.append({"name": "EURUSD"})
        svc.set_symbol("EURUSD")
        self.assertEqual(svc.live_bars(), {})
        # Quotes for the previous symbol are discarded.
        svc.on_quote("XAUUSD", 200.0, 201.0, broker(2024, 3, 15, 12) * 1000 + 1000)
        self.assertEqual(svc.live_bars(), {})
        # The new symbol can be seeded independently.
        result = svc.submit_bars(
            BarsRequest("eur", "EURUSD", "1m", 5)).result(timeout=5)
        self.assertEqual(result.symbol, "EURUSD")
        self.assertEqual(set(svc.live_bars()), {"1m"})
        svc.on_quote("EURUSD", 200.0, 201.0, broker(2024, 3, 15, 12) * 1000 + 2000)
        self.assertEqual(svc.live_bars()["1m"].row[4], 200.0)

    def test_live_bars_results_are_copies(self):
        svc, _session, _clock, _offset, _broker_now, _result = self._live_setup()
        first = svc.live_bars()["1m"]
        first.row[4] = -1.0
        self.assertNotEqual(svc.live_bars()["1m"].row[4], -1.0)


class ConcurrencyTests(HistoryTestCase):
    def _blocked_session(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        gate = threading.Event()
        entered = threading.Event()
        bars = make_bars(broker(2024, 3, 15, 10), 30)
        pages = {(2024, 3): bars, ("EURUSD", 2024, 3): bars}
        session = FakeSession(
            pages, offset_minutes=0, clock=clock, block_event=gate,
            entered_event=entered, symbols=["XAUUSD", "EURUSD"],
        )
        return session, clock, gate, entered

    def test_second_explicit_request_gets_bars_busy(self):
        session, clock, gate, entered = self._blocked_session()
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        first = svc.submit_bars(BarsRequest("a", "XAUUSD", "1m", 10))
        self.assertTrue(entered.wait(3.0))
        with self.assertRaises(HistoryError) as caught:
            svc.submit_bars(BarsRequest("b", "XAUUSD", "1m", 10))
        self.assertEqual(caught.exception.code, nh.BARS_BUSY)
        gate.set()
        result = first.result(timeout=5)
        self.assertEqual(len(result.bars), 10)
        # Once the job resolved, a new one is accepted.
        again = svc.submit_bars(BarsRequest("c", "XAUUSD", "1m", 5))
        self.assertEqual(len(again.result(timeout=5).bars), 5)

    def test_symbol_change_cancels_old_request_and_accepts_new(self):
        session, clock, gate, entered = self._blocked_session()
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        old = svc.submit_bars(BarsRequest("old", "XAUUSD", "1m", 10))
        self.assertTrue(entered.wait(3.0))
        svc.set_symbol("EURUSD")
        new = svc.submit_bars(BarsRequest("new", "EURUSD", "1m", 5))
        gate.set()
        with self.assertRaises(HistoryError) as caught:
            old.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.SYMBOL_CHANGED)
        result = new.result(timeout=5)
        self.assertEqual(result.symbol, "EURUSD")
        self.assertEqual(len(result.bars), 5)

    def test_prefetch_does_not_cause_bars_busy(self):
        session, clock, gate, entered = self._blocked_session()
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        svc.prefetch("XAUUSD")
        self.assertTrue(entered.wait(3.0))
        explicit = svc.submit_bars(BarsRequest("explicit", "XAUUSD", "1m", 5))
        gate.set()
        self.assertEqual(len(explicit.result(timeout=5).bars), 5)

    def test_done_callback_can_submit_the_next_request(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        bars = make_bars(broker(2024, 3, 15, 10), 30)
        session = FakeSession({(2024, 3): bars}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        followups = []
        first = svc.submit_bars(BarsRequest("first", "XAUUSD", "1m", 10))
        first.add_done_callback(
            lambda _f: followups.append(
                svc.submit_bars(BarsRequest("second", "XAUUSD", "1m", 5))))
        self.assertEqual(len(first.result(timeout=5).bars), 10)
        for _ in range(100):
            if followups:
                break
            threading.Event().wait(0.01)
        self.assertEqual(len(followups), 1)
        self.assertEqual(len(followups[0].result(timeout=5).bars), 5)

    def test_cancel_current_bars_uses_requested_error_code(self):
        session, clock, gate, entered = self._blocked_session()
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        future = svc.submit_bars(BarsRequest("cancel", "XAUUSD", "1m", 10))
        self.assertTrue(entered.wait(3.0))
        svc.cancel_bars_for_symbol_change()
        gate.set()
        with self.assertRaises(HistoryError) as caught:
            future.result(timeout=5)
        self.assertEqual(caught.exception.code, nh.SYMBOL_CHANGED)

    def test_closed_service_rejects_new_requests(self):
        clock = FakeClock(broker(2024, 3, 15, 12))
        session = FakeSession({}, offset_minutes=0, clock=clock)
        svc = self.service(session, clock=clock)
        svc.set_symbol("XAUUSD")
        svc.close()
        svc.close()
        with self.assertRaises(HistoryError) as caught:
            svc.submit_bars(BarsRequest("closed", "XAUUSD", "1m", 5))
        self.assertEqual(caught.exception.code, nh.HISTORY_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
