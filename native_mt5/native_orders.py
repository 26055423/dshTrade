"""Native MT5 order command mapping, durable idempotency journal and order worker.

This module is intentionally offline-testable and never reads ``.env``.  It does
not open sockets or talk to a broker by itself: callers inject a ``NativeSession``
(see ``native_session.py``) and a ``CommandJournal``.  Higher layers are
responsible for authenticating the websocket request and deciding whether
trading is enabled at all; ``OrderService`` re-checks the durable journal and the
injected session state before every single native send.

Protocol decisions implemented here follow ``NATIVE_GATEWAY_DESIGN.md`` §3.3 and
§6.  In particular:

* a ``command_id`` is persisted with its canonical fingerprint and a unique
  native ``request_id`` before any trade frame is sent;
* duplicate ``command_id`` values with the same payload replay the journal entry
  and never send again; a different payload is rejected as a conflict;
* an unknown outcome (timeout, native disconnect, send error, crash recovery)
  becomes ``uncertain`` and is never automatically replayed;
* the journal never stores tokens, passwords, pairing codes or account plaintext.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, Mapping

from mt5native import build_trade_record

try:  # Windows exclusive journal lock
    import msvcrt
except ImportError:  # pragma: no cover - Linux/macOS
    msvcrt = None  # type: ignore[assignment]

try:  # POSIX exclusive journal lock
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


COMMAND_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
DECIMAL_ID_RE = re.compile(r"^[0-9]{1,20}$")
FINGERPRINT_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PENDING_ORDER_TYPES = {
    "buy-limit": 2,
    "buy_limit": 2,
    "buy-limit-order": 2,
    "sell-limit": 3,
    "sell_limit": 3,
    "sell-limit-order": 3,
    "buy-stop": 4,
    "buy_stop": 4,
    "sell-stop": 5,
    "sell_stop": 5,
    "buy-stop-limit": 6,
    "buy_stop_limit": 6,
    "sell-stop-limit": 7,
    "sell_stop_limit": 7,
}
ORDER_KINDS = {
    "buy-limit": 2,
    "buy_limit": 2,
    "sell-limit": 3,
    "sell_limit": 3,
    "buy-stop": 4,
    "buy_stop": 4,
    "sell-stop": 5,
    "sell_stop": 5,
    "buy-stop-limit": 6,
    "buy_stop_limit": 6,
    "sell-stop-limit": 7,
    "sell_stop_limit": 7,
}
ACTIONS = ("market", "limit", "stop", "close", "cancel", "modify")
TRADING_ACTIONS = frozenset(ACTIONS)
OPENING_ACTIONS = frozenset(("market", "limit", "stop"))
PENDING_ACTIONS = frozenset(("limit", "stop"))
JOURNAL_STATES = frozenset(("intent", "submitted", "completed", "rejected", "uncertain"))
TERMINAL_STATES = frozenset(("completed", "rejected"))
UNRESOLVED_STATES = frozenset(("intent", "submitted", "uncertain"))
RECOVERY_ERROR = (
    "Recovered pending command; inspect broker history. "
    "Automatic replay is prohibited."
)
UNKNOWN_STATUS_ERROR = "No durable intent found; do not automatically resubmit"
INTENT_EXTERNAL_ERROR = "Durable intent recorded; outcome not yet known"
CONFLICT_ERROR = "COMMAND_ID_CONFLICT: id was used with a different payload"
MAX_REQUEST_ID = 2_147_483_647
DEFAULT_MAX_DEVIATION_POINTS = 20
DEFAULT_MAX_SPREAD_POINTS = 100
DEFAULT_MAX_PENDING_DEVIATION_PCT = 10.0
DEFAULT_COMMENT_PREFIX = "tpn:"
COMMAND_FIELDS = frozenset((
    "type", "token", "account_id", "server", "epoch",
    "command_id", "action", "side", "symbol", "volume", "price", "sl", "tp",
    "deviation", "position_ticket", "order_ticket", "ticket", "expires_at_ms",
))
IDENTITY_FIELDS = (
    "product", "features", "instance_id", "account_id", "server", "epoch",
    "demo", "hedging", "netting_manage", "real_no_caps", "unrestricted",
    "block_reason", "real_trading", "quota_unrestricted", "read_only",
    "trade_enabled", "capabilities", "server_offset_sec", "account_key",
)
_UNSET = object()


class OrderValidationError(Exception):
    """A command was rejected before it could be sent to the broker."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class JournalError(Exception):
    """The durable journal could not be opened or written safely."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# Numeric / text normalization used by validation and fingerprints
# ---------------------------------------------------------------------------


def _to_decimal(value, field: str = "number") -> Decimal:
    if isinstance(value, bool) or value is None:
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, float)):
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise OrderValidationError("NUMERIC", "Invalid numeric field") from None
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except (InvalidOperation, ValueError):
            raise OrderValidationError("NUMERIC", "Invalid numeric field") from None
    else:
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    if not number.is_finite():
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    return number


def _json_number(command: Mapping, name: str, default, *, integer: bool = False) -> Decimal:
    """Read a JSON number (not a numeric string/bool) with a default value."""

    if name not in command or command[name] is None:
        return Decimal(default)
    value = command[name]
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    number = _to_decimal(value, name)
    if integer and number != number.to_integral_value():
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    return number


def _format_fixed(number: Decimal, places: int) -> str:
    if number == 0:
        number = abs(number)  # avoid "-0.000..." in fingerprints
    return format(number, f".{places}f")


def _fingerprint_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _fingerprint_number(fields: Mapping, name: str, default, *, integer: bool) -> Decimal:
    value = fields.get(name)
    if value is None:
        value = default
    if isinstance(value, bool):
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    try:
        number = _to_decimal(value, name)
    except OrderValidationError:
        raise
    if integer and number != number.to_integral_value():
        raise OrderValidationError("NUMERIC", "Invalid numeric field")
    return number


def canonical_fingerprint(fields: dict) -> str:
    """Return the EA-compatible SHA-256 fingerprint for a command payload.

    The canonical string is::

        action|side|symbol|volume(8)|price(12)|sl(12)|tp(12)|deviation(0)|
        position_ticket|order_ticket|ticket|expires_at_ms(0)

    ``command_id`` and authentication fields are deliberately excluded.
    ``expires_at_ms`` is part of the fingerprint, matching the old protocol:
    reusing a command id with a different expiry is a conflict.
    """

    if not isinstance(fields, Mapping):
        raise OrderValidationError("NUMERIC", "Invalid command payload")
    action = _fingerprint_text(fields.get("action"))
    side = _fingerprint_text(fields.get("side"))
    symbol = _fingerprint_text(fields.get("symbol"))
    volume = _fingerprint_number(fields, "volume", 0, integer=False)
    price = _fingerprint_number(fields, "price", 0, integer=False)
    sl = _fingerprint_number(fields, "sl", 0, integer=False)
    tp = _fingerprint_number(fields, "tp", 0, integer=False)
    deviation = _fingerprint_number(
        fields, "deviation", DEFAULT_MAX_DEVIATION_POINTS, integer=True)
    position_ticket = _fingerprint_text(fields.get("position_ticket"))
    order_ticket = _fingerprint_text(fields.get("order_ticket"))
    ticket = _fingerprint_text(fields.get("ticket"))
    expires = _fingerprint_number(fields, "expires_at_ms", 0, integer=True)
    payload = "|".join((
        action,
        side,
        symbol,
        _format_fixed(volume, 8),
        _format_fixed(price, 12),
        _format_fixed(sl, 12),
        _format_fixed(tp, 12),
        str(int(deviation)),
        position_ticket,
        order_ticket,
        ticket,
        str(int(expires)),
    ))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Pure validation / record construction helpers
# ---------------------------------------------------------------------------


def _checked_units(units: int, symbol: Mapping, shown=None) -> int:
    try:
        units = int(units)
    except (TypeError, ValueError):
        raise OrderValidationError("VOLUME", f"invalid volume: {shown}") from None
    minimum = int(symbol.get("volume_min", 0))
    maximum = int(symbol.get("volume_max", 0))
    step = int(symbol.get("volume_step", 0))
    if units <= 0 or units < minimum or units > maximum:
        raise OrderValidationError(
            "VOLUME",
            f"volume {shown if shown is not None else units} out of range: "
            f"min={minimum / 1e8:g} max={maximum / 1e8:g}",
        )
    if step <= 0 or units % step:
        raise OrderValidationError(
            "VOLUME",
            f"volume {shown if shown is not None else units} is not a multiple of "
            f"step {step / 1e8:g}",
        )
    return units


def volume_units(lots, symbol: dict) -> int:
    """Convert lots to native 1e-8-lot units without exiting the process."""

    number = _to_decimal(lots, "volume")
    units = number * Decimal(100_000_000)
    if units != units.to_integral_value():
        raise OrderValidationError("VOLUME", f"invalid volume: {lots}")
    return _checked_units(int(units), symbol, lots)


def fill_policy_for(symbol: dict, trade_type: int) -> int:
    """Match the verified CLI fill-policy rule; never retry a different mode."""

    if int(trade_type) == 5:
        return 2
    flags = int(symbol.get("filling_flags", 0))
    execution = int(symbol.get("execution_mode", 0))
    if execution >= 2 and flags & 2:
        return 1
    return 0


def _side_int(side) -> int:
    if isinstance(side, int) and not isinstance(side, bool) and side in (0, 1):
        return side
    if side == "buy":
        return 0
    if side == "sell":
        return 1
    raise OrderValidationError("SIDE", "Side must be buy or sell")


def _order_type_int(kind) -> int:
    if isinstance(kind, bool):
        raise OrderValidationError("ORDER", "Invalid order kind")
    if isinstance(kind, str):
        if kind in ORDER_KINDS:
            return ORDER_KINDS[kind]
        try:
            kind = int(kind)
        except ValueError:
            raise OrderValidationError("ORDER", "Invalid order kind") from None
    try:
        kind = int(kind)
    except (TypeError, ValueError):
        raise OrderValidationError("ORDER", "Invalid order kind") from None
    return kind


def _position_ticket_int(value) -> int:
    if isinstance(value, bool):
        raise OrderValidationError("TICKET", "Position ticket must be a decimal string")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and DECIMAL_ID_RE.match(value):
        number = int(value)
    else:
        raise OrderValidationError("TICKET", "Position ticket must be a decimal string")
    if number <= 0:
        raise OrderValidationError("TICKET", "Position ticket must be positive")
    return number


def _order_ticket_int(value) -> int:
    if isinstance(value, bool):
        raise OrderValidationError("TICKET", "Order ticket must be a decimal string")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and DECIMAL_ID_RE.match(value):
        number = int(value)
    else:
        raise OrderValidationError("TICKET", "Order ticket must be a decimal string")
    if number <= 0:
        raise OrderValidationError("TICKET", "Order ticket must be positive")
    return number


def _request_id_int(request_id) -> int:
    if isinstance(request_id, bool):
        raise OrderValidationError("REQUEST_ID", "Invalid request id")
    try:
        number = int(request_id)
    except (TypeError, ValueError):
        raise OrderValidationError("REQUEST_ID", "Invalid request id") from None
    if number <= 0 or number > MAX_REQUEST_ID:
        raise OrderValidationError("REQUEST_ID", "Invalid request id")
    return number


def _login_int(login) -> int:
    if isinstance(login, bool):
        raise OrderValidationError("LOGIN", "Invalid login")
    try:
        number = int(login)
    except (TypeError, ValueError):
        raise OrderValidationError("LOGIN", "Invalid login") from None
    if number < 0:
        raise OrderValidationError("LOGIN", "Invalid login")
    return number


def build_market_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    volume_units: int,
    trade_type: int,
    fill_policy: int,
    side=None,
    order_type=None,
    stop_loss: float = 0.0,
    take_profit: float = 0.0,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    """Build the 800-byte market/close-by-deal record.

    ``side`` may be ``"buy"``/``"sell"``; ``order_type`` may be supplied instead
    for callers that already resolved 0/1.  ``deviation`` defaults to zero to
    preserve the CLI's verified vectors; the gateway passes the command's
    validated deviation explicitly.
    """

    if order_type is None:
        order_type = _side_int(side)
    else:
        order_type = int(order_type)
    if order_type not in (0, 1):
        raise OrderValidationError("ORDER", "Invalid market order type")
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        volume_units=int(volume_units),
        order_type=order_type,
        fill_policy=int(fill_policy),
        price=0.0,
        stop_loss=float(stop_loss),
        take_profit=float(take_profit),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def pending_order_type(action, side=None) -> int:
    if isinstance(action, str):
        if action in PENDING_ORDER_TYPES:
            return PENDING_ORDER_TYPES[action]
        if action in PENDING_ACTIONS:
            if side not in ("buy", "sell"):
                raise OrderValidationError("SIDE", "Side must be buy or sell")
            return (2 if action == "limit" else 4) + (1 if side == "sell" else 0)
    raise OrderValidationError("ACTION", "Unsupported pending order type")


def build_pending_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    volume_units: int,
    price: float,
    trade_type: int = 5,
    fill_policy: int = 2,
    action=None,
    side=None,
    order_type=None,
    stop_loss: float = 0.0,
    take_profit: float = 0.0,
    stop_limit_price: float = 0.0,
    expiration_time: int = 0,
    expiration_type: int = 0,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    if order_type is None:
        if action is None:
            raise OrderValidationError("ACTION", "Unsupported pending order type")
        order_type = pending_order_type(action, side)
    order_type = int(order_type)
    if order_type < 2 or order_type > 7:
        raise OrderValidationError("ORDER", "Invalid pending order type")
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        volume_units=int(volume_units),
        order_type=order_type,
        fill_policy=int(fill_policy),
        price=float(price),
        stop_loss=float(stop_loss),
        take_profit=float(take_profit),
        stop_limit_price=float(stop_limit_price),
        expiration_time=int(expiration_time),
        expiration_type=int(expiration_type),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def build_close_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    position_kind: int | None = None,
    volume_units: int,
    position_ticket: int,
    trade_type: int,
    fill_policy: int,
    order_type: int | None = None,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    if order_type is None:
        if position_kind is None:
            raise OrderValidationError("POSITION", "Invalid position kind")
        kind = int(position_kind)
        if kind not in (0, 1):
            raise OrderValidationError("POSITION", "Invalid position kind")
        order_type = 1 - kind
    order_type = int(order_type)
    if order_type not in (0, 1):
        raise OrderValidationError("ORDER", "Invalid market order type")
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        volume_units=int(volume_units),
        order_type=order_type,
        fill_policy=int(fill_policy),
        position_ticket=_position_ticket_int(position_ticket),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def build_modify_position_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    position_kind: int | None = None,
    position_ticket: int,
    stop_loss: float,
    take_profit: float,
    fill_policy: int,
    trade_type: int = 6,
    order_type: int | None = None,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    if order_type is None:
        if position_kind is None:
            raise OrderValidationError("POSITION", "Invalid position kind")
        order_type = int(position_kind)
    else:
        order_type = int(order_type)
    if order_type not in (0, 1):
        raise OrderValidationError("POSITION", "Invalid position kind")
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        order_type=order_type,
        fill_policy=int(fill_policy),
        stop_loss=float(stop_loss),
        take_profit=float(take_profit),
        position_ticket=_position_ticket_int(position_ticket),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def build_modify_order_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    order_kind: int | None = None,
    order_ticket: int,
    price: float,
    stop_loss: float,
    take_profit: float,
    fill_policy: int,
    stop_limit_price: float = 0.0,
    expiration_time: int = 0,
    expiration_type: int = 0,
    trade_type: int = 7,
    order_type: int | None = None,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    if order_type is None:
        order_type = _order_type_int(order_kind)
    else:
        order_type = _order_type_int(order_type)
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        order_type=order_type,
        fill_policy=int(fill_policy),
        price=float(price),
        stop_loss=float(stop_loss),
        take_profit=float(take_profit),
        stop_limit_price=float(stop_limit_price),
        expiration_time=int(expiration_time),
        expiration_type=int(expiration_type),
        order_ticket=_order_ticket_int(order_ticket),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def build_cancel_record(
    *,
    request_id: int,
    login: int,
    symbol: str,
    digits: int,
    order_kind: int | None = None,
    order_ticket: int,
    fill_policy: int,
    trade_type: int = 8,
    order_type: int | None = None,
    deviation: int = 0,
    comment: str = "",
    expert_id: int = 0,
) -> bytes:
    if order_type is None:
        order_type = _order_type_int(order_kind)
    else:
        order_type = _order_type_int(order_type)
    return build_trade_record(
        request_id=_request_id_int(request_id),
        login=_login_int(login),
        trade_type=int(trade_type),
        symbol=str(symbol),
        digits=int(digits),
        order_type=order_type,
        fill_policy=int(fill_policy),
        order_ticket=_order_ticket_int(order_ticket),
        deviation=int(deviation),
        expert_id=int(expert_id),
        comment=str(comment),
    )


def submission_state(action: str, retcode: int, fill_policy: int) -> str:
    """Map a broker retcode to the external command state (design §6.8)."""

    code = int(retcode)
    if code == 10010:
        return "submitted" if int(fill_policy) == 2 else "completed"
    if code in (10009, 10025):
        return "completed"
    if code == 10008:
        return "completed" if action in PENDING_ACTIONS else "submitted"
    if code in (0, 10011, 10012, 10031):
        return "uncertain"
    return "rejected"


def capabilities_for(
    *,
    trading_enabled: bool,
    hedging: bool | None,
    netting_manage: bool = False,
    pending_enabled: bool = True,
) -> list[str]:
    """Compute the action capability list from the account margin mode.

    Unknown margin mode always yields an empty list (read-only).  Netting
    accounts only get market orders unless ``netting_manage`` is explicitly
    authorised; cancelling/modifying a netting position cannot prove ownership.
    """

    if not trading_enabled or hedging is None:
        return []
    manage = bool(hedging) or bool(netting_manage)
    capabilities = ["market"]
    if pending_enabled and manage:
        capabilities.extend(("pending", "limit", "stop"))
    if manage:
        capabilities.extend(("close", "cancel", "modify"))
    return capabilities


# ---------------------------------------------------------------------------
# Durable command journal
# ---------------------------------------------------------------------------


@dataclass
class JournalEntry:
    command_id: str
    fingerprint: str
    action: str
    request_id: int = 0
    state: str = "intent"
    order: str = ""
    deal: str = ""
    volume: float | None = None
    price: float | None = None
    retcode: int = 0
    partial: bool = False
    error: str = ""
    created_ms: int = 0
    updated_ms: int = 0


def _safe_error(value, limit: int = 300) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) > limit:
        text = text[:limit]
    return text


def _optional_ticket(value) -> str:
    """Return a decimal ticket string; absent/zero orders use ``"0"``.

    The protocol requires ``order``/``deal`` to be decimal strings (design
    §4.1), matching the old CommandResult which stringified an absent ticket as
    ``"0"``.
    """

    if value is None or isinstance(value, bool):
        return "0"
    if isinstance(value, str):
        text = value.strip()
        return "0" if text in ("", "0") else text
    if isinstance(value, (int, float, Decimal)):
        try:
            number = int(value)
        except (OverflowError, ValueError):
            return "0"
        return "0" if number == 0 else str(number)
    return "0"


def _entry_to_obj(entry: JournalEntry) -> dict:
    return asdict(entry)


def _entry_from_obj(obj: Mapping) -> JournalEntry:
    if not isinstance(obj, Mapping):
        raise JournalError("JOURNAL_CORRUPT", "Journal line is not an object")
    command_id = obj.get("command_id")
    fingerprint = obj.get("fingerprint")
    action = obj.get("action")
    state = obj.get("state")
    if not isinstance(command_id, str) or not COMMAND_ID_RE.match(command_id):
        raise JournalError("JOURNAL_CORRUPT", "Journal command id is invalid")
    if not isinstance(fingerprint, str) or not FINGERPRINT_RE.match(fingerprint):
        raise JournalError("JOURNAL_CORRUPT", "Journal fingerprint is invalid")
    if not isinstance(action, str) or not action:
        raise JournalError("JOURNAL_CORRUPT", "Journal action is invalid")
    if state not in JOURNAL_STATES:
        raise JournalError("JOURNAL_CORRUPT", "Journal state is invalid")
    try:
        request_id = int(obj.get("request_id", 0))
        retcode = int(obj.get("retcode", 0))
        created_ms = int(obj.get("created_ms", 0))
        updated_ms = int(obj.get("updated_ms", 0))
    except (TypeError, ValueError):
        raise JournalError("JOURNAL_CORRUPT", "Journal integer field is invalid") from None
    if request_id < 0 or request_id > MAX_REQUEST_ID or retcode < 0:
        raise JournalError("JOURNAL_CORRUPT", "Journal integer field is invalid")

    def optional_float(name: str):
        value = obj.get(name)
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise JournalError("JOURNAL_CORRUPT", "Journal numeric field is invalid")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise JournalError("JOURNAL_CORRUPT", "Journal numeric field is invalid") from None
        if not math.isfinite(number):
            raise JournalError("JOURNAL_CORRUPT", "Journal numeric field is invalid")
        return number

    volume = optional_float("volume")
    price = optional_float("price")
    order = obj.get("order", "")
    deal = obj.get("deal", "")
    if order is None:
        order = ""
    if deal is None:
        deal = ""
    if not isinstance(order, (str, int)) or isinstance(order, bool):
        raise JournalError("JOURNAL_CORRUPT", "Journal order field is invalid")
    if not isinstance(deal, (str, int)) or isinstance(deal, bool):
        raise JournalError("JOURNAL_CORRUPT", "Journal deal field is invalid")
    error = obj.get("error", "")
    if error is None:
        error = ""
    if not isinstance(error, str):
        raise JournalError("JOURNAL_CORRUPT", "Journal error field is invalid")
    partial = obj.get("partial", False)
    if not isinstance(partial, bool):
        raise JournalError("JOURNAL_CORRUPT", "Journal partial field is invalid")
    return JournalEntry(
        command_id=command_id,
        fingerprint=fingerprint,
        action=action,
        request_id=request_id,
        state=state,
        order=str(order),
        deal=str(deal),
        volume=volume,
        price=price,
        retcode=retcode,
        partial=partial,
        error=_safe_error(error),
        created_ms=created_ms,
        updated_ms=updated_ms,
    )


class CommandJournal:
    """Append-only JSONL command journal with exclusive locking and recovery.

    Each line is either a header (``kind: "header"``) or one complete command
    state snapshot.  The last line for a ``command_id`` wins.  Every append is
    flushed and fsynced before the caller is allowed to send a trade.  A lock
    file next to the journal prevents a second process from using the same
    account journal.
    """

    def __init__(self, path: Path, account_key: str, max_entries: int = 10000, *,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.account_key = str(account_key)
        self.max_entries = int(max_entries)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[str, JournalEntry] = {}
        self._order: list[str] = []
        self._fh = None
        self._lock_fh = None
        self._healthy = False
        self._opened = False
        self._capacity_exhausted = False

    # -- lifecycle --------------------------------------------------------
    @property
    def healthy(self) -> bool:
        with self._lock:
            return bool(self._opened and self._healthy and not self._capacity_exhausted)

    @property
    def capacity_full(self) -> bool:
        with self._lock:
            return self._capacity_exhausted

    def _clear(self) -> None:
        self._entries.clear()
        self._order.clear()
        self._fh = None
        self._lock_fh = None
        self._healthy = False
        self._opened = False
        self._capacity_exhausted = False

    def _release_lock(self) -> None:
        fh = self._lock_fh
        self._lock_fh = None
        if fh is None:
            return
        try:
            if os.name == "nt" and msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass

    def _acquire_lock(self) -> None:
        lock_path = Path(str(self.path) + ".lock")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+b")
        except OSError as exc:
            raise JournalError("JOURNAL_IO", "Could not open command journal lock") from exc
        try:
            if os.name == "nt" and msvcrt is not None:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - platform without either lock primitive
                raise JournalError("JOURNAL_LOCK", "Exclusive file locking is unavailable")
        except OSError as exc:
            try:
                fh.close()
            except OSError:
                pass
            raise JournalError("JOURNAL_LOCKED", "Command journal is locked by another process") from exc
        except JournalError:
            try:
                fh.close()
            except OSError:
                pass
            raise
        self._lock_fh = fh

    def _append_line(self, obj: Mapping) -> None:
        if self._fh is None:
            raise JournalError("JOURNAL_CLOSED", "Command journal is not open")
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            self._fh.write(line)
            self._fh.flush()
            os.fsync(self._fh.fileno())
        except OSError as exc:
            self._healthy = False
            raise JournalError("JOURNAL_IO", "Could not persist command journal") from exc

    def open(self) -> None:
        with self._lock:
            if self._opened:
                return
            try:
                self._capacity_exhausted = False
                self._healthy = False
                self._acquire_lock()
                self.path.parent.mkdir(parents=True, exist_ok=True)
                header_seen = False
                parsed: list[JournalEntry] = []
                if self.path.exists():
                    try:
                        text = self.path.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        raise JournalError("JOURNAL_IO", "Could not read command journal") from exc
                    for line_no, line in enumerate(text.splitlines(), 1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except (ValueError, TypeError):
                            raise JournalError(
                                "JOURNAL_CORRUPT", f"Journal line {line_no} is not valid JSON") from None
                        if not isinstance(obj, dict):
                            raise JournalError("JOURNAL_CORRUPT", f"Journal line {line_no} is invalid")
                        if "command_id" not in obj and (
                                obj.get("kind") == "header"
                                or obj.get("journal") == "tongpin-command-journal"):
                            if header_seen:
                                raise JournalError("JOURNAL_CORRUPT", "Duplicate journal header")
                            header_seen = True
                            if "account_key" in obj and self.account_key and obj["account_key"] != self.account_key:
                                raise JournalError("JOURNAL_CORRUPT", "Journal belongs to a different account")
                            continue
                        entry = _entry_from_obj(obj)
                        existing = next((x for x in parsed if x.command_id == entry.command_id), None)
                        if existing is not None and existing.fingerprint != entry.fingerprint:
                            raise JournalError(
                                "JOURNAL_CORRUPT", "Journal contains conflicting fingerprints")
                        if existing is None:
                            if len(parsed) >= self.max_entries:
                                raise JournalError(
                                    "JOURNAL_CAPACITY", "Command journal exceeds capacity")
                            parsed.append(entry)
                        else:
                            parsed[parsed.index(existing)] = entry
                self._entries = {x.command_id: x for x in parsed}
                self._order = [x.command_id for x in parsed]
                if self.max_entries <= 0 or len(self._entries) >= self.max_entries:
                    self._capacity_exhausted = True
                try:
                    self._fh = open(self.path, "a", encoding="utf-8", newline="\n")
                except OSError as exc:
                    raise JournalError("JOURNAL_IO", "Could not open command journal") from exc
                self._healthy = True
                now_ms = int(self._clock() * 1000)
                for command_id in list(self._order):
                    entry = self._entries[command_id]
                    if entry.state in ("intent", "submitted"):
                        recovered = replace(
                            entry,
                            state="uncertain",
                            error=RECOVERY_ERROR,
                            updated_ms=now_ms,
                        )
                        self._append_line(_entry_to_obj(recovered))
                        self._entries[command_id] = recovered
                self._opened = True
            except Exception:
                try:
                    if self._fh is not None:
                        self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._release_lock()
                self._entries.clear()
                self._order.clear()
                self._opened = False
                self._healthy = False
                self._capacity_exhausted = False
                raise

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    os.fsync(self._fh.fileno())
                except OSError:
                    self._healthy = False
                try:
                    self._fh.close()
                except OSError:
                    pass
            self._fh = None
            self._release_lock()
            self._opened = False
            self._healthy = False

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def _require_open(self) -> None:
        if not self._opened or self._fh is None:
            raise JournalError("JOURNAL_CLOSED", "Command journal is not open")

    def _require_writable(self) -> None:
        self._require_open()
        if not self._healthy:
            raise JournalError("JOURNAL_IO", "Command journal is unhealthy")

    # -- reads ------------------------------------------------------------
    def find(self, command_id: str) -> JournalEntry | None:
        with self._lock:
            self._require_open()
            entry = self._entries.get(str(command_id))
            return replace(entry) if entry is not None else None

    def find_by_request_id(self, request_id: int) -> JournalEntry | None:
        with self._lock:
            self._require_open()
            number = int(request_id)
            for entry in self._entries.values():
                if entry.request_id == number:
                    return replace(entry)
            return None

    def has_unresolved(self) -> bool:
        with self._lock:
            return any(entry.state in UNRESOLVED_STATES for entry in self._entries.values())

    def used_request_ids(self) -> frozenset[int]:
        with self._lock:
            return frozenset(
                entry.request_id for entry in self._entries.values() if entry.request_id > 0)

    def entries(self) -> list[JournalEntry]:
        with self._lock:
            return [replace(self._entries[command_id]) for command_id in self._order]

    # -- writes -----------------------------------------------------------
    def append_intent(self, entry: JournalEntry) -> None:
        """Append a new command entry.  Rejected pre-intent entries are allowed."""

        with self._lock:
            self._require_writable()
            if not isinstance(entry, JournalEntry):
                raise JournalError("JOURNAL_CORRUPT", "Invalid journal entry")
            if not COMMAND_ID_RE.match(entry.command_id):
                raise JournalError("JOURNAL_CORRUPT", "Invalid command id")
            if not FINGERPRINT_RE.match(entry.fingerprint):
                raise JournalError("JOURNAL_CORRUPT", "Invalid fingerprint")
            if entry.state not in ("intent", "rejected"):
                raise JournalError("JOURNAL_CORRUPT", "New journal entry must be intent or rejected")
            if entry.command_id in self._entries:
                raise JournalError("JOURNAL_DUPLICATE", "Command id already exists")
            if len(self._entries) >= self.max_entries or self._capacity_exhausted:
                self._capacity_exhausted = True
                raise JournalError("JOURNAL_FULL", "Journal capacity reached")
            self._append_line(_entry_to_obj(entry))
            self._entries[entry.command_id] = replace(entry)
            self._order.append(entry.command_id)

    def append_state(self, entry: JournalEntry) -> None:
        with self._lock:
            self._require_writable()
            existing = self._entries.get(entry.command_id)
            if existing is None:
                raise JournalError("JOURNAL_MISSING", "Command id is not in the journal")
            if existing.fingerprint != entry.fingerprint:
                raise JournalError("JOURNAL_CONFLICT", "Command fingerprint changed")
            if existing.action != entry.action:
                raise JournalError("JOURNAL_CONFLICT", "Command action changed")
            if entry.request_id != existing.request_id:
                if existing.request_id != 0 or entry.request_id != 0:
                    raise JournalError("JOURNAL_CONFLICT", "Command request id changed")
            if entry.state not in JOURNAL_STATES:
                raise JournalError("JOURNAL_CORRUPT", "Invalid journal state")
            if existing.state in TERMINAL_STATES and entry.state != existing.state:
                raise JournalError("JOURNAL_TERMINAL", "Terminal command cannot change state")
            self._append_line(_entry_to_obj(entry))
            self._entries[entry.command_id] = replace(entry)


# ---------------------------------------------------------------------------
# OrderService worker
# ---------------------------------------------------------------------------


@dataclass
class _Prepared:
    entry: JournalEntry
    record: bytes
    origin: object | None
    expected_epoch: str | None
    received_utc_ms: int
    received_mono: float
    deadline_utc_ms: int
    action: str
    fill_policy: int
    account_id: str = ""
    server: str = ""


@dataclass
class _Tracked:
    entry: JournalEntry
    origin: object | None
    expected_epoch: str | None
    received_utc_ms: int
    received_mono: float
    deadline_utc_ms: int
    fill_policy: int
    awaiting: bool = True
    sent_mono: float = 0.0


def _deadline_valid(deadline_ms: int, now_utc_ms: int) -> bool:
    return (
        now_utc_ms > 0
        and deadline_ms > now_utc_ms
        and deadline_ms <= now_utc_ms + 30000
    )


def _deadline_ready(deadline_ms: int, received_utc_ms: int, received_mono: float,
                    now_utc_ms: int, now_mono: float) -> bool:
    if not _deadline_valid(deadline_ms, received_utc_ms):
        return False
    if not _deadline_valid(deadline_ms, now_utc_ms):
        return False
    if now_mono < received_mono:
        return False
    return (now_mono - received_mono) * 1000.0 < (deadline_ms - received_utc_ms)


def _looks_like_sender(value) -> bool:
    if value is None:
        return False
    return any(callable(getattr(value, name, None)) for name in (
        "send_json", "queue_text", "send_message", "send", "send_command_result"))


class OrderService:
    """Serial, journal-first order worker.

    All validation, idempotency and sending happen on the worker thread.  The
    public methods only enqueue events and never block on native I/O.

    Integration notes (documented because this module cannot own the websocket
    connection):

    * ``origin`` is the connection-like object that should receive
      ``command_result`` messages.  It may implement ``send_json(dict)``,
      ``queue_text(str)`` (JSON text), ``send_message(dict)`` or be callable.
    * ``set_sender(current_connection, pairing_service)`` tells the worker which
      connection is currently paired.  Results are delivered only while
      ``origin`` is still that connection.  If the pairing service exposes an
      ``identity()``/``identity`` dictionary, its fields (including the current
      ``epoch``) are merged into every command result and an epoch change drops
      old results instead of delivering them to a new session.
    * ``session.snapshot()`` supplies positions/orders/selected symbol/account;
      ``session.find_symbol(name)`` supplies the exact native symbol record;
      ``session.current_tick()`` supplies the quote; ``session.send_trade(record)``
      is called exactly once per validated command.
    """

    def __init__(
        self,
        session,
        journal: CommandJournal,
        *,
        trading_enabled: bool,
        clock: Callable[[], float] = time.time,
        result_timeout_sec: float = 30.0,
        min_interval_ms: int = 500,
        monotonic: Callable[[], float] | None = None,
        max_deviation_points: int = DEFAULT_MAX_DEVIATION_POINTS,
        max_spread_points: int = DEFAULT_MAX_SPREAD_POINTS,
        max_pending_deviation_pct: float = DEFAULT_MAX_PENDING_DEVIATION_PCT,
        pending_enabled: bool = True,
        comment_prefix: str = DEFAULT_COMMENT_PREFIX,
        write_comment: bool = True,
        capabilities: list[str] | None = None,
        margin_mode: str | None = None,
        netting_manage: bool | None = None,
    ):
        self._session = session
        self._journal = journal
        self._trading_enabled = bool(trading_enabled)
        self._clock = clock
        self._monotonic = monotonic or time.monotonic
        self._result_timeout_sec = max(0.0, float(result_timeout_sec))
        self._min_interval_ms = max(0, int(min_interval_ms))
        self._max_deviation_points = int(max_deviation_points)
        self._max_spread_points = int(max_spread_points)
        self._max_pending_deviation_pct = float(max_pending_deviation_pct)
        self._pending_enabled = bool(pending_enabled)
        self._comment_prefix = str(comment_prefix)
        self._write_comment = bool(write_comment)

        self._capabilities_override = list(capabilities) if capabilities is not None else None
        self._margin_mode_override = margin_mode
        self._netting_manage_override = netting_manage

        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._started = False
        self._stop = threading.Event()
        self._tracked: dict[int, _Tracked] = {}
        self._send_queue: deque[_Prepared] = deque()
        self._memory: dict[str, JournalEntry] = {}
        self._last_send_monotonic: float | None = None
        self._native_down = False
        self._sender_configured = False
        self._current_connection = _UNSET
        self._pairing = None
        self._identity_provider = None
        self._state_observer = None
        self._last_worker_error = ""

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="native-mt5-orders", daemon=True)
        self._thread.start()
        self._started = True

    def close(self, timeout: float = 2.0) -> None:
        if not self._started:
            return
        self._stop.set()
        try:
            self._queue.put(("stop",))
        except Exception:
            pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        self._started = False

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                event = self._queue.get(timeout=0.02)
            except queue.Empty:
                event = None
            if event is not None:
                kind = event[0]
                if kind == "stop":
                    break
                try:
                    self._dispatch(event)
                except Exception as exc:  # keep the worker alive for later results
                    self._last_worker_error = type(exc).__name__
            try:
                self._process_timeouts()
                self._drain_send_queue()
            except Exception as exc:  # pragma: no cover - defensive
                self._last_worker_error = type(exc).__name__

    def _dispatch(self, event) -> None:
        kind = event[0]
        if kind == "submit":
            _, command, origin, received_utc_ms, received_mono, last_send_at_receipt = event
            self._handle_submit(
                command, origin, received_utc_ms, received_mono, last_send_at_receipt)
        elif kind == "status":
            _, command_id, origin = event
            self._handle_status(command_id, origin)
        elif kind == "results":
            self._handle_results(event[1])
        elif kind == "disconnect":
            self._handle_disconnect(event[1] if len(event) > 1 else "")
        elif kind == "barrier":
            self._process_timeouts()
            self._drain_send_queue()
            event[1].set()

    # -- public API -------------------------------------------------------
    def set_sender(self, current_connection, pairing_service) -> None:
        """Remember the currently paired connection (or a getter for it)."""

        self._current_connection = current_connection
        self._pairing = pairing_service
        self._sender_configured = True

    def set_identity_provider(self, provider) -> None:
        self._identity_provider = provider

    def set_state_observer(self, observer) -> None:
        """Optional hook called after a broker result changes command state."""

        self._state_observer = observer

    def set_capabilities(self, capabilities: list[str] | None) -> None:
        self._capabilities_override = None if capabilities is None else list(capabilities)

    def submit(self, command: dict, origin) -> None:
        received_utc_ms = int(self._clock() * 1000)
        received_mono = self._monotonic()
        # Snapshot the send clock at receipt time; the worker may handle this
        # event after another queued command has already sent.
        last_send_at_receipt = self._last_send_monotonic
        self._queue.put((
            "submit", command, origin, received_utc_ms, received_mono,
            last_send_at_receipt,
        ))

    def status(self, command_id: str, origin) -> None:
        self._queue.put(("status", command_id, origin))

    def on_trade_result(self, results: list[dict]) -> None:
        # Called from the native actor thread: enqueue without blocking.
        try:
            self._queue.put(("results", list(results or [])))
        except Exception:
            pass

    def on_native_disconnect(self, reason: str = "") -> None:
        try:
            self._queue.put(("disconnect", reason))
        except Exception:
            pass

    def has_unresolved(self) -> bool:
        try:
            return self._journal.has_unresolved()
        except JournalError:
            return True

    def wait_idle(self, timeout: float = 2.0) -> bool:
        """Test/integration helper: wait until queued events and deadlines ran."""

        if not self._started:
            return False
        done = threading.Event()
        self._queue.put(("barrier", done))
        return done.wait(timeout)

    # -- sender / identity helpers ---------------------------------------
    def _resolve_current_connection(self):
        if not self._sender_configured:
            return None
        current = self._current_connection
        if current is _UNSET:
            return None
        if callable(current) and not _looks_like_sender(current):
            try:
                current = current()
            except Exception:
                return None
        return current

    @staticmethod
    def _same_connection(left, right) -> bool:
        if left is None or right is None:
            return False
        if left is right:
            return True
        try:
            if left == right:
                return True
        except Exception:
            pass
        left_id = getattr(left, "connection_id", None)
        right_id = getattr(right, "connection_id", None)
        return left_id is not None and left_id == right_id

    def _identity_fields(self) -> dict:
        identity: dict = {}
        for source in (self._identity_provider,):
            if source is None:
                continue
            value = source() if callable(source) else source
            if isinstance(value, Mapping):
                identity.update(value)
        pairing = self._pairing
        if pairing is not None:
            for name in ("identity", "current_identity", "pairing_identity"):
                value = getattr(pairing, name, None)
                try:
                    value = value() if callable(value) else value
                except Exception:
                    value = None
                if isinstance(value, Mapping):
                    identity.update(value)
                    break
            for name in ("policy", "identity_fields"):
                value = getattr(pairing, name, None)
                if callable(value):
                    try:
                        value = value()
                    except Exception:
                        value = None
                if isinstance(value, Mapping):
                    identity.update(value)
        current = self._resolve_current_connection()
        if current is not None:
            value = getattr(current, "identity", None)
            try:
                value = value() if callable(value) else value
            except Exception:
                value = None
            if isinstance(value, Mapping):
                identity.update(value)
        try:
            snapshot = self._session.snapshot()
        except Exception:
            snapshot = None
        if isinstance(snapshot, Mapping):
            account = snapshot.get("account")
            if isinstance(account, Mapping) and account.get("login") not in (None, ""):
                identity.setdefault("account_id", str(account.get("login")))
            for name in (
                "instance_id", "epoch", "server", "product", "features",
                "demo", "hedging", "netting_manage", "real_no_caps",
                "unrestricted", "block_reason", "real_trading",
                "quota_unrestricted", "read_only", "trade_enabled",
                "capabilities", "server_offset_sec", "account_key",
            ):
                if name in snapshot:
                    identity.setdefault(name, snapshot[name])
        return {key: identity[key] for key in IDENTITY_FIELDS if key in identity}

    def _origin_current(self, origin, expected_epoch: str | None) -> bool:
        if origin is None:
            return False
        if self._sender_configured:
            current = self._resolve_current_connection()
            if not self._same_connection(origin, current):
                return False
        pairing = self._pairing
        if pairing is not None:
            checker = getattr(pairing, "is_current", None)
            if callable(checker):
                try:
                    verdict = checker(origin)
                except TypeError:
                    try:
                        verdict = checker(origin, expected_epoch)
                    except Exception:
                        verdict = True
                except Exception:
                    verdict = True
                if verdict is False:
                    return False
        if expected_epoch:
            identity = self._identity_fields()
            current_epoch = identity.get("epoch")
            if current_epoch is not None and str(current_epoch) != str(expected_epoch):
                return False
            if current_epoch is None:
                current = self._resolve_current_connection()
                attr_epoch = getattr(current, "epoch", None)
                if attr_epoch is not None and str(attr_epoch) != str(expected_epoch):
                    return False
        return True

    def _send_message(self, origin, message: dict) -> bool:
        if origin is None:
            return False
        wrapper = getattr(origin, "wrap_command_result", None)
        if message.get("type") == "command_result" and callable(wrapper):
            try:
                wrapped = wrapper(dict(message))
            except Exception:
                wrapped = None
            if isinstance(wrapped, Mapping):
                message = dict(wrapped)
        try:
            sender = getattr(origin, "send_json", None)
            if callable(sender):
                sender(message)
                return True
            sender = getattr(origin, "send_command_result", None)
            if callable(sender) and message.get("type") == "command_result":
                sender(message)
                return True
            sender = getattr(origin, "queue_text", None)
            if callable(sender):
                sender(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
                return True
            sender = getattr(origin, "send_message", None)
            if callable(sender):
                sender(message)
                return True
            sender = getattr(origin, "send", None)
            if callable(sender):
                sender(message)
                return True
            if callable(origin):
                origin(message)
                return True
        except Exception:
            return False
        return False

    def _deliver(self, message: dict, origin, expected_epoch: str | None = None) -> bool:
        if not self._origin_current(origin, expected_epoch):
            return False
        if message.get("type") == "command_result":
            identity = self._identity_fields()
            if identity:
                message = {**message, **identity}
            message["server_time_ms"] = int(self._clock() * 1000)
        return self._send_message(origin, message)

    def _notify_state(self) -> None:
        observer = self._state_observer
        if callable(observer):
            try:
                observer()
            except Exception:
                pass
            return
        for target in (self._pairing, self._resolve_current_connection()):
            fn = getattr(target, "force_snapshot", None) if target is not None else None
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                return

    # -- message construction --------------------------------------------
    @staticmethod
    def _result_message(command_id: str, state: str, *, ok: bool = False,
                        retcode: int = 0, order: str = "", deal: str = "",
                        price: float = 0.0, volume: float = 0.0,
                        partial: bool = False, error: str = "",
                        server_time_ms: int = 0) -> dict:
        return {
            "type": "command_result",
            "command_id": command_id,
            "state": state,
            "ok": bool(ok),
            "retcode": int(retcode),
            "order": str(order) if order not in (None, "") else "0",
            "deal": str(deal) if deal not in (None, "") else "0",
            "price": float(price or 0.0),
            "volume": float(volume or 0.0),
            "partial": bool(partial),
            "error": str(error or ""),
            "server_time_ms": int(server_time_ms),
        }

    def _entry_message(self, entry: JournalEntry, *, state: str | None = None) -> dict:
        external_state = state or ("uncertain" if entry.state == "intent" else entry.state)
        error = entry.error
        if entry.state == "intent" and not error:
            error = INTENT_EXTERNAL_ERROR
        return self._result_message(
            entry.command_id,
            external_state,
            ok=external_state in ("completed", "submitted"),
            retcode=entry.retcode,
            order=entry.order,
            deal=entry.deal,
            price=entry.price if entry.price is not None else 0.0,
            volume=entry.volume if entry.volume is not None else 0.0,
            partial=entry.partial,
            error=error,
            server_time_ms=int(self._clock() * 1000),
        )

    @staticmethod
    def _error_message(code: str, error: str, request_id: str = "") -> dict:
        return {
            "type": "error",
            "code": code,
            "error": error,
            "request_id": request_id,
        }

    # -- command handling ------------------------------------------------
    def _handle_submit(self, command, origin, received_utc_ms: int, received_mono: float,
                       last_send_at_receipt: float | None = None) -> None:
        expected_epoch = self._expected_epoch(command, origin)
        if not isinstance(command, Mapping):
            self._deliver(self._error_message(
                "COMMAND_ID", "command_id must be 8..64 ASCII letters/digits/-/_"), origin)
            return
        command_id = command.get("command_id")
        if not isinstance(command_id, str) or not COMMAND_ID_RE.match(command_id):
            self._deliver(self._error_message(
                "COMMAND_ID", "command_id must be 8..64 ASCII letters/digits/-/_"), origin)
            return
        if set(command) - COMMAND_FIELDS:
            self._deliver(self._entry_message_placeholder(
                command_id, "Unknown command field"), origin, expected_epoch)
            return
        try:
            normalized = self._normalize_command(command)
            fingerprint = canonical_fingerprint(normalized)
        except OrderValidationError as exc:
            self._deliver(self._entry_message_placeholder(
                command_id, exc.message), origin, expected_epoch)
            return

        existing = self._memory.get(command_id)
        if existing is None:
            try:
                existing = self._journal.find(command_id)
            except JournalError:
                existing = None
            if existing is not None:
                self._memory[command_id] = existing
        if existing is not None:
            if existing.fingerprint != fingerprint:
                self._deliver(self._entry_message_placeholder(
                    command_id, CONFLICT_ERROR), origin, expected_epoch)
            else:
                self._deliver(self._entry_message(existing), origin, expected_epoch)
            return

        action = normalized["action"]
        try:
            self._validate_and_prepare(
                normalized, fingerprint, command, origin, expected_epoch,
                received_utc_ms, received_mono, last_send_at_receipt)
        except OrderValidationError as exc:
            self._record_rejection(
                command_id, fingerprint, action, exc.message, origin, expected_epoch)
        except JournalError as exc:
            # Do not leak journal paths/contents to the browser.
            message = (
                "Journal capacity reached; trading disabled until reviewed"
                if exc.code in ("JOURNAL_FULL", "JOURNAL_CAPACITY")
                else "READ_ONLY: journal"
            )
            self._deliver(self._entry_message_placeholder(
                command_id, message), origin, expected_epoch)

    def _expected_epoch(self, command, origin) -> str | None:
        if isinstance(command, Mapping):
            value = command.get("epoch")
            if isinstance(value, str) and value:
                return value
        value = getattr(origin, "epoch", None)
        return str(value) if value else None

    def _entry_message_placeholder(self, command_id: str, error: str) -> dict:
        return self._result_message(
            command_id,
            "rejected",
            ok=False,
            error=error,
            server_time_ms=int(self._clock() * 1000),
        )

    def _normalize_command(self, command: Mapping) -> dict:
        action = command.get("action")
        if not isinstance(action, str) or not action:
            raise OrderValidationError("ACTION", "Unsupported trading action")
        side = command.get("side", "")
        symbol = command.get("symbol", "")
        if not isinstance(side, str):
            raise OrderValidationError("SIDE", "Invalid command field")
        if not isinstance(symbol, str):
            raise OrderValidationError("FIELD", "Invalid command field")
        for name in ("position_ticket", "order_ticket", "ticket"):
            value = command.get(name, "")
            if value is not None and not isinstance(value, str):
                raise OrderValidationError("TICKET", f"{name} must be a decimal string")
        normalized = {
            "command_id": command.get("command_id"),
            "action": action,
            "side": side,
            "symbol": symbol,
            "volume": _json_number(command, "volume", 0),
            "price": _json_number(command, "price", 0),
            "sl": _json_number(command, "sl", 0),
            "tp": _json_number(command, "tp", 0),
            "deviation": _json_number(
                command, "deviation", self._max_deviation_points, integer=True),
            "expires_at_ms": _json_number(command, "expires_at_ms", 0, integer=True),
            "position_ticket": command.get("position_ticket") or "",
            "order_ticket": command.get("order_ticket") or "",
            "ticket": command.get("ticket") or "",
        }
        return normalized

    # -- validation -------------------------------------------------------
    def _snapshot(self) -> dict:
        try:
            snapshot = self._session.snapshot()
        except Exception:
            return {}
        return snapshot if isinstance(snapshot, Mapping) else {}

    @staticmethod
    def _snapshot_read_only(snapshot: Mapping) -> bool:
        if snapshot.get("read_only") is True or snapshot.get("trade_enabled") is False:
            return True
        account = snapshot.get("account")
        if isinstance(account, Mapping) and account.get("read_only") is True:
            return True
        if snapshot.get("connected") is False:
            return True
        return False

    def _snapshot_hedging(self, snapshot: Mapping):
        # NativeSession.snapshot() publishes both margin_mode and a derived
        # ``hedging`` boolean (False when the mode is unknown).  Check the
        # explicit mode first so an unknown mode stays read-only instead of
        # being mistaken for netting.
        if "margin_mode" in snapshot:
            value = snapshot.get("margin_mode")
            if value == "hedging":
                return True
            if value == "netting":
                return False
            return None
        if "hedging" in snapshot:
            value = snapshot.get("hedging")
            return value if isinstance(value, bool) else None
        account = snapshot.get("account")
        if isinstance(account, Mapping):
            value = account.get("margin_mode")
            if value == "hedging":
                return True
            if value == "netting":
                return False
        if self._margin_mode_override is not None:
            if self._margin_mode_override == "hedging":
                return True
            if self._margin_mode_override == "netting":
                return False
        return None

    def _current_capabilities(self, snapshot: Mapping) -> list[str] | None:
        if self._capabilities_override is not None:
            return list(self._capabilities_override)
        value = snapshot.get("capabilities")
        if isinstance(value, (list, tuple)):
            return [item for item in value if isinstance(item, str)]
        hedging = self._snapshot_hedging(snapshot)
        if hedging is None and "hedging" not in snapshot and "margin_mode" not in snapshot \
                and self._margin_mode_override is None:
            # The gateway already gated trading through ``trading_enabled`` and did
            # not publish account-mode metadata.  Do not invent a margin mode; allow
            # the explicitly supported action set in that integration mode.
            return ["market", "pending", "limit", "stop", "close", "cancel", "modify"]
        netting_manage = self._netting_manage_override
        if netting_manage is None:
            value = snapshot.get("netting_manage")
            netting_manage = value if isinstance(value, bool) else False
        return capabilities_for(
            trading_enabled=True,
            hedging=hedging,
            netting_manage=bool(netting_manage),
            pending_enabled=self._pending_enabled,
        )

    def _check_trading_capability(self, action: str, snapshot: Mapping) -> None:
        if self._native_down:
            raise OrderValidationError("READ_ONLY", "READ_ONLY: account")
        if not self._trading_enabled:
            raise OrderValidationError("READ_ONLY", "READ_ONLY: allow_trading")
        if self._journal.capacity_full:
            raise OrderValidationError(
                "JOURNAL_FULL", "Journal capacity reached; trading disabled until reviewed")
        if not self._journal.healthy:
            raise OrderValidationError("READ_ONLY", "READ_ONLY: journal")
        if self._snapshot_read_only(snapshot):
            raise OrderValidationError("READ_ONLY", "READ_ONLY: account")
        if action not in TRADING_ACTIONS:
            raise OrderValidationError("ACTION", "Unsupported trading action")
        capabilities = self._current_capabilities(snapshot)
        if capabilities is None or action not in capabilities:
            raise OrderValidationError(
                "READ_ONLY", "Action is not permitted by local policy")

    def _validate_and_prepare(self, normalized, fingerprint, original, origin,
                              expected_epoch, received_utc_ms, received_mono,
                              last_send_at_receipt: float | None = None) -> None:
        action = normalized["action"]
        snapshot = self._snapshot()
        self._check_trading_capability(action, snapshot)

        deadline_ms = int(normalized["expires_at_ms"])
        if not _deadline_valid(deadline_ms, received_utc_ms):
            raise OrderValidationError(
                "DEADLINE",
                "Command expired or deadline is more than 30s ahead; check computer clock")
        if self._rate_limited_against(received_mono, last_send_at_receipt):
            raise OrderValidationError("RATE_LIMIT", "Local command rate limit: wait 500ms")

        selected = snapshot.get("selected_symbol")
        if not isinstance(selected, str) or not selected:
            selected = snapshot.get("symbol") if isinstance(snapshot.get("symbol"), str) else ""
        if not selected:
            raise OrderValidationError("SYMBOL", "Symbol is not allowed by this EA")
        command_symbol = normalized["symbol"]
        if command_symbol and command_symbol != selected:
            raise OrderValidationError("SYMBOL", "Symbol is not allowed by this EA")
        if action in OPENING_ACTIONS and command_symbol != selected:
            raise OrderValidationError("SYMBOL", "Symbol is not allowed by this EA")
        if not self._account_matches(original, snapshot, expected_epoch):
            raise OrderValidationError("ACCOUNT", "Account changed before submission")

        deviation = int(normalized["deviation"])
        if deviation < 0 or deviation > self._max_deviation_points:
            raise OrderValidationError("DEVIATION", "Deviation exceeds local limit")

        tick = self._quote(selected, snapshot)
        if tick is None:
            raise OrderValidationError("QUOTE", "No current broker quote")

        netting_restricted = self._is_netting_restricted(snapshot)
        if netting_restricted:
            if action in ("close", "modify", "limit", "stop"):
                raise OrderValidationError(
                    "NETTING",
                    "NETTING_MANAGEMENT_REQUIRED: pending orders/position management "
                    "need explicit netting authority")
            if action == "market" and self._has_same_symbol_exposure(snapshot, selected):
                raise OrderValidationError(
                    "NETTING",
                    "NETTING_EXPOSURE: a new order could change an existing position outside local consent")

        prepared = self._action_plan(
            normalized, original, snapshot, selected, tick, action, deviation)
        request_id = self._allocate_request_id()
        now_ms = int(self._clock() * 1000)
        comment = (
            f"{self._comment_prefix}{normalized['command_id'][:26]}"
            if self._write_comment else ""
        )
        # Build the pure 800-byte record before persisting the intent.  The
        # closure also validates account/symbol state that the builder needs.
        record = prepared["build"](request_id, comment)
        entry = JournalEntry(
            command_id=normalized["command_id"],
            fingerprint=fingerprint,
            action=action,
            request_id=request_id,
            state="intent",
            volume=None,
            price=None,
            created_ms=now_ms,
            updated_ms=now_ms,
        )
        # Build before persisting intent: a pure-record failure must not send.
        try:
            self._journal.append_intent(entry)
        except JournalError as exc:
            message = (
                "Journal capacity reached; trading disabled until reviewed"
                if exc.code in ("JOURNAL_FULL", "JOURNAL_CAPACITY")
                else "Could not flush durable intent; order was not sent"
            )
            self._deliver(self._entry_message_placeholder(
                normalized["command_id"], message), origin, expected_epoch)
            return
        self._memory[entry.command_id] = entry
        prepared_entry = JournalEntry(
            command_id=entry.command_id,
            fingerprint=entry.fingerprint,
            action=entry.action,
            request_id=entry.request_id,
            state="intent",
            created_ms=now_ms,
            updated_ms=now_ms,
        )
        prepared = _Prepared(
            entry=prepared_entry,
            record=record,
            origin=origin,
            expected_epoch=expected_epoch,
            received_utc_ms=received_utc_ms,
            received_mono=received_mono,
            deadline_utc_ms=deadline_ms,
            action=action,
            fill_policy=prepared["fill_policy"],
            account_id=original.get("account_id") if isinstance(original.get("account_id"), str) else "",
            server=original.get("server") if isinstance(original.get("server"), str) else "",
        )
        self._send_queue.append(prepared)

    def _account_matches(self, original: Mapping, snapshot: Mapping,
                         expected_epoch: str | None) -> bool:
        account = snapshot.get("account") if isinstance(snapshot.get("account"), Mapping) else {}
        command_account = original.get("account_id")
        if command_account and account.get("login") not in (None, ""):
            if str(command_account) != str(account.get("login")):
                return False
        command_server = original.get("server")
        snapshot_server = snapshot.get("server")
        if command_server and snapshot_server and str(command_server) != str(snapshot_server):
            return False
        if expected_epoch:
            identity = self._identity_fields()
            current_epoch = identity.get("epoch")
            if current_epoch is not None and str(current_epoch) != str(expected_epoch):
                return False
        return True

    def _rate_limited_against(self, now_mono: float, last: float | None) -> bool:
        if last is None:
            return False
        return (now_mono - last) * 1000.0 < self._min_interval_ms

    def _rate_limited(self, now_mono: float) -> bool:
        return self._rate_limited_against(now_mono, self._last_send_monotonic)

    def _quote(self, selected: str, snapshot: Mapping):
        tick = None
        getter = getattr(self._session, "current_tick", None)
        if callable(getter):
            try:
                tick = getter()
            except Exception:
                tick = None
        if not isinstance(tick, Mapping):
            maybe = snapshot.get("tick")
            tick = maybe if isinstance(maybe, Mapping) else None
        if tick is None:
            return None
        if tick.get("symbol") not in (None, "", selected):
            return None
        try:
            bid = float(tick.get("bid"))
            ask = float(tick.get("ask"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(bid) or not math.isfinite(ask) or bid <= 0 or ask <= 0:
            return None
        return {"symbol": selected, "bid": bid, "ask": ask}

    def _find_symbol(self, name: str) -> dict:
        finder = getattr(self._session, "find_symbol", None)
        if not callable(finder):
            raise OrderValidationError("SYMBOL", "Symbol specification unavailable")
        try:
            symbol = finder(name)
        except Exception:
            symbol = None
        if not isinstance(symbol, Mapping):
            raise OrderValidationError("SYMBOL", "Symbol is not allowed by this EA")
        for key in ("volume_min", "volume_max", "volume_step", "execution_mode", "filling_flags"):
            if key not in symbol:
                raise OrderValidationError("SYMBOL", "Symbol specification unavailable")
        return dict(symbol)

    def _position_rows(self, snapshot: Mapping) -> list[dict]:
        rows = snapshot.get("positions")
        return [dict(row) for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []

    def _order_rows(self, snapshot: Mapping) -> list[dict]:
        rows = snapshot.get("orders")
        return [dict(row) for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []

    @staticmethod
    def _position_ticket(row: Mapping) -> str:
        value = row.get("ticket")
        if value in (None, "", 0, "0"):
            value = row.get("position")
        return str(value) if value is not None else ""

    @staticmethod
    def _position_side(row: Mapping) -> str | None:
        kind = row.get("kind")
        if isinstance(kind, int) and not isinstance(kind, bool) and kind in (0, 1):
            return "buy" if kind == 0 else "sell"
        side = row.get("side")
        return side if side in ("buy", "sell") else None

    @staticmethod
    def _position_units(row: Mapping) -> int:
        units = row.get("volume_units")
        if isinstance(units, int) and not isinstance(units, bool):
            return units
        value = row.get("volume")
        if isinstance(value, int) and not isinstance(value, bool) and value > 1000:
            return value
        try:
            number = _to_decimal(value, "volume")
        except OrderValidationError:
            raise OrderValidationError("VOLUME", "Invalid position volume")
        units = number * Decimal(100_000_000)
        if units != units.to_integral_value():
            raise OrderValidationError("VOLUME", "Invalid position volume")
        return int(units)

    @staticmethod
    def _order_kind(row: Mapping) -> int | None:
        kind = row.get("kind")
        if isinstance(kind, int) and not isinstance(kind, bool):
            return kind
        label = row.get("type")
        if isinstance(label, str):
            return ORDER_KINDS.get(label) or ORDER_KINDS.get(label.replace("-", "_"))
        return None

    def _position(self, snapshot: Mapping, ticket: str) -> dict | None:
        for row in self._position_rows(snapshot):
            if str(row.get("ticket")) == ticket or str(row.get("position")) == ticket:
                return row
        return None

    def _order(self, snapshot: Mapping, ticket: str) -> dict | None:
        for row in self._order_rows(snapshot):
            if str(row.get("ticket")) == ticket:
                return row
        return None

    def _has_same_symbol_exposure(self, snapshot: Mapping, symbol: str) -> bool:
        for row in self._position_rows(snapshot):
            if row.get("symbol") == symbol:
                return True
        for row in self._order_rows(snapshot):
            if row.get("symbol") == symbol:
                return True
        return False

    def _is_netting_restricted(self, snapshot: Mapping) -> bool:
        hedging = self._snapshot_hedging(snapshot)
        if hedging is not False:
            return False
        netting_manage = self._netting_manage_override
        if netting_manage is None:
            value = snapshot.get("netting_manage")
            netting_manage = value if isinstance(value, bool) else False
        return not bool(netting_manage)

    @staticmethod
    def _price_valid(price: Decimal, symbol: Mapping) -> bool:
        if not price.is_finite() or price < 0:
            return False
        if price == 0:
            return True
        tick_size = symbol.get("tick_size")
        if tick_size is None:
            point = symbol.get("point")
            tick_size = point
        if tick_size is None:
            return False
        step = _to_decimal(tick_size, "tick_size")
        if step <= 0:
            return False
        ratio = price / step
        return abs(ratio - ratio.to_integral_value()) < Decimal("0.00001")

    @staticmethod
    def _stop_distance(symbol: Mapping, *, freeze: bool = False) -> Decimal:
        stops = int(symbol.get("stops_level", 0) or 0)
        if freeze:
            stops = max(stops, int(symbol.get("freeze_level", 0) or 0))
        point = symbol.get("point")
        if point is None:
            point = symbol.get("tick_size", 0)
        try:
            point_d = _to_decimal(point, "point")
        except OrderValidationError:
            point_d = Decimal(0)
        return Decimal(max(0, stops)) * point_d

    @classmethod
    def _stops_valid(cls, buy: bool, sl: Decimal, tp: Decimal, reference: Decimal,
                     symbol: Mapping) -> bool:
        if not cls._price_valid(sl, symbol) or not cls._price_valid(tp, symbol):
            return False
        distance = cls._stop_distance(symbol)
        if sl > 0:
            if buy:
                if sl >= reference or reference - sl < distance:
                    return False
            else:
                if sl <= reference or sl - reference < distance:
                    return False
        if tp > 0:
            if buy:
                if tp <= reference or tp - reference < distance:
                    return False
            else:
                if tp >= reference or reference - tp < distance:
                    return False
        return True

    @classmethod
    def _pending_side_valid(cls, action: str, buy: bool, price: Decimal, tick: Mapping,
                            symbol: Mapping) -> bool:
        if price <= 0:
            return False
        bid = _to_decimal(tick["bid"], "bid")
        ask = _to_decimal(tick["ask"], "ask")
        distance = cls._stop_distance(symbol, freeze=True)
        if action == "limit":
            return (price < ask and ask - price >= distance) if buy else (
                price > bid and price - bid >= distance)
        if action == "stop":
            return (price > ask and price - ask >= distance) if buy else (
                price < bid and bid - price >= distance)
        return False

    def _action_plan(self, normalized: Mapping, original: Mapping, snapshot: Mapping,
                     selected: str, tick: Mapping, action: str, deviation: int) -> dict:
        """Validate action-specific rules and return a record-builder closure."""

        symbol_name = selected
        symbol = self._find_symbol(selected)
        digits = int(symbol.get("digits", 0))
        volume = normalized["volume"]
        price = normalized["price"]
        sl = normalized["sl"]
        tp = normalized["tp"]

        if not self._price_valid(sl, symbol) or not self._price_valid(tp, symbol):
            raise OrderValidationError("PRICE", "SL/TP must be finite non-negative prices on tick grid")

        if action == "market":
            side = normalized["side"]
            if side not in ("buy", "sell"):
                raise OrderValidationError(
                    "SIDE", "Market order symbol/side/volume invalid")
            units = volume_units(volume, symbol)
            buy = side == "buy"
            if not self._stops_valid(
                    buy, sl, tp, Decimal(str(tick["bid"] if buy else tick["ask"])), symbol):
                raise OrderValidationError(
                    "STOPS", "SL/TP side or broker stop distance invalid")
            point = symbol.get("point")
            if self._max_spread_points > 0:
                try:
                    point_d = _to_decimal(point if point is not None else symbol.get("tick_size"), "point")
                except OrderValidationError:
                    point_d = Decimal(0)
                if point_d <= 0 or (Decimal(str(tick["ask"])) - Decimal(str(tick["bid"]))) / point_d > Decimal(self._max_spread_points):
                    raise OrderValidationError("SPREAD", "Spread exceeds local limit")
            tt = int(symbol["execution_mode"]) + 1
            fill = fill_policy_for(symbol, tt)

            def build(request_id: int, comment: str) -> bytes:
                return build_market_record(
                    request_id=request_id, login=self._login(snapshot),
                    symbol=symbol_name, digits=digits, volume_units=units,
                    trade_type=tt, fill_policy=fill, side=side,
                    stop_loss=float(sl), take_profit=float(tp),
                    deviation=deviation, comment=comment,
                )

            return {"build": build, "fill_policy": fill}

        if action in PENDING_ACTIONS:
            side = normalized["side"]
            if side not in ("buy", "sell"):
                raise OrderValidationError(
                    "SIDE", "Pending order symbol/side/volume invalid")
            if not self._pending_enabled:
                raise OrderValidationError("ACTION", "Pending orders are disabled by this EA")
            units = volume_units(volume, symbol)
            if not self._price_valid(price, symbol) or price <= 0:
                raise OrderValidationError(
                    "PRICE", "Pending price must be a positive price on the tick grid")
            buy = side == "buy"
            if not self._pending_side_valid(action, buy, price, tick, symbol):
                raise OrderValidationError(
                    "PRICE",
                    "Pending price is on the wrong side of the market "
                    "(buy limit < ask, buy stop > ask)")
            if not self._stops_valid(buy, sl, tp, price, symbol):
                raise OrderValidationError(
                    "STOPS", "Pending SL/TP must use the entry price and broker stop distance")
            if self._max_pending_deviation_pct > 0:
                mid = (Decimal(str(tick["bid"])) + Decimal(str(tick["ask"]))) / 2
                if mid > 0 and abs(price - mid) / mid * 100 > Decimal(str(self._max_pending_deviation_pct)):
                    raise OrderValidationError(
                        "PRICE", "Pending price deviates too far from the mid price")

            def build(request_id: int, comment: str) -> bytes:
                return build_pending_record(
                    request_id=request_id, login=self._login(snapshot),
                    symbol=symbol_name, digits=digits, volume_units=units,
                    price=float(price), trade_type=5, fill_policy=2,
                    action=action, side=side, stop_loss=float(sl), take_profit=float(tp),
                    deviation=deviation, comment=comment,
                )

            return {"build": build, "fill_policy": 2}

        if action == "close":
            ticket = self._required_ticket(normalized.get("position_ticket"),
                                           "Close disabled or position not found")
            if not ticket:
                raise OrderValidationError("POSITION", "Close disabled or position not found")
            row = self._position(snapshot, ticket)
            if row is None:
                raise OrderValidationError("POSITION", "Close disabled or position not found")
            if row.get("symbol") != selected:
                raise OrderValidationError("POSITION", "Position is outside local ownership policy")
            side = self._position_side(row)
            if side is None:
                raise OrderValidationError("POSITION", "Close disabled or position not found")
            position_units = self._position_units(row)
            if volume < 0:
                raise OrderValidationError(
                    "VOLUME", "Close volume exceeds position/local limit or is off grid")
            if volume == 0:
                units = _checked_units(position_units, symbol, volume)
            else:
                units = volume_units(volume, symbol)
                if units > position_units:
                    raise OrderValidationError(
                        "VOLUME", "Close volume exceeds position/local limit or is off grid")
            tt = int(symbol["execution_mode"]) + 1
            fill = fill_policy_for(symbol, tt)
            position_ticket = int(ticket)

            def build(request_id: int, comment: str) -> bytes:
                return build_close_record(
                    request_id=request_id, login=self._login(snapshot),
                    symbol=symbol_name, digits=digits,
                    position_kind=0 if side == "buy" else 1,
                    volume_units=units, position_ticket=position_ticket,
                    trade_type=tt, fill_policy=fill,
                    deviation=deviation, comment=comment,
                )

            return {"build": build, "fill_policy": fill}

        if action == "cancel":
            ticket = self._required_ticket(normalized.get("order_ticket"),
                                           "Cancel disabled or pending order not found")
            if not ticket:
                raise OrderValidationError("ORDER", "Cancel disabled or pending order not found")
            row = self._order(snapshot, ticket)
            if row is None:
                raise OrderValidationError("ORDER", "Cancel disabled or pending order not found")
            if row.get("symbol") != selected:
                raise OrderValidationError("ORDER", "Order is outside local ownership policy")
            kind = self._order_kind(row)
            if kind is None:
                raise OrderValidationError("ORDER", "Cancel disabled or pending order not found")
            order_ticket = int(ticket)
            fill = fill_policy_for(symbol, 8)

            def build(request_id: int, comment: str) -> bytes:
                return build_cancel_record(
                    request_id=request_id, login=self._login(snapshot),
                    symbol=symbol_name, digits=digits, order_kind=kind,
                    order_ticket=order_ticket, fill_policy=fill,
                    deviation=deviation, comment=comment,
                )

            return {"build": build, "fill_policy": fill}

        if action == "modify":
            if "sl" not in original or "tp" not in original:
                raise OrderValidationError(
                    "STOPS", "Modify requires explicit valid sl and tp (0 clears)")
            if sl < 0 or tp < 0:
                raise OrderValidationError(
                    "STOPS", "Modify requires explicit valid sl and tp (0 clears)")
            ticket = self._required_ticket(normalized.get("ticket"),
                                           "Modify disabled or position not found; "
                                           "pending-order modification is not supported in v1")
            if not ticket:
                raise OrderValidationError(
                    "POSITION",
                    "Modify disabled or position not found; pending-order modification is not supported in v1")
            row = self._position(snapshot, ticket)
            if row is None:
                raise OrderValidationError(
                    "POSITION",
                    "Modify disabled or position not found; pending-order modification is not supported in v1")
            if row.get("symbol") != selected:
                raise OrderValidationError("POSITION", "Position is outside local ownership policy")
            side = self._position_side(row)
            if side is None:
                raise OrderValidationError(
                    "POSITION", "Modify disabled or position not found; pending-order modification is not supported in v1")
            buy = side == "buy"
            if not sl.is_finite() or not tp.is_finite() or sl < 0 or tp < 0:
                raise OrderValidationError(
                    "STOPS", "Modify requires explicit valid sl and tp (0 clears)")
            if not self._stops_valid(
                    buy, sl, tp, Decimal(str(tick["bid"] if buy else tick["ask"])), symbol):
                raise OrderValidationError(
                    "STOPS", "Modify requires explicit valid sl and tp (0 clears)")
            fill = fill_policy_for(symbol, 6)
            position_ticket = int(ticket)

            def build(request_id: int, comment: str) -> bytes:
                return build_modify_position_record(
                    request_id=request_id, login=self._login(snapshot),
                    symbol=symbol_name, digits=digits,
                    position_kind=0 if buy else 1, position_ticket=position_ticket,
                    stop_loss=float(sl), take_profit=float(tp),
                    fill_policy=fill, deviation=deviation, comment=comment,
                )

            return {"build": build, "fill_policy": fill}

        raise OrderValidationError("ACTION", "Unsupported trading action")

    def _login(self, snapshot: Mapping) -> int:
        account = snapshot.get("account")
        if isinstance(account, Mapping):
            try:
                return _login_int(account.get("login", 0))
            except OrderValidationError:
                raise
        raise OrderValidationError("ACCOUNT", "Account is not stable")

    @staticmethod
    def _required_ticket(value, error: str) -> str:
        if isinstance(value, str) and DECIMAL_ID_RE.match(value) and int(value) > 0:
            return value
        return ""

    def _allocate_request_id(self) -> int:
        used: set[int] = set(self._tracked)
        try:
            used.update(self._journal.used_request_ids())
        except JournalError:
            pass
        for _ in range(10000):
            candidate = secrets.randbelow(MAX_REQUEST_ID) + 1
            if candidate not in used:
                return candidate
        start = secrets.randbelow(MAX_REQUEST_ID) + 1
        for offset in range(MAX_REQUEST_ID):
            candidate = ((start + offset - 1) % MAX_REQUEST_ID) + 1
            if candidate not in used:
                return candidate
        raise OrderValidationError("REQUEST_ID", "No request id available")

    # -- send queue / results --------------------------------------------
    def _has_awaiting(self) -> bool:
        return any(item.awaiting for item in self._tracked.values())

    def _drain_send_queue(self) -> None:
        while self._send_queue and not self._has_awaiting() and not self._stop.is_set():
            prepared = self._send_queue.popleft()
            self._send_prepared(prepared)

    def _send_prepared(self, prepared: _Prepared) -> bool:
        entry = prepared.entry
        snapshot = self._snapshot()
        error = ""
        if self._native_down:
            error = "Trading permission changed before submission"
        elif not self._trading_enabled or not self._journal.healthy or self._journal.capacity_full:
            error = "Trading permission changed before submission"
        elif self._snapshot_read_only(snapshot):
            error = "Trading permission changed before submission"
        elif prepared.action not in (self._current_capabilities(snapshot) or []):
            error = "Trading permission changed before submission"
        else:
            if not self._account_matches(
                    {"account_id": prepared.account_id, "server": prepared.server},
                    snapshot, prepared.expected_epoch):
                error = "Account changed before submission"
            elif not _deadline_ready(
                    prepared.deadline_utc_ms, prepared.received_utc_ms,
                    prepared.received_mono, int(self._clock() * 1000),
                    self._monotonic()):
                error = "Command expired before submission; order was not sent"
            elif self._rate_limited(self._monotonic()):
                error = "Local command rate limit: wait 500ms"
        if error:
            self._reject_intent(entry, error, prepared.origin, prepared.expected_epoch)
            return False

        self._last_send_monotonic = self._monotonic()
        try:
            self._session.send_trade(prepared.record)
        except Exception:
            uncertain = replace(
                entry,
                state="uncertain",
                error="Submission result unknown; native send failed",
                updated_ms=int(self._clock() * 1000),
            )
            self._update_entry(uncertain, prepared.origin, prepared.expected_epoch,
                               notify=False, track=False)
            self._tracked[entry.request_id] = _Tracked(
                entry=uncertain,
                origin=prepared.origin,
                expected_epoch=prepared.expected_epoch,
                received_utc_ms=prepared.received_utc_ms,
                received_mono=prepared.received_mono,
                deadline_utc_ms=prepared.deadline_utc_ms,
                fill_policy=prepared.fill_policy,
                awaiting=False,
                sent_mono=self._last_send_monotonic,
            )
            return False

        tracked = _Tracked(
            entry=entry,
            origin=prepared.origin,
            expected_epoch=prepared.expected_epoch,
            received_utc_ms=prepared.received_utc_ms,
            received_mono=prepared.received_mono,
            deadline_utc_ms=prepared.deadline_utc_ms,
            fill_policy=prepared.fill_policy,
            awaiting=True,
            sent_mono=self._monotonic(),
        )
        self._tracked[entry.request_id] = tracked
        return True

    def _reject_intent(self, entry: JournalEntry, message: str, origin,
                       expected_epoch: str | None) -> None:
        rejected = replace(
            entry,
            state="rejected",
            error=_safe_error(message),
            updated_ms=int(self._clock() * 1000),
        )
        self._update_entry(rejected, origin, expected_epoch, notify=False, track=False)

    def _record_rejection(self, command_id: str, fingerprint: str, action: str,
                          message: str, origin, expected_epoch: str | None) -> None:
        now_ms = int(self._clock() * 1000)
        entry = JournalEntry(
            command_id=command_id,
            fingerprint=fingerprint,
            action=action,
            request_id=0,
            state="rejected",
            error=_safe_error(message),
            created_ms=now_ms,
            updated_ms=now_ms,
        )
        persisted = False
        if self._journal.healthy and not self._journal.capacity_full:
            try:
                self._journal.append_intent(entry)
                persisted = True
            except JournalError:
                persisted = False
        if persisted:
            self._memory[command_id] = entry
        self._deliver(self._entry_message(entry), origin, expected_epoch)

    def _update_entry(self, entry: JournalEntry, origin, expected_epoch: str | None, *,
                      notify: bool, track: bool) -> None:
        self._memory[entry.command_id] = entry
        try:
            self._journal.append_state(entry)
        except JournalError:
            # Keep the in-memory result; journal health now blocks new intents.
            pass
        self._deliver(self._entry_message(entry), origin, expected_epoch)
        if notify:
            self._notify_state()

    def _process_timeouts(self) -> None:
        now_mono = self._monotonic()
        for tracked in list(self._tracked.values()):
            if not tracked.awaiting:
                continue
            if (now_mono - tracked.sent_mono) < self._result_timeout_sec:
                continue
            entry = tracked.entry
            if entry.state in TERMINAL_STATES:
                tracked.awaiting = False
                continue
            uncertain = replace(
                entry,
                state="uncertain",
                error="Submission result unknown; no TradeResult received",
                updated_ms=int(self._clock() * 1000),
            )
            tracked.entry = uncertain
            tracked.awaiting = False
            self._update_entry(uncertain, tracked.origin, tracked.expected_epoch,
                               notify=False, track=True)

    def _handle_results(self, results: Iterable[dict]) -> None:
        for result in results:
            if not isinstance(result, Mapping):
                continue
            try:
                request_id = int(result.get("request_id", 0))
                retcode = int(result.get("status", result.get("retcode", 0)))
            except (TypeError, ValueError):
                continue
            tracked = self._tracked.get(request_id)
            if tracked is None:
                continue
            entry = tracked.entry
            if entry.state in TERMINAL_STATES:
                continue
            state = submission_state(entry.action, retcode, tracked.fill_policy)
            comment = _safe_error(result.get("comment", ""))
            error = comment if state in ("rejected", "uncertain") else ""
            if state == "rejected" and not error:
                error = "Broker rejected the command"
            volume = None
            try:
                raw_volume = result.get("volume")
                if raw_volume is not None and not isinstance(raw_volume, bool):
                    number = float(raw_volume) / 100_000_000
                    if math.isfinite(number):
                        volume = round(number, 8)
            except (TypeError, ValueError):
                volume = None
            price = None
            try:
                raw_price = result.get("price")
                if raw_price is not None and not isinstance(raw_price, bool):
                    number = float(raw_price)
                    if math.isfinite(number):
                        price = number
            except (TypeError, ValueError):
                price = None
            order_value = result.get("order")
            if order_value in (None, "", 0, "0"):
                order_value = result.get("ticket")
            updated = replace(
                entry,
                state=state,
                order=_optional_ticket(order_value),
                deal=_optional_ticket(result.get("deal")),
                volume=volume,
                price=price,
                retcode=max(0, retcode),
                partial=retcode == 10010,
                error=error,
                updated_ms=int(self._clock() * 1000),
            )
            tracked.awaiting = False
            tracked.entry = updated
            self._update_entry(updated, tracked.origin, tracked.expected_epoch,
                               notify=True, track=False)
            if state in TERMINAL_STATES:
                self._tracked.pop(request_id, None)

    def _handle_status(self, command_id, origin) -> None:
        if not isinstance(command_id, str) or not COMMAND_ID_RE.match(command_id):
            self._deliver(self._error_message(
                "COMMAND_ID", "Invalid command id"), origin)
            return
        entry = self._memory.get(command_id)
        if entry is None:
            try:
                entry = self._journal.find(command_id)
            except JournalError:
                entry = None
            if entry is not None:
                self._memory[command_id] = entry
        if entry is None:
            message = self._result_message(
                command_id,
                "not_found",
                ok=False,
                error=UNKNOWN_STATUS_ERROR,
                server_time_ms=int(self._clock() * 1000),
            )
            self._deliver(message, origin)
            return
        self._deliver(self._entry_message(entry), origin)

    def _handle_disconnect(self, reason: str = "") -> None:
        self._native_down = True
        now_ms = int(self._clock() * 1000)
        queued = list(self._send_queue)
        self._send_queue.clear()
        for prepared in queued:
            uncertain = replace(
                prepared.entry,
                state="uncertain",
                error="Native connection closed; outcome unknown. "
                      "Do not automatically resubmit.",
                updated_ms=now_ms,
            )
            self._memory[uncertain.command_id] = uncertain
            try:
                self._journal.append_state(uncertain)
            except JournalError:
                pass
            self._deliver(self._entry_message(uncertain), prepared.origin, prepared.expected_epoch)
        for tracked in list(self._tracked.values()):
            if tracked.entry.state in TERMINAL_STATES:
                continue
            if tracked.entry.state == "intent" or tracked.entry.state == "submitted":
                uncertain = replace(
                    tracked.entry,
                    state="uncertain",
                    error="Native connection closed; outcome unknown. "
                          "Do not automatically resubmit.",
                    updated_ms=now_ms,
                )
                tracked.entry = uncertain
                tracked.awaiting = False
                self._update_entry(uncertain, tracked.origin, tracked.expected_epoch,
                                   notify=False, track=True)
            else:
                tracked.awaiting = False


__all__ = [
    "CommandJournal",
    "JournalEntry",
    "JournalError",
    "OrderService",
    "OrderValidationError",
    "build_cancel_record",
    "build_close_record",
    "build_market_record",
    "build_modify_order_record",
    "build_modify_position_record",
    "build_pending_record",
    "canonical_fingerprint",
    "capabilities_for",
    "fill_policy_for",
    "pending_order_type",
    "submission_state",
    "volume_units",
]
