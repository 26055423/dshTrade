"""Offline tests for native_orders: record mapping, validation, journal, worker.

Run from bridge/native_mt5:
    python -m unittest discover -s tests -q

No test here opens a socket, reads .env, contacts a broker, or sends a real
order.  The fake session records the exact 800-byte records it is given.
"""
from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from native_orders import (
    CommandJournal,
    JournalEntry,
    JournalError,
    OrderService,
    OrderValidationError,
    build_cancel_record,
    build_close_record,
    build_market_record,
    build_modify_order_record,
    build_modify_position_record,
    build_pending_record,
    canonical_fingerprint,
    capabilities_for,
    fill_policy_for,
    submission_state,
    volume_units,
)

FAKE_ACCOUNT = "10000001"
FAKE_SERVER = "Fake-Server"
FAKE_EPOCH = "e1"
FAKE_ACCOUNT_KEY = hashlib.sha256(
    (FAKE_SERVER + "\n" + FAKE_ACCOUNT).encode("utf-8")).hexdigest()

SYMBOL = {
    "id": 1,
    "name": "XAUUSD",
    "digits": 2,
    "point": 0.01,
    "tick_size": 0.01,
    "contract_size": 100.0,
    "tick_value": 1.0,
    "base_currency": "USD",
    "profit_currency": "USD",
    "execution_mode": 2,
    "filling_flags": 2,
    "trade_mode": 4,
    "volume_min": 1_000_000,
    "volume_max": 10_000_000_000,
    "volume_step": 1_000_000,
    "stops_level": 0,
    "freeze_level": 0,
}
FULL_CAPABILITIES = ["market", "pending", "limit", "stop", "close", "cancel", "modify"]


class FakeClock:
    def __init__(self, utc: float = 1_700_000_000.0, mono: float = 1000.0):
        self.utc = utc
        self.mono = mono

    def time(self) -> float:
        return self.utc

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.utc += seconds
        self.mono += seconds


class FakeOrigin:
    def __init__(self):
        self.messages: list[dict] = []

    def send_json(self, message: dict) -> None:
        self.messages.append(message)


class FakePairing:
    def __init__(self, identity: dict):
        self._identity = dict(identity)

    def identity(self) -> dict:
        return dict(self._identity)


class FakeSession:
    def __init__(self, **overrides):
        self.selected_symbol = "XAUUSD"
        self.symbols = {"XAUUSD": dict(SYMBOL)}
        self.tick = {"symbol": "XAUUSD", "bid": 2000.00, "ask": 2000.05,
                     "time": 1_700_000_000, "time_msc": 1_700_000_000_000}
        self.positions = [{
            "ticket": "555", "symbol": "XAUUSD", "side": "buy",
            "volume": 0.01, "price_open": 2000.0, "sl": 0.0, "tp": 0.0,
            "profit": 0.0, "magic": "0",
        }]
        self.orders = [{
            "ticket": "777", "symbol": "XAUUSD", "type": "buy-limit",
            "volume": 0.01, "price": 1900.0, "sl": 0.0, "tp": 0.0,
            "magic": "0",
        }]
        self.account = {"login": FAKE_ACCOUNT, "read_only": False}
        self.server = FAKE_SERVER
        self.epoch = FAKE_EPOCH
        self.instance_id = "i1"
        self.read_only = False
        self.connected = True
        self.hedging = True
        self.margin_mode = "hedging"
        self.netting_manage = False
        self.capabilities = list(FULL_CAPABILITIES)
        self.symbol_spec = {
            "digits": 2, "tick_size": 0.01, "volume_min": 0.01,
            "volume_max": 100.0, "volume_step": 0.01,
        }
        self.attempts = 0
        self.sent: list[bytes] = []
        self.send_error = False
        for name, value in overrides.items():
            setattr(self, name, value)

    def snapshot(self) -> dict:
        snapshot = {
            "connected": self.connected,
            "read_only": self.read_only,
            "selected_symbol": self.selected_symbol,
            "symbol": self.selected_symbol,
            "server": self.server,
            "epoch": self.epoch,
            "instance_id": self.instance_id,
            "account": dict(self.account),
            "positions": [dict(row) for row in self.positions],
            "orders": [dict(row) for row in self.orders],
            "symbol_spec": dict(self.symbol_spec),
            "tick": dict(self.tick) if isinstance(self.tick, dict) else None,
            "hedging": self.hedging,
            "margin_mode": self.margin_mode,
            "netting_manage": self.netting_manage,
        }
        if self.capabilities is not None:
            snapshot["capabilities"] = list(self.capabilities)
        return snapshot

    def find_symbol(self, name: str):
        symbol = self.symbols.get(name)
        return dict(symbol) if symbol is not None else None

    def current_tick(self):
        return dict(self.tick) if isinstance(self.tick, dict) else None

    def send_trade(self, record: bytes):
        self.attempts += 1
        if self.send_error:
            raise OSError("fake native send failure")
        self.sent.append(record)
        return None


def _auth(clock: FakeClock, expires_delta_ms: int = 10000) -> dict:
    return {
        "type": "command",
        "expires_at_ms": int(clock.time() * 1000) + expires_delta_ms,
        "account_id": FAKE_ACCOUNT,
        "server": FAKE_SERVER,
        "epoch": FAKE_EPOCH,
    }


def market_command(ctx, *, action: str = "market", command_id: str = "market-0001",
                   side: str = "buy", symbol: str = "XAUUSD", volume=0.01,
                   price=0, sl=0, tp=0, deviation=20, expires_delta_ms: int = 10000,
                   **extra) -> dict:
    command = {
        **_auth(ctx.clock, expires_delta_ms),
        "command_id": command_id,
        "action": action,
        "side": side,
        "symbol": symbol,
        "volume": volume,
        "price": price,
        "sl": sl,
        "tp": tp,
        "deviation": deviation,
    }
    command.update(extra)
    return command


def close_command(ctx, *, command_id: str = "close-00001",
                  position_ticket: str = "555", volume=0,
                  expires_delta_ms: int = 10000, **extra) -> dict:
    command = {
        **_auth(ctx.clock, expires_delta_ms),
        "command_id": command_id,
        "action": "close",
        "position_ticket": position_ticket,
        "volume": volume,
    }
    command.update(extra)
    return command


def cancel_command(ctx, *, command_id: str = "cancel-0001",
                   order_ticket: str = "777",
                   expires_delta_ms: int = 10000, **extra) -> dict:
    command = {
        **_auth(ctx.clock, expires_delta_ms),
        "command_id": command_id,
        "action": "cancel",
        "order_ticket": order_ticket,
    }
    command.update(extra)
    return command


