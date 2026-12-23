"""Offline tests for the native session actor / shared session manager.

Run from ``bridge/native_mt5``::

    python -m unittest discover -s tests -q

Every test uses a fake MT5 transport; nothing connects to a broker, no port is
bound and no credential is read from ``.env``.
"""
from __future__ import annotations

import json
import queue
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mt5native  # noqa: E402
import native_session  # noqa: E402
from mt5native import Message  # noqa: E402
from native_session import (  # noqa: E402
    NativeSession,
    NativeSessionManager,
    RequestTimeout,
    ServerConfig,
    SessionClosed,
)

FAKE_LOGIN = "424242"
FAKE_LOGIN_INT = 424242
FAKE_PASSWORD = "fake-PASSWORD-123"
FAKE_SERVER = "FakeServer-Test"
QUOTE_FIXTURE = bytes.fromhex("9bfe25fd1f40fc54d98f8e783f44e2fdfc8807")


# ------------------------------------------------------------------ fixtures

def fake_symbols():
    def symbol(sid, name, digits):
        return {
            "id": sid,
            "name": name,
            "digits": digits,
            "point": 0.01 if digits == 2 else 0.00001,
            "contract_size": 100.0,
            "tick_size": 0.01 if digits == 2 else 0.00001,
            "tick_value": 1.0,
            "base_currency": "USD",
            "profit_currency": "USD",
            "margin_currency": "USD",
            "calculation_mode": 0,
            "execution_mode": 2,
            "trade_mode": 4,
            "filling_flags": 3,
            "order_flags": 0,
            "volume_min": 1_000_000,
            "volume_max": 10_000_000_000,
            "volume_step": 1_000_000,
            "stops_level": 0,
            "freeze_level": 0,
            "expiration_flags": 0,
        }

    return [symbol(1001, "XAUUSD", 2), symbol(1002, "EURUSD", 5)]


def fake_state(login=FAKE_LOGIN_INT):
    return {
        "account": {
            "login": login,
            "balance": 10000.0,
            "credit": 0.0,
            "blocked": 0.0,
            "leverage": 100,
            "trade_flags": 0,
            "account_read_only": False,
        },
        "symbols": fake_symbols(),
        "orders": [],
        "positions": [],
        "server_timezone_minutes": 180,
    }


def config(sid="fake", default_symbol="XAUUSD"):
    return ServerConfig(
        id=sid,
        label="Fake Broker",
        server=FAKE_SERVER,
        host="127.0.0.1",
        port=1,
        profile="does-not-exist.json",
        default_symbol=default_symbol,
        account_mode="real",
        margin_mode="hedging",
        account_currency="USD",
    )


def order_add_payload(ticket, symbol="XAUUSD", kind=2, price=1800.0,
                      volume=1_000_000, magic=0, action=0):
    payload = bytearray(1 + 4 + 152 + 636)
    payload[0] = 31
    struct.pack_into("<i", payload, 1, 1)
    struct.pack_into("<i", payload, 9, action)
    order = 5 + 152
    struct.pack_into("<Q", payload, order + 0, ticket)
    raw = symbol.encode("utf-16-le")
    payload[order + 88:order + 88 + len(raw)] = raw
    struct.pack_into("<i", payload, order + 184, kind)
    struct.pack_into("<d", payload, order + 212, price)
    struct.pack_into("<Q", payload, order + 260, volume)
    struct.pack_into("<q", payload, order + 272, magic)
    return bytes(payload)


def position_add_payload(ticket, symbol="XAUUSD", volume=1_000_000,
                         price_open=1800.0, profit=1.0, magic=0, action=0):
    payload = bytearray(1 + 4 + 152 + 672 + 672 + 192 + 64 + 4 + 4)
    payload[0] = 33
    struct.pack_into("<i", payload, 1, 1)
    struct.pack_into("<i", payload, 9, action)
    position = 5 + 152 + 672
    struct.pack_into("<Q", payload, position + 0, ticket)
    raw = symbol.encode("utf-16-le")
    payload[position + 120:position + 120 + len(raw)] = raw
    struct.pack_into("<i", payload, position + 184, 0)
    struct.pack_into("<d", payload, position + 192, price_open)
    struct.pack_into("<d", payload, position + 200, price_open + 1.0)
    struct.pack_into("<Q", payload, position + 224, volume)
    struct.pack_into("<d", payload, position + 232, profit)
    struct.pack_into("<q", payload, position + 280, magic)
    struct.pack_into("<Q", payload, position + 288, ticket)
    return bytes(payload)


