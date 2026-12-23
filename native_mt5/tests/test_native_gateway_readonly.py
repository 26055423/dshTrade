"""Offline checks for the native gateway's default read-only policy.

These tests never log in to a broker, never bind the production ports and never
send a trade record.  They pin the safety contract: without ``--enable-trading``
the gateway reports ``read_only=true`` and ``capabilities=[]`` and command
dispatch cannot reach a broker.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import native_gateway  # noqa: E402
from native_gateway import Gateway, GatewayOptions, _SessionServices  # noqa: E402

ACCOUNT_ID = "TEST-10001"
SERVER = "Tongpin-Test-Source"
EPOCH = "epoch-fixture"
INSTANCE = "instance-fixture"


class FakeManager:
    def __init__(self, instance_id: str = INSTANCE):
        self.instance_id = instance_id
        self._servers = {}
        self.listeners = []
        self.closed = 0

    def add_listener(self, listener) -> None:
        self.listeners.append(listener)

    def close(self) -> None:
        self.closed += 1


class FakeJournal:
    def __init__(self, healthy: bool = True):
        self.healthy = bool(healthy)

    def close(self) -> None:
        return None


class FakeSession:
    def __init__(self, *, connected: bool = True, margin_mode: str | None = "hedging",
                 account_read_only: bool = False, demo: bool = False):
        self._snapshot = {
            "connected": connected,
            "selected_symbol": "XAUUSD",
            "symbol": "XAUUSD",
            "server": SERVER,
            "epoch": EPOCH,
            "instance_id": INSTANCE,
            "account": {
                "login": ACCOUNT_ID if connected else "",
                "balance": 100000.0,
                "equity": 100000.0,
                "currency": "USD",
                "read_only": account_read_only,
            },
            "margin_mode": margin_mode,
            "demo": demo,
            "positions": [],
            "orders": [],
            "tick": None,
            "symbol_spec": None,
            "quote_sessions": None,
            "state_version": 1,
        }

    def snapshot(self) -> dict:
        return dict(self._snapshot)

    def touch(self) -> None:
        return None

    def is_alive(self) -> bool:
        return bool(self._snapshot.get("connected"))

    def symbols_page(self, offset, limit):
        return [], 0, False

    def find_symbol(self, name):
        return None

    def set_symbol(self, name):
        raise AssertionError("default read-only policy must not switch symbols in this test")

    def close(self) -> None:
        return None


class FakeHistory:
    def close(self) -> None:
        return None


class FakeOrder:
    def __init__(self):
        self.submitted = []

    def submit(self, message, connection):
        self.submitted.append(dict(message))

    def status(self, command_id, connection):
        return None

    def set_identity_provider(self, provider):
        return None

    def set_sender(self, *args):
        return None

    def set_state_observer(self, observer):
        return None

    def start(self):
        return None

    def close(self):
        return None


class FakeConnection:
    def __init__(self):
        self.messages = []
        self.ready = True
        self.closed = False
        self.connection_id = "fake-connection"

    def send_json(self, message: dict) -> bool:
        self.messages.append(dict(message))
        return True


def make_gateway(**options):
    options = dict(options)
    options.setdefault("login_port", 0)
    options.setdefault("ws_port", 0)
    manager = FakeManager()
    gateway = Gateway(GatewayOptions(**options), manager=manager)
    return gateway, manager


def attach_services(gateway, *, session=None, journal_healthy=True, order=None):
    service = _SessionServices(
        session=session or FakeSession(),
        history=FakeHistory(),
        journal=FakeJournal(journal_healthy),
        order=order or FakeOrder(),
        account_key="fixture-account-key",
    )
    gateway._services = service
    return service


class DefaultReadOnlyPolicyTests(unittest.TestCase):
    def test_cli_defaults_are_read_only_and_production_ports(self):
        args = native_gateway._parse_args([])
        self.assertEqual(args.login_port, 18910)
        self.assertEqual(args.ws_port, 18765)
        self.assertFalse(args.enable_trading)
        self.assertFalse(args.netting_manage)
        self.assertFalse(native_gateway.GatewayOptions().enable_trading)

    def test_connected_account_without_enable_trading_stays_read_only(self):
        gateway, manager = make_gateway()
        attach_services(gateway, session=FakeSession(account_read_only=False))
        policy = gateway.policy()
        self.assertTrue(policy["read_only"])
        self.assertEqual(policy["capabilities"], [])
        self.assertFalse(policy["trade_enabled"])
        self.assertFalse(policy["real_trading"])
        self.assertEqual(policy["block_reason"], "allow_trading")
        self.assertEqual(policy["account_id"], ACCOUNT_ID)
        self.assertEqual(policy["server"], SERVER)
        self.assertIn("symbols", policy["features"])
        self.assertIn("select_symbol", policy["features"])
        # Even a snapshot built by the gateway carries the read-only policy.
        message = gateway._snapshot_message(FakeSession().snapshot(), policy)
        self.assertEqual(message["type"], "snapshot")
        self.assertTrue(message["read_only"])
        self.assertEqual(message["capabilities"], [])
        self.assertEqual(message["account"]["login"], ACCOUNT_ID)

    def test_no_session_policy_is_read_only_with_no_capabilities(self):
        gateway, _manager = make_gateway()
        policy = gateway.policy()
        self.assertTrue(policy["read_only"])
        self.assertEqual(policy["capabilities"], [])
        self.assertFalse(policy["trade_enabled"])
        self.assertEqual(policy["block_reason"], "account")

    def test_explicit_enable_trading_still_requires_known_margin_and_healthy_journal(self):
        gateway, _manager = make_gateway(enable_trading=True)

        attach_services(gateway, session=FakeSession(margin_mode=None), journal_healthy=True)
        unknown_margin = gateway.policy()
        self.assertTrue(unknown_margin["read_only"])
        self.assertEqual(unknown_margin["capabilities"], [])
        self.assertEqual(unknown_margin["block_reason"], "margin_mode")

        attach_services(gateway, session=FakeSession(margin_mode="hedging"), journal_healthy=False)
        unhealthy = gateway.policy()
        self.assertTrue(unhealthy["read_only"])
        self.assertEqual(unhealthy["capabilities"], [])
        self.assertEqual(unhealthy["block_reason"], "journal")

        attach_services(gateway, session=FakeSession(margin_mode="hedging", account_read_only=True),
                        journal_healthy=True)
        account_blocked = gateway.policy()
        self.assertTrue(account_blocked["read_only"])
        self.assertEqual(account_blocked["capabilities"], [])
        self.assertEqual(account_blocked["block_reason"], "allow_trading")

        attach_services(gateway, session=FakeSession(margin_mode="hedging", account_read_only=False),
                        journal_healthy=True)
        enabled = gateway.policy()
        self.assertFalse(enabled["read_only"])
        self.assertTrue(enabled["trade_enabled"])
        self.assertTrue(enabled["capabilities"])

    def test_demo_account_is_never_marked_as_real_trading(self):
        gateway, _manager = make_gateway(enable_trading=True)
        attach_services(gateway, session=FakeSession(margin_mode="hedging", demo=True))
        policy = gateway.policy()
        self.assertFalse(policy["read_only"])
        self.assertTrue(policy["demo"])
        self.assertFalse(policy["real_trading"])

    def test_command_without_active_session_is_rejected_without_side_effects(self):
        gateway, _manager = make_gateway()
        connection = FakeConnection()
        gateway._handle_command(connection, {
            "type": "command",
            "command_id": "readonly-0001",
            "action": "market",
            "symbol": "XAUUSD",
            "volume": 0.01,
        })
        self.assertEqual(len(connection.messages), 1)
        result = connection.messages[0]
        self.assertEqual(result["type"], "command_result")
        self.assertEqual(result["command_id"], "readonly-0001")
        self.assertEqual(result["state"], "rejected")
        self.assertFalse(result["ok"])
        self.assertIn("READ_ONLY", result["error"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["capabilities"], [])


if __name__ == "__main__":
    unittest.main()
