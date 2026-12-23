#!/usr/bin/env python3
"""Shared native MT5 session for the local gateway (single-actor transport).

Only one thread (the actor owned by :class:`NativeSession`) ever touches the
``MT5Session`` socket, sequence counter or cipher.  Every other thread talks to
it through :class:`NativeSession`:

* ``request``      - request/response correlation by ``(command, sequence)``
* ``send_trade``   - send an already built 800-byte record exactly once
* ``subscribe``    - enqueue a command-105 subscription
* ``set_symbol``   - select the symbol whose ticks are published

Command 50/51 quotes, command 55 state updates and command 55/35 trade results
are consumed in arrival order by the actor.  Quote/state/trade callbacks are
non-blocking and are caught individually so an observer can never kill the
session.

This module never reads ``.env`` and never stores a password, a login token or
a pairing token.  Login tokens live only in :class:`NativeSessionManager`.
"""
from __future__ import annotations

import concurrent.futures
import inspect
import json
import queue
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mt5native  # noqa: E402
from mt5native import (  # noqa: E402
    MT5ProtocolError,
    decode_quotes,
    parse_trade_results,
    quote_prices,
)

MT5Session = mt5native.MT5Session
_ORIGINAL_MT5SESSION = mt5native.MT5Session

LOT_UNITS = 100_000_000
ORDER_KINDS = {
    2: "buy_limit",
    3: "sell_limit",
    4: "buy_stop",
    5: "sell_stop",
    6: "buy_stop_limit",
    7: "sell_stop_limit",
}
ACCOUNT_MODES = ("demo", "real")
MARGIN_MODES = ("hedging", "netting")


class SessionClosed(Exception):
    """The native session is not running (or has died)."""


class RequestTimeout(Exception):
    """The actor did not produce a response/send result before the timeout."""


@dataclass(frozen=True)
class ServerConfig:
    id: str
    label: str
    server: str
    host: str
    port: int
    profile: str = "native_profile.json"
    default_symbol: str | None = None
    account_mode: str | None = None
    margin_mode: str | None = None
    account_currency: str | None = None
    server_offset_sec: int | None = None

    @classmethod
    def from_mapping(cls, row: dict) -> "ServerConfig":
        """Build a config from a ``native_servers.json`` entry.

        Unknown optional metadata is dropped rather than guessed, so an
        ambiguous config keeps the conservative read-only default.
        """
        if not isinstance(row, dict):
            raise ValueError("服务器映射项必须是对象")
        sid = str(row.get("id") or "").strip()
        server = str(row.get("server") or "").strip()
        host = str(row.get("host") or "").strip()
        if not sid or not server or not host:
            raise ValueError("服务器映射项不完整")
        port = row.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError("服务器映射端口不合法")
        label = str(row.get("label") or server).strip()
        profile = str(row.get("profile") or "native_profile.json").strip()
        default_symbol = row.get("default_symbol")
        if not isinstance(default_symbol, str) or not default_symbol.strip():
            default_symbol = None
        else:
            default_symbol = default_symbol.strip()
        account_mode = row.get("account_mode")
        account_mode = account_mode if account_mode in ACCOUNT_MODES else None
        margin_mode = row.get("margin_mode")
        margin_mode = margin_mode if margin_mode in MARGIN_MODES else None
        account_currency = row.get("account_currency")
        if not isinstance(account_currency, str) or not account_currency.strip():
            account_currency = None
        else:
            account_currency = account_currency.strip()
        offset = row.get("server_offset_sec")
        if isinstance(offset, bool) or not isinstance(offset, (int, float)):
            offset = None
        else:
            offset = int(offset)
        return cls(
            id=sid,
            label=label,
            server=server,
            host=host,
            port=port,
            profile=profile,
            default_symbol=default_symbol,
            account_mode=account_mode,
            margin_mode=margin_mode,
            account_currency=account_currency,
            server_offset_sec=offset,
        )


class SessionSnapshot(dict):
    """JSON-ready snapshot with both mapping and attribute access.

    ``snapshot["connected"]``, ``snapshot.connected`` and ``json.dumps(snapshot)``
    all work, which keeps the 18910 page and the gateway publisher simple.
    """

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def to_dict(self) -> dict:
        return {key: value for key, value in self.items()}

    as_dict = to_dict

    def copy(self) -> "SessionSnapshot":
        return SessionSnapshot(self)


def _finite(value, digits: int = 8):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return round(number, digits)