def account_update_payload(login=FAKE_LOGIN_INT, balance=25000.0, credit=0.0,
                           leverage=100, trade_flags=0):
    record = bytearray(2996)
    struct.pack_into("<Q", record, 0, login)
    struct.pack_into("<i", record, 456, trade_flags)
    struct.pack_into("<d", record, 1836, balance)
    struct.pack_into("<d", record, 1844, credit)
    struct.pack_into("<d", record, 1928, 0.0)
    struct.pack_into("<i", record, 2020, leverage)
    payload = bytearray(1 + 4 + 216 + 2996)
    payload[0] = 19
    struct.pack_into("<i", payload, 1, 1)
    payload[5 + 216:5 + 216 + 2996] = record
    return bytes(payload)


def trade_result_payload(request_id, status=10009, deal=100, ticket=200,
                         volume=1_000_000, price=1800.0, comment=""):
    body = bytearray(1217)
    body[0] = 35
    struct.pack_into("<i", body, 1, 1)
    struct.pack_into("<i", body, 5 + 152, request_id)
    result = 5 + 152 + 800
    struct.pack_into("<i", body, result + 0, status)
    struct.pack_into("<Q", body, result + 4, deal)
    struct.pack_into("<Q", body, result + 12, ticket)
    struct.pack_into("<Q", body, result + 20, volume)
    struct.pack_into("<d", body, result + 28, price)
    raw = comment.encode("utf-16-le")
    body[result + 68:result + 68 + len(raw)] = raw[:64]
    return bytes(body)


class RecordingSocket:
    def __init__(self):
        self.sent = []
        self.shutdown_calls = 0
        self.closed = 0

    def sendall(self, data):
        self.sent.append(bytes(data))

    def shutdown(self, how):
        self.shutdown_calls += 1

    def close(self):
        self.closed += 1


class FakeNative(mt5native.MT5Session):
    """A fake socket layer under the real state/record parsers."""

    def __init__(self, password="", login=FAKE_LOGIN_INT, state=None):
        super().__init__(
            "127.0.0.1", 1, login, password, 6182, 5830, FAKE_SERVER, "fake-env"
        )
        self.state = state if state is not None else fake_state(login)
        self._password = password
        self.login_calls = 0
        self.login_error = None
        self.inbound: queue.Queue = queue.Queue()
        self.break_error = None
        self.auto_responses = {}
        self.sent_requests = []
        self.trade_sends = []
        self.subscribes = []
        self.ping_calls = 0
        self.close_calls = 0
        self.close_transport_calls = 0
        self.socket_threads = set()

    # logging helpers
    def _socket_call(self, name):
        self.socket_threads.add(threading.get_ident())
        return threading.get_ident()

    # login / state
    def login(self):
        self.login_calls += 1
        if self.login_error is not None:
            raise self.login_error
        return self

    def apply_update(self, payload):
        return super().apply_update(payload)

    def find_symbol(self, name):
        return super().find_symbol(name)

    # socket-facing methods
    def next_message(self, timeout=None):
        self._socket_call("next_message")
        try:
            item = self.inbound.get(timeout=timeout if timeout is not None else 0.05)
        except queue.Empty:
            if self.break_error is not None:
                raise self.break_error
            return None
        if isinstance(item, BaseException):
            raise item
        return item

    def send_request(self, command, payload):
        self._socket_call("send_request")
        sequence = self._take_sequence()
        self.sent_requests.append((command, bytes(payload), sequence, threading.get_ident()))
        responder = self.auto_responses.get(command)
        if responder is not None:
            for message in responder(payload, sequence):
                self.inbound.put(message)
        return sequence

    def send_trade(self, record):
        self._socket_call("send_trade")
        self.trade_sends.append((bytes(record), threading.get_ident()))
        return struct.unpack_from("<i", record, 0)[0] if len(record) >= 4 else 0

    def subscribe(self, symbol_ids):
        self._socket_call("subscribe")
        self.subscribes.append((list(symbol_ids), threading.get_ident()))
        return len(self.subscribes)

    def ping(self):
        self._socket_call("ping")
        self.ping_calls += 1

    def close(self):
        self._socket_call("close")
        self.close_calls += 1
        self._closed = True

    def close_transport(self):
        self._socket_call("close_transport")
        self.close_transport_calls += 1
        self._closed = True


class FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.now = start
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self.now

    def advance(self, seconds):
        with self._lock:
            self.now += seconds


class Listener:
    def __init__(self):
        self.events = []
        self._lock = threading.Lock()
        self.changed = threading.Event()

    def on_session_created(self, session):
        with self._lock:
            self.events.append(("created", session))
            self.changed.set()

    def on_session_closed(self):
        with self._lock:
            self.events.append(("closed", None))
            self.changed.set()

    def kinds(self):
        with self._lock:
            return [kind for kind, _session in self.events]


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def make_session(config_override=None, fake=None, ping_interval=25.0):
    config_override = config_override or config()
    fake = fake or FakeNative(password=FAKE_PASSWORD)
    session = NativeSession(
        config_override,
        fake,
        instance_id="instance-1",
        epoch="epoch-1",
        ping_interval=ping_interval,
    )
    return session, fake


# --------------------------------------------------------------------- tests

class NativeSessionTests(unittest.TestCase):
    def test_concurrent_requests_subscribe_trade_and_pushes(self):
        session, fake = make_session()
        quotes = []
        quote_threads = []
        lock = threading.Lock()

        def on_quote(symbol, bid, ask, broker_ms):
            quote_threads.append(threading.get_ident())
            with lock:
                quotes.append((symbol, bid, ask, broker_ms))

        session.set_quote_observer(on_quote)
        pushed = {"done": False}

        def respond(payload, sequence):
            if not pushed["done"]:
                pushed["done"] = True
                # Deliver pushes before the reply; the actor must not swallow them.
                return [
                    Message(55, 0, order_add_payload(9001)),
                    Message(51, 0, QUOTE_FIXTURE),
                    Message(102, sequence, b"reply:" + payload + b":" + str(sequence).encode()),
                ]
            return [Message(102, sequence, b"reply:" + payload + b":" + str(sequence).encode())]

        fake.auto_responses[102] = respond
        session.start()

        results = {}

        def do_request(key, payload):
            try:
                results[key] = session.request(102, payload, timeout=5.0)
            except BaseException as error:  # pragma: no cover - failure detail
                results[key] = error

        def do_trade():
            try:
                session.send_trade(b"T" * 800, timeout=5.0)
                results["trade"] = None
            except BaseException as error:  # pragma: no cover - failure detail
                results["trade"] = error

        threads = []
        for key, payload in (("a", b"AAA"), ("b", b"BBB"), ("c", b"CCC")):
            thread = threading.Thread(target=do_request, args=(key, payload))
            threads.append(thread)
        threads.append(threading.Thread(target=lambda: session.subscribe([1002])))
        threads.append(threading.Thread(target=do_trade))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5.0)
            self.assertFalse(thread.is_alive())

        for key, payload in (("a", b"AAA"), ("b", b"BBB"), ("c", b"CCC")):
            self.assertIsInstance(results[key], bytes)
            self.assertTrue(results[key].startswith(b"reply:" + payload + b":"))
        self.assertIsNone(results["trade"])

        self.assertTrue(wait_until(lambda: len(quotes) >= 1))
        self.assertEqual(quotes[0][0], "XAUUSD")
        self.assertTrue(wait_until(lambda: session.snapshot()["orders"]))
        self.assertEqual(session.snapshot()["orders"][0]["ticket"], "9001")
        self.assertTrue(wait_until(lambda: any(1002 in ids for ids, _tid in fake.subscribes)))
        self.assertEqual(len(fake.trade_sends), 1)
        self.assertEqual(fake.trade_sends[0][0], b"T" * 800)

        # All socket access happened on the one actor thread.
        self.assertEqual(len(fake.socket_threads), 1)
        actor_thread = next(iter(fake.socket_threads))
        self.assertNotEqual(actor_thread, threading.get_ident())
        self.assertEqual(quote_threads, [actor_thread])
        self.assertTrue(all(tid == actor_thread for _c, _p, _s, tid in fake.sent_requests))
        self.assertTrue(all(tid == actor_thread for _ids, tid in fake.subscribes))

        session.close()
        self.assertFalse(session.is_alive())
        self.assertEqual(fake.close_calls, 1)
        self.assertEqual(len(fake.socket_threads), 1)

    def test_command_55_state_updates_and_trade_result_observer(self):
        session, fake = make_session()
        results = []
        session.set_trade_result_observer(results.append)
        session.start()
        self.assertTrue(session.is_alive())

        fake.inbound.put(Message(55, 0, order_add_payload(9002, price=1801.5)))
        fake.inbound.put(Message(55, 0, position_add_payload(9100, profit=2.5)))
        fake.inbound.put(Message(55, 0, account_update_payload(balance=25000.0)))
        self.assertTrue(wait_until(lambda: session.snapshot()["orders"]))
        self.assertTrue(wait_until(lambda: session.snapshot()["positions"]))
        self.assertTrue(wait_until(lambda: session.snapshot()["account"]["balance"] == 25000.0))

        snapshot = session.snapshot()
        order = snapshot["orders"][0]
        self.assertEqual(order["ticket"], "9002")
        self.assertEqual(order["type"], "buy_limit")
        self.assertEqual(order["volume"], 0.01)
        self.assertEqual(order["price"], 1801.5)
        position = snapshot["positions"][0]
        self.assertEqual(position["ticket"], "9100")
        self.assertEqual(position["symbol"], "XAUUSD")
        self.assertEqual(position["side"], "buy")
        self.assertEqual(position["volume"], 0.01)
        self.assertEqual(position["profit"], 2.5)
        self.assertEqual(position["magic"], "0")
        self.assertEqual(snapshot["account"]["login"], FAKE_LOGIN)
        self.assertNotIn(FAKE_PASSWORD, json.dumps(snapshot))

        fake.inbound.put(Message(55, 0, trade_result_payload(
            4242, status=10009, deal=100, ticket=200, comment="done"
        )))
        self.assertTrue(wait_until(lambda: len(results) == 1))
        result = results[0][0]
        self.assertEqual(result["request_id"], 4242)
        self.assertEqual(result["status"], 10009)
        self.assertEqual(result["deal"], 100)
        self.assertEqual(result["ticket"], 200)
        self.assertEqual(result["price"], 1800.0)
        self.assertEqual(result["comment"], "done")

        session.close()

    def test_native_disconnect_fails_pending_and_notifies(self):
        session, fake = make_session()
        closed = threading.Event()
        reasons = []
        session.set_close_observer(lambda reason: (reasons.append(reason), closed.set()))
        session.start()
        errors = []

        def do_request():
            try:
                session.request(102, b"hold", timeout=5.0)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=do_request)
        thread.start()
        self.assertTrue(wait_until(lambda: len(fake.sent_requests) >= 1))
        fake.break_error = ConnectionError("fake drop")
        self.assertTrue(closed.wait(3.0))
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SessionClosed)
        self.assertFalse(session.is_alive())
        snapshot = session.snapshot()
        self.assertFalse(snapshot["connected"])
        self.assertTrue(snapshot["error"])
        self.assertNotIn(FAKE_PASSWORD, snapshot["error"])
        self.assertEqual(len(reasons), 1)
        self.assertNotIn(FAKE_PASSWORD, reasons[0])
        self.assertEqual(fake.close_calls, 1)

    def test_timeout_late_response_not_misrouted_and_decoder_errors_survive(self):
        session, fake = make_session()
        session.start()

        errors = []

        def do_slow():
            try:
                session.request(102, b"slow", timeout=0.12)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=do_slow)
        thread.start()
        self.assertTrue(wait_until(lambda: len(fake.sent_requests) >= 1))
        thread.join(3.0)
        self.assertEqual([type(error) for error in errors], [RequestTimeout])
        _command, _payload, slow_sequence, _tid = fake.sent_requests[0]
        # Late response for the timed-out request must be dropped.
        fake.inbound.put(Message(102, slow_sequence, b"late"))
        time.sleep(0.05)

        # A malformed quote push must be recorded, not kill the session.
        fake.inbound.put(Message(51, 0, b"not-a-quote"))
        self.assertTrue(wait_until(lambda: session.health()["observer_errors"] >= 1))

        fresh = []
        thread = threading.Thread(target=lambda: fresh.append(
            session.request(102, b"fresh", timeout=3.0)))
        thread.start()
        self.assertTrue(wait_until(lambda: len(fake.sent_requests) >= 2))
        _command, _payload, fresh_sequence, _tid = fake.sent_requests[1]
        fake.inbound.put(Message(102, fresh_sequence, b"fresh-reply"))
        thread.join(3.0)
        self.assertEqual(fresh, [b"fresh-reply"])
        self.assertTrue(session.is_alive())

        session.close()

    def test_symbols_selection_and_tick_from_quotes(self):
        session, fake = make_session(config(default_symbol="EURUSD"))
        quotes = []
        session.set_quote_observer(lambda *row: quotes.append(row))
        session.start()
        self.assertTrue(wait_until(lambda: any(1002 in ids for ids, _tid in fake.subscribes)))

        snapshot = session.snapshot()
        self.assertEqual(snapshot["selected_symbol"], "EURUSD")
        self.assertEqual(snapshot["symbols"], 2)
        self.assertEqual(snapshot["symbol_spec"]["digits"], 5)
        self.assertEqual(snapshot["symbol_spec"]["volume_min"], 0.01)
        self.assertEqual(snapshot["symbol_spec"]["volume_step"], 0.01)
        self.assertEqual(snapshot["symbol_spec"]["tick_value_profit"], 1.0)
        self.assertEqual(snapshot["symbol_spec"]["tick_value_loss"], 1.0)
        self.assertEqual(snapshot["server_offset_sec"], 10800)
        self.assertIsNone(snapshot["quote_sessions"])

        rows, total, has_more = session.symbols_page(0, 1)
        self.assertEqual(total, 2)
        self.assertTrue(has_more)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], "XAUUSD")
        self.assertFalse(rows[0]["selected"])
        self.assertEqual(rows[0]["volume_min"], 0.01)
        self.assertIn("XAUUSD", [row["symbol"] for row in session.symbols_page(0, 2)[0]])

        # The fixture quote belongs to XAUUSD (id 1001), not the selected EURUSD.
        fake.inbound.put(Message(51, 0, QUOTE_FIXTURE))
        time.sleep(0.08)
        self.assertEqual(quotes, [])
        self.assertIsNone(session.current_tick())
        self.assertIsNotNone(session.find_symbol("xauusd"))

        selected = session.set_symbol("XAUUSD")
        self.assertEqual(selected["name"], "XAUUSD")
        self.assertTrue(wait_until(lambda: any(1001 in ids for ids, _tid in fake.subscribes)))
        self.assertEqual(session.snapshot()["selected_symbol"], "XAUUSD")
        self.assertIsNone(session.current_tick())

        # The real command-51 fixture has a broker second but no millisecond
        # extension; the session must still derive UTC tick time from it.
        fake.inbound.put(Message(51, 0, QUOTE_FIXTURE))
        self.assertTrue(wait_until(lambda: session.current_tick() is not None))
        fixture_tick = session.current_tick()
        self.assertEqual(fixture_tick["bid"], 1234.5)
        self.assertEqual(fixture_tick["ask"], 1234.6)
        self.assertEqual(fixture_tick["time_msc"], 1_700_000_000_000 - 10800 * 1000)
        self.assertEqual(fixture_tick["time"], fixture_tick["time_msc"] // 1000)
        self.assertEqual(len(quotes), 1)

        quotes.clear()
        with mock.patch.object(
            native_session, "decode_quotes",
            return_value=[{"symbol_id": 1001, "command": 51}],
        ), mock.patch.object(
            native_session, "quote_prices",
            return_value=(1800.5, 1800.7, 1_700_000_000_500),
        ):
            fake.inbound.put(Message(51, 0, b"stub"))
            self.assertTrue(wait_until(
                lambda: (session.current_tick() or {}).get("bid") == 1800.5
            ))
        tick = session.current_tick()
        self.assertEqual(tick["symbol"], "XAUUSD")
        self.assertEqual(tick["bid"], 1800.5)
        self.assertEqual(tick["ask"], 1800.7)
        self.assertEqual(tick["time_msc"], 1_700_000_000_500 - 10800 * 1000)
        self.assertEqual(tick["time"], tick["time_msc"] // 1000)
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0][0], "XAUUSD")
        self.assertEqual(quotes[0][3], 1_700_000_000_500)

        with self.assertRaises(ValueError):
            session.set_symbol("NOPE")
        session.close()

    def test_idle_ping_and_observer_failure_does_not_kill_session(self):
        session, fake = make_session(ping_interval=0.05)
        calls = []
        session.set_quote_observer(lambda *row: (_ for _ in ()).throw(RuntimeError("boom")))
        session.start()
        self.assertTrue(wait_until(lambda: fake.ping_calls >= 1))
        self.assertTrue(session.is_alive())
        self.assertTrue(fake.socket_threads)
        self.assertNotIn(threading.get_ident(), fake.socket_threads)

        fake.inbound.put(Message(51, 0, QUOTE_FIXTURE))
        self.assertTrue(wait_until(lambda: session.health()["observer_errors"] >= 1))
        self.assertTrue(session.is_alive())
        self.assertEqual(session.health()["last_observer_error"], "RuntimeError")
        session.close()

    def test_snapshot_is_safe_while_state_updates(self):
        session, fake = make_session()
        session.start()
        errors = []
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    snapshot = session.snapshot()
                    json.dumps(snapshot)
                    snapshot.positions
            except BaseException as error:  # pragma: no cover - failure detail
                errors.append(error)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        for thread in readers:
            thread.start()
        for index in range(80):
            fake.inbound.put(Message(55, 0, order_add_payload(1000 + index)))
            if index % 20 == 0:
                fake.inbound.put(Message(55, 0, account_update_payload(
                    balance=25000.0 + index)))
        self.assertTrue(wait_until(lambda: session.snapshot()["account"]["balance"] == 25060.0))
        self.assertTrue(wait_until(lambda: len(session.snapshot()["orders"]) == 80))
        stop.set()
        for thread in readers:
            thread.join(5.0)
        self.assertEqual(errors, [])
        session.close()


