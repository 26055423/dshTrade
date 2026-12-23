#!/usr/bin/env python3
"""Local gateway for the native MT5 client (18910 login + 18765 WebSocket).

The gateway owns one :class:`NativeSessionManager` shared by the 18910 login
page and the 18765 ``tongpin-local.v1`` WebSocket endpoint.  Pairing codes and
WebSocket tokens only live in memory; passwords are used once for the native
login and never written to disk, logs or responses.

The first version opens an automatically authorised pairing on a correct
8-digit code (the 18910 page is the local approval surface).  Trading stays
read-only unless the operator explicitly enables it and the account margin mode
is known.  All state changes are applied by the session actor; this module only
publishes snapshots, tick/bar pushes and dispatch results.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import secrets
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import native_ws  # noqa: E402
from native_history import (  # noqa: E402
    BarsRequest,
    HistoryError,
    HistoryService,
)
from native_orders import (  # noqa: E402
    CommandJournal,
    JournalError,
    OrderService,
    capabilities_for,
)
from native_session import NativeSessionManager, ServerConfig  # noqa: E402
from native_ws import WSConnection, WSError  # noqa: E402

PROTOCOL = "tongpin-local"
VERSION = 1
PRODUCT = "SyncTrade"
SUBPROTOCOL = "tongpin-local.v1"
FEATURES = ("symbols", "select_symbol")
GATEWAY_VERSION = "native-mt5/1.0"
DEFAULT_ORIGINS = frozenset((
    "https://sync-trade.top",
    "http://127.0.0.1:18900",
    "http://localhost:18900",
))
AUTH_FIELDS = ("token", "account_id", "server", "epoch")
AUTH_KEYS = frozenset(("type",) + AUTH_FIELDS)
PAIR_TTL_SEC = 120.0
PAIR_MAX_ATTEMPTS = 5
WS_IDLE_SEC = 90.0
PUBLISH_INTERVAL_SEC = 0.05


class PairingError(Exception):
    def __init__(self, code: str, message: str = ""):
        self.code = str(code)
        self.message = str(message) if message else self.code
        super().__init__(self.message)


class AuthError(Exception):
    def __init__(self, message: str = "Pair this local connection again"):
        self.code = "AUTH_REQUIRED"
        self.message = str(message)
        super().__init__(self.message)


class ProtocolError(Exception):
    def __init__(self, code: str, message: str, request_id: str = "",
                 fatal: bool = False):
        self.code = str(code)
        self.message = str(message)
        self.request_id = request_id if isinstance(request_id, str) else ""
        self.fatal = bool(fatal)
        super().__init__(self.message)


def _code8() -> str:
    return f"{secrets.randbelow(100_000_000):08d}"


def _json_dumps(message: dict) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


def _account_key(server: str, account_id: str) -> str:
    return hashlib.sha256(
        (str(server) + "\n" + str(account_id)).encode("utf-8")
    ).hexdigest()


def _default_state_dir() -> Path:
    return Path.home() / ".tongpin" / "native_mt5"


# ---------------------------------------------------------------------------
# Pairing / token / epoch
# ---------------------------------------------------------------------------


class PairingService:
    """Per-process pairing codes, 18765 tokens and paired connection state.

    A code is 8 decimal digits, valid for 120 seconds and allows at most five
    ``pair`` attempts.  A successful code issues a 64-hex token bound to one
    connection and the current ``(instance_id, epoch, account, server)``.
    Closing the WebSocket (paired or not) rotates the code; closing/replacing
    the native session clears everything.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        instance_id: str = "",
        ttl: float = PAIR_TTL_SEC,
        max_attempts: int = PAIR_MAX_ATTEMPTS,
        code_factory: Callable[[], str] | None = None,
    ):
        self._clock = clock
        self._instance_id = str(instance_id or "")
        self._ttl = float(ttl)
        self._max_attempts = max(1, int(max_attempts))
        self._code_factory = code_factory or _code8
        self._lock = threading.RLock()
        self._session = None
        self._code = ""
        self._code_expires = 0.0
        self._attempts = 0
        self._active_connection = None
        self._paired_connection = None
        self._token = ""
        self._epoch = ""
        self._account_id = ""
        self._server = ""

    # -- session lifecycle -------------------------------------------------
    def on_session_created(self, session) -> None:
        with self._lock:
            self._session = session
            self._paired_connection = None
            self._token = ""
            self._epoch = ""
            self._account_id = ""
            self._server = ""
            self._code = ""
            self._attempts = 0
            self._rotate_code_locked(self._clock())

    def on_session_closed(self) -> None:
        with self._lock:
            self._session = None
            self._paired_connection = None
            self._token = ""
            self._epoch = ""
            self._account_id = ""
            self._server = ""
            self._code = ""
            self._code_expires = 0.0
            self._attempts = 0

    # -- code helpers ------------------------------------------------------
    def _new_code_locked(self) -> str:
        try:
            value = str(self._code_factory())
        except Exception:
            value = ""
        if len(value) != 8 or not value.isdigit():
            value = _code8()
        return value

    def _rotate_code_locked(self, now: float) -> None:
        if self._paired_connection is not None:
            self._code = ""
            self._code_expires = 0.0
            self._attempts = 0
            return
        self._code = self._new_code_locked()
        self._code_expires = now + self._ttl
        self._attempts = 0

    def _live_session_locked(self):
        session = self._session
        if session is None:
            return None
        try:
            return session if session.is_alive() else None
        except Exception:
            return None

    # -- 18910 summary -----------------------------------------------------
    def summary(self) -> dict:
        now = self._clock()
        with self._lock:
            session = self._live_session_locked()
            if self._paired_connection is not None and session is not None:
                return {
                    "active": False,
                    "code": "",
                    "expires_at_ms": 0,
                    "expires_in_sec": 0,
                    "attempts_remaining": 0,
                    "state": "paired",
                    "paired": True,
                    "connection_id": None,
                }
            if session is None:
                return {
                    "active": False,
                    "code": "",
                    "expires_at_ms": 0,
                    "expires_in_sec": 0,
                    "attempts_remaining": 0,
                    "state": "none",
                    "paired": False,
                    "connection_id": None,
                }
            if not self._code or now >= self._code_expires:
                self._rotate_code_locked(now)
            locked = self._attempts >= self._max_attempts
            expires_ms = int(self._code_expires * 1000)
            remaining = max(0, int(math.ceil(self._code_expires - now)))
            return {
                "active": bool(self._code and now < self._code_expires),
                "code": self._code,
                "expires_at_ms": expires_ms,
                "expires_in_sec": remaining,
                "attempts_remaining": max(0, self._max_attempts - self._attempts),
                "state": "locked" if locked else "waiting",
                "paired": False,
                "connection_id": None,
            }

    # -- connection lifecycle ---------------------------------------------
    def note_connection(self, connection) -> None:
        with self._lock:
            self._active_connection = connection

    def current_connection(self):
        with self._lock:
            return self._paired_connection

    def is_paired_connection(self, connection) -> bool:
        with self._lock:
            return connection is not None and connection is self._paired_connection

    def on_connection_closed(self, connection) -> None:
        now = self._clock()
        with self._lock:
            was_active = connection is self._active_connection
            if was_active:
                self._active_connection = None
            if connection is self._paired_connection:
                self._paired_connection = None
                self._token = ""
                self._epoch = ""
                self._account_id = ""
                self._server = ""
            if (was_active and self._live_session_locked() is not None
                    and self._paired_connection is None):
                self._rotate_code_locked(now)

    # -- pair / auth -------------------------------------------------------
    def pair(self, connection, code) -> dict:
        if not isinstance(code, str):
            raise PairingError("PAIR_CODE", "A pairing code is 8 digits.")
        now = self._clock()
        with self._lock:
            session = self._live_session_locked()
            if session is None:
                raise PairingError("PAIR_LOCKED", "Native session is not active; sign in again.")
            if self._paired_connection is not None:
                raise PairingError(
                    "PAIR_REVOKE_REQUIRED",
                    "This connection already holds an authorization; disconnect first.",
                )
            if not self._code or now >= self._code_expires:
                self._rotate_code_locked(now)
            if self._attempts >= self._max_attempts:
                raise PairingError(
                    "PAIR_LOCKED",
                    "Too many pairing attempts; wait for a new code.",
                )
            self._attempts += 1
            correct = len(code) == 8 and secrets.compare_digest(
                code.encode("ascii", "ignore"), self._code.encode("ascii", "ignore")
            )
            if not correct:
                if self._attempts >= self._max_attempts:
                    raise PairingError(
                        "PAIR_LOCKED", "Too many pairing attempts; wait for a new code."
                    )
                raise PairingError("PAIR_CODE", "Pairing code is incorrect.")
            return self._issue_pair_locked(connection, session)

    def pair_authorized(self, connection, session) -> dict:
        """Authorize a WebSocket from an already authenticated native session.

        The chart page logs in through the local HTTP API, then presents that
        short-lived login token here. No 8-digit code is needed for this path.
        """
        with self._lock:
            live = self._live_session_locked()
            if live is None or live is not session:
                raise PairingError(
                    "PAIR_LOCKED", "Native session is not active; sign in again."
                )
            if self._paired_connection is not None:
                raise PairingError(
                    "PAIR_REVOKE_REQUIRED",
                    "This connection already holds an authorization; disconnect first.",
                )
            return self._issue_pair_locked(connection, session)

    def _issue_pair_locked(self, connection, session) -> dict:
        snapshot = session.snapshot()
        account = snapshot.get("account") if isinstance(snapshot, dict) else None
        account_id = str((account or {}).get("login") or "")
        server = str(snapshot.get("server") or "") if isinstance(snapshot, dict) else ""
        epoch = str(snapshot.get("epoch") or "") if isinstance(snapshot, dict) else ""
        if not account_id or not server or not epoch:
            raise PairingError(
                "PAIR_LOCKED", "Account identity is not ready; sign in again."
            )
        token = secrets.token_hex(32)
        self._paired_connection = connection
        self._token = token
        self._epoch = epoch
        self._account_id = account_id
        self._server = server
        self._code = ""
        self._code_expires = 0.0
        self._attempts = 0
        return {
            "token": token,
            "epoch": epoch,
            "account_id": account_id,
            "server": server,
        }

    def validate(self, connection, message: dict, *, require_ready: bool = True) -> dict:
        with self._lock:
            session = self._live_session_locked()
            if (
                connection is None
                or connection is not self._paired_connection
                or session is None
                or not self._token
                or (require_ready and not bool(getattr(connection, "ready", False)))
            ):
                raise AuthError()
            token = message.get("token")
            if not isinstance(token, str) or not secrets.compare_digest(token, self._token):
                raise AuthError()
            if str(message.get("account_id")) != self._account_id:
                raise AuthError()
            if str(message.get("server")) != self._server:
                raise AuthError()
            if str(message.get("epoch")) != self._epoch:
                raise AuthError()
            try:
                session_epoch = str(session.epoch)
            except Exception:
                session_epoch = ""
            if session_epoch != self._epoch:
                raise AuthError()
            try:
                session.touch()
            except Exception:
                pass
            return {
                "token": self._token,
                "account_id": self._account_id,
                "server": self._server,
                "epoch": self._epoch,
            }

    def is_current(self, connection, expected_epoch: str | None = None) -> bool:
        with self._lock:
            session = self._live_session_locked()
            if (
                connection is None
                or connection is not self._paired_connection
                or session is None
                or not self._token
                or not bool(getattr(connection, "ready", False))
            ):
                return False
            try:
                if str(session.epoch) != self._epoch:
                    return False
            except Exception:
                return False
            if expected_epoch is not None and str(expected_epoch) != self._epoch:
                return False
            return True

    def revoke_connection(self, connection) -> None:
        with self._lock:
            if connection is self._paired_connection:
                self._paired_connection = None
                self._token = ""
                self._epoch = ""
                self._account_id = ""
                self._server = ""

    def revoke(self, reason: str = "") -> None:
        with self._lock:
            self._paired_connection = None
            self._active_connection = None
            self._token = ""
            self._epoch = ""
            self._account_id = ""
            self._server = ""
            self._code = ""
            self._code_expires = 0.0
            self._attempts = 0


