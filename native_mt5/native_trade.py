#!/usr/bin/env python3
"""自己实现的 MT5 原生交易 CLI（不使用 MT5 终端 / broker-wire）。

例子：
    .venv/bin/python native_trade.py account
    .venv/bin/python native_trade.py symbols EUR
    .venv/bin/python native_trade.py positions
    .venv/bin/python native_trade.py buy EURUSD 0.01 --sl 1.08 --tp 1.10
    .venv/bin/python native_trade.py sell EURUSD 0.01
    .venv/bin/python native_trade.py close 12345678
    .venv/bin/python native_trade.py modify 12345678 --sl 1.085 --tp 1.095
    .venv/bin/python native_trade.py pending EURUSD buy-limit 0.01 1.08
    .venv/bin/python native_trade.py modify-order 12345678 --price 1.075 --sl 1.07 --tp 1.09
    .venv/bin/python native_trade.py cancel 12345678
    .venv/bin/python native_trade.py self-test-invalid-volume EURUSD

真实会下单的命令都会先打印要发送的字段，再等待服务器 TradeResult。
注意：这会是真实账户操作。当前会话在 market closed 时会返回 10018（MARKET_CLOSED）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values

from mt5native import (
    MT5ProtocolError, MT5Session, build_trade_record, decode_quotes, quote_prices,
)

ROOT = Path(__file__).resolve().parent

RETCODES = {
    10004: "REQUOTE", 10006: "REJECT", 10007: "CANCEL", 10008: "PLACED",
    10009: "DONE", 10010: "DONE_PARTIAL", 10011: "ERROR", 10012: "TIMEOUT",
    10013: "INVALID", 10014: "INVALID_VOLUME", 10015: "INVALID_PRICE",
    10016: "INVALID_STOPS", 10017: "TRADE_DISABLED", 10018: "MARKET_CLOSED",
    10019: "NO_MONEY", 10020: "PRICE_CHANGED", 10021: "PRICE_OFF",
    10022: "INVALID_EXPIRATION", 10023: "ORDER_CHANGED", 10024: "TOO_MANY_REQUESTS",
    10025: "NO_CHANGES", 10026: "SERVER_DISABLES_AT", 10027: "CLIENT_DISABLES_AT",
    10028: "LOCKED", 10029: "FROZEN", 10030: "INVALID_FILL", 10031: "CONNECTION",
    10032: "ONLY_REAL_ACCOUNTS", 10033: "LIMIT_ORDERS", 10034: "LIMIT_VOLUME",
    10035: "INVALID_ORDER", 10036: "POSITION_CLOSED", 10038: "INVALID_CLOSE_VOLUME",
    10039: "CLOSE_ORDER_EXIST", 10040: "LIMIT_POSITIONS", 10041: "REJECT_CANCEL",
    10042: "REVERSE_CLOSED", 10043: "LONG_ONLY", 10044: "SHORT_ONLY",
    10045: "CLOSE_ONLY", 10046: "FIFO_CLOSE",
}
PENDING_KINDS = {
    "buy-limit": 2, "sell-limit": 3, "buy-stop": 4, "sell-stop": 5,
    "buy-stop-limit": 6, "sell-stop-limit": 7,
}


def read_env():
    cfg = dotenv_values(ROOT / ".env", interpolate=False)
    cfg = {k: (v or "").strip() for k, v in cfg.items()}
    profile = json.loads((ROOT / cfg.get("MT5_NATIVE_PROFILE", "native_profile.json")).read_text())
    addr = cfg["MT5_NATIVE_ADDRESS"]
    host, _, port = addr.rpartition(":")
    return cfg, profile, host, int(port)


def new_session() -> MT5Session:
    cfg, profile, host, port = read_env()
    s = MT5Session(host, port, int(cfg["MT5_LOGIN"]), cfg["MT5_PASSWORD"],
                   int(cfg.get("MT5_CLIENT_BUILD", "6182")),
                   int(cfg.get("MT5_SERVER_BUILD", "5830")),
                   cfg["MT5_SERVER"], profile["environment"])
    s.login()
    return s


def new_request_id() -> int:
    rid = int(time.time() * 1000) % 2_000_000_000
    return rid or 1


def volume_units_from_lots(lots: str | float, sym: dict) -> int:
    try:
        units = int(Decimal(str(lots)) * Decimal(100_000_000))
    except (InvalidOperation, ValueError):
        raise SystemExit(f"invalid volume: {lots}")
    if units <= 0 or units < sym["volume_min"] or units > sym["volume_max"]:
        raise SystemExit(
            f"volume {lots} out of range: min={sym['volume_min'] / 1e8} "
            f"max={sym['volume_max'] / 1e8}")
    if sym["volume_step"] <= 0 or units % sym["volume_step"]:
        raise SystemExit(
            f"volume {lots} is not a multiple of step {sym['volume_step'] / 1e8}")
    return units


def fill_policy_for(sym: dict, trade_type: int) -> int:
    if trade_type == 5:
        return 2
    if sym["execution_mode"] >= 2 and sym["filling_flags"] & 2:
        return 1
    return 0


def print_result(r: dict) -> int:
    code = r.get("status")
    print(f"status={code} ({RETCODES.get(code, 'unknown')}) request_id={r.get('request_id')} "
          f"deal={r.get('deal')} ticket={r.get('ticket')} volume={r.get('volume') / 1e8:g} "
          f"price={r.get('price')} comment={r.get('comment')!r}")
    ok = 10008 <= code <= 10010
    print("SUCCESS" if ok else "NOT-EXECUTED/REJECTED")
    return 0 if ok else 2


def cmd_account(args):
    s = new_session()
    try:
        print(json.dumps(s.summary(), ensure_ascii=False, indent=2))
    finally:
        s.close()
    return 0


def cmd_symbols(args):
    s = new_session()
    try:
        q = (args.pattern or "").lower()
        rows = [x for x in s.state["symbols"] if q in x["name"].lower()]
        print(f"{'name':<10} {'digits':>6} {'exec':>4} {'fillflags':>9} {'min':>8} {'step':>8} "
              f"{'max':>12} {'stops':>5} {'id':>10}")
        for x in rows:
            print(f"{x['name']:<10} {x['digits']:>6} {x['execution_mode']:>4} {x['filling_flags']:>9} "
                  f"{x['volume_min'] / 1e8:>8g} {x['volume_step'] / 1e8:>8g} "
                  f"{x['volume_max'] / 1e8:>12g} {x['stops_level']:>5} {x['id']:>10}")
        print(f"{len(rows)} symbols")
    finally:
        s.close()
    return 0


def _print_positions(s):
    if not s.state["positions"]:
        print("no open positions")
        return
    for p in s.state["positions"]:
        print(f"ticket={p['ticket']} position={p['position']} {p['symbol']} "
              f"{'BUY' if p['kind'] == 0 else 'SELL'} vol={p['volume'] / 1e8:g} "
              f"open={p['price_open']} sl={p['sl']} tp={p['tp']} profit={p['profit']} "
              f"comment={p['comment']!r}")


def _print_orders(s):
    if not s.state["orders"]:
        print("no pending orders")
        return
    for o in s.state["orders"]:
        print(f"ticket={o['ticket']} {o['symbol']} kind={o['kind']} "
              f"vol={o['volume'] / 1e8:g} price={o['price']} sl={o['sl']} tp={o['tp']} "
              f"state={o['state']} comment={o['comment']!r}")


def cmd_positions(args):
    s = new_session()
    try:
        _print_positions(s)
    finally:
        s.close()
    return 0


def cmd_orders(args):
    s = new_session()
    try:
        _print_orders(s)
    finally:
        s.close()
    return 0


def cmd_quote(args):
    s = new_session()
    try:
        sym = s.find_symbol(args.symbol)
        if not sym:
            print(f"unknown symbol {args.symbol}")
            return 1
        s.subscribe([sym["id"]])
        deadline = time.monotonic() + args.seconds
        bid = ask = None
        last_time = 0
        while time.monotonic() < deadline:
            m = s.next_message(min(1.0, max(0.05, deadline - time.monotonic())))
            if m is None:
                continue
            if m.command in (50, 51):
                for row in decode_quotes(m.payload, m.command):
                    if row["symbol_id"] != sym["id"]:
                        continue
                    b, a, t = quote_prices(row, sym["digits"])
                    if b:
                        bid = b
                    if a:
                        ask = a
                    last_time = t or last_time
                    if bid and ask:
                        print(f"{sym['name']} bid={bid} ask={ask} spread={ask - bid:.{sym['digits']}f} "
                              f"time_ms={last_time} (cmd {m.command})")
                        return 0
        if bid or ask:
            print(f"{sym['name']} bid={bid} ask={ask} time_ms={last_time}")
            return 0
        print(f"no quote received for {sym['name']} within {args.seconds}s.")
        return 2
    finally:
        s.close()


def _send_and_wait(s, record, what):
    print(f"{what}: sending {len(record)}-byte record ...")
    rid = s.send_trade(record)
    print(f"request_id={rid}; waiting for TradeResult (cmd55/subtype35) ...")
    r = s.wait_trade_result(rid, timeout=120)
    return print_result(r)


def cmd_market(args):
    s = new_session()
    try:
        sym = s.find_symbol(args.symbol)
        if not sym:
            print(f"unknown symbol {args.symbol}; try: native_trade.py symbols")
            return 1
        units = volume_units_from_lots(args.volume, sym)
        tt = sym["execution_mode"] + 1
        order_type = 0 if args.side == "buy" else 1
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=tt, symbol=sym["name"], digits=sym["digits"],
            volume_units=units, order_type=order_type,
            fill_policy=fill_policy_for(sym, tt),
            stop_loss=args.sl, take_profit=args.tp, comment=args.comment,
        )
        print(f"{args.side.upper()} {sym['name']} {args.volume} lots, "
              f"trade_type={tt}, fill_policy={fill_policy_for(sym, tt)}, "
              f"sl={args.sl}, tp={args.tp}")
        return _send_and_wait(s, rec, f"market {args.side}")
    finally:
        s.close()


def cmd_close(args):
    s = new_session()
    try:
        p = next((x for x in s.state["positions"]
                  if x["ticket"] == args.ticket or x["position"] == args.ticket), None)
        if not p:
            print(f"position {args.ticket} not found in current state")
            _print_positions(s)
            return 1
        sym = s.find_symbol(p["symbol"])
        units = p["volume"] if args.volume is None else volume_units_from_lots(args.volume, sym)
        if units > p["volume"]:
            print("close volume exceeds position")
            return 1
        tt = sym["execution_mode"] + 1
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=tt, symbol=p["symbol"], digits=sym["digits"], volume_units=units,
            order_type=1 - p["kind"], fill_policy=fill_policy_for(sym, tt),
            position_ticket=p["ticket"], comment=args.comment,
        )
        return _send_and_wait(s, rec, f"close position {p['ticket']}")
    finally:
        s.close()


def cmd_modify(args):
    s = new_session()
    try:
        p = next((x for x in s.state["positions"]
                  if x["ticket"] == args.ticket or x["position"] == args.ticket), None)
        if not p:
            print(f"position {args.ticket} not found in current state")
            return 1
        sym = s.find_symbol(p["symbol"])
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=6, symbol=p["symbol"], digits=sym["digits"], order_type=p["kind"],
            fill_policy=fill_policy_for(sym, 6), position_ticket=p["ticket"],
            stop_loss=p["sl"] if args.sl is None else args.sl,
            take_profit=p["tp"] if args.tp is None else args.tp,
            comment="",
        )
        return _send_and_wait(s, rec, f"modify position {p['ticket']}")
    finally:
        s.close()


def cmd_pending(args):
    s = new_session()
    try:
        sym = s.find_symbol(args.symbol)
        if not sym:
            print(f"unknown symbol {args.symbol}")
            return 1
        units = volume_units_from_lots(args.volume, sym)
        expiration_time = 0
        expiration_type = 0
        if args.expires:
            tz = s.state.get("server_timezone_minutes")
            if tz is None:
                print("server timezone unknown; cannot compute order expiration")
                return 1
            expiration_time = int(time.time()) + int(tz) * 60 + args.expires
            expiration_type = 2
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=5, symbol=sym["name"], digits=sym["digits"], volume_units=units,
            order_type=PENDING_KINDS[args.kind], fill_policy=2,
            price=args.price, stop_loss=args.sl, take_profit=args.tp,
            stop_limit_price=args.stop_limit,
            expiration_time=expiration_time, expiration_type=expiration_type,
            comment=args.comment,
        )
        return _send_and_wait(s, rec, f"pending {args.kind}")
    finally:
        s.close()


def cmd_modify_order(args):
    s = new_session()
    try:
        o = next((x for x in s.state["orders"] if x["ticket"] == args.ticket), None)
        if not o:
            print(f"order {args.ticket} not found in current state")
            _print_orders(s)
            return 1
        sym = s.find_symbol(o["symbol"])
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=7, symbol=o["symbol"], digits=sym["digits"], order_type=o["kind"],
            fill_policy=fill_policy_for(sym, 7), order_ticket=o["ticket"],
            price=o["price"] if args.price is None else args.price,
            stop_loss=o["sl"] if args.sl is None else args.sl,
            take_profit=o["tp"] if args.tp is None else args.tp,
            stop_limit_price=o["stop_limit"], expiration_time=o["expiration"],
            expiration_type=2 if o["expiration"] > 0 else 0,
        )
        return _send_and_wait(s, rec, f"modify order {o['ticket']}")
    finally:
        s.close()


def cmd_cancel(args):
    s = new_session()
    try:
        o = next((x for x in s.state["orders"] if x["ticket"] == args.ticket), None)
        if not o:
            print(f"order {args.ticket} not found in current state")
            _print_orders(s)
            return 1
        sym = s.find_symbol(o["symbol"])
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=8, symbol=o["symbol"], digits=sym["digits"], order_type=o["kind"],
            fill_policy=fill_policy_for(sym, 8), order_ticket=o["ticket"],
        )
        return _send_and_wait(s, rec, f"cancel order {o['ticket']}")
    finally:
        s.close()


def cmd_bars(args):
    """Read-only recent M1 history via command 102 (broker clock)."""
    s = new_session()
    try:
        sym = s.find_symbol(args.symbol)
        if not sym:
            print(f"unknown symbol {args.symbol}")
            return 1
        offset = int(s.state.get("server_timezone_minutes") or 0) * 60
        now_broker = int(time.time()) + offset
        end = args.to_ts if args.to_ts is not None else now_broker
        start = args.from_ts if args.from_ts is not None else end - int(args.minutes) * 60
        rows = s.history_bars(sym["name"], start, end, max_bars=args.max_bars)
        print(f"{sym['name']} M1 {len(rows)} bars; broker clock {start}..{end}")
        for row in rows[-max(0, args.tail):]:
            print(f"  {row['time']} O={row['open']} H={row['high']} L={row['low']} "
                  f"C={row['close']} tick_volume={row['tick_volume']} spread={row['spread']}")
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
        return 0
    finally:
        s.close()


def cmd_self_test(args):
    """发送 volume=0 的请求：证明签名/加密交易通道被服务器接受，但不会成交。"""
    s = new_session()
    try:
        sym = s.find_symbol(args.symbol)
        if not sym:
            print(f"unknown symbol {args.symbol}")
            return 1
        rec = build_trade_record(
            request_id=args.request_id or new_request_id(), login=s.login_id,
            trade_type=sym["execution_mode"] + 1, symbol=sym["name"], digits=sym["digits"],
            volume_units=0, order_type=0, fill_policy=fill_policy_for(sym, sym["execution_mode"] + 1),
            comment="native-python-invalid-volume-selftest",
        )
        return _send_and_wait(s, rec, "self-test invalid volume (must NOT execute)")
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("account").set_defaults(func=cmd_account)

    p = sub.add_parser("symbols"); p.add_argument("pattern", nargs="?", default="")
    p.set_defaults(func=cmd_symbols)

    sub.add_parser("positions").set_defaults(func=cmd_positions)
    sub.add_parser("orders").set_defaults(func=cmd_orders)

    p = sub.add_parser("quote"); p.add_argument("symbol")
    p.add_argument("--seconds", type=float, default=5.0)
    p.set_defaults(func=cmd_quote)

    p = sub.add_parser("bars")
    p.add_argument("symbol")
    p.add_argument("--minutes", type=int, default=120)
    p.add_argument("--from-ts", dest="from_ts", type=int)
    p.add_argument("--to-ts", dest="to_ts", type=int)
    p.add_argument("--tail", type=int, default=5)
    p.add_argument("--max-bars", dest="max_bars", type=int, default=200000)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_bars)

    for side in ("buy", "sell"):
        p = sub.add_parser(side)
        p.add_argument("symbol")
        p.add_argument("volume")
        p.add_argument("--sl", type=float, default=0.0)
        p.add_argument("--tp", type=float, default=0.0)
        p.add_argument("--comment", default="")
        p.add_argument("--request-id", type=int)
        p.set_defaults(func=cmd_market, side=side)

    p = sub.add_parser("close"); p.add_argument("ticket", type=int)
    p.add_argument("volume", nargs="?"); p.add_argument("--comment", default="")
    p.add_argument("--request-id", type=int); p.set_defaults(func=cmd_close)

    p = sub.add_parser("modify"); p.add_argument("ticket", type=int)
    p.add_argument("--sl", type=float); p.add_argument("--tp", type=float)
    p.add_argument("--request-id", type=int); p.set_defaults(func=cmd_modify)

    p = sub.add_parser("pending")
    p.add_argument("symbol"); p.add_argument("kind", choices=sorted(PENDING_KINDS))
    p.add_argument("volume"); p.add_argument("price", type=float)
    p.add_argument("--sl", type=float, default=0.0); p.add_argument("--tp", type=float, default=0.0)
    p.add_argument("--stop-limit", type=float, default=0.0)
    p.add_argument("--expires", type=int, default=0,
                   help="seconds until expiration (server wall clock; 0 = GTC)")
    p.add_argument("--comment", default=""); p.add_argument("--request-id", type=int)
    p.set_defaults(func=cmd_pending)

    p = sub.add_parser("modify-order"); p.add_argument("ticket", type=int)
    p.add_argument("--price", type=float); p.add_argument("--sl", type=float)
    p.add_argument("--tp", type=float)
    p.add_argument("--request-id", type=int); p.set_defaults(func=cmd_modify_order)

    p = sub.add_parser("cancel"); p.add_argument("ticket", type=int)
    p.add_argument("--request-id", type=int); p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("self-test-invalid-volume"); p.add_argument("symbol", nargs="?", default="EURUSD")
    p.add_argument("--request-id", type=int); p.set_defaults(func=cmd_self_test)

    args = ap.parse_args()
    try:
        return args.func(args)
    except MT5ProtocolError as exc:
        print(f"protocol error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