def modify_command(ctx, *, command_id: str = "modify-0001",
                   ticket: str = "555", sl=1999.0, tp=2001.0,
                   expires_delta_ms: int = 10000, **extra) -> dict:
    command = {
        **_auth(ctx.clock, expires_delta_ms),
        "command_id": command_id,
        "action": "modify",
        "ticket": ticket,
        "sl": sl,
        "tp": tp,
    }
    command.update(extra)
    return command


class TestCaseWithOrders(unittest.TestCase):
    def make_orders(self, **options):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        clock = options.pop("clock", None) or FakeClock()
        session = options.pop("session", None) or FakeSession()
        journal_max = options.pop("journal_max", 1000)
        open_journal = options.pop("open_journal", True)
        journal_path = Path(temp.name) / "commands-fake.journal"
        journal = CommandJournal(
            journal_path, FAKE_ACCOUNT_KEY, max_entries=journal_max, clock=clock.time)
        if open_journal:
            journal.open()
        self.addCleanup(journal.close)
        service = OrderService(
            session, journal,
            trading_enabled=options.pop("trading_enabled", True),
            clock=clock.time,
            monotonic=clock.monotonic,
            result_timeout_sec=options.pop("result_timeout_sec", 30.0),
            min_interval_ms=options.pop("min_interval_ms", 500),
            max_deviation_points=options.pop("max_deviation_points", 20),
            max_spread_points=options.pop("max_spread_points", 100),
            max_pending_deviation_pct=options.pop("max_pending_deviation_pct", 10.0),
            pending_enabled=options.pop("pending_enabled", True),
            capabilities=options.pop("capabilities", None),
            margin_mode=options.pop("margin_mode", None),
            netting_manage=options.pop("netting_manage", None),
        )
        origin = FakeOrigin()
        service.set_sender(origin, options.pop("pairing", None))
        service.start()
        self.addCleanup(service.close)
        return SimpleNamespace(
            clock=clock, session=session, journal=journal, journal_path=journal_path,
            service=service, origin=origin, temp=temp)

    def submit(self, ctx, command: dict) -> None:
        ctx.service.submit(command, ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0), "order worker did not become idle")

    def deliver(self, ctx, request_id: int, status: int = 10009, **fields) -> None:
        result = {
            "request_id": request_id,
            "status": status,
            "deal": 111,
            "ticket": 222,
            "volume": 1_000_000,
            "price": 2000.05,
            "comment": "",
        }
        result.update(fields)
        ctx.service.on_trade_result([result])
        self.assertTrue(ctx.service.wait_idle(2.0), "result was not processed")

    @staticmethod
    def last_request_id(ctx) -> int:
        return struct.unpack_from("<i", ctx.session.sent[-1], 0)[0]

    def assert_no_send(self, ctx) -> None:
        self.assertEqual(ctx.session.attempts, 0)
        self.assertEqual(ctx.session.sent, [])


