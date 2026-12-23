#!/usr/bin/env python3
"""自己实现的 MT5 原生 TCP 登录（只读）：不依赖 broker-wire、不启动 MT5 终端。

读取 .env / native_profile.json，调用 mt5native.login_and_sync()。
用法：.venv/bin/python own_native_login.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import dotenv_values

from mt5native import MT5ProtocolError, login_and_sync

ROOT = Path(__file__).resolve().parent


def main() -> int:
    cfg = dotenv_values(ROOT / ".env", interpolate=False)
    cfg = {k: (v or "").strip() for k, v in cfg.items()}
    profile = json.loads((ROOT / "native_profile.json").read_text(encoding="utf-8"))
    environment = profile["environment"]

    addr = cfg["MT5_NATIVE_ADDRESS"]
    host, _, port_s = addr.rpartition(":")
    port = int(port_s)
    login = int(cfg["MT5_LOGIN"])
    client_build = int(cfg.get("MT5_CLIENT_BUILD", "6182"))
    server_build = int(cfg.get("MT5_SERVER_BUILD", "5830"))

    print(f"== 自实现 MT5 原生协议登录 -> {host}:{port} (只读) ==")
    try:
        result = login_and_sync(
            host=host, port=port, login=login, password=cfg["MT5_PASSWORD"],
            client_build=client_build, server_build_expected=server_build,
            server_name=cfg["MT5_SERVER"], environment_text=environment,
        )
    except (MT5ProtocolError, ConnectionError, ValueError, OSError) as exc:
        print(f"失败: {type(exc).__name__}: {exc}")
        return 1

    for key in ("success", "synchronized", "server_identity_verified",
                "account_identity_verified", "account_login", "balance",
                "leverage", "account_read_only", "symbols", "access_points",
                "server_build", "record_build", "synchronization_bytes"):
        print(f"  {key}: {result.get(key)}")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