class SessionManagerTests(unittest.TestCase):
    def tearDown(self):
        manager = getattr(self, "manager", None)
        if manager is not None:
            manager.close()

    def _manager(self, factory, clock=None, idle_seconds=1200):
        self.manager = NativeSessionManager(
            {"fake": config()},
            clock=clock or time.time,
            idle_seconds=idle_seconds,
            session_factory=factory,
        )
        listener = Listener()
        self.manager.add_listener(listener)
        self.listener = listener
        return self.manager

    def test_replace_session_clears_password_and_tokens(self):
        fakes = []

        def factory(_config, _profile, _login, password):
            fake = FakeNative(password=password)
            fakes.append(fake)
            return fake

        manager = self._manager(factory, idle_seconds=1000)
        token1, snapshot1 = manager.connect("fake", FAKE_LOGIN, FAKE_PASSWORD)
        self.assertTrue(snapshot1["connected"])
        self.assertEqual(fakes[0].login_calls, 1)
        self.assertEqual(fakes[0]._password, "")
        self.assertNotIn(FAKE_PASSWORD, json.dumps(snapshot1))
        self.assertNotIn(token1, json.dumps(snapshot1))
        first = manager.current()
        self.assertIs(manager.state(token1), first)
        self.assertEqual(self.listener.kinds(), ["created"])

        token2, snapshot2 = manager.connect("fake", FAKE_LOGIN, "second-password")
        self.assertFalse(first.is_alive())
        self.assertEqual(fakes[0].close_calls, 1)
        self.assertEqual(fakes[1].login_calls, 1)
        self.assertEqual(fakes[1]._password, "")
        self.assertEqual(self.listener.kinds(), ["created", "closed", "created"])
        self.assertIsNot(manager.current(), first)
        self.assertIs(manager.current(), self.listener.events[-1][1])
        with self.assertRaises(KeyError):
            manager.state(token1)
        self.assertIs(manager.state(token2), manager.current())
        self.assertNotIn("second-password", json.dumps(snapshot2))
        with self.assertRaises(ValueError):
            manager.connect("missing", FAKE_LOGIN, FAKE_PASSWORD)

    def test_login_failure_closes_old_session_and_scrubs_password(self):
        fakes = []

        def factory(_config, _profile, _login, password):
            fake = FakeNative(password=password)
            fakes.append(fake)
            return fake

        manager = self._manager(factory, idle_seconds=1000)
        token1, _snapshot = manager.connect("fake", FAKE_LOGIN, FAKE_PASSWORD)
        old = manager.current()
        second_password = "fake-OTHER-secret"
        fakes[1] if len(fakes) > 1 else None

        # Make the next created fake fail while echoing the password.
        def failing_factory(_config, _profile, _login, password):
            fake = FakeNative(password=password)
            fake.login_error = mt5native.MT5ProtocolError(
                "authentication rejected with status 7: " + password
            )
            fakes.append(fake)
            return fake

        manager._session_factory = failing_factory
        with self.assertRaises(mt5native.MT5ProtocolError) as ctx:
            manager.connect("fake", FAKE_LOGIN, second_password)
        self.assertNotIn(second_password, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))
        self.assertNotIn(second_password, repr(ctx.exception))
        self.assertFalse(old.is_alive())
        self.assertIsNone(manager.current())
        with self.assertRaises(KeyError):
            manager.state(token1)
        self.assertEqual(self.listener.kinds()[-1], "closed")

    def test_native_disconnect_keeps_page_error_state_until_disconnect(self):
        def factory(_config, _profile, _login, password):
            return FakeNative(password=password)

        manager = self._manager(factory, idle_seconds=1000)
        token, _snapshot = manager.connect("fake", FAKE_LOGIN, FAKE_PASSWORD)
        session = manager.current()
        # The fake is the only MT5Session instance held by the session.
        fake = session._native
        fake.break_error = ConnectionError("fake drop")
        self.assertTrue(wait_until(lambda: "closed" in self.listener.kinds(), timeout=3.0))
        self.assertEqual(self.listener.kinds(), ["created", "closed"])
        self.assertIsNone(manager.current())
        # 18910 must still be able to read connected:false + error for its token.
        same = manager.state(token)
        self.assertIs(same, session)
        snapshot = same.snapshot()
        self.assertFalse(snapshot["connected"])
        self.assertTrue(snapshot["error"])
        self.assertNotIn(FAKE_PASSWORD, snapshot["error"])
        manager.disconnect(token)
        self.assertIsNone(manager.current())
        with self.assertRaises(KeyError):
            manager.state(token)

    def test_idle_expiry_uses_injected_clock(self):
        clock = FakeClock()

        def factory(_config, _profile, _login, password):
            return FakeNative(password=password)

        manager = self._manager(factory, clock=clock, idle_seconds=100)
        token, _snapshot = manager.connect("fake", FAKE_LOGIN, FAKE_PASSWORD)
        session = manager.current()
        clock.advance(101)
        manager.touch(token)
        self.assertFalse(manager.expire_idle())
        self.assertTrue(session.is_alive())
        clock.advance(101)
        self.assertTrue(manager.expire_idle())
        self.assertFalse(session.is_alive())
        self.assertIsNone(manager.current())
        with self.assertRaises(KeyError):
            manager.state(token)
        self.assertEqual(self.listener.kinds(), ["created", "closed"])

        # Without an explicit login token, WS activity keeps the session alive.
        token2, _snapshot = manager.connect("fake", FAKE_LOGIN, FAKE_PASSWORD)
        clock.advance(101)
        manager.touch()
        self.assertFalse(manager.expire_idle())
        manager.close()
        self.assertIsNone(manager.current())
        with self.assertRaises(KeyError):
            manager.state(token2)