class RecordBuilderTests(unittest.TestCase):
    def test_cli_compatible_record_vectors(self):
        cases = [
            (
                "c1ed5ee1ec9f86166b6faf1e7255df3daae160c2d95548371c32541752b3dea8",
                build_market_record(
                    request_id=1001, trade_type=3, login=510715, symbol="EURUSD",
                    volume_units=1000000, digits=5, side="buy", fill_policy=1,
                    stop_loss=1.08, take_profit=1.09, deviation=20, comment="hi"),
            ),
            (
                "94f58c5137926089c20daf05acbf357f0ef3ce2f425306c0aee04df26278e277",
                build_modify_position_record(
                    request_id=1002, trade_type=6, login=510715, symbol="EURUSD",
                    digits=5, position_kind=0, fill_policy=1, position_ticket=123456,
                    stop_loss=1.5, take_profit=2.5),
            ),
            (
                "e771a02f37af6a2d3538a5eef4349e5342dbc7fc3d062d11304fcfb44a82dd0c",
                build_pending_record(
                    request_id=1003, trade_type=5, login=510715, symbol="XAUUSD",
                    volume_units=1000000, digits=2, action="buy-limit",
                    fill_policy=2, price=1000.0, stop_loss=900.0,
                    take_profit=1100.0, comment="p"),
            ),
            (
                "9376a521550ecea287dcc9992f491c578f0e1f996b4add3b95c387bc666c5882",
                build_cancel_record(
                    request_id=1004, trade_type=8, login=510715, symbol="XAUUSD",
                    digits=2, order_kind=2, order_ticket=999, fill_policy=0),
            ),
        ]
        for expected, record in cases:
            with self.subTest(expected=expected):
                self.assertEqual(len(record), 800)
                self.assertEqual(hashlib.sha256(record).hexdigest(), expected)

    def test_new_mapping_vectors_with_deviation_and_comment(self):
        cases = [
            (
                "59bc24b42d130285364d03699b454c2e30f2a84bc11e24991d8cc5406c6ad02d",
                build_market_record(
                    request_id=2001, login=510715, symbol="EURUSD", digits=5,
                    volume_units=1000000, trade_type=3, fill_policy=1, side="buy",
                    stop_loss=1.08, take_profit=1.09, deviation=20,
                    comment="tpn:abcd1234"),
            ),
            (
                "d445d6278c1c3995e0202188d65298d53fbdcd9b17a1812955c45b0e7abaacd9",
                build_pending_record(
                    request_id=2002, login=510715, symbol="XAUUSD", digits=2,
                    volume_units=1000000, price=1000.0, action="limit", side="buy",
                    stop_loss=900.0, take_profit=1100.0, deviation=20,
                    comment="tpn:pend1234"),
            ),
            (
                "d0e969bd8a75868a93cd65ebf3458c74677e3cc86b95cec892a3b6c56b4e1675",
                build_close_record(
                    request_id=2003, login=510715, symbol="XAUUSD", digits=2,
                    position_kind=0, volume_units=1000000, position_ticket=123456,
                    trade_type=3, fill_policy=1, deviation=20,
                    comment="tpn:close123"),
            ),
            (
                "7af9189984d9266a04d8005091103154b6a9edaead08438bc4cc40162642ae8a",
                build_modify_position_record(
                    request_id=2004, login=510715, symbol="EURUSD", digits=5,
                    position_kind=0, position_ticket=123456, stop_loss=1.5,
                    take_profit=2.5, fill_policy=1, deviation=20,
                    comment="tpn:mod12345"),
            ),
            (
                "72c1cdbaa2f0bc119e492e3c6a733cf2864cbf3b64d1a988831332c251814180",
                build_cancel_record(
                    request_id=2005, login=510715, symbol="XAUUSD", digits=2,
                    order_kind=2, order_ticket=999, fill_policy=0, deviation=20,
                    comment="tpn:cancel12"),
            ),
            (
                "dea56940d9a96eb8a1407146147479f2fab5a66a29f146657e740cfd05540edf",
                build_modify_order_record(
                    request_id=2006, login=510715, symbol="XAUUSD", digits=2,
                    order_kind=2, order_ticket=999, price=1000.0, stop_loss=900.0,
                    take_profit=1100.0, fill_policy=0, deviation=20,
                    comment="tpn:modord12"),
            ),
        ]
        for expected, record in cases:
            with self.subTest(expected=expected):
                self.assertEqual(len(record), 800)
                self.assertEqual(hashlib.sha256(record).hexdigest(), expected)

    def test_builder_offsets(self):
        record = build_market_record(
            request_id=42, login=510715, symbol="EURUSD", digits=5,
            volume_units=1_000_000, trade_type=3, fill_policy=1, side="sell",
            stop_loss=1.08, take_profit=1.09, deviation=20,
            comment="tpn:abcdef")
        self.assertEqual(struct.unpack_from("<i", record, 0)[0], 42)
        self.assertEqual(struct.unpack_from("<i", record, 68)[0], 3)
        self.assertEqual(struct.unpack_from("<i", record, 488)[0], 1)
        self.assertEqual(struct.unpack_from("<i", record, 492)[0], 1)
        self.assertEqual(struct.unpack_from("<Q", record, 560)[0], 20)
        self.assertEqual(record[608:608 + 20].decode("utf-16-le"), "tpn:abcdef")
        self.assertEqual(record[288:288 + 12].decode("utf-16-le"), "EURUSD")

        close = build_close_record(
            request_id=43, login=510715, symbol="XAUUSD", digits=2,
            position_kind=0, volume_units=1_000_000, position_ticket=555,
            trade_type=3, fill_policy=1)
        self.assertEqual(struct.unpack_from("<i", close, 488)[0], 1)
        self.assertEqual(struct.unpack_from("<q", close, 672)[0], 555)

        modify = build_modify_position_record(
            request_id=44, login=510715, symbol="XAUUSD", digits=2,
            position_kind=1, position_ticket=555, stop_loss=2001.0,
            take_profit=1999.0, fill_policy=1)
        self.assertEqual(struct.unpack_from("<i", modify, 488)[0], 1)
        self.assertEqual(struct.unpack_from("<i", modify, 68)[0], 6)

    def test_builders_accept_native_order_type_aliases(self):
        common = dict(
            request_id=77, login=510715, symbol="XAUUSD", digits=2,
            volume_units=1_000_000, trade_type=3, fill_policy=1)
        self.assertEqual(
            build_close_record(**common, position_kind=0, position_ticket=555),
            build_close_record(**common, order_type=1, position_ticket=555))
        self.assertEqual(
            build_modify_position_record(
                request_id=78, login=510715, symbol="XAUUSD", digits=2,
                position_ticket=555, stop_loss=1999.0, take_profit=2001.0,
                fill_policy=1, position_kind=1),
            build_modify_position_record(
                request_id=78, login=510715, symbol="XAUUSD", digits=2,
                position_ticket=555, stop_loss=1999.0, take_profit=2001.0,
                fill_policy=1, order_type=1))
        self.assertEqual(
            build_cancel_record(
                request_id=79, login=510715, symbol="XAUUSD", digits=2,
                order_ticket=777, fill_policy=0, order_kind=2),
            build_cancel_record(
                request_id=79, login=510715, symbol="XAUUSD", digits=2,
                order_ticket=777, fill_policy=0, order_type=2))
        self.assertEqual(
            build_modify_order_record(
                request_id=80, login=510715, symbol="XAUUSD", digits=2,
                order_ticket=777, price=1000.0, stop_loss=900.0,
                take_profit=1100.0, fill_policy=0, order_kind=2),
            build_modify_order_record(
                request_id=80, login=510715, symbol="XAUUSD", digits=2,
                order_ticket=777, price=1000.0, stop_loss=900.0,
                take_profit=1100.0, fill_policy=0, order_type=2))

    def test_volume_units_validation(self):
        self.assertEqual(volume_units(0.01, SYMBOL), 1_000_000)
        self.assertEqual(volume_units("0.02", SYMBOL), 2_000_000)
        for value in (0, -0.01, 0.001, 0.015, 0.010000001, 100.01, float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(OrderValidationError):
                    volume_units(value, SYMBOL)

    def test_fill_policy_rule(self):
        self.assertEqual(fill_policy_for(SYMBOL, 5), 2)
        self.assertEqual(fill_policy_for(SYMBOL, 3), 1)
        self.assertEqual(fill_policy_for({**SYMBOL, "execution_mode": 1}, 3), 0)
        self.assertEqual(fill_policy_for({**SYMBOL, "filling_flags": 0}, 3), 0)
        self.assertEqual(fill_policy_for({**SYMBOL, "execution_mode": 2, "filling_flags": 0}, 3), 0)

    def test_capabilities_for_account_modes(self):
        self.assertEqual(capabilities_for(trading_enabled=False, hedging=True), [])
        self.assertEqual(capabilities_for(trading_enabled=True, hedging=None), [])
        self.assertEqual(
            capabilities_for(trading_enabled=True, hedging=True),
            ["market", "pending", "limit", "stop", "close", "cancel", "modify"])
        self.assertEqual(
            capabilities_for(trading_enabled=True, hedging=True, pending_enabled=False),
            ["market", "close", "cancel", "modify"])
        self.assertEqual(
            capabilities_for(trading_enabled=True, hedging=False), ["market"])
        self.assertEqual(
            capabilities_for(trading_enabled=True, hedging=False, netting_manage=True),
            ["market", "pending", "limit", "stop", "close", "cancel", "modify"])

    def test_submission_state_table(self):
        cases = [
            ("market", 10010, 2, "submitted"),
            ("market", 10010, 0, "completed"),
            ("market", 10009, 0, "completed"),
            ("market", 10025, 0, "completed"),
            ("market", 10008, 0, "submitted"),
            ("limit", 10008, 2, "completed"),
            ("stop", 10008, 2, "completed"),
            ("market", 0, 0, "uncertain"),
            ("market", 10011, 0, "uncertain"),
            ("market", 10012, 0, "uncertain"),
            ("market", 10031, 0, "uncertain"),
            ("market", 10004, 0, "rejected"),
            ("market", 10006, 0, "rejected"),
            ("close", 10013, 0, "rejected"),
        ]
        for action, retcode, fill, expected in cases:
            with self.subTest(action=action, retcode=retcode, fill=fill):
                self.assertEqual(submission_state(action, retcode, fill), expected)

    def test_fingerprint_is_stable_and_sensitive(self):
        base = {
            "action": "market", "side": "buy", "symbol": "EURUSD",
            "volume": 0.01, "price": 0, "sl": 1.08, "tp": 1.09,
            "deviation": 20, "position_ticket": "", "order_ticket": "",
            "ticket": "", "expires_at_ms": 1700000000000,
        }
        expected = "b5b6add0b0861567b0a651271d41ccd8cd712597ebd7a384eab3e286d0fa83fb"
        self.assertEqual(canonical_fingerprint(base), expected)
        same = dict(base)
        same.update(volume=0.010, price=0.0, sl=1.080, tp=1.090, deviation=20.0)
        self.assertEqual(canonical_fingerprint(same), expected)
        later = dict(base)
        later["expires_at_ms"] = 1700000000001
        self.assertEqual(
            canonical_fingerprint(later),
            "901fba5ddb00822d8a9e59f6fd740bd6c69825375b93527711d1318b90d1eb9f")
        self.assertNotEqual(canonical_fingerprint(base), canonical_fingerprint(later))
        changed = dict(base)
        changed["sl"] = 1.081
        self.assertNotEqual(canonical_fingerprint(base), canonical_fingerprint(changed))
        changed = dict(base)
        changed["position_ticket"] = "123"
        self.assertNotEqual(canonical_fingerprint(base), canonical_fingerprint(changed))
        for bad in (
            {**base, "deviation": 20.5},
            {**base, "expires_at_ms": 1.5},
            {**base, "volume": float("nan")},
            {**base, "price": True},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(OrderValidationError):
                    canonical_fingerprint(bad)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "commands-test.journal"

    @staticmethod
    def entry(command_id: str, action: str = "market", state: str = "intent",
              request_id: int = 10, fingerprint: str | None = None,
              **fields) -> JournalEntry:
        if fingerprint is None:
            fingerprint = hashlib.sha256(command_id.encode("utf-8")).hexdigest()
        return JournalEntry(
            command_id=command_id,
            fingerprint=fingerprint,
            action=action,
            request_id=request_id if state in ("intent", "submitted") else request_id,
            state=state,
            created_ms=1,
            updated_ms=1,
            **fields,
        )

    def open(self, **kwargs) -> CommandJournal:
        journal = CommandJournal(self.path, FAKE_ACCOUNT_KEY, **kwargs)
        journal.open()
        self.addCleanup(journal.close)
        return journal

    def test_reopen_recovers_intent_and_submitted_only(self):
        journal = self.open()
        completed = self.entry("completed-0001", request_id=11)
        journal.append_intent(completed)
        journal.append_state(JournalEntry(
            **{**completed.__dict__, "state": "completed", "order": "9",
               "deal": "8", "updated_ms": 2}))
        rejected = self.entry("rejected-001", state="rejected", request_id=0)
        journal.append_intent(rejected)
        submitted = self.entry("submitted-001", request_id=12)
        journal.append_intent(submitted)
        journal.append_state(JournalEntry(
            **{**submitted.__dict__, "state": "submitted", "updated_ms": 2}))
        pending = self.entry("pending-0001", request_id=13)
        journal.append_intent(pending)
        journal.close()

        reopened = CommandJournal(self.path, FAKE_ACCOUNT_KEY, clock=lambda: 2000.0)
        reopened.open()
        self.addCleanup(reopened.close)
        completed_after = reopened.find("completed-0001")
        self.assertEqual(completed_after.state, "completed")
        self.assertEqual(completed_after.order, "9")
        self.assertEqual(completed_after.request_id, 11)
        rejected_after = reopened.find("rejected-001")
        self.assertEqual(rejected_after.state, "rejected")
        self.assertTrue(reopened.find("submitted-001").state == "uncertain")
        self.assertIn("Automatic replay is prohibited", reopened.find("submitted-001").error)
        self.assertEqual(reopened.find("pending-0001").state, "uncertain")
        self.assertEqual(reopened.find("pending-0001").request_id, 13)
        self.assertEqual(reopened.used_request_ids(), frozenset({11, 12, 13}))
        self.assertTrue(reopened.has_unresolved())
        self.assertTrue(reopened.healthy)

    def test_duplicate_and_terminal_state_rules(self):
        journal = self.open()
        first = self.entry("duplicate-01")
        journal.append_intent(first)
        with self.assertRaises(JournalError) as raised:
            journal.append_intent(self.entry("duplicate-01"))
        self.assertEqual(raised.exception.code, "JOURNAL_DUPLICATE")
        conflict = self.entry("duplicate-01", fingerprint="b" * 64)
        with self.assertRaises(JournalError) as raised:
            journal.append_state(conflict)
        self.assertEqual(raised.exception.code, "JOURNAL_CONFLICT")
        with self.assertRaises(JournalError) as raised:
            journal.append_state(self.entry(
                "duplicate-01", request_id=99, fingerprint=first.fingerprint))
        self.assertEqual(raised.exception.code, "JOURNAL_CONFLICT")
        journal.append_state(JournalEntry(
            **{**first.__dict__, "state": "completed", "updated_ms": 2}))
        with self.assertRaises(JournalError) as raised:
            journal.append_state(JournalEntry(
                **{**first.__dict__, "state": "uncertain", "updated_ms": 3}))
        self.assertEqual(raised.exception.code, "JOURNAL_TERMINAL")

    def test_capacity_full_rejects_new_commands_but_allows_state_updates(self):
        journal = self.open(max_entries=1)
        first = self.entry("capacity-001")
        journal.append_intent(first)
        with self.assertRaises(JournalError) as raised:
            journal.append_intent(self.entry("capacity-002"))
        self.assertEqual(raised.exception.code, "JOURNAL_FULL")
        self.assertTrue(journal.capacity_full)
        self.assertFalse(journal.healthy)
        journal.append_state(JournalEntry(
            **{**first.__dict__, "state": "completed", "updated_ms": 2}))
        self.assertEqual(journal.find("capacity-001").state, "completed")

    def test_reopen_over_capacity_is_rejected(self):
        journal = self.open(max_entries=3)
        for command_id in ("overflow-01", "overflow-02", "overflow-03"):
            journal.append_intent(self.entry(command_id))
        journal.close()
        again = CommandJournal(self.path, FAKE_ACCOUNT_KEY, max_entries=2)
        with self.assertRaises(JournalError) as raised:
            again.open()
        self.assertIn(raised.exception.code, ("JOURNAL_CAPACITY", "JOURNAL_CORRUPT"))
        again.close()

    def test_corrupt_and_foreign_journals_are_rejected(self):
        self.path.write_text('{"command_id": "bad"}\n', encoding="utf-8")
        corrupt = CommandJournal(self.path, FAKE_ACCOUNT_KEY)
        with self.assertRaises(JournalError):
            corrupt.open()
        corrupt.close()

        self.path.write_text(
            json.dumps({"journal": "tongpin-command-journal", "kind": "header",
                        "account_key": "b" * 64}) + "\n", encoding="utf-8")
        foreign = CommandJournal(self.path, FAKE_ACCOUNT_KEY)
        with self.assertRaises(JournalError):
            foreign.open()
        foreign.close()

    def test_exclusive_lock_blocks_second_journal(self):
        journal = self.open()
        second = CommandJournal(self.path, FAKE_ACCOUNT_KEY)
        with self.assertRaises(JournalError) as raised:
            second.open()
        self.assertEqual(raised.exception.code, "JOURNAL_LOCKED")
        second.close()
        journal.close()
        third = CommandJournal(self.path, FAKE_ACCOUNT_KEY)
        third.open()
        third.close()

    def test_journal_never_stores_tokens_or_passwords(self):
        journal = self.open()
        entry = self.entry(
            "secret-0001", fingerprint=hashlib.sha256(b"x").hexdigest(),
            error="validation failed")
        journal.append_intent(entry)
        journal.close()
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-token", text)
        self.assertNotIn("password", text)
        self.assertNotIn("secret-0001|hash", text)
        self.assertNotIn("super-secret-token", text)
        self.assertIn("secret-0001", text)

    def test_unresolved_helpers(self):
        journal = self.open()
        self.assertFalse(journal.has_unresolved())
        entry = self.entry("unresolved-1")
        journal.append_intent(entry)
        self.assertTrue(journal.has_unresolved())
        journal.append_state(JournalEntry(
            **{**entry.__dict__, "state": "rejected", "updated_ms": 2}))
        self.assertFalse(journal.has_unresolved())
        journal.append_intent(self.entry("uncertain-01", request_id=20))
        journal.append_state(JournalEntry(
            **{**self.entry("uncertain-01", request_id=20).__dict__,
               "state": "uncertain", "updated_ms": 3}))
        self.assertTrue(journal.has_unresolved())


class OrderServiceTests(TestCaseWithOrders):
    def test_market_roundtrip_and_journal(self):
        ctx = self.make_orders()
        command = market_command(
            ctx, command_id="market-0001", sl=1999.0, tp=2001.0,
            token="super-secret-token")
        self.submit(ctx, command)
        self.assertEqual(len(ctx.session.sent), 1)
        self.assertEqual(ctx.session.attempts, 1)
        record = ctx.session.sent[0]
        self.assertEqual(len(record), 800)
        request_id = struct.unpack_from("<i", record, 0)[0]
        self.assertGreater(request_id, 0)
        self.assertEqual(struct.unpack_from("<i", record, 68)[0], 3)
        self.assertEqual(struct.unpack_from("<I", record, 560)[0], 20)
        comment = record[608:608 + 64].decode("utf-16-le").split("\x00", 1)[0]
        self.assertEqual(comment, "tpn:market-0001")
        entry = ctx.journal.find("market-0001")
        self.assertEqual(entry.state, "intent")
        self.assertEqual(entry.request_id, request_id)
        self.assertEqual(entry.fingerprint, canonical_fingerprint(command))
        self.assertTrue(ctx.service.has_unresolved())

        self.deliver(ctx, request_id, status=10009, deal=111, ticket=222,
                     volume=1_000_000, price=2000.05, comment="Done")
        self.assertEqual(ctx.session.attempts, 1)
        message = ctx.origin.messages[-1]
        self.assertEqual(message["type"], "command_result")
        self.assertEqual(message["state"], "completed")
        self.assertTrue(message["ok"])
        self.assertEqual(message["command_id"], "market-0001")
        self.assertEqual(message["order"], "222")
        self.assertEqual(message["deal"], "111")
        self.assertEqual(message["volume"], 0.01)
        self.assertEqual(message["price"], 2000.05)
        self.assertEqual(message["account_id"], FAKE_ACCOUNT)
        self.assertEqual(message["server"], FAKE_SERVER)
        self.assertEqual(message["epoch"], FAKE_EPOCH)
        self.assertIsInstance(message["server_time_ms"], int)
        finished = ctx.journal.find("market-0001")
        self.assertEqual(finished.state, "completed")
        self.assertEqual(finished.order, "222")
        self.assertFalse(ctx.service.has_unresolved())

        text = ctx.journal_path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-token", text)

    def test_duplicate_command_id_is_cached_and_conflict_is_rejected(self):
        ctx = self.make_orders()
        command = market_command(ctx, command_id="duplicate-001")
        self.submit(ctx, command)
        request_id = self.last_request_id(ctx)
        self.deliver(ctx, request_id, status=10009, ticket=222, deal=111)
        self.assertEqual(ctx.session.attempts, 1)

        self.submit(ctx, command)
        self.assertEqual(ctx.session.attempts, 1)
        replay = ctx.origin.messages[-1]
        self.assertEqual(replay["state"], "completed")
        self.assertEqual(replay["order"], "222")
        entry = ctx.journal.find("duplicate-001")
        self.assertEqual(entry.request_id, request_id)
        self.assertEqual(entry.state, "completed")

        conflict = dict(command)
        conflict["volume"] = 0.02
        self.submit(ctx, conflict)
        self.assertEqual(ctx.session.attempts, 1)
        rejected = ctx.origin.messages[-1]
        self.assertEqual(rejected["state"], "rejected")
        self.assertIn("COMMAND_ID_CONFLICT", rejected["error"])
        self.assertEqual(ctx.journal.find("duplicate-001").state, "completed")
        self.assertEqual(ctx.journal.find("duplicate-001").request_id, request_id)

    def test_command_status_hit_intent_not_found_and_no_send(self):
        ctx = self.make_orders()
        command = market_command(ctx, command_id="status-0001")
        self.submit(ctx, command)
        request_id = self.last_request_id(ctx)
        self.submit(ctx, command)  # duplicate still returns cached intent
        self.assertEqual(ctx.session.attempts, 1)

        ctx.service.status("status-0001", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        pending = ctx.origin.messages[-1]
        self.assertEqual(pending["state"], "uncertain")
        self.assertIn("Durable intent recorded", pending["error"])

        self.deliver(ctx, request_id, status=10009, ticket=333, deal=444)
        ctx.service.status("status-0001", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        done = ctx.origin.messages[-1]
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["order"], "333")
        self.assertEqual(done["deal"], "444")

        ctx.service.status("missing-0001", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        missing = ctx.origin.messages[-1]
        self.assertEqual(missing["state"], "not_found")
        self.assertFalse(missing["ok"])
        self.assertEqual(
            missing["error"], "No durable intent found; do not automatically resubmit")
        self.assertEqual(ctx.session.attempts, 1)
        self.assertEqual(ctx.journal.find("status-0001").state, "completed")

        ctx.service.status("short", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        error = ctx.origin.messages[-1]
        self.assertEqual(error["type"], "error")
        self.assertEqual(error["code"], "COMMAND_ID")
        self.assertEqual(ctx.session.attempts, 1)

    def test_validation_rejections_do_not_send(self):
        ctx = self.make_orders()
        cases = []

        def add(label, command):
            cases.append((label, command))

        add("unknown field", market_command(
            ctx, command_id="unknown-001", magic=1))
        add("unknown action", market_command(
            ctx, command_id="unknown-002", action="received"))
        add("symbol mismatch", market_command(
            ctx, command_id="symbol-0001", symbol="EURUSD"))
        add("missing symbol", market_command(
            ctx, command_id="symbol-0002", symbol=""))
        add("volume off grid", market_command(
            ctx, command_id="volume-0001", volume=0.015))
        add("volume below min", market_command(
            ctx, command_id="volume-0002", volume=0.001))
        add("bad side", market_command(
            ctx, command_id="side-0001", side="hold"))
        add("bad limit price grid", market_command(
            ctx, command_id="price-0001", action="limit", price=2000.005))
        add("buy limit wrong side", market_command(
            ctx, command_id="price-0002", action="limit", price=2001.0))
        add("buy stop wrong side", market_command(
            ctx, command_id="price-0003", action="stop", price=1999.0))
        add("buy sl wrong side", market_command(
            ctx, command_id="stop-0001", sl=2001.0))
        add("buy tp wrong side", market_command(
            ctx, command_id="stop-0002", tp=1999.0))
        add("pending too far", market_command(
            ctx, command_id="price-0004", action="limit", price=1500.0))
        add("deviation out of range", market_command(
            ctx, command_id="dev-0001", deviation=21))
        add("numeric string", market_command(
            ctx, command_id="numeric-001", volume="0.01"))
        add("expired deadline", market_command(
            ctx, command_id="expired-0001", expires_delta_ms=-1))
        add("deadline too far", market_command(
            ctx, command_id="future-0001", expires_delta_ms=30001))
        add("account mismatch", market_command(
            ctx, command_id="account-001", account_id="99999999"))
        add("missing position", close_command(
            ctx, command_id="close-00001", position_ticket="999"))
        add("close volume over position", close_command(
            ctx, command_id="close-00002", volume=0.02))
        add("missing order", cancel_command(
            ctx, command_id="cancel-0001", order_ticket="999"))
        modify = modify_command(ctx, command_id="modify-0001")
        modify.pop("sl")
        add("modify missing sl", modify)
        add("modify missing position", modify_command(
            ctx, command_id="modify-0002", ticket="999"))

        for label, command in cases:
            with self.subTest(label=label):
                self.submit(ctx, command)
                self.assertEqual(ctx.origin.messages[-1]["state"], "rejected")
                self.assertEqual(ctx.session.attempts, 0)
                self.assertFalse(ctx.service.has_unresolved())

        self.assertIsNone(ctx.journal.find("unknown-001"))
        self.assertEqual(ctx.journal.find("expired-0001").state, "rejected")

    def test_read_only_capabilities_quote_and_spread_rejections(self):
        ctx = self.make_orders()
        ctx.session.read_only = True
        self.submit(ctx, market_command(ctx, command_id="readonly-1"))
        self.assertIn("READ_ONLY", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)
        ctx.session.read_only = False

        ctx.session.capabilities = ["market"]
        self.submit(ctx, market_command(
            ctx, command_id="caps-00001", action="limit", price=1900.0))
        self.assertIn("not permitted", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)
        ctx.session.capabilities = list(FULL_CAPABILITIES)

        saved_tick = ctx.session.tick
        ctx.session.tick = None
        self.submit(ctx, market_command(ctx, command_id="quote-0001"))
        self.assertIn("No current broker quote", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)
        ctx.session.tick = saved_tick

        saved_ask = ctx.session.tick["ask"]
        ctx.session.tick["ask"] = 2010.0
        self.submit(ctx, market_command(ctx, command_id="spread-0001", sl=1999.0))
        self.assertIn("Spread exceeds local limit", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)
        ctx.session.tick["ask"] = saved_ask

        ctx.service.submit(
            {**market_command(ctx),
             "command_id": "bad id", "volume": 0.01}, ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        error = ctx.origin.messages[-1]
        self.assertEqual(error["type"], "error")
        self.assertEqual(error["code"], "COMMAND_ID")
        self.assertEqual(ctx.session.attempts, 0)

    def test_trading_disabled_is_read_only(self):
        ctx = self.make_orders(trading_enabled=False)
        self.submit(ctx, market_command(ctx, command_id="disabled-001"))
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "rejected")
        self.assertIn("READ_ONLY", message["error"])
        self.assertEqual(ctx.session.attempts, 0)
        self.assertEqual(ctx.journal.find("disabled-001").state, "rejected")

    def test_unknown_margin_mode_is_read_only_and_mode_is_derived(self):
        ctx = self.make_orders()
        ctx.session.capabilities = None
        ctx.session.margin_mode = None
        ctx.session.hedging = False
        self.submit(ctx, market_command(ctx, command_id="margin-0001"))
        self.assertIn("not permitted", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)

        ctx.session.margin_mode = "hedging"
        ctx.session.hedging = True
        self.submit(ctx, market_command(ctx, command_id="margin-0002"))
        self.assertEqual(ctx.session.attempts, 1)
        self.assertEqual(ctx.journal.find("margin-0002").state, "intent")

    def test_rate_limit_uses_clock_and_rejects_at_receipt(self):
        ctx = self.make_orders()
        first = market_command(ctx, command_id="rate-00001")
        self.submit(ctx, first)
        self.assertEqual(ctx.session.attempts, 1)
        first_id = self.last_request_id(ctx)

        ctx.clock.advance(0.2)
        self.submit(ctx, market_command(ctx, command_id="rate-00002"))
        self.assertEqual(ctx.origin.messages[-1]["state"], "rejected")
        self.assertIn("wait 500ms", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 1)

        ctx.clock.advance(0.4)
        self.deliver(ctx, first_id, status=10009)
        self.submit(ctx, market_command(ctx, command_id="rate-00003"))
        self.assertEqual(ctx.session.attempts, 2)

    def test_deadline_is_rechecked_after_intent_before_send(self):
        ctx = self.make_orders()
        original = ctx.journal.append_intent

        def append_then_expire(entry):
            original(entry)
            ctx.clock.advance(20.0)

        with mock.patch.object(
                ctx.journal, "append_intent", side_effect=append_then_expire):
            self.submit(ctx, market_command(
                ctx, command_id="presend-001", expires_delta_ms=10000))
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "rejected")
        self.assertIn("expired before submission", message["error"])
        self.assertEqual(ctx.session.attempts, 0)
        self.assertEqual(ctx.journal.find("presend-001").state, "rejected")

    def test_send_exception_marks_uncertain_and_never_retries(self):
        ctx = self.make_orders()
        ctx.session.send_error = True
        command = market_command(ctx, command_id="senderr-001")
        self.submit(ctx, command)
        self.assertEqual(ctx.session.attempts, 1)
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "uncertain")
        self.assertFalse(message["ok"])
        self.assertIn("unknown", message["error"].lower())
        entry = ctx.journal.find("senderr-001")
        self.assertEqual(entry.state, "uncertain")

        ctx.session.send_error = False
        self.submit(ctx, command)
        self.assertEqual(ctx.session.attempts, 1)
        self.assertEqual(ctx.origin.messages[-1]["state"], "uncertain")
        self.assertEqual(ctx.journal.find("senderr-001").request_id, entry.request_id)

    def test_timeout_marks_uncertain_and_late_result_updates(self):
        ctx = self.make_orders(result_timeout_sec=30.0)
        command = market_command(ctx, command_id="timeout-001")
        self.submit(ctx, command)
        request_id = self.last_request_id(ctx)
        self.assertNotIn("command_result", [m["type"] for m in ctx.origin.messages])

        ctx.clock.advance(31.0)
        self.assertTrue(ctx.service.wait_idle(2.0))
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "uncertain")
        self.assertIn("no TradeResult", message["error"])
        self.assertEqual(ctx.journal.find("timeout-001").state, "uncertain")

        self.deliver(ctx, request_id, status=10009, ticket=900, deal=901)
        late = ctx.origin.messages[-1]
        self.assertEqual(late["state"], "completed")
        self.assertEqual(late["order"], "900")
        self.assertEqual(ctx.journal.find("timeout-001").state, "completed")
        self.assertEqual(ctx.session.attempts, 1)

    def test_second_command_waits_for_first_result(self):
        ctx = self.make_orders()
        first = market_command(ctx, command_id="queue-0001")
        self.submit(ctx, first)
        self.assertEqual(ctx.session.attempts, 1)
        first_id = self.last_request_id(ctx)
        ctx.clock.advance(1.0)
        second = market_command(ctx, command_id="queue-0002")
        self.submit(ctx, second)
        self.assertEqual(ctx.session.attempts, 1)
        self.assertEqual(ctx.journal.find("queue-0002").state, "intent")
        self.assertTrue(ctx.service.has_unresolved())

        self.deliver(ctx, first_id, status=10009)
        self.assertEqual(ctx.session.attempts, 2)
        self.assertEqual(len(ctx.session.sent), 2)
        self.assertNotEqual(
            struct.unpack_from("<i", ctx.session.sent[0], 0)[0],
            struct.unpack_from("<i", ctx.session.sent[1], 0)[0])
        second_id = self.last_request_id(ctx)
        self.deliver(ctx, second_id, status=10009)
        self.assertFalse(ctx.service.has_unresolved())

    def test_native_disconnect_marks_pending_uncertain_and_blocks_new(self):
        ctx = self.make_orders()
        first = market_command(ctx, command_id="down-00001")
        self.submit(ctx, first)
        self.assertEqual(ctx.session.attempts, 1)
        ctx.clock.advance(1.0)
        second = market_command(ctx, command_id="down-00002")
        self.submit(ctx, second)
        self.assertEqual(ctx.session.attempts, 1)

        ctx.service.on_native_disconnect("fake native close")
        self.assertTrue(ctx.service.wait_idle(2.0))
        self.assertEqual(ctx.journal.find("down-00001").state, "uncertain")
        self.assertEqual(ctx.journal.find("down-00002").state, "uncertain")
        self.assertEqual(ctx.session.attempts, 1)
        self.assertEqual(ctx.origin.messages[-1]["state"], "uncertain")

        ctx.clock.advance(1.0)
        self.submit(ctx, market_command(ctx, command_id="down-00003"))
        self.assertEqual(ctx.origin.messages[-1]["state"], "rejected")
        self.assertEqual(ctx.session.attempts, 1)

    def test_pending_placement_10008_is_completed(self):
        ctx = self.make_orders()
        command = market_command(
            ctx, action="limit", command_id="pending-001", price=1900.0)
        self.submit(ctx, command)
        self.assertEqual(ctx.session.attempts, 1)
        record = ctx.session.sent[0]
        self.assertEqual(struct.unpack_from("<i", record, 68)[0], 5)
        self.assertEqual(struct.unpack_from("<i", record, 488)[0], 2)
        self.assertEqual(struct.unpack_from("<i", record, 492)[0], 2)
        request_id = struct.unpack_from("<i", record, 0)[0]
        self.deliver(ctx, request_id, status=10008, ticket=880, deal=0,
                     volume=0, price=1900.0)
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "completed")
        self.assertTrue(message["ok"])
        self.assertEqual(message["order"], "880")
        self.assertEqual(message["deal"], "0")
        self.assertEqual(ctx.journal.find("pending-001").state, "completed")

    def test_close_cancel_modify_native_mapping(self):
        ctx = self.make_orders()
        ctx.clock.advance(1.0)
        self.submit(ctx, close_command(ctx, command_id="close-map1"))
        close = ctx.session.sent[0]
        self.assertEqual(struct.unpack_from("<i", close, 68)[0], 3)
        self.assertEqual(struct.unpack_from("<i", close, 488)[0], 1)
        self.assertEqual(struct.unpack_from("<q", close, 672)[0], 555)
        self.assertEqual(struct.unpack_from("<Q", close, 352)[0], 1_000_000)
        self.assertEqual(struct.unpack_from("<Q", close, 560)[0], 20)
        self.deliver(ctx, self.last_request_id(ctx), status=10009)

        ctx.clock.advance(1.0)
        self.submit(ctx, cancel_command(ctx, command_id="cancel-map"))
        cancel = ctx.session.sent[1]
        self.assertEqual(struct.unpack_from("<i", cancel, 68)[0], 8)
        self.assertEqual(struct.unpack_from("<i", cancel, 488)[0], 2)
        self.assertEqual(struct.unpack_from("<q", cancel, 400)[0], 777)
        self.deliver(ctx, self.last_request_id(ctx), status=10009)

        ctx.clock.advance(1.0)
        self.submit(ctx, modify_command(ctx, command_id="modify-map"))
        modify = ctx.session.sent[2]
        self.assertEqual(struct.unpack_from("<i", modify, 68)[0], 6)
        self.assertEqual(struct.unpack_from("<i", modify, 488)[0], 0)
        self.assertEqual(struct.unpack_from("<q", modify, 672)[0], 555)
        self.assertEqual(struct.unpack_from("<d", modify, 544)[0], 1999.0)
        self.assertEqual(struct.unpack_from("<d", modify, 552)[0], 2001.0)
        self.assertEqual(struct.unpack_from("<Q", modify, 560)[0], 20)
        self.deliver(ctx, self.last_request_id(ctx), status=10009)
        self.assertEqual(ctx.session.attempts, 3)

    def test_pending_disabled_and_netting_restrictions(self):
        ctx = self.make_orders(pending_enabled=False)
        self.submit(ctx, market_command(
            ctx, action="limit", command_id="pending-dis", price=1900.0))
        self.assertIn("Pending orders are disabled", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 0)

        ctx2 = self.make_orders()
        ctx2.session.hedging = False
        ctx2.session.margin_mode = "netting"
        ctx2.session.netting_manage = False
        self.submit(ctx2, market_command(ctx2, command_id="netting-001"))
        self.assertIn("NETTING_EXPOSURE", ctx2.origin.messages[-1]["error"])
        self.assertEqual(ctx2.session.attempts, 0)
        self.submit(ctx2, close_command(ctx2, command_id="netting-002"))
        self.assertIn("NETTING_MANAGEMENT_REQUIRED", ctx2.origin.messages[-1]["error"])
        self.assertEqual(ctx2.session.attempts, 0)
        self.submit(ctx2, market_command(
            ctx2, action="limit", command_id="netting-003", price=1900.0))
        self.assertIn("NETTING_MANAGEMENT_REQUIRED", ctx2.origin.messages[-1]["error"])
        self.assertEqual(ctx2.session.attempts, 0)

        ctx2.session.positions = []
        ctx2.session.orders = []
        self.submit(ctx2, market_command(ctx2, command_id="netting-004"))
        self.assertEqual(ctx2.session.attempts, 1)

    def test_identity_epoch_gates_result_delivery(self):
        ctx = self.make_orders()
        pairing_one = FakePairing({"epoch": FAKE_EPOCH, "product": "SyncTrade"})
        ctx.service.set_sender(ctx.origin, pairing_one)
        command = market_command(ctx, command_id="epoch-0001")
        self.submit(ctx, command)
        request_id = self.last_request_id(ctx)

        pairing_two = FakePairing({"epoch": "e2", "product": "SyncTrade"})
        ctx.service.set_sender(ctx.origin, pairing_two)
        self.deliver(ctx, request_id, status=10009, ticket=700, deal=701)
        self.assertEqual(ctx.origin.messages, [])
        self.assertEqual(ctx.journal.find("epoch-0001").state, "completed")

        ctx.service.status("epoch-0001", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "completed")
        self.assertEqual(message["epoch"], "e2")
        self.assertEqual(message["order"], "700")

    def test_results_are_only_sent_to_the_current_connection(self):
        ctx = self.make_orders()
        command = market_command(ctx, command_id="origin-0001")
        self.submit(ctx, command)
        request_id = self.last_request_id(ctx)

        other = FakeOrigin()
        ctx.service.set_sender(other, None)
        self.deliver(ctx, request_id, status=10009, ticket=750, deal=751)
        self.assertEqual(ctx.origin.messages, [])
        self.assertEqual(other.messages, [])
        self.assertEqual(ctx.journal.find("origin-0001").state, "completed")

        ctx.service.status("origin-0001", other)
        self.assertTrue(ctx.service.wait_idle(2.0))
        self.assertEqual(len(other.messages), 1)
        self.assertEqual(other.messages[0]["state"], "completed")
        self.assertEqual(other.messages[0]["order"], "750")

        ctx.service.set_sender(None, None)
        ctx.service.status("origin-0001", other)
        self.assertTrue(ctx.service.wait_idle(2.0))
        self.assertEqual(len(other.messages), 1)

    def test_result_journal_write_failure_keeps_memory_result_and_disables_trading(self):
        ctx = self.make_orders()
        self.submit(ctx, market_command(ctx, command_id="journalfail-1"))
        request_id = self.last_request_id(ctx)
        ctx.journal.close()
        self.deliver(ctx, request_id, status=10009, ticket=800, deal=801)
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "completed")
        self.assertEqual(ctx.session.attempts, 1)

        ctx.clock.advance(1.0)
        self.submit(ctx, market_command(ctx, command_id="journalfail-2"))
        rejected = ctx.origin.messages[-1]
        self.assertEqual(rejected["state"], "rejected")
        self.assertIn("READ_ONLY", rejected["error"])
        self.assertEqual(ctx.session.attempts, 1)

        ctx.service.status("journalfail-1", ctx.origin)
        self.assertTrue(ctx.service.wait_idle(2.0))
        self.assertEqual(ctx.origin.messages[-1]["state"], "completed")

    def test_intent_write_failure_does_not_send(self):
        ctx = self.make_orders()
        with mock.patch.object(
                ctx.journal, "append_intent",
                side_effect=JournalError("JOURNAL_IO", "fake intent failure")):
            self.submit(ctx, market_command(ctx, command_id="intentfail-1"))
        message = ctx.origin.messages[-1]
        self.assertEqual(message["state"], "rejected")
        self.assertIn("Could not flush durable intent", message["error"])
        self.assertEqual(ctx.session.attempts, 0)
        self.assertIsNone(ctx.journal.find("intentfail-1"))

    def test_journal_capacity_rejects_new_trades(self):
        ctx = self.make_orders(journal_max=1)
        self.submit(ctx, market_command(ctx, command_id="capacity-001"))
        request_id = self.last_request_id(ctx)
        self.deliver(ctx, request_id, status=10009)

        ctx.clock.advance(1.0)
        self.submit(ctx, market_command(ctx, command_id="capacity-002"))
        self.assertIn("Journal capacity reached", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 1)
        self.assertTrue(ctx.journal.capacity_full)
        self.assertFalse(ctx.journal.healthy)

        ctx.clock.advance(1.0)
        self.submit(ctx, market_command(ctx, command_id="capacity-003"))
        self.assertIn("Journal capacity reached", ctx.origin.messages[-1]["error"])
        self.assertEqual(ctx.session.attempts, 1)


if __name__ == "__main__":
    unittest.main()