# ---------------------------------------------------------------------------
# WebSocket connection wrapper
# ---------------------------------------------------------------------------


class GatewayConnection:
    """The origin object shared by dispatch and :class:`OrderService`."""

    def __init__(self, ws: WSConnection, connection_id: str):
        self.ws = ws
        self.connection_id = connection_id
        self.ready = False
        self.paired = False
        self.epoch = ""
        self.account_id = ""
        self.server = ""
        self._lock = threading.Lock()
        self._closed = False
        self.snapshot_event = threading.Event()
        self.bars_pending: dict[str, object] = {}
        self.last_tick_version = -1
        self.last_tick_sent = 0.0
        self.live_versions: dict[str, int] = {}
        self.live_sent: dict[str, float] = {}
        self.last_snapshot_time = 0.0
        self.last_snapshot_version = -1
        self.last_symbol = ""

    @property
    def closed(self) -> bool:
        return self._closed or self.ws.closed

    def send_json(self, message: dict) -> bool:
        if self._closed:
            return False
        try:
            text = _json_dumps(message)
        except (TypeError, ValueError):
            return False
        try:
            ok = self.ws.queue_text(text)
        except Exception:
            ok = False
        if not ok:
            self.ready = False
        return bool(ok)

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        self.ready = False
        try:
            self.ws.close(code, reason)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Session service bundle
# ---------------------------------------------------------------------------


@dataclass
class _SessionServices:
    session: object
    history: HistoryService
    journal: CommandJournal
    order: OrderService
    account_key: str