class Mt5NativeSendRequestTests(unittest.TestCase):
    def _session(self):
        session = mt5native.MT5Session(
            "127.0.0.1", 1, FAKE_LOGIN_INT, "pw", 6182, 5830, FAKE_SERVER, "env"
        )
        session.sock = RecordingSocket()
        session.tx = mt5native.SessionCipher(b"k")
        session.next_sequence = 65535
        return session

    def test_send_request_returns_sequence_and_wraps(self):
        session = self._session()
        first = session.send_request(102, b"")
        second = session.send_request(102, b"")
        self.assertEqual(first, 65535)
        self.assertEqual(second, 1)
        self.assertEqual(len(session.sock.sent), 2)
        command = session.sock.sent[0][0]
        size, sequence, flags = struct.unpack_from("<iHH", session.sock.sent[0], 1)
        self.assertEqual((command, size, sequence, flags), (102, 0, 65535, mt5native.FINAL))
        size, sequence, flags = struct.unpack_from("<iHH", session.sock.sent[1], 1)
        command = session.sock.sent[1][0]
        self.assertEqual((command, sequence, flags), (102, 1, mt5native.FINAL))

    def test_close_transport_unblocks_and_enter_returns_self(self):
        session = self._session()
        self.assertIs(session.__enter__(), session)
        session.close_transport()
        self.assertEqual(session.sock.shutdown_calls, 1)
        self.assertEqual(session.sock.closed, 1)
        self.assertTrue(session._closed)


if __name__ == "__main__":
    unittest.main()