def _lots(units):
    try:
        number = int(units)
    except (TypeError, ValueError):
        return None
    if isinstance(units, bool):
        return None
    return round(number / LOT_UNITS, 8)


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _accepts_positional(callback) -> bool:
    """Whether *callback* accepts at least one positional argument."""
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
    count = sum(
        1
        for param in sig.parameters.values()
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY,
                          inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    return count >= 1


def _connection_error_text(error: BaseException) -> str:
    text = ""
    try:
        text = str(error).strip()
    except Exception:
        text = ""
    if not text:
        text = type(error).__name__
    # Never echo raw frames; native exceptions only carry short diagnostics.
    text = " ".join(text.split())[:300]
    return "券商连接已断开：" + text


def _scrub_exception(error: BaseException, secret: str) -> BaseException:
    """Return an exception whose message cannot echo the supplied secret."""
    if not secret:
        return error
    try:
        text = str(error)
    except Exception:
        return error
    if secret not in text:
        return error
    text = text.replace(secret, "***")
    if isinstance(error, MT5ProtocolError):
        return MT5ProtocolError(text)
    if isinstance(error, ValueError):
        return ValueError(text)
    return MT5ProtocolError(text)


@dataclass
class _RequestTask:
    request_id: int
    command: int
    payload: bytes
    future: concurrent.futures.Future
    sequence: int | None = None


@dataclass
class _TradeTask:
    record: bytes
    future: concurrent.futures.Future


@dataclass
class _SubscribeTask:
    symbol_ids: list[int]


class NativeSession:
    """One logged-in native connection with a single socket-owning actor."""

    def __init__(
        self,
        config: ServerConfig,
        native,
        *,
        instance_id: str | None = None,
        epoch: str | None = None,
        clock=time.time,
        profile_account_mode: str | None = None,
        ping_interval: float = 25.0,
    ):
        if not isinstance(config, ServerConfig):
            config = ServerConfig.from_mapping(config)
        self.config = config
        self.instance_id = str(instance_id or secrets.token_hex(16))
        self.epoch = str(epoch or secrets.token_hex(16))
        self._native = native
        self._clock = clock
        self._ping_interval = max(0.0, float(ping_interval))

        self._state_lock = threading.RLock()
        self._pending_lock = threading.Lock()
        self._outbox: queue.Queue = queue.Queue()
        self._pending: dict[tuple[int, int], _RequestTask] = {}
        self._pending_by_id: dict[int, _RequestTask] = {}
        self._send_futures: set[concurrent.futures.Future] = set()
        self._next_request_id = 0
        self._accepting = False

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._dead = False
        self._error = ""

        self._close_observer = None
        self._close_observers: list = []
        self._quote_observer = None
        self._trade_result_observer = None
        self._close_notified = False
        self._close_lock = threading.Lock()

        self._state_version = 0
        self._quote_versions: dict[str, int] = {}
        self._quotes: dict[str, dict] = {}
        self._symbol_meta: dict[int, tuple[str, int]] = {}
        self._selected: str | None = None
        self._profile_account_mode = (
            profile_account_mode if profile_account_mode in ACCOUNT_MODES else None
        )

        self._observer_errors = 0
        self._last_observer_error = ""
        self.created_at = self._clock()
        self.last_used = self.created_at

        with self._state_lock:
            self._refresh_symbol_meta_locked()
            self._select_initial_symbol_locked()
            self._state_version = 1

    # ---- basic properties -------------------------------------------------

    def is_alive(self) -> bool:
        with self._state_lock:
            return self._started and not self._dead and not self._stop.is_set()

    def touch(self) -> None:
        self.last_used = self._clock()

    @property
    def state_version(self) -> int:
        with self._state_lock:
            return self._state_version

    def quote_version(self, symbol: str | None = None) -> int:
        with self._state_lock:
            name = symbol if symbol is not None else self._selected
            return int(self._quote_versions.get(name or "", 0))

    def versions(self) -> dict:
        """Latest mutation versions for gateway publishers."""
        with self._state_lock:
            return {
                "state": self._state_version,
                "selected": self._selected,
                "quote": int(self._quote_versions.get(self._selected or "", 0)),
                "quotes": dict(self._quote_versions),
            }

    def health(self) -> dict:
        with self._state_lock:
            return {
                "alive": self._started and not self._dead and not self._stop.is_set(),
                "observer_errors": self._observer_errors,
                "last_observer_error": self._last_observer_error,
                "error": self._error,
            }

    # ---- lifecycle --------------------------------------------------------

    def start(self) -> None:
        with self._state_lock:
            if self._dead or self._stop.is_set():
                raise SessionClosed("native session is already closed")
            if self._started:
                return
            self._started = True
            initial_id = self._selected_id_locked()
        with self._pending_lock:
            self._accepting = True
        if initial_id is not None:
            self._outbox.put(_SubscribeTask([initial_id]))
        self._thread = threading.Thread(
            target=self._run, name="native-mt5-actor", daemon=True
        )
        self._thread.start()

    def close(self, reason: str = "") -> None:
        with self._state_lock:
            message = reason or "native session closed"
            if not self._error:
                self._error = message
            self._dead = True
            thread = self._thread
        self._stop.set()
        self._fail_all_pending(self._error or message)
        self._notify_close_once(reason or message)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
            if thread.is_alive():
                self._close_transport()
                thread.join(timeout=2.0)
            elif thread.ident is None:
                # The thread was built but never started.
                self._close_native()
        elif thread is None:
            self._close_native()

    def _close_native(self) -> None:
        try:
            self._native.close()
        except Exception:
            pass

    def _close_transport(self) -> None:
        closer = getattr(self._native, "close_transport", None)
        if callable(closer):
            try:
                closer()
                return
            except Exception:
                pass
        self._close_native()

    # ---- observers --------------------------------------------------------

    def set_quote_observer(self, callback) -> None:
        with self._state_lock:
            self._quote_observer = callback

    def set_trade_result_observer(self, callback) -> None:
        with self._state_lock:
            self._trade_result_observer = callback

    def set_close_observer(self, callback) -> None:
        with self._close_lock:
            self._close_observer = callback

    def add_close_observer(self, callback) -> None:
        """Register an additional close callback (the manager uses this)."""
        with self._close_lock:
            self._close_observers.append(callback)

    def _notify_close_once(self, reason: str) -> None:
        with self._close_lock:
            if self._close_notified:
                return
            self._close_notified = True
            observers = list(self._close_observers)
            if self._close_observer is not None:
                observers.append(self._close_observer)
        for observer in observers:
            try:
                if _accepts_positional(observer):
                    observer(reason)
                else:
                    observer()
            except Exception as error:
                self._record_health_error(error)

    def _record_health_error(self, error: BaseException) -> None:
        with self._state_lock:
            self._observer_errors += 1
            self._last_observer_error = type(error).__name__

    # ---- symbol selection / reads ----------------------------------------

    def _refresh_symbol_meta_locked(self) -> None:
        meta: dict[int, tuple[str, int]] = {}
        for symbol in self._native.state.get("symbols") or []:
            try:
                sid = int(symbol.get("id"))
                name = str(symbol.get("name") or "")
                digits = int(symbol.get("digits") or 0)
            except (TypeError, ValueError):
                continue
            if not name:
                continue
            meta[sid] = (name, digits)
        self._symbol_meta = meta

    def _select_initial_symbol_locked(self) -> None:
        symbols = list(self._native.state.get("symbols") or [])
        chosen = None
        wanted = self.config.default_symbol
        if wanted:
            for symbol in symbols:
                if symbol.get("name") == wanted:
                    chosen = symbol
                    break
            if chosen is None:
                lowered = wanted.lower()
                for symbol in symbols:
                    if str(symbol.get("name") or "").lower() == lowered:
                        chosen = symbol
                        break
        if chosen is None:
            for symbol in symbols:
                trade_mode = symbol.get("trade_mode")
                if trade_mode not in (None, 0):
                    chosen = symbol
                    break
        if chosen is None and symbols:
            chosen = symbols[0]
        if chosen is not None:
            self._selected = str(chosen.get("name") or "") or None
        else:
            self._selected = wanted or "XAUUSD"

    def _selected_id_locked(self) -> int | None:
        if not self._selected:
            return None
        for sid, (name, _digits) in self._symbol_meta.items():
            if name == self._selected:
                return sid
        return None

    def _find_symbol_locked(self, name: str) -> dict | None:
        finder = getattr(self._native, "find_symbol", None)
        if callable(finder):
            found = finder(name)
            if isinstance(found, dict):
                return dict(found)
            return None
        lowered = name.lower()
        for symbol in self._native.state.get("symbols") or []:
            if symbol.get("name") == name:
                return dict(symbol)
        for symbol in self._native.state.get("symbols") or []:
            if str(symbol.get("name") or "").lower() == lowered:
                return dict(symbol)
        return None

    def find_symbol(self, name: str) -> dict | None:
        if not isinstance(name, str) or not name:
            return None
        with self._state_lock:
            return self._find_symbol_locked(name)

    def symbols_page(self, offset: int, limit: int) -> tuple[list[dict], int, bool]:
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        with self._state_lock:
            symbols = list(self._native.state.get("symbols") or [])
            selected = self._selected
        total = len(symbols)
        chunk = symbols[offset:offset + limit] if offset < total else []
        rows = [self._symbol_row(symbol, selected) for symbol in chunk]
        return rows, total, (offset + len(rows)) < total

    @staticmethod
    def _symbol_row(symbol: dict, selected: str | None) -> dict:
        name = str(symbol.get("name") or "")
        return {
            "symbol": name,
            "description": "",
            "path": "",
            "selected": name == selected,
            "trade_mode": _int_or_none(symbol.get("trade_mode")),
            "digits": _int_or_none(symbol.get("digits")),
            "volume_min": _lots(symbol.get("volume_min")),
            "volume_max": _lots(symbol.get("volume_max")),
            "volume_step": _lots(symbol.get("volume_step")),
        }

    def set_symbol(self, name: str) -> dict:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("symbol must be a non-empty string")
        self._require_alive()
        with self._state_lock:
            symbol = self._find_symbol_locked(name.strip())
            if symbol is None:
                raise ValueError("unknown symbol")
            chosen = str(symbol.get("name") or "")
            if not chosen:
                raise ValueError("invalid symbol")
            self._selected = chosen
            # Never expose a quote that predates the selection change.
            self._quotes.pop(chosen, None)
            self._state_version += 1
            sid = _int_or_none(symbol.get("id"))
        if sid is not None:
            self._outbox.put(_SubscribeTask([sid]))
        return symbol

    def current_tick(self) -> dict | None:
        with self._state_lock:
            return self._current_tick_locked()

    def get_tick(self) -> dict | None:
        return self.current_tick()

    def _current_tick_locked(self) -> dict | None:
        if not self._selected:
            return None
        state = self._quotes.get(self._selected)
        if not state:
            return None
        public = state.get("public")
        return dict(public) if isinstance(public, dict) else None

    # ---- snapshots --------------------------------------------------------

    def _server_offset_locked(self) -> int | None:
        minutes = self._native.state.get("server_timezone_minutes")
        if isinstance(minutes, bool):
            minutes = None
        if isinstance(minutes, (int, float)):
            return int(minutes) * 60
        return self.config.server_offset_sec

    def _account_meta_locked(self) -> tuple[str | None, str | None, str | None]:
        account = self._native.state.get("account") or {}
        mode = account.get("account_mode")
        if mode not in ACCOUNT_MODES:
            mode = self._profile_account_mode
        if mode not in ACCOUNT_MODES:
            mode = self.config.account_mode
        margin = account.get("margin_mode")
        if margin not in MARGIN_MODES:
            margin = self.config.margin_mode
        currency = account.get("currency") or account.get("account_currency")
        if not isinstance(currency, str) or not currency:
            currency = self.config.account_currency
        return mode, margin, currency

    @staticmethod
    def _symbol_spec(symbol: dict | None) -> dict | None:
        if not symbol:
            return None
        tick_value = _finite(symbol.get("tick_value"))
        spec = {
            "contract_size": _finite(symbol.get("contract_size")),
            "tick_size": _finite(symbol.get("tick_size")),
            "tick_value_profit": tick_value,
            "tick_value_loss": tick_value,
            "volume_min": _lots(symbol.get("volume_min")),
            "volume_max": _lots(symbol.get("volume_max")),
            "volume_step": _lots(symbol.get("volume_step")),
            "digits": _int_or_none(symbol.get("digits")),
            "currency_profit": symbol.get("profit_currency") or "",
            "trade_calc_mode": _int_or_none(symbol.get("calculation_mode")),
            "point": _finite(symbol.get("point")),
            "stops_level": _int_or_none(symbol.get("stops_level")),
            "freeze_level": _int_or_none(symbol.get("freeze_level")),
            "execution_mode": _int_or_none(symbol.get("execution_mode")),
            "filling_flags": _int_or_none(symbol.get("filling_flags")),
            "trade_mode": _int_or_none(symbol.get("trade_mode")),
        }
        return spec

    def snapshot(self) -> SessionSnapshot:
        with self._state_lock:
            state = self._native.state
            account_raw = dict(state.get("account") or {})
            positions_raw = list(state.get("positions") or [])
            orders_raw = list(state.get("orders") or [])
            symbols = list(state.get("symbols") or [])
            server_minutes = state.get("server_timezone_minutes")
            if isinstance(server_minutes, bool):
                server_minutes = None
            selected = self._selected
            symbol_raw = None
            for symbol in symbols:
                if symbol.get("name") == selected:
                    symbol_raw = dict(symbol)
                    break
            offset = self._server_offset_locked()
            mode, margin, currency = self._account_meta_locked()
            version = self._state_version
            error = self._error
            alive = self._started and not self._dead and not self._stop.is_set()
            tick = self._current_tick_locked()
            now = self._clock()
            account_read_only = bool(account_raw.get("account_read_only"))

        account = {
            "login": str(account_raw.get("login", "")),
            "balance": _finite(account_raw.get("balance")),
            "credit": _finite(account_raw.get("credit")),
            "leverage": account_raw.get("leverage"),
            "read_only": account_read_only,
        }
        for key in ("equity", "margin", "free_margin", "profit"):
            if key in account_raw and account_raw[key] is not None:
                account[key] = _finite(account_raw[key])
        if currency:
            account["currency"] = currency

        def position_row(row: dict) -> dict:
            return {
                "ticket": str(row.get("ticket")),
                "symbol": row.get("symbol"),
                "side": "buy" if row.get("kind") == 0 else "sell",
                "volume": _lots(row.get("volume")),
                "price_open": _finite(row.get("price_open")),
                "price": _finite(row.get("price")),
                "sl": _finite(row.get("sl")),
                "tp": _finite(row.get("tp")),
                "profit": _finite(row.get("profit")),
                "magic": str(row.get("magic", 0)),
                "comment": row.get("comment") or "",
            }

        def order_row(row: dict) -> dict:
            kind = _int_or_none(row.get("kind"))
            return {
                "ticket": str(row.get("ticket")),
                "symbol": row.get("symbol"),
                "type": ORDER_KINDS.get(kind, "unknown-" + str(kind)),
                "volume": _lots(row.get("volume")),
                "price": _finite(row.get("price")),
                "stop_limit": _finite(row.get("stop_limit")),
                "sl": _finite(row.get("sl")),
                "tp": _finite(row.get("tp")),
                "magic": str(row.get("magic", 0)),
                "comment": row.get("comment") or "",
            }

        return SessionSnapshot(
            {
                "connected": alive,
                "error": error,
                "serverId": self.config.id,
                "label": self.config.label,
                "server": self.config.server,
                "address": f"{self.config.host}:{self.config.port}",
                "account": account,
                "server_timezone_minutes": server_minutes,
                "server_offset_sec": offset,
                "symbols": len(symbols),
                "positions": [position_row(row) for row in positions_raw[:500]],
                "orders": [order_row(row) for row in orders_raw[:500]],
                "selected_symbol": selected,
                "symbol_spec": self._symbol_spec(symbol_raw),
                "quote_sessions": None,
                "tick": tick,
                "account_mode": mode,
                "margin_mode": margin,
                "account_currency": currency,
                "demo": mode == "demo",
                "hedging": margin == "hedging",
                "instance_id": self.instance_id,
                "epoch": self.epoch,
                "state_version": version,
                "updated_at": now,
                "server_time_ms": int(now * 1000),
            }
        )

    # ---- request / trade / subscribe -------------------------------------

    def _require_alive(self) -> None:
        if not self.is_alive():
            raise SessionClosed(self._error or "native session is not running")

    def request(self, command: int, payload: bytes, timeout: float = 30.0) -> bytes:
        self._require_alive()
        if isinstance(command, bool):
            raise ValueError("command must be an integer")
        command = int(command)
        if not isinstance(payload, (bytes, bytearray)):
            raise TypeError("payload must be bytes")
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._pending_lock:
            if not self._accepting:
                raise SessionClosed(self._error or "native session is not accepting requests")
            self._next_request_id += 1
            request_id = self._next_request_id
            task = _RequestTask(request_id, command, bytes(payload), future)
            self._pending_by_id[request_id] = task
        self._outbox.put(task)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            with self._pending_lock:
                self._pending_by_id.pop(request_id, None)
                if task.sequence is not None:
                    key = (task.command, task.sequence)
                    if self._pending.get(key) is task:
                        self._pending.pop(key, None)
            future.cancel()
            raise RequestTimeout("native request timed out") from None

    def send_trade(self, record: bytes, timeout: float = 5.0) -> None:
        self._require_alive()
        if not isinstance(record, (bytes, bytearray)):
            raise TypeError("trade record must be bytes")
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._pending_lock:
            if not self._accepting:
                raise SessionClosed(self._error or "native session is not accepting requests")
            self._send_futures.add(future)
        self._outbox.put(_TradeTask(bytes(record), future))
        try:
            future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise RequestTimeout("native trade send timed out") from None
        finally:
            with self._pending_lock:
                self._send_futures.discard(future)

    def subscribe(self, symbol_ids: list[int]) -> None:
        self._require_alive()
        ids = []
        for value in symbol_ids:
            if isinstance(value, bool):
                raise ValueError("symbol ids must be integers")
            ids.append(int(value))
        self._outbox.put(_SubscribeTask(ids))

    # ---- actor ------------------------------------------------------------

    def _is_transport_error(self, error: BaseException) -> bool:
        return isinstance(error, (OSError, ConnectionError, EOFError))

    def _run(self) -> None:
        last_activity = time.monotonic()
        try:
            while not self._stop.is_set():
                if not self._drain_outbox():
                    break
                if self._stop.is_set():
                    break
                try:
                    message = self._native.next_message(0.05)
                except Exception as error:
                    self._fatal(error)
                    break
                now = time.monotonic()
                if message is None:
                    if now - last_activity >= self._ping_interval:
                        try:
                            self._native.ping()
                        except Exception as error:
                            if self._is_transport_error(error):
                                self._fatal(error)
                                break
                            self._record_health_error(error)
                        last_activity = now
                    continue
                last_activity = now
                self._dispatch(message)
        except Exception as error:  # unexpected actor failure: never leave state half-updated
            self._fatal(error)
        finally:
            with self._state_lock:
                if not self._dead:
                    self._dead = True
                    if not self._error:
                        self._error = "native session stopped"
            self._stop.set()
            self._fail_all_pending(self._error or "native session closed")
            self._notify_close_once(self._error or "native session closed")
            self._fail_remaining_outbox()
            self._close_native()

    def _drain_outbox(self) -> bool:
        while True:
            if self._stop.is_set():
                return False
            try:
                task = self._outbox.get_nowait()
            except queue.Empty:
                return True
            if isinstance(task, _RequestTask):
                if not self._send_request_task(task):
                    return False
            elif isinstance(task, _TradeTask):
                if not self._send_trade_task(task):
                    return False
            elif isinstance(task, _SubscribeTask):
                try:
                    self._native.subscribe(task.symbol_ids)
                except Exception as error:
                    if self._is_transport_error(error):
                        self._fatal(error)
                        return False
                    self._record_health_error(error)

    def _send_request_task(self, task: _RequestTask) -> bool:
        if task.future.done():
            self._discard_request_task(task)
            return True
        next_sequence = getattr(self._native, "next_sequence", None)
        if isinstance(next_sequence, int) and not isinstance(next_sequence, bool):
            with self._pending_lock:
                collides = (task.command, next_sequence) in self._pending
            if collides:
                self._fail_request_task(
                    task, SessionClosed("native request sequence collision")
                )
                return True
        try:
            sequence = self._native.send_request(task.command, task.payload)
        except Exception as error:
            self._fail_request_task(task, error)
            if self._is_transport_error(error):
                self._fatal(error)
                return False
            self._record_health_error(error)
            return True
        return self._bind_request_task(task, sequence)

    def _bind_request_task(self, task: _RequestTask, sequence: int) -> bool:
        sequence = int(sequence)
        collision = False
        with self._pending_lock:
            if task.future.done():
                self._pending_by_id.pop(task.request_id, None)
                return True
            if self._pending_by_id.get(task.request_id) is not task:
                return True
            key = (task.command, sequence)
            existing = self._pending.get(key)
            if existing is not None:
                self._pending.pop(key, None)
                self._pending_by_id.pop(task.request_id, None)
                self._pending_by_id.pop(existing.request_id, None)
                for entry in (task, existing):
                    if not entry.future.done():
                        entry.future.set_exception(
                            SessionClosed("native request sequence collision")
                        )
                collision = True
            else:
                task.sequence = sequence
                self._pending[key] = task
        if collision:
            self._fatal(SessionClosed("native request sequence collision"))
            return False
        return True

    def _discard_request_task(self, task: _RequestTask) -> None:
        with self._pending_lock:
            self._pending_by_id.pop(task.request_id, None)
            if task.sequence is not None:
                key = (task.command, task.sequence)
                if self._pending.get(key) is task:
                    self._pending.pop(key, None)

    def _fail_request_task(self, task: _RequestTask, error: BaseException) -> None:
        with self._pending_lock:
            self._pending_by_id.pop(task.request_id, None)
            if task.sequence is not None:
                key = (task.command, task.sequence)
                if self._pending.get(key) is task:
                    self._pending.pop(key, None)
        if not task.future.done():
            task.future.set_exception(error)

    def _send_trade_task(self, task: _TradeTask) -> bool:
        future = task.future
        if future.done():
            return True
        try:
            self._native.send_trade(task.record)
        except Exception as error:
            if not future.done():
                future.set_exception(error)
            if self._is_transport_error(error):
                self._fatal(error)
                return False
            self._record_health_error(error)
            return True
        if not future.done():
            future.set_result(None)
        return True

    def _fail_remaining_outbox(self) -> None:
        error = SessionClosed(self._error or "native session closed")
        while True:
            try:
                task = self._outbox.get_nowait()
            except queue.Empty:
                return
            if isinstance(task, _RequestTask):
                if not task.future.done():
                    task.future.set_exception(error)
                with self._pending_lock:
                    self._pending_by_id.pop(task.request_id, None)
            elif isinstance(task, _TradeTask):
                if not task.future.done():
                    task.future.set_exception(error)

    def _fail_all_pending(self, reason: str) -> None:
        error = SessionClosed(reason or "native session closed")
        with self._pending_lock:
            self._accepting = False
            requests = list(self._pending_by_id.values())
            self._pending.clear()
            self._pending_by_id.clear()
            sends = list(self._send_futures)
            self._send_futures.clear()
        for task in requests:
            if not task.future.done():
                task.future.set_exception(error)
        for future in sends:
            if not future.done():
                future.set_exception(error)

    def _fatal(self, error: BaseException) -> None:
        message = (
            str(error) if isinstance(error, SessionClosed) else _connection_error_text(error)
        )
        with self._state_lock:
            if not self._dead:
                self._dead = True
            if not self._error:
                self._error = message
        self._stop.set()
        self._fail_all_pending(self._error or message)
        self._notify_close_once(self._error or message)

    # ---- inbound dispatch -------------------------------------------------

    def _dispatch(self, message) -> None:
        command = message.command
        try:
            if command in (50, 51):
                self._handle_quotes(message)
            elif command == 55:
                self._handle_update(message)
            else:
                self._resolve_message(message)
        except Exception as error:
            # A malformed push must not kill the session; observers already
            # catch their own exceptions, this is a last-resort guard.
            self._record_health_error(error)

    def _resolve_message(self, message) -> None:
        with self._pending_lock:
            task = self._pending.pop((message.command, message.sequence), None)
            if task is None:
                return
            self._pending_by_id.pop(task.request_id, None)
        if not task.future.done():
            task.future.set_result(message.payload)

    def _handle_quotes(self, message) -> None:
        try:
            rows = decode_quotes(message.payload, message.command)
        except Exception as error:
            self._record_health_error(error)
            return
        for row in rows:
            symbol_id = row.get("symbol_id")
            try:
                symbol_id = int(symbol_id)
            except (TypeError, ValueError):
                continue
            with self._state_lock:
                meta = self._symbol_meta.get(symbol_id)
            if meta is None:
                continue
            name, digits = meta
            try:
                bid, ask, broker_ms = quote_prices(row, digits)
            except Exception as error:
                self._record_health_error(error)
                continue
            if not broker_ms:
                # Snapshot rows always carry the broker second even when the
                # millisecond extension bit is absent.
                seconds = row.get("seconds")
                if (
                    isinstance(seconds, (int, float))
                    and not isinstance(seconds, bool)
                    and seconds > 0
                ):
                    broker_ms = int(seconds) * 1000
            self._on_quote(name, bid, ask, broker_ms)

    def _on_quote(self, name: str, bid, ask, broker_time_ms) -> None:
        try:
            broker_time_ms = int(broker_time_ms or 0)
        except (TypeError, ValueError):
            broker_time_ms = 0
        observer = None
        with self._state_lock:
            previous = self._quotes.get(name) or {}
            if bid is None:
                bid = previous.get("bid")
            if ask is None:
                ask = previous.get("ask")
            if bid is None and ask is None:
                return
            if broker_time_ms <= 0:
                broker_time_ms = int(previous.get("broker_time_ms") or 0)
            offset = self._server_offset_locked()
            public = self._public_tick_locked(name, bid, ask, broker_time_ms, offset)
            changed = previous.get("public") != public
            self._quotes[name] = {
                "bid": bid,
                "ask": ask,
                "broker_time_ms": broker_time_ms,
                "public": public,
            }
            if changed:
                self._quote_versions[name] = self._quote_versions.get(name, 0) + 1
            if self._selected == name:
                observer = self._quote_observer
        if observer is not None:
            try:
                observer(name, bid, ask, broker_time_ms)
            except Exception as error:
                self._record_health_error(error)

    @staticmethod
    def _public_tick_locked(name, bid, ask, broker_time_ms, offset):
        utc_ms = 0
        if offset is not None and broker_time_ms > 0:
            utc_ms = broker_time_ms - int(offset) * 1000
        return {
            "symbol": name,
            "bid": bid,
            "ask": ask,
            "time": int(utc_ms // 1000) if utc_ms else 0,
            "time_msc": int(utc_ms),
        }

    def _handle_update(self, message) -> None:
        payload = message.payload
        if not payload:
            return
        if payload[0] == 35:
            try:
                results = parse_trade_results(payload)
            except Exception as error:
                self._record_health_error(error)
                return
            with self._state_lock:
                self._state_version += 1
                observer = self._trade_result_observer
            if observer is not None:
                try:
                    observer(results)
                except Exception as error:
                    self._record_health_error(error)
            return
        try:
            with self._state_lock:
                update = self._native.apply_update(payload)
                if isinstance(update, dict) and update.get("kind") == 7:
                    self._refresh_symbol_meta_locked()
                    for symbol in update.get("symbols") or []:
                        name = str(symbol.get("name") or "")
                        if name:
                            self._quotes.pop(name, None)
                self._state_version += 1
        except Exception as error:
            self._record_health_error(error)


class NativeSessionManager:
    """Owns the one active :class:`NativeSession` and the 18910 login token."""

    def __init__(
        self,
        servers: dict[str, ServerConfig],
        *,
        instance_id: str | None = None,
        clock=time.time,
        idle_seconds: int = 1200,
        session_factory=None,
    ):
        self.instance_id = instance_id or secrets.token_hex(16)
        self._servers: dict[str, ServerConfig] = {}
        for key, row in (servers or {}).items():
            config = row if isinstance(row, ServerConfig) else ServerConfig.from_mapping(row)
            if not isinstance(config, ServerConfig):
                raise TypeError("servers must map to ServerConfig")
            self._servers[config.id or str(key)] = config
        self._clock = clock
        self._idle_seconds = idle_seconds
        self._session_factory = session_factory

        self._lock = threading.RLock()
        self._control_lock = threading.RLock()
        self._session: NativeSession | None = None
        self._token = ""
        self._listeners: list = []
        self._listeners_lock = threading.Lock()
        self._events: queue.Queue = queue.Queue()
        self._close_events: dict[int, threading.Event] = {}
        self._shutdown = threading.Event()
        self._closed = False

        self._notifier = threading.Thread(
            target=self._notification_loop, name="native-session-notify", daemon=True
        )
        self._notifier.start()
        try:
            interval = max(
                0.05,
                min(30.0, float(idle_seconds) / 4.0 if idle_seconds > 0 else 0.05),
            )
        except (TypeError, ValueError):
            interval = 30.0
        self._sweep_interval = interval
        self._sweeper = threading.Thread(
            target=self._sweep_loop, name="native-session-idle", daemon=True
        )
        self._sweeper.start()

    # ---- listener plumbing ------------------------------------------------

    def add_listener(self, listener) -> None:
        with self._listeners_lock:
            self._listeners.append(listener)

    def _notify_listeners(self, method: str, session: NativeSession) -> None:
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            callback = getattr(listener, method, None)
            if not callable(callback):
                continue
            try:
                if _accepts_positional(callback):
                    callback(session)
                else:
                    callback()
            except Exception:
                # Listeners are non-blocking notifications; never let one
                # break the session manager or another listener.
                continue

    def _notification_loop(self) -> None:
        while True:
            item = self._events.get()
            if item is None:
                return
            kind, session, ack = item
            try:
                with self._lock:
                    current = self._session is session
                if kind == "created":
                    if current and session.is_alive():
                        self._notify_listeners("on_session_created", session)
                elif kind == "closed":
                    if current:
                        self._notify_listeners("on_session_closed", session)
            except Exception:
                pass
            finally:
                if ack is not None:
                    ack.set()

    # ---- session lifecycle ------------------------------------------------

    def _attach_observer(self, session: NativeSession) -> None:
        ack = threading.Event()
        self._close_events[id(session)] = ack

        def on_close(_reason="", _session=session, _ack=ack):
            self._events.put(("closed", _session, _ack))

        adder = getattr(session, "add_close_observer", None)
        if callable(adder):
            adder(on_close)
        else:
            session.set_close_observer(on_close)

    def _wait_close(self, session: NativeSession) -> None:
        ack = self._close_events.get(id(session))
        if ack is not None:
            ack.wait(timeout=10.0)

    def _close_and_wait(self, session: NativeSession) -> None:
        try:
            session.close()
        finally:
            self._wait_close(session)

    def _drop_current(self, session: NativeSession) -> None:
        with self._lock:
            if self._session is session:
                self._session = None
                self._token = ""
        self._close_events.pop(id(session), None)

    # ---- public API -------------------------------------------------------

    def connect(self, server_id: str, login: str, password: str) -> tuple[str, SessionSnapshot]:
        with self._control_lock:
            if self._closed:
                raise SessionClosed("native session manager is closed")
            config = self._servers.get(str(server_id or ""))
            if config is None:
                raise ValueError("没有找到这个服务器的映射")
            login = str(login or "").strip()
            password = str(password or "")
            if not re.fullmatch(r"\d{1,20}", login):
                raise ValueError("账号必须是 MT5 登录号（纯数字）")
            if not password:
                raise ValueError("请输入密码")
            if len(password) > 512:
                raise ValueError("密码过长")

            with self._lock:
                old = self._session
            if old is not None:
                self._close_and_wait(old)
                self._drop_current(old)

            profile = None
            native = None
            session: NativeSession | None = None
            token = ""
            try:
                if self._session_factory is None:
                    profile = self._load_profile(config)
                    native = self._default_session_factory(
                        config, profile, login, password
                    )
                else:
                    native = self._session_factory(config, profile, login, password)
                try:
                    native.login()
                finally:
                    try:
                        native._password = ""
                    except Exception:
                        pass
                profile_mode = self._profile_mode(profile, login)
                session = NativeSession(
                    config,
                    native,
                    instance_id=self.instance_id,
                    epoch=secrets.token_hex(16),
                    clock=self._clock,
                    profile_account_mode=profile_mode,
                )
                self._attach_observer(session)
                token = secrets.token_urlsafe(32)
                with self._lock:
                    self._session = session
                    self._token = token
                session.start()
                if not session.is_alive():
                    raise MT5ProtocolError("native session is not alive after login")
                ack = threading.Event()
                self._events.put(("created", session, ack))
                ack.wait(timeout=10.0)
                if not session.is_alive():
                    raise MT5ProtocolError("native session closed during startup")
                return token, session.snapshot()
            except BaseException as error:
                if session is not None:
                    try:
                        self._close_and_wait(session)
                    except Exception:
                        pass
                    self._drop_current(session)
                raise _scrub_exception(error, password) from None

    def _default_session_factory(self, config: ServerConfig, profile: dict,
                                 login: str, password: str):
        environment = profile.get("environment")
        if not isinstance(environment, str) or not environment:
            raise ValueError("native_profile 缺少 environment")
        client_build = int(profile.get("client_build", 6182))
        server_build = int(profile.get("server_build", 5830))
        builder = mt5native.MT5Session
        if MT5Session is not _ORIGINAL_MT5SESSION:
            builder = MT5Session
        return builder(
            config.host,
            int(config.port),
            int(login),
            password,
            client_build,
            server_build,
            config.server,
            environment,
        )

    @staticmethod
    def _load_profile(config: ServerConfig) -> dict:
        try:
            path = (ROOT / config.profile).resolve()
            path.relative_to(ROOT)
        except (OSError, ValueError):
            raise ValueError("服务器 profile 必须位于 native_mt5 目录内") from None
        if path.name == ".env" or path.name.startswith(".env"):
            raise ValueError("服务器 profile 不能指向 .env")
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("无法读取服务器 profile") from None
        if not isinstance(profile, dict):
            raise ValueError("服务器 profile 格式不合法")
        account = profile.get("account")
        if not isinstance(account, dict):
            account = {}
        profile_server = str(account.get("server") or "")
        if profile_server and profile_server != config.server:
            raise ValueError("profile server does not match the server mapping")
        environment = profile.get("environment")
        if not isinstance(environment, str) or not environment:
            raise ValueError("native_profile 缺少 environment")
        return profile

    @staticmethod
    def _profile_mode(profile: dict | None, login: str) -> str | None:
        if not isinstance(profile, dict):
            return None
        account = profile.get("account")
        if not isinstance(account, dict):
            return None
        if str(account.get("login", "")) != str(login):
            return None
        mode = account.get("mode")
        return mode if mode in ACCOUNT_MODES else None

    def state(self, login_token: str) -> NativeSession:
        with self._lock:
            session = self._session
            if (
                session is None
                or not login_token
                or not secrets.compare_digest(self._token, str(login_token))
            ):
                raise KeyError("登录会话不存在或已过期")
            session.touch()
            return session

    def disconnect(self, login_token: str) -> None:
        with self._control_lock:
            with self._lock:
                session = self._session
                if (
                    session is None
                    or not login_token
                    or not secrets.compare_digest(self._token, str(login_token))
                ):
                    raise KeyError("登录会话不存在或已过期")
            self._close_and_wait(session)
            self._drop_current(session)

    def current(self) -> NativeSession | None:
        """Return the active session (``None`` after a native disconnect).

        ``state(login_token)`` keeps returning a dead session so the 18910 page
        can render ``connected:false`` plus the error until the user or the
        idle sweeper disconnects it; callers that need a live session use this
        method or check ``is_alive()``.
        """
        with self._lock:
            session = self._session
        if session is not None and session.is_alive():
            return session
        return None

    def touch(self, login_token: str | None = None) -> None:
        with self._lock:
            session = self._session
            if session is None:
                return
            if login_token is not None:
                if not login_token or not secrets.compare_digest(self._token, str(login_token)):
                    raise KeyError("登录会话不存在或已过期")
            session.touch()

    def expire_idle(self) -> bool:
        with self._control_lock:
            with self._lock:
                session = self._session
                if session is None:
                    return False
                if self._clock() - session.last_used <= self._idle_seconds:
                    return False
            self._close_and_wait(session)
            self._drop_current(session)
            return True

    def _sweep_loop(self) -> None:
        while not self._shutdown.wait(self._sweep_interval):
            try:
                self.expire_idle()
            except Exception:
                continue

    def close(self) -> None:
        with self._control_lock:
            if self._closed:
                return
            self._closed = True
            with self._lock:
                session = self._session
            if session is not None:
                self._close_and_wait(session)
                self._drop_current(session)
            self._shutdown.set()
            self._events.put(None)
            if threading.current_thread() is not self._notifier:
                self._notifier.join(timeout=2.0)
            if threading.current_thread() is not self._sweeper:
                self._sweeper.join(timeout=2.0)