@dataclass
class GatewayOptions:
    login_port: int = 18910
    ws_port: int = 18765
    allowed_origins: set[str] | frozenset[str] = field(
        default_factory=lambda: set(DEFAULT_ORIGINS)
    )
    enable_trading: bool = False
    initial_history_prefetch: bool = True
    state_dir: Path | None = None
    idle_seconds: int = 1200
    tick_push_ms: int = 100
    bar_push_ms: int = 100
    snapshot_interval_sec: float = 1.0
    ws_idle_timeout: float = WS_IDLE_SEC
    servers_path: Path = ROOT / "native_servers.json"
    margin_mode: str | None = None
    account_mode: str | None = None
    account_currency: str | None = None
    default_symbol: str | None = None
    netting_manage: bool = False
    pair_confirm: bool = False
    clock: Callable[[], float] | None = None
    code_factory: Callable[[], str] | None = None


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------


class Gateway:
    """Owns the shared manager, services, pairing and both local endpoints."""

    def __init__(self, options: GatewayOptions | None = None, *,
                 manager: NativeSessionManager | None = None,
                 session_factory=None,
                 clock: Callable[[], float] | None = None,
                 code_factory: Callable[[], str] | None = None):
        self.options = options or GatewayOptions()
        self._clock = clock or self.options.clock or time.time
        self._public_servers: list[dict] = []
        if manager is None:
            manager = self._build_manager(session_factory)
        else:
            try:
                rows = getattr(manager, "_servers", None) or {}
                self._public_servers = [
                    {
                        "id": row.id,
                        "label": row.label,
                        "server": row.server,
                        "address": f"{row.host}:{row.port}",
                    }
                    for row in rows.values()
                ]
            except Exception:
                self._public_servers = []
        self.manager = manager
        self.instance_id = str(manager.instance_id)
        self.pairing = PairingService(
            clock=self._clock,
            instance_id=self.instance_id,
            code_factory=code_factory or self.options.code_factory,
        )
        self._state_dir = Path(self.options.state_dir) if self.options.state_dir else _default_state_dir()
        self._services_lock = threading.RLock()
        self._services: _SessionServices | None = None
        self._active_lock = threading.Lock()
        self._active_connection: GatewayConnection | None = None
        self._publish_lock = threading.RLock()
        self._stop = threading.Event()
        self._started = False
        self._stopping = False
        self._login_server = None
        self._login_thread: threading.Thread | None = None
        self._ws_sock: socket.socket | None = None
        self._ws_thread: threading.Thread | None = None
        self._publisher_thread: threading.Thread | None = None
        self._login_port = int(self.options.login_port)
        self._ws_port = int(self.options.ws_port)
        self._connection_seq = 0
        self._connection_seq_lock = threading.Lock()
        self.manager.add_listener(self)

    # -- construction helper ----------------------------------------------
    def _build_manager(self, session_factory=None) -> NativeSessionManager:
        import native_web  # lazy: avoids a module import cycle at startup

        rows = native_web.load_servers(Path(self.options.servers_path))
        self._public_servers = [
            native_web.public_server(row) for row in rows.values()
        ]
        for row in rows.values():
            if self.options.margin_mode is not None:
                row["margin_mode"] = self.options.margin_mode
            if self.options.account_mode is not None:
                row["account_mode"] = self.options.account_mode
            if self.options.account_currency is not None:
                row["account_currency"] = self.options.account_currency
            if self.options.default_symbol is not None:
                row["default_symbol"] = self.options.default_symbol
        # ServerConfig validation is deliberately run here so a malformed
        # mapping fails before any listener or port is created.
        servers = {
            key: row if isinstance(row, ServerConfig) else ServerConfig.from_mapping(row)
            for key, row in rows.items()
        }
        return NativeSessionManager(
            servers,
            clock=self._clock,
            idle_seconds=self.options.idle_seconds,
            session_factory=session_factory,
        )

    # -- public properties -------------------------------------------------
    @property
    def login_port(self) -> int:
        return self._login_port

    @property
    def ws_port(self) -> int:
        return self._ws_port

    @property
    def login_url(self) -> str:
        return f"http://127.0.0.1:{self._login_port}/"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self._ws_port}/ws"

    def pairing_summary(self) -> dict:
        return self.pairing.summary()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        if self._stopping:
            raise RuntimeError("gateway is stopping")
        import native_web

        login_server = None
        ws_sock = None
        try:
            login_server = native_web.create_http_server(
                self.options.login_port, self.manager, self.pairing,
                public_servers=self._public_servers,
                allowed_origins=self.options.allowed_origins,
            )
            self._login_port = int(login_server.server_address[1])
            ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            ws_sock.bind(("127.0.0.1", int(self.options.ws_port)))
            ws_sock.listen(8)
            ws_sock.settimeout(0.3)
            self._ws_port = int(ws_sock.getsockname()[1])
            self._login_server = login_server
            self._ws_sock = ws_sock
            self._login_thread = threading.Thread(
                target=login_server.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="native-web-http",
                daemon=True,
            )
            self._login_thread.start()
            self._ws_thread = threading.Thread(
                target=self._accept_loop, name="native-ws-accept", daemon=True
            )
            self._ws_thread.start()
            self._publisher_thread = threading.Thread(
                target=self._publish_loop, name="native-gateway-publish", daemon=True
            )
            self._publisher_thread.start()
            self._started = True
        except Exception:
            try:
                if ws_sock is not None:
                    ws_sock.close()
            except OSError:
                pass
            if login_server is not None:
                try:
                    login_server.server_close()
                except Exception:
                    pass
            self._login_server = None
            self._ws_sock = None
            raise

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._stop.set()
        ws_sock = self._ws_sock
        self._ws_sock = None
        if ws_sock is not None:
            try:
                ws_sock.close()
            except OSError:
                pass
        connection = self._active_connection
        if connection is not None:
            connection.close(1001, "gateway stopping")
        login_server = self._login_server
        self._login_server = None
        if login_server is not None:
            try:
                login_server.shutdown()
            except Exception:
                pass
            try:
                login_server.server_close()
            except Exception:
                pass
        for thread in (
            self._publisher_thread,
            self._ws_thread,
            self._login_thread,
        ):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        try:
            self.manager.close()
        except Exception:
            pass
        self._stop_services()
        if connection is not None:
            try:
                connection.ws.join(1.0)
            except Exception:
                pass
        self._active_connection = None
        self._started = False

    # -- manager listener --------------------------------------------------
    def on_session_created(self, session) -> None:
        self._start_services(session)

    def on_session_closed(self, session=None) -> None:
        service = self._services
        if service is not None and (session is None or service.session is session):
            self._stop_services()
        self.pairing.on_session_closed()
        self._revoke_active_connection()

    def _start_services(self, session) -> None:
        with self._services_lock:
            if self._services is not None and self._services.session is session:
                return
        # A new login replaces any old authorization even if the old session
        # close notification raced with this event.
        old = self._active_connection
        if old is not None and old.ready:
            self._revoke_connection(old)
        self._stop_services()
        self.pairing.on_session_created(session)
        try:
            session.touch()
        except Exception:
            pass

        history = HistoryService(session, clock=self._clock)
        history.start()
        try:
            selected = session.snapshot().get("selected_symbol")
        except Exception:
            selected = None
        if isinstance(selected, str) and selected:
            try:
                history.set_symbol(selected)
            except Exception:
                pass
            if self.options.initial_history_prefetch:
                try:
                    history.prefetch(selected)
                except Exception:
                    pass

        snapshot = session.snapshot()
        account = snapshot.get("account") or {}
        account_id = str(account.get("login") or "")
        server = str(snapshot.get("server") or "")
        key = _account_key(server, account_id)
        journal = CommandJournal(
            self._state_dir / f"commands-{key}.journal", key, clock=self._clock
        )
        try:
            journal.open()
        except JournalError:
            # Policy will keep trading disabled; the service still answers
            # command_status/not_found without ever sending a trade.
            pass
        policy = self._policy_fields(snapshot, journal.healthy)
        order = OrderService(
            session,
            journal,
            trading_enabled=bool(self.options.enable_trading),
            clock=self._clock,
            capabilities=policy["capabilities"],
            margin_mode=(snapshot.get("margin_mode")
                         if snapshot.get("margin_mode") in ("hedging", "netting")
                         else None),
            netting_manage=bool(self.options.netting_manage),
        )
        order.set_identity_provider(self.identity)
        order.set_sender(self.pairing.current_connection, self.pairing)
        order.set_state_observer(self._request_snapshot)
        order.start()
        session.set_quote_observer(history.on_quote)
        session.set_trade_result_observer(order.on_trade_result)
        # A native close must reach the order worker immediately (queue put).
        session.add_close_observer(
            lambda reason="", _order=order: _order.on_native_disconnect(str(reason or ""))
        )
        with self._services_lock:
            self._services = _SessionServices(
                session=session,
                history=history,
                journal=journal,
                order=order,
                account_key=key,
            )

    def _stop_services(self) -> None:
        with self._services_lock:
            service = self._services
            self._services = None
        if service is None:
            return
        try:
            service.history.close()
        except Exception:
            pass
        try:
            service.order.close()
        except Exception:
            pass
        try:
            service.journal.close()
        except Exception:
            pass

    def _services_for(self, session=None) -> _SessionServices | None:
        with self._services_lock:
            service = self._services
        if service is None:
            return None
        if session is not None and service.session is not session:
            return None
        return service

    # -- policy / identity -------------------------------------------------
    def _policy_fields(self, snapshot: dict, journal_healthy: bool) -> dict:
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        account = snapshot.get("account") if isinstance(snapshot.get("account"), Mapping) else {}
        account_id = str(account.get("login") or "")
        server = str(snapshot.get("server") or "")
        epoch = str(snapshot.get("epoch") or "")
        symbol = str(snapshot.get("selected_symbol") or snapshot.get("symbol") or "")
        margin_mode = snapshot.get("margin_mode")
        if margin_mode not in ("hedging", "netting"):
            margin_mode = None
        demo = bool(snapshot.get("demo"))
        hedging = margin_mode == "hedging"
        netting_manage = bool(self.options.netting_manage) if margin_mode == "netting" else False
        offset = snapshot.get("server_offset_sec")
        if isinstance(offset, bool) or not isinstance(offset, (int, float)):
            offset = 0
        else:
            offset = int(offset)
        read_only = True
        block_reason = "account"
        capabilities: list[str] = []
        connected = bool(snapshot.get("connected")) and bool(account_id)
        if not connected:
            read_only, block_reason = True, "account"
        elif not self.options.enable_trading:
            read_only, block_reason = True, "allow_trading"
        elif bool(account.get("read_only")):
            read_only, block_reason = True, "allow_trading"
        elif not journal_healthy:
            read_only, block_reason = True, "journal"
        elif margin_mode not in ("hedging", "netting"):
            read_only, block_reason = True, "margin_mode"
        else:
            capabilities = capabilities_for(
                trading_enabled=True,
                hedging=hedging,
                netting_manage=netting_manage,
                pending_enabled=True,
            )
            if capabilities:
                read_only, block_reason = False, ""
            else:
                read_only, block_reason = True, "margin_mode"
        trade_enabled = not read_only
        return {
            "product": PRODUCT,
            "features": list(FEATURES),
            "instance_id": self.instance_id,
            "account_id": account_id,
            "server": server,
            "epoch": epoch,
            "symbol": symbol,
            "demo": demo,
            "hedging": hedging,
            "netting_manage": netting_manage,
            "unrestricted": False,
            "quota_unrestricted": True,
            "real_no_caps": trade_enabled,
            "block_reason": block_reason,
            "real_trading": bool(trade_enabled and not demo),
            "read_only": read_only,
            "trade_enabled": trade_enabled,
            "capabilities": capabilities,
            "server_offset_sec": offset,
            "account_key": _account_key(server, account_id),
        }

    def policy(self) -> dict:
        service = self._services_for()
        if service is None:
            snapshot: dict = {}
            journal_healthy = False
        else:
            try:
                snapshot = dict(service.session.snapshot())
            except Exception:
                snapshot = {}
            journal_healthy = bool(service.journal.healthy)
        return self._policy_fields(snapshot, journal_healthy)

    def identity(self) -> dict:
        return dict(self.policy())

    # -- snapshot construction --------------------------------------------
    @staticmethod
    def _public_position(row) -> dict | None:
        if not isinstance(row, Mapping):
            return None
        side = row.get("side")
        if side not in ("buy", "sell"):
            kind = row.get("kind")
            side = "buy" if kind == 0 else "sell" if kind == 1 else "buy"
        return {
            "ticket": str(row.get("ticket") or ""),
            "symbol": str(row.get("symbol") or ""),
            "side": side,
            "volume": row.get("volume"),
            "price_open": row.get("price_open"),
            "sl": row.get("sl"),
            "tp": row.get("tp"),
            "profit": row.get("profit"),
            "magic": str(row.get("magic", 0)),
            "comment": row.get("comment") or "",
        }

    @staticmethod
    def _public_order(row) -> dict | None:
        if not isinstance(row, Mapping):
            return None
        return {
            "ticket": str(row.get("ticket") or ""),
            "symbol": str(row.get("symbol") or ""),
            "type": str(row.get("type") or ""),
            "volume": row.get("volume"),
            "price": row.get("price"),
            "stop_limit": row.get("stop_limit"),
            "sl": row.get("sl"),
            "tp": row.get("tp"),
            "magic": str(row.get("magic", 0)),
            "comment": row.get("comment") or "",
        }

    def _snapshot_message(self, snapshot: dict, policy: dict) -> dict:
        raw_account = snapshot.get("account") if isinstance(snapshot.get("account"), Mapping) else {}
        account = {
            "login": str(raw_account.get("login") or ""),
            "server": policy["server"],
            "balance": raw_account.get("balance"),
            "credit": raw_account.get("credit"),
            "leverage": raw_account.get("leverage"),
            "read_only": bool(raw_account.get("read_only")),
        }
        for key in ("equity", "margin", "free_margin", "profit", "currency"):
            if key in raw_account and raw_account[key] is not None:
                account[key] = raw_account[key]
        positions = [
            row for row in (self._public_position(item)
                            for item in (snapshot.get("positions") or [])[:500])
            if row is not None
        ]
        orders = [
            row for row in (self._public_order(item)
                            for item in (snapshot.get("orders") or [])[:500])
            if row is not None
        ]
        tick = snapshot.get("tick")
        symbol = policy["symbol"]
        if not isinstance(tick, Mapping) or tick.get("symbol") != symbol:
            tick = None
        message = {
            "type": "snapshot",
            "quote_sessions": snapshot.get("quote_sessions"),
            "symbol_spec": snapshot.get("symbol_spec"),
            "account": account,
            "positions": positions,
            "orders": orders,
            "tick": dict(tick) if tick is not None else None,
            "bars": {},
            "server_time_ms": int(self._clock() * 1000),
        }
        message.update(policy)
        return message

    def _send_snapshot(self, connection: GatewayConnection,
                       snapshot: dict | None = None,
                       policy: dict | None = None) -> bool:
        service = self._services_for()
        if service is None:
            return False
        with self._publish_lock:
            if snapshot is None:
                try:
                    snapshot = dict(service.session.snapshot())
                except Exception:
                    return False
            if policy is None:
                policy = self._policy_fields(snapshot, bool(service.journal.healthy))
            message = self._snapshot_message(snapshot, policy)
            ok = self._send_json(connection, message)
            if ok:
                connection.last_snapshot_time = time.monotonic()
                connection.last_snapshot_version = snapshot.get("state_version", -1)
                connection.snapshot_event.clear()
            return ok

    def _symbol_selected_message(self, symbol: str, request_id: str,
                                 policy: dict, snapshot: dict) -> dict:
        message = {
            "type": "symbol_selected",
            "request_id": request_id,
            "symbol": symbol,
            "quote_sessions": snapshot.get("quote_sessions"),
            "server_time_ms": int(self._clock() * 1000),
        }
        message.update(policy)
        return message

    def _bars_message(self, result) -> dict:
        policy = self.policy()
        message = {
            "type": "bars",
            "request_id": result.request_id,
            "symbol": result.symbol,
            "tf": result.tf,
            "bars": result.bars,
            "server_time_ms": int(self._clock() * 1000),
        }
        message.update(policy)
        if result.range is not None:
            message["range"] = {
                "from_server": int(result.range[0]),
                "to_server": int(result.range[1]),
            }
            message["time_basis"] = "broker_server"
            message["confirmed_empty"] = bool(result.confirmed_empty)
        if bool(getattr(result, "partial", False)):
            message["partial"] = True
        return message

    # -- sending helpers ---------------------------------------------------
    def _send_json(self, connection: GatewayConnection | None, message: dict) -> bool:
        if connection is None:
            return False
        try:
            return bool(connection.send_json(message))
        except Exception:
            return False

    def _send_error(self, connection: GatewayConnection, code: str, message: str,
                    request_id: str | None = None) -> bool:
        payload = {"type": "error", "code": str(code), "error": str(message)}
        if request_id is not None:
            payload["request_id"] = request_id if isinstance(request_id, str) else ""
        return self._send_json(connection, payload)

    def _request_snapshot(self) -> None:
        connection = self._active_connection
        if connection is not None:
            connection.snapshot_event.set()

    # -- connection management --------------------------------------------
    def _next_connection_id(self) -> str:
        with self._connection_seq_lock:
            self._connection_seq += 1
            return f"c{self._connection_seq}-{secrets.token_hex(4)}"

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._ws_sock
            if sock is None:
                return
            try:
                client, _address = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                client.settimeout(5.0)
            except OSError:
                try:
                    client.close()
                except OSError:
                    pass
                continue
            with self._active_lock:
                active = self._active_connection
                busy = active is not None and not active.closed
            if busy:
                native_ws.send_http_error(
                    client, 503, "Service Unavailable",
                    "Only one local connection is allowed",
                )
                continue
            expected_host = f"127.0.0.1:{self._ws_port}"
            try:
                rest = native_ws.accept_websocket(
                    client,
                    expected_host=expected_host,
                    allowed_origins=set(self.options.allowed_origins),
                    subprotocol=SUBPROTOCOL,
                    timeout=5.0,
                )
            except WSError:
                continue
            except Exception:
                try:
                    client.close()
                except OSError:
                    pass
                continue
            if self._stop.is_set():
                try:
                    client.close()
                except OSError:
                    pass
                continue
            ws = WSConnection(client, initial=rest, idle_timeout=self.options.ws_idle_timeout)
            connection = GatewayConnection(ws, self._next_connection_id())
            with self._active_lock:
                self._active_connection = connection
            self.pairing.note_connection(connection)
            thread = threading.Thread(
                target=self._handle_connection,
                args=(connection,),
                name="native-ws-connection",
                daemon=True,
            )
            thread.start()

    def _handle_connection(self, connection: GatewayConnection) -> None:
        try:
            connection.ws.start_writer()
            hello = {
                "type": "hello",
                "protocol": PROTOCOL,
                "version": VERSION,
                "ea_version": GATEWAY_VERSION,
                "instance_id": self.instance_id,
                "pairing_required": True,
                "product": PRODUCT,
                "features": list(FEATURES),
                "server_time_ms": int(self._clock() * 1000),
            }
            self._send_json(connection, hello)
            while not self._stop.is_set():
                try:
                    text = connection.ws.read_text(timeout=self.options.ws_idle_timeout)
                except WSError as error:
                    try:
                        connection.ws.close(error.code, "")
                    except Exception:
                        pass
                    break
                except (OSError, ConnectionError):
                    break
                if text is None:
                    break
                try:
                    keep = self._handle_text(connection, text)
                except AuthError:
                    self._send_error(connection, "AUTH_REQUIRED",
                                     "Pair this local connection again")
                    connection.close(1008, "auth required")
                    break
                except ProtocolError as error:
                    self._send_error(connection, error.code, error.message,
                                     error.request_id)
                    if error.fatal:
                        connection.close(1008, "protocol error")
                        break
                except Exception:
                    # Never echo exception text: it may contain wire/account
                    # details.  Close rather than risk an inconsistent state.
                    self._send_error(connection, "INTERNAL", "Local gateway error")
                    connection.close(1011, "internal error")
                    break
                if not keep:
                    break
        finally:
            self._finish_connection(connection)

    def _finish_connection(self, connection: GatewayConnection) -> None:
        connection.ready = False
        connection.paired = False
        with connection._lock:
            pending = list(connection.bars_pending.values())
            connection.bars_pending.clear()
        for future in pending:
            try:
                future.cancel()
            except Exception:
                pass
        try:
            connection.ws.close()
        except Exception:
            pass
        try:
            connection.ws.join(1.0)
        except Exception:
            pass
        try:
            self.pairing.on_connection_closed(connection)
        except Exception:
            pass
        with self._active_lock:
            if self._active_connection is connection:
                self._active_connection = None

    def _revoke_connection(self, connection: GatewayConnection) -> None:
        if connection is None:
            return
        was_paired = self.pairing.is_paired_connection(connection)
        connection.ready = False
        if was_paired:
            self._send_json(connection, {"type": "revoked"})
        else:
            self._send_error(connection, "SESSION_CLOSED",
                             "Native session closed; reconnect and pair again")
        try:
            connection.close(1000, "")
        except Exception:
            pass

    def _revoke_active_connection(self) -> None:
        connection = self._active_connection
        if connection is not None:
            self._revoke_connection(connection)

    # -- protocol input ----------------------------------------------------
    @staticmethod
    def _pairs_no_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ProtocolError("FIELDS", "Duplicate JSON field", fatal=True)
            result[key] = value
        return result

    @staticmethod
    def _reject_constant(_text):
        raise ProtocolError("FIELDS", "Non-finite numbers are not allowed", fatal=True)

    def _decode_message(self, text: str) -> dict:
        try:
            message = json.loads(
                text,
                object_pairs_hook=self._pairs_no_duplicates,
                parse_constant=self._reject_constant,
            )
        except ProtocolError:
            raise
        except (ValueError, TypeError):
            raise ProtocolError("JSON", "Message is not valid JSON", fatal=True) from None
        if not isinstance(message, dict):
            raise ProtocolError("TYPE", "Request must be a JSON object", fatal=True)
        for value in message.values():
            if isinstance(value, (dict, list)):
                raise ProtocolError(
                    "FIELDS", "Request fields must be flat primitive values", fatal=True
                )
            if isinstance(value, float) and not math.isfinite(value):
                raise ProtocolError(
                    "FIELDS", "Non-finite numbers are not allowed", fatal=True
                )
        return message

    @staticmethod
    def _request_id(message: dict):
        value = message.get("request_id")
        return value if isinstance(value, str) else None

    def _validate_fields(self, message: dict, allowed: set[str] | frozenset[str],
                         kind: str) -> None:
        extra = set(message) - set(allowed)
        if extra:
            raise ProtocolError(
                "FIELDS", f"Unknown field in {kind} request",
                request_id=self._request_id(message) or "",
            )

    def _handle_text(self, connection: GatewayConnection, text: str) -> bool:
        message = self._decode_message(text)
        kind = message.get("type")
        if not isinstance(kind, str) or not kind:
            raise ProtocolError("TYPE", "Missing message type", fatal=True)
        if kind == "pair":
            return self._handle_pair(connection, message)
        # Every other request must be authenticated.
        self.pairing.validate(connection, message)
        if kind == "snapshot" or kind == "subscribe":
            self._validate_fields(message, AUTH_KEYS, kind)
            self._send_snapshot(connection)
        elif kind == "ping":
            self._validate_fields(message, AUTH_KEYS | {"request_id"}, "ping")
            request_id = message.get("request_id")
            if request_id is not None and not isinstance(request_id, str):
                raise ProtocolError("FIELDS", "request_id must be a string")
            pong = {"type": "pong", "server_time_ms": int(self._clock() * 1000)}
            if request_id is not None:
                pong["request_id"] = request_id
            self._send_json(connection, pong)
        elif kind == "bars":
            self._handle_bars(connection, message)
        elif kind == "symbols":
            self._handle_symbols(connection, message)
        elif kind == "select_symbol":
            self._handle_select_symbol(connection, message)
        elif kind == "history":
            self._handle_history(connection, message)
        elif kind == "command":
            self._handle_command(connection, message)
        elif kind == "command_status":
            self._handle_command_status(connection, message)
        elif kind == "disconnect":
            self._validate_fields(message, AUTH_KEYS, "disconnect")
            self.pairing.revoke_connection(connection)
            return False
        else:
            raise ProtocolError("TYPE", "Unknown message type", fatal=False)
        return True

    # -- pairing -----------------------------------------------------------
    def _handle_pair(self, connection: GatewayConnection, message: dict) -> bool:
        if connection.ready or self.pairing.is_paired_connection(connection):
            self._send_error(connection, "PAIR_REVOKE_REQUIRED",
                             "This connection already holds an authorization.")
            return True
        if "token" in message:
            self._validate_fields(message, {"type", "token"}, "pair")
            token = message.get("token")
            if not isinstance(token, str) or not token:
                self._send_error(connection, "PAIR_TOKEN",
                                 "本机券商登录会话无效，请在交易台重新登录券商。")
                return True
            try:
                session = self.manager.state(token)
            except KeyError:
                self._send_error(connection, "PAIR_TOKEN",
                                 "本机券商登录会话已过期，请在交易台重新登录券商。")
                return True
            try:
                context = self.pairing.pair_authorized(connection, session)
            except PairingError as error:
                self._send_error(connection, error.code, error.message)
                return True
            return self._complete_pairing(connection, context)

        self._validate_fields(message, {"type", "code"}, "pair")
        code = message.get("code")
        try:
            context = self.pairing.pair(connection, code)
        except PairingError as error:
            self._send_error(connection, error.code, error.message)
            return True
        return self._complete_pairing(connection, context)

    def _complete_pairing(self, connection: GatewayConnection, context: dict) -> bool:
        connection.paired = True
        connection.epoch = context["epoch"]
        connection.account_id = context["account_id"]
        connection.server = context["server"]
        policy = self.policy()
        paired = {"type": "paired", "token": context["token"],
                  "ea_version": GATEWAY_VERSION}
        paired.update(policy)
        self._send_json(connection, paired)
        self._send_snapshot(connection)
        connection.ready = True
        connection.snapshot_event.clear()
        self._reset_connection_tracking(connection)
        return True

    def _reset_connection_tracking(self, connection: GatewayConnection) -> None:
        connection.last_tick_version = -1
        connection.last_tick_sent = 0.0
        connection.live_versions.clear()
        connection.live_sent.clear()
        connection.last_symbol = ""
        connection.last_snapshot_time = 0.0
        connection.last_snapshot_version = -1

    # -- bars --------------------------------------------------------------
    def _handle_bars(self, connection: GatewayConnection, message: dict) -> None:
        allowed = AUTH_KEYS | {"request_id", "symbol", "tf", "limit",
                               "from_server", "to_server"}
        self._validate_fields(message, allowed, "bars")
        request_id = message.get("request_id")
        service = self._services_for()
        if service is None:
            self._send_error(connection, "HISTORY_UNAVAILABLE",
                             "Native session is not active",
                             request_id if isinstance(request_id, str) else "")
            return
        request = BarsRequest(
            request_id=request_id,
            symbol=message.get("symbol"),
            tf=message.get("tf"),
            limit=message.get("limit"),
            from_server=message.get("from_server"),
            to_server=message.get("to_server"),
        )
        try:
            future = service.history.submit_bars(request)
        except HistoryError as error:
            rid = request_id if isinstance(request_id, str) else ""
            self._send_error(connection, error.code, error.message, rid)
            return
        key = request_id if isinstance(request_id, str) else f"<{id(future)}>"
        with connection._lock:
            connection.bars_pending[key] = future
        future.add_done_callback(
            lambda done, _conn=connection, _key=key: self._bars_done(_conn, _key, done)
        )

    def _bars_done(self, connection: GatewayConnection, key: str, future) -> None:
        with connection._lock:
            tracked = connection.bars_pending.pop(key, None)
        if tracked is None:
            return
        if future.cancelled():
            return
        if not connection.ready or connection.closed or not self.pairing.is_current(connection):
            return
        try:
            result = future.result()
        except HistoryError as error:
            self._send_error(connection, error.code, error.message, key)
            return
        except Exception:
            self._send_error(connection, "HISTORY_UNAVAILABLE",
                             "MT5 history is not ready for this range", key)
            return
        if result.range is None:
            try:
                current = None
                service = self._services_for()
                if service is not None:
                    snapshot = service.session.snapshot()
                    current = snapshot.get("selected_symbol") or snapshot.get("symbol")
            except Exception:
                current = None
            if current and result.symbol != current:
                self._send_error(connection, "SYMBOL_CHANGED",
                                 "Symbol changed while loading bars", key)
                return
        self._send_json(connection, self._bars_message(result))

    def _cancel_pending_bars(self, connection: GatewayConnection, request_ids=None) -> None:
        with connection._lock:
            keys = list(connection.bars_pending)
            if request_ids is not None:
                keys = [key for key in keys if key in request_ids]
            pending = [(key, connection.bars_pending.pop(key)) for key in keys]
        for key, future in pending:
            try:
                future.cancel()
            except Exception:
                pass
            self._send_error(connection, "SYMBOL_CHANGED",
                             "Symbol changed while loading bars", key)

    # -- symbols -----------------------------------------------------------
    def _handle_symbols(self, connection: GatewayConnection, message: dict) -> None:
        self._validate_fields(
            message, AUTH_KEYS | {"request_id", "offset", "limit"}, "symbols"
        )
        request_id = message.get("request_id")
        offset = message.get("offset")
        limit = message.get("limit")
        if (
            not isinstance(request_id, str)
            or not request_id
            or len(request_id) > 80
            or isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > 200
        ):
            self._send_error(connection, "SYMBOLS_REQUEST",
                             "Expected request_id and offset>=0, limit 1..200",
                             request_id if isinstance(request_id, str) else "")
            return
        service = self._services_for()
        if service is None:
            self._send_error(connection, "SYMBOLS_REQUEST",
                             "Native session is not active", request_id)
            return
        try:
            rows, total, has_more = service.session.symbols_page(offset, limit)
        except Exception:
            self._send_error(connection, "SYMBOLS_REQUEST",
                             "Symbol list is unavailable", request_id)
            return
        if offset > total:
            self._send_error(connection, "SYMBOLS_REQUEST",
                             "offset is past the end of the symbol list", request_id)
            return
        next_offset = offset + len(rows)
        self._send_json(connection, {
            "type": "symbols",
            "request_id": request_id,
            "symbols": rows,
            "next_offset": next_offset,
            "has_more": bool(has_more),
        })

    def _handle_select_symbol(self, connection: GatewayConnection,
                              message: dict) -> None:
        self._validate_fields(
            message, AUTH_KEYS | {"request_id", "symbol"}, "select_symbol"
        )
        request_id = message.get("request_id")
        symbol = message.get("symbol")
        if (
            not isinstance(request_id, str)
            or not request_id
            or len(request_id) > 80
            or not isinstance(symbol, str)
            or not symbol
            or len(symbol) > 128
        ):
            self._send_error(connection, "SYMBOL_REQUEST",
                             "Expected request_id and symbol",
                             request_id if isinstance(request_id, str) else "")
            return
        service = self._services_for()
        if service is None:
            self._send_error(connection, "SYMBOL_UNAVAILABLE",
                             "Native session is not active", request_id)
            return
        try:
            found = service.session.find_symbol(symbol)
        except Exception:
            found = None
        if not isinstance(found, Mapping):
            self._send_error(connection, "SYMBOL_UNAVAILABLE",
                             "Symbol is not available on this account", request_id)
            return
        canonical = str(found.get("name") or symbol)
        try:
            if service.order.has_unresolved():
                self._send_error(connection, "COMMAND_UNRESOLVED",
                                 "Wait for unresolved commands before switching symbols",
                                 request_id)
                return
        except Exception:
            pass
        with self._publish_lock:
            self._cancel_pending_bars(connection)
            try:
                service.session.set_symbol(canonical)
            except Exception:
                self._send_error(connection, "SYMBOL_UNAVAILABLE",
                                 "Symbol is not available on this account", request_id)
                return
            try:
                service.history.set_symbol(canonical)
            except Exception:
                pass
            connection.last_tick_version = -1
            connection.last_tick_sent = 0.0
            connection.live_versions.clear()
            connection.live_sent.clear()
            connection.last_symbol = canonical
            try:
                snapshot = dict(service.session.snapshot())
            except Exception:
                snapshot = {}
            policy = self._policy_fields(snapshot, bool(service.journal.healthy))
            self._send_json(connection, self._symbol_selected_message(
                canonical, request_id, policy, snapshot))
            self._send_snapshot(connection, snapshot=snapshot, policy=policy)
        return

    # -- history (deals) ---------------------------------------------------
    def _handle_history(self, connection: GatewayConnection, message: dict) -> None:
        self._validate_fields(
            message,
            AUTH_KEYS | {"request_id", "from", "to", "cursor", "limit"},
            "history",
        )
        request_id = message.get("request_id")
        self._send_error(
            connection,
            "HISTORY_UNAVAILABLE",
            "Native deal history is not implemented",
            request_id if isinstance(request_id, str) else "",
        )

    # -- commands ----------------------------------------------------------
    def _handle_command(self, connection: GatewayConnection, message: dict) -> None:
        service = self._services_for()
        if service is None:
            command_id = message.get("command_id")
            if isinstance(command_id, str):
                self._send_json(connection, {
                    "type": "command_result",
                    "command_id": command_id,
                    "state": "rejected",
                    "ok": False,
                    "error": "READ_ONLY: account",
                    **self.policy(),
                    "server_time_ms": int(self._clock() * 1000),
                })
            else:
                self._send_error(connection, "COMMAND_ID",
                                 "command_id must be 8..64 ASCII letters/digits/-/_")
            return
        # Unknown fields are deliberately passed through: OrderService returns
        # them as a command_result rejected with the right command_id.
        service.order.submit(dict(message), connection)

    def _handle_command_status(self, connection: GatewayConnection,
                               message: dict) -> None:
        self._validate_fields(
            message, AUTH_KEYS | {"command_id"}, "command_status"
        )
        command_id = message.get("command_id")
        if not isinstance(command_id, str):
            self._send_error(connection, "COMMAND_ID", "Invalid command id")
            return
        service = self._services_for()
        if service is None:
            self._send_json(connection, {
                "type": "command_result",
                "command_id": command_id,
                "state": "not_found",
                "ok": False,
                "error": "No durable intent found; do not automatically resubmit",
                **self.policy(),
                "server_time_ms": int(self._clock() * 1000),
            })
            return
        service.order.status(command_id, connection)

    # -- publisher ---------------------------------------------------------
    def _publish_loop(self) -> None:
        while not self._stop.wait(PUBLISH_INTERVAL_SEC):
            try:
                self._publish_once()
            except Exception:
                continue

    def _publish_once(self) -> None:
        connection = self._active_connection
        if connection is None or not connection.ready or connection.closed:
            return
        service = self._services_for()
        if service is None:
            return
        session = service.session
        now = time.monotonic()
        tick_ms = max(0, int(self.options.tick_push_ms)) / 1000.0
        bar_ms = max(0, int(self.options.bar_push_ms)) / 1000.0
        snapshot_interval = max(0.01, float(self.options.snapshot_interval_sec))
        with self._publish_lock:
            if connection is not self._active_connection or not connection.ready:
                return
            if not self.pairing.is_current(connection):
                return
            try:
                snapshot = dict(session.snapshot())
            except Exception:
                return
            symbol = str(snapshot.get("selected_symbol") or snapshot.get("symbol") or "")
            if not symbol:
                return
            # tick: only the current selected symbol, only when it changed.
            try:
                tick = session.current_tick()
                quote_version = session.quote_version(symbol)
            except Exception:
                tick = None
                quote_version = -1
            if (
                isinstance(tick, Mapping)
                and tick.get("symbol") == symbol
                and quote_version != connection.last_tick_version
                and (tick_ms <= 0 or now - connection.last_tick_sent >= tick_ms)
            ):
                if self._send_json(connection, {"type": "tick", "tick": dict(tick)}):
                    connection.last_tick_version = quote_version
                    connection.last_tick_sent = now
            # live bars: each timeframe is throttled independently.
            try:
                live = service.history.live_bars()
            except Exception:
                live = {}
            for tf, bar in live.items():
                version = connection.live_versions.get(tf)
                if version is not None and bar.version == version:
                    continue
                if bar_ms > 0 and now - connection.live_sent.get(tf, 0.0) < bar_ms:
                    continue
                row = bar.row
                if not isinstance(row, (list, tuple)) or len(row) < 6:
                    continue
                message = {
                    "type": "bar",
                    "symbol": symbol,
                    "tf": tf,
                    "bar_time": row[0],
                    "open": row[1],
                    "high": row[2],
                    "low": row[3],
                    "close": row[4],
                    "volume": row[5],
                }
                if self._send_json(connection, message):
                    connection.live_versions[tf] = bar.version
                    connection.live_sent[tf] = now
            # snapshot: periodic, plus a bounded fast path for state changes.
            state_version = snapshot.get("state_version", -1)
            forced = connection.snapshot_event.is_set()
            periodic = now - connection.last_snapshot_time >= snapshot_interval
            changed = (
                state_version != connection.last_snapshot_version
                and now - connection.last_snapshot_time >= min(0.1, snapshot_interval)
            )
            if forced or periodic or changed:
                policy = self._policy_fields(snapshot, bool(service.journal.healthy))
                if self._send_json(connection, self._snapshot_message(snapshot, policy)):
                    connection.snapshot_event.clear()
                    connection.last_snapshot_time = now
                    connection.last_snapshot_version = state_version


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="原生 MT5 本机网关：18910 登录页 + 18765 tongpin-local.v1 WebSocket"
    )
    parser.add_argument("--login-port", "--port", dest="login_port", type=int,
                        default=18910, help="18910 登录页端口（默认 18910）")
    parser.add_argument("--ws-port", type=int, default=18765,
                        help="18765 WebSocket 端口（默认 18765）")
    parser.add_argument("--servers", default=str(ROOT / "native_servers.json"),
                        help="服务器映射文件")
    parser.add_argument("--allowed-origin", action="append", default=None,
                        help="允许的 WebSocket Origin（可重复；默认内置 3 个）")
    parser.add_argument("--enable-trading", action="store_true",
                        help="显式启用交易；仍要求保证金模式已知且日志健康")
    parser.add_argument("--state-dir", default=None,
                        help="命令 journal 目录（默认 ~/.tongpin/native_mt5）")
    parser.add_argument("--margin-mode", choices=("hedging", "netting"),
                        default=None, help="账户保证金模式（原生未解码时的显式配置）")
    parser.add_argument("--account-mode", choices=("demo", "real"),
                        default=None, help="账户模式（原生未解码时的显式配置）")
    parser.add_argument("--account-currency", default=None,
                        help="账户币种（原生未解码时的显式配置）")
    parser.add_argument("--default-symbol", default=None,
                        help="初始品种（不存在时回退到第一个可交易品种）")
    parser.add_argument("--netting-manage", action="store_true",
                        help="净额账户允许平仓/改单/挂单（需明确授权）")
    parser.add_argument("--no-prefetch", action="store_true",
                        help="登录后不后台预热历史")
    parser.add_argument("--tick-push-ms", type=int, default=100,
                        help="tick 推送节流（毫秒，50..1000）")
    parser.add_argument("--bar-push-ms", type=int, default=100,
                        help="实时 bar 推送节流（毫秒，50..1000）")
    parser.add_argument("--idle-seconds", type=int, default=1200,
                        help="无活动关闭原生会话的秒数")
    parser.add_argument("--pair-confirm", action="store_true", default=False,
                        help="预留：手工批准模式（当前版本不启用）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    origins = (set(args.allowed_origin) if args.allowed_origin
               else set(DEFAULT_ORIGINS))
    options = GatewayOptions(
        login_port=args.login_port,
        ws_port=args.ws_port,
        allowed_origins=origins,
        enable_trading=bool(args.enable_trading),
        initial_history_prefetch=not args.no_prefetch,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        idle_seconds=args.idle_seconds,
        tick_push_ms=args.tick_push_ms,
        bar_push_ms=args.bar_push_ms,
        servers_path=Path(args.servers),
        margin_mode=args.margin_mode,
        account_mode=args.account_mode,
        account_currency=args.account_currency,
        default_symbol=args.default_symbol,
        netting_manage=bool(args.netting_manage),
        pair_confirm=bool(args.pair_confirm),
    )
    gateway = Gateway(options)
    gateway.start()
    print(f"原生 MT5 登录页：{gateway.login_url}", flush=True)
    print(f"本机 WebSocket：{gateway.ws_url}", flush=True)
    print(
        "交易：" + ("已启用（仍需账户模式已知且日志健康）"
                  if options.enable_trading else "只读（默认；需要显式 --enable-trading）"),
        flush=True,
    )
    if options.pair_confirm:
        print("注意：手工批准模式当前未启用，配对码正确后自动授权。", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        gateway.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
