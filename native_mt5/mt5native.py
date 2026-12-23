#!/usr/bin/env python3
"""MT5 原生 TCP 协议 —— 自写实现（不启动 MT5 终端）。

不依赖 broker-wire 运行时，也不启动 MT5 终端。协议细节来自对 MT5 客户端的
逆向观察（broker-wire 的公开实现仅作对照资料）。依赖：Python 标准库 +
pycryptodome（只用于 AES-128-CBC 的 session key 派生）。

实现范围：
  hello(cmd 0) -> 拿 16 字节 server challenge
  auth(cmd 1)  -> MD5 续算的密码应答 -> auth result + TLV
  TLV 7 派生 session key（AES-128-CBC, key=password_hash, IV=0）
  tag 28 / tag 35 的 challenge program 求值
  sync(cmd 12) -> 解 session cipher -> LZO1X 解压 -> 解析同步流 -> 账户
  command 50/51 -> 实时行情订阅与解码
  command 55 -> 账户/订单/持仓/品种状态更新与 TradeResult
  command 108 -> 800 字节交易 record + TLV85 HMAC-SHA256 签名
"""
from __future__ import annotations

import hashlib
import hmac
import os
import select
import socket
import struct
import time
from collections import deque
from dataclasses import dataclass, field

from Crypto.Cipher import AES

MASK32 = 0xFFFFFFFF
MASK64 = 0xFFFFFFFFFFFFFFFF

# ---------------------------------------------------------------- MD5 (带初始状态)
# 标准 MD5 之外还需要一种“续算”：把上一步的 16 字节 digest 当作 MD5 的初始 state，
# 对新的 16 字节 challenge 再压缩一遍。hashlib 做不了，所以自己实现压缩函数。
_K = (
    0xD76AA478, 0xE8C7B756, 0x242070DB, 0xC1BDCEEE, 0xF57C0FAF, 0x4787C62A,
    0xA8304613, 0xFD469501, 0x698098D8, 0x8B44F7AF, 0xFFFF5BB1, 0x895CD7BE,
    0x6B901122, 0xFD987193, 0xA679438E, 0x49B40821, 0xF61E2562, 0xC040B340,
    0x265E5A51, 0xE9B6C7AA, 0xD62F105D, 0x02441453, 0xD8A1E681, 0xE7D3FBC8,
    0x21E1CDE6, 0xC33707D6, 0xF4D50D87, 0x455A14ED, 0xA9E3E905, 0xFCEFA3F8,
    0x676F02D9, 0x8D2A4C8A, 0xFFFA3942, 0x8771F681, 0x6D9D6122, 0xFDE5380C,
    0xA4BEEA44, 0x4BDECFA9, 0xF6BB4B60, 0xBEBFBC70, 0x289B7EC6, 0xEAA127FA,
    0xD4EF3085, 0x04881D05, 0xD9D4D039, 0xE6DB99E5, 0x1FA27CF8, 0xC4AC5665,
    0xF4292244, 0x432AFF97, 0xAB9423A7, 0xFC93A039, 0x655B59C3, 0x8F0CCC92,
    0xFFEFF47D, 0x85845DD1, 0x6FA87E4F, 0xFE2CE6E0, 0xA3014314, 0x4E0811A1,
    0xF7537E82, 0xBD3AF235, 0x2AD7D2BB, 0xEB86D391,
)
_SHIFTS = (7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
           5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
           4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
           6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21)


def _md5_compress(state, block):
    w = struct.unpack("<16I", block)
    a, b, c, d = state
    for i in range(64):
        if i < 16:
            f = (b & c) | (~b & d)
            g = i
        elif i < 32:
            f = (d & b) | (~d & c)
            g = (5 * i + 1) % 16
        elif i < 48:
            f = b ^ c ^ d
            g = (3 * i + 5) % 16
        else:
            f = c ^ (b | ~d)
            g = (7 * i) % 16
        f &= MASK32
        x = (a + f + _K[i] + w[g]) & MASK32
        rotated = ((x << _SHIFTS[i]) | (x >> (32 - _SHIFTS[i]))) & MASK32
        a, b, c, d = d, (b + rotated) & MASK32, b, c
    return [(state[0] + a) & MASK32, (state[1] + b) & MASK32,
            (state[2] + c) & MASK32, (state[3] + d) & MASK32]


def md5_with_state(data: bytes, initial_digest: bytes) -> bytes:
    state = list(struct.unpack("<4I", initial_digest))
    full = len(data) // 64
    for i in range(full):
        state = _md5_compress(state, data[i * 64:(i + 1) * 64])
    rem = data[full * 64:]
    tail = bytearray(rem)
    tail.append(0x80)
    while len(tail) % 64 != 56:
        tail.append(0)
    tail += struct.pack("<Q", (len(data) * 8) & MASK64)
    for i in range(0, len(tail), 64):
        state = _md5_compress(state, bytes(tail[i:i + 64]))
    return struct.pack("<4I", *state)


def md5(data: bytes) -> bytes:
    return hashlib.md5(data).digest()


# ---------------------------------------------------------------- credentials

def _utf16_units(text: str, limit: int | None = None) -> list[int]:
    raw = text.encode("utf-16-le", "surrogatepass")
    units = list(struct.unpack("<%dH" % (len(raw) // 2), raw))
    if limit is not None:
        units = units[:limit]
    # 修掉截断后落单的代理对（与客户端的行为一致）。
    i = 0
    while i < len(units):
        u = units[i]
        if 0xD800 <= u <= 0xDBFF:
            if i + 1 < len(units) and 0xDC00 <= units[i + 1] <= 0xDFFF:
                i += 2
                continue
            units[i] = 0xFFFD
        elif 0xDC00 <= u <= 0xDFFF:
            units[i] = 0xFFFD
        i += 1
    return units


def _units_le(units: list[int]) -> bytes:
    return b"".join(struct.pack("<H", u) for u in units)


def password_hash(login: int, password: str) -> bytes:
    """MD5(login_le8 || password_utf16le(<=16 units) || 0x004D 0x0051)."""
    units = _utf16_units(password, 16)
    return md5(struct.pack("<Q", login) + _units_le(units) + b"M\x00Q\x00")


def challenge_response(login: int, password: str, challenge: bytes) -> bytes:
    return md5_with_state(challenge, password_hash(login, password))


def hardware_id(login: int) -> bytes:
    state = login & 0xFFFFFFFF
    material = bytearray(256)
    for i in range(256):
        state = (state * 214013 + 2531011) & 0xFFFFFFFF
        material[i] = (state >> 16) & 0xFF
    digest = bytearray(md5(bytes(material)))
    digest[0] = sum(digest[1:]) & 0xFF
    return bytes(digest)


# ---------------------------------------------------------------- 两种流密码

STARTUP_KEY = bytes.fromhex("41b67f58380cf02d7b3908fe21bb4158")


def startup_crypt(data: bytes, key: bytes = STARTUP_KEY) -> bytes:
    """握手流密码：反馈是 ciphertext，key index 每次调用都从头开始。"""
    prev = 0
    out = bytearray(len(data))
    n = len(key)
    for i, b in enumerate(data):
        c = b ^ ((prev + key[i % n]) & 0xFF)
        out[i] = c
        prev = c
    return bytes(out)


def startup_decrypt(data: bytes, key: bytes = STARTUP_KEY) -> bytes:
    prev = 0
    out = bytearray(len(data))
    n = len(key)
    for i, c in enumerate(data):
        p = c ^ ((prev + key[i % n]) & 0xFF)
        out[i] = p
        prev = c
    return bytes(out)


class SessionCipher:
    """认证之后的流密码：反馈是 plaintext，状态跨包延续。"""

    def __init__(self, key: bytes):
        if not key:
            raise ValueError("empty session key")
        self.key = bytes(key)
        self.prev = 0
        self.pos = 0

    def encrypt(self, data: bytes) -> bytes:
        out = bytearray(len(data))
        n = len(self.key)
        for i, p in enumerate(data):
            c = p ^ ((self.prev + self.key[self.pos % n]) & 0xFF)
            out[i] = c
            self.prev = p
            self.pos += 1
        return bytes(out)

    def decrypt(self, data: bytes) -> bytes:
        out = bytearray(len(data))
        n = len(self.key)
        for i, c in enumerate(data):
            p = c ^ ((self.prev + self.key[self.pos % n]) & 0xFF)
            out[i] = p
            self.prev = p
            self.pos += 1
        return bytes(out)


# ---------------------------------------------------------------- TLV / frame

COMPRESSED = 0x0001
FINAL = 0x0002
HELLO, AUTH, PING, ACCOUNT_STATE = 0, 1, 10, 12
MAX_FRAME = 16 * 1024 * 1024


def encode_tlvs(items) -> bytes:
    out = bytearray()
    for tag, value in items:
        if not 0 <= tag <= 255 or len(value) > 0x7FFFFFFF:
            raise ValueError("invalid TLV")
        out += bytes([tag]) + struct.pack("<i", len(value)) + value
    return bytes(out)


def parse_tlvs(payload: bytes) -> list[tuple[int, bytes]]:
    out = []
    off = 0
    while off < len(payload):
        if len(payload) - off < 5:
            raise ValueError("truncated TLV header")
        tag = payload[off]
        size = struct.unpack_from("<i", payload, off + 1)[0]
        off += 5
        if size < 0 or size > len(payload) - off:
            raise ValueError(f"invalid TLV {tag} size {size}")
        out.append((tag, payload[off:off + size]))
        off += size
    return out


@dataclass
class Frame:
    command: int
    sequence: int
    flags: int
    payload: bytes


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("server closed the connection")
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket) -> Frame:
    head = _recv_exact(sock, 9)
    command = head[0]
    size = struct.unpack_from("<i", head, 1)[0]
    seq, flags = struct.unpack_from("<HH", head, 5)
    if size < 0 or size > MAX_FRAME:
        raise ValueError(f"invalid frame size {size}")
    return Frame(command, seq, flags, _recv_exact(sock, size))


def send_frame(sock: socket.socket, command: int, seq: int, flags: int, payload: bytes) -> None:
    sock.sendall(bytes([command]) + struct.pack("<iHH", len(payload), seq, flags) + payload)


# ---------------------------------------------------------------- 会话密钥

def derive_session_key(digest: bytes, tag7_value: bytes) -> bytes:
    if not tag7_value:
        raise ValueError("empty tag 7")
    pad = (16 - len(tag7_value) % 16) % 16
    material = tag7_value + b"\x00" * pad
    return AES.new(digest, AES.MODE_CBC, iv=b"\x00" * 16).encrypt(material)


def derive_trade_key(digest: bytes, tag27_value: bytes) -> bytes:
    # trade key：tag27 用 digest 做 startup_decrypt，再 sha256(transformed || digest)。
    transformed = startup_decrypt(tag27_value, digest)
    return hashlib.sha256(transformed + digest).digest()


# ---------------------------------------------------------------- challenge 程序

LOGIN_SEED = 0xC9D1C26516D7
FINAL_XOR = 0xC9D140050011

_CH28_INIT = 0x16BBB956877806
_CH35_INIT = 0x674AF6C7862323


def solve_challenge(version: int, program: bytes, seed: int = LOGIN_SEED) -> int:
    """求值服务端下发的 24 字节/条的 challenge 指令序列。

    version 28 -> tag 28 的 11-bit 指令编码；version 35 -> tag 35 的 17-bit 编码。
    """
    if not program or len(program) % 24 != 0 or len(program) > 64 * 1024:
        raise ValueError("invalid challenge program length")
    if version == 28:
        shift, accop, value = 11, 252, seed ^ _CH28_INIT
    elif version == 35:
        shift, accop, value = 17, 242, seed ^ _CH35_INIT
    else:
        raise ValueError(version)

    for off in range(0, len(program), 24):
        w0, w1, w2 = struct.unpack_from("<3Q", program, off)
        opcode = (w0 >> shift) & 0xFF
        a = value if ((w1 >> shift) & 0xFF) == accop else w1
        left, right = w1, w2

        if version == 28:
            if opcode == 39: value = ((a & right) ^ 5) & MASK64
            elif opcode == 98: value = (a | right) & MASK64
            elif opcode == 214: value = (a ^ right ^ 5) & MASK64
            elif opcode == 113: value = (a + right) & MASK64
            elif opcode == 63: value = (((a - right) & MASK64) ^ 5) & MASK64
            elif opcode == 51: value = (a << (right % 16)) & MASK64
            elif opcode == 205: value = ((a >> (right % 16)) ^ 5) & MASK64
            elif opcode == 88: value = (a ^ right) & MASK64
            elif opcode == 25: value = (((a | 0xC8) & right) ^ 5) & MASK64
            elif opcode == 80: value = (a | right | 0x28000000) & MASK64
            elif opcode == 118:
                value = (((a ^ 0x760000000000) + (right ^ 0x3B0)) ^ 5) & MASK64
            elif opcode == 74: value = (((a ^ 0x12800) - right) & MASK64)
            elif opcode == 220:
                value = ((a & 0xF732673211279323) ^ right ^ 5) & MASK64
            elif opcode == 237: value = ((a // 237) ^ right) & MASK64
            elif opcode == 7: value = (a ^ (right // 7) ^ 5) & MASK64
            elif opcode == 106: return (value ^ seed ^ FINAL_XOR) & MASK64
            # 未知 opcode 与参考实现一致：value 不变
        else:
            if opcode == 34: value = (a & right) & MASK64
            elif opcode == 147: value = (a | right) & MASK64
            elif opcode == 194: value = (a ^ right) & MASK64
            elif opcode == 127: value = (a + right) & MASK64
            elif opcode == 78: value = ((a - right) & MASK64)
            elif opcode == 56: value = (a << (right % 24)) & MASK64
            elif opcode == 171: value = (a >> (right % 24)) & MASK64
            elif opcode == 50: value = ((a | (0x32 << 37)) ^ (right | 0x32)) & MASK64
            elif opcode == 17: value = ((a | (17 << 43)) & (right | (17 << 12))) & MASK64
            elif opcode == 95: value = (a | right | (95 << 52) | (95 << 18)) & MASK64
            elif opcode == 154:
                value = (((a ^ (154 << 35)) + (right ^ (154 << 7))) & MASK64)
            elif opcode == 39:
                value = (((a ^ (39 << 40)) - (right ^ (39 << 21))) & MASK64)
            elif opcode == 226:
                value = ((((a ^ (226 << 40)) & MASK64) % 226) ^ right) & MASK64
            elif opcode == 206: value = ((a // 206) ^ right) & MASK64
            elif opcode == 134: value = (a ^ (right // 134)) & MASK64
            elif opcode == 114:
                low = 0 if ((left >> 14) & 0xFF) == 83 else (left & 0xFFFFFFFF)
                return (value ^ seed ^ FINAL_XOR ^ low ^
                        (right & 0xFFFFFFFF00000000)) & MASK64
    return value & MASK64


# ---------------------------------------------------------------- login/sync 请求

_K_WRAP = 371664536245528874
_J_WRAP = 1185773498152003
SYNC_CONST_17 = bytes.fromhex("f6eb0645cd1274f152d99793cbd8dad8")


def login_value_wrapper(login: int, client_build: int, server_build: int,
                        server_challenge: bytes, f28: int, f35: int):
    q = int.from_bytes(server_challenge[:8], "little")
    x = f28
    if server_build >= 5409:
        x = (x + (server_build & 7)) & MASK64
    login_id = (x ^ login ^ client_build ^ q ^ _K_WRAP) & MASK64

    y = (f35 ^ login ^ client_build ^ q) & MASK64
    if server_build >= 4852:
        y ^= _J_WRAP
    if server_build >= 5409:
        y = (y + (server_build & 7)) & MASK64
    extended = (y ^ _K_WRAP) & MASK64
    return login_id, extended


def make_sync_request(login: int, client_build: int, server_build: int,
                      unix_seconds: int, login_id: int, extended_login_id: int,
                      environment_text: str | None) -> bytes:
    e = md5(b"")
    modern = client_build > 4200 and server_build >= 4200
    items: list[tuple[int, bytes]] = []
    items.append((34, struct.pack("<q", -1)))
    items.append((39, struct.pack("<I", 0)))
    items.append((108, md5(struct.pack("<Q", login))[:8]))
    items.append((139, struct.pack("<Q", login) + b"\x00" * 8))
    items.append((22, b"\x00" + b"\x00" * 8))
    items.append((24, struct.pack("<q", unix_seconds)))
    if modern:
        items.append((132, b""))
        v127 = (environment_text or "").encode("utf-16-le") + b"\x00\x00"
        items.append((127, v127))
    items.append((7, struct.pack("<qI", 0, 0) + e + e))
    items.append((40, struct.pack("<qI", 0, 0) + e))
    items.append((103, struct.pack("<qI", 0, 0)))
    items.append((17, SYNC_CONST_17))
    items.append((88, struct.pack("<Q", login_id ^ _K_WRAP)))
    if modern:
        items.append((134, struct.pack("<Q", extended_login_id ^ _K_WRAP)))
    return encode_tlvs(items)


# ---------------------------------------------------------------- LZO1X 解压

def _lzo1x_decompress(data: bytes, expected_size: int, max_output: int = 64 * 1024 * 1024) -> bytes:
    if expected_size > max_output:
        raise ValueError("invalid decompressed size")
    if len(data) < 3 or data[-3:] != b"\x11\x00\x00":
        raise ValueError("missing LZO1X end marker")
    pos = 0
    out = bytearray()

    def byte() -> int:
        nonlocal pos
        if pos >= len(data):
            raise ValueError("truncated LZO instruction")
        v = data[pos]
        pos += 1
        return v

    def word() -> int:
        lo = byte()
        hi = byte()
        return lo | (hi << 8)

    def length_extension(v: int, mask: int) -> int:
        if v != 0:
            return v
        acc = mask
        while True:
            extra = byte()
            if extra != 0:
                return acc + extra
            acc += 255
            if acc > max_output:
                raise ValueError("excessive LZO length extension")

    def literal(length: int) -> None:
        nonlocal pos
        if length > len(data) - pos or len(out) + length > expected_size:
            raise ValueError("LZO literal exceeds input or declared output")
        out.extend(data[pos:pos + length])
        pos += length

    def do_match(distance: int, length: int) -> None:
        if distance < 1 or distance > len(out) or len(out) + length > expected_size:
            raise ValueError("invalid LZO match")
        for _ in range(length):
            out.append(out[-distance])

    if data[0] > 17:
        count = byte() - 17
        literal(count)
        state = min(count, 4)
    else:
        state = 0

    while True:
        token = byte()
        if token < 16:
            if state == 0:
                n = length_extension(token, 15) + 3
                literal(n)
                state = 4
                continue
            d = (token >> 2) + (byte() << 2) + (2049 if state == 4 else 1)
            distance = d
            length = 3 if state == 4 else 2
            following = token & 3
        elif token < 32:
            length = length_extension(token & 7, 7) + 2
            operand = word()
            distance = 16384 + ((token & 8) << 11) + (operand >> 2)
            following = operand & 3
            if distance == 16384:
                if (token != 17 or operand != 0 or pos != len(data)
                        or len(out) != expected_size):
                    raise ValueError("invalid LZO termination or output length")
                return bytes(out)
        elif token < 64:
            length = length_extension(token & 31, 31) + 2
            operand = word()
            distance = (operand >> 2) + 1
            following = operand & 3
        else:
            length = (token >> 5) + 1
            distance = ((token >> 2) & 7) + (byte() << 3) + 1
            following = token & 3
        do_match(distance, length)
        literal(following)
        state = following


def decompress_payload(payload: bytes) -> bytes:
    if len(payload) < 8:
        raise ValueError("compressed payload lacks its two size fields")
    expected, compressed = struct.unpack_from("<ii", payload, 0)
    if compressed < 0 or compressed != len(payload) - 8:
        raise ValueError("compressed payload length does not match its envelope")
    if expected < 0:
        raise ValueError("invalid decompressed size")
    return _lzo1x_decompress(payload[8:], expected)


# ---------------------------------------------------------------- sync 解析

ACCOUNT_REC_SIZE = 2996


class SyncReader:
    def __init__(self, data: bytes):
        self.data = data
        self.off = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.off

    def take(self, n: int) -> bytes:
        if n < 0 or n > self.remaining:
            raise ValueError(f"truncated synchronization record (need {n}, have {self.remaining})")
        v = self.data[self.off:self.off + n]
        self.off += n
        return v

    def word(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def count(self) -> int:
        n = self.word()
        if n < 0 or n > self.remaining:
            raise ValueError("invalid synchronization count")
        return n

    def array(self, stride: int) -> None:
        n = self.count()
        self.take(n * stride)

    def changed(self) -> bool:
        v = self.word()
        if v == 0:
            return True
        if v == 1:
            return False
        raise ValueError(f"unsupported synchronization collection status {v}")


def _record_text(raw: bytes, limit: int) -> str:
    units = raw[:limit]
    units = units[:len(units) // 2 * 2]
    s = units.decode("utf-16-le", "replace")
    return s.split("\x00", 1)[0]


def _i32_at(buf: bytes, off: int) -> int:
    return struct.unpack_from("<i", buf, off)[0]


def _u64_at(buf: bytes, off: int) -> int:
    return struct.unpack_from("<Q", buf, off)[0]


def _f64_at(buf: bytes, off: int) -> float:
    return struct.unpack_from("<d", buf, off)[0]


def parse_symbol(info: bytes, group: bytes) -> dict:
    """Parse a 1952-byte symbol info + 1228-byte symbol group record."""
    if len(info) != 1952 or len(group) != 1228:
        raise ValueError("invalid symbol record sizes")
    digits = _i32_at(info, 1424)
    if not 0 <= digits <= 12:
        raise ValueError(f"invalid symbol digits {digits}")
    return {
        "id": _i32_at(info, 1444),
        "name": _record_text(info[8:8 + 64], 64),
        "digits": digits,
        "point": _f64_at(info, 1428),
        "contract_size": _f64_at(info, 1648),
        "tick_size": _f64_at(info, 1640),
        "tick_value": _f64_at(info, 1632),
        "base_currency": _record_text(info[1288:1288 + 32], 32),
        "profit_currency": _record_text(info[1320:1320 + 32], 32),
        "margin_currency": _record_text(info[1352:1352 + 32], 32),
        "calculation_mode": _i32_at(info, 1660),
        "execution_mode": _i32_at(group, 316),
        "trade_mode": _i32_at(group, 304),
        "filling_flags": _i32_at(group, 320),
        "order_flags": _i32_at(group, 328),
        "volume_min": _u64_at(group, 744),
        "volume_max": _u64_at(group, 752),
        "volume_step": _u64_at(group, 760),
        "stops_level": _i32_at(group, 308),
        "freeze_level": _i32_at(group, 312),
        "expiration_flags": _i32_at(group, 324),
    }


def parse_order(rec: bytes) -> dict:
    """Parse a 636-byte pending order record."""
    if len(rec) != 636:
        raise ValueError("order record must be 636 bytes")
    return {
        "ticket": _u64_at(rec, 0),
        "symbol": _record_text(rec[88:88 + 64], 64),
        "kind": _i32_at(rec, 184),
        "state": _i32_at(rec, 268),
        "time": struct.unpack_from("<q", rec, 160)[0],
        "time_done": struct.unpack_from("<q", rec, 176)[0],
        "expiration": struct.unpack_from("<q", rec, 168)[0],
        "price": _f64_at(rec, 212),
        "stop_limit": _f64_at(rec, 220),
        "sl": _f64_at(rec, 236),
        "tp": _f64_at(rec, 244),
        "volume": _u64_at(rec, 260),
        "volume_initial": _u64_at(rec, 252),
        "magic": struct.unpack_from("<q", rec, 272)[0],
        "comment": _record_text(rec[288:288 + 64], 64),
    }


def parse_position(rec: bytes) -> dict:
    """Parse a 672-byte open position record (same layout as Deal)."""
    if len(rec) != 672:
        raise ValueError("position record must be 672 bytes")
    return {
        "ticket": _u64_at(rec, 0),
        "order": _u64_at(rec, 88),
        "position": _u64_at(rec, 288),
        "symbol": _record_text(rec[120:120 + 64], 64),
        "kind": _i32_at(rec, 184),
        "entry": _i32_at(rec, 188),
        "time": struct.unpack_from("<q", rec, 104)[0],
        "price_open": _f64_at(rec, 192),
        "price": _f64_at(rec, 200),
        "sl": _f64_at(rec, 208),
        "tp": _f64_at(rec, 216),
        "volume": _u64_at(rec, 224),
        "profit": _f64_at(rec, 232),
        "commission": _f64_at(rec, 256),
        "swap": _f64_at(rec, 272),
        "magic": struct.unpack_from("<q", rec, 280)[0],
        "comment": _record_text(rec[296:296 + 64], 64),
    }


def parse_sync(stream: bytes, record_build: int) -> dict:
    if record_build < 4072:
        raise ValueError("account synchronization requires record build 4072+")
    r = SyncReader(stream)
    status = r.word()
    if status != 0:
        raise ValueError(f"account synchronization rejected with status {status}")

    account = None
    terms = None
    symbols: list[dict] = []
    orders: list[dict] = []
    positions: list[dict] = []
    timezone_minutes = None
    access_points: list[dict] = []

    while r.remaining:
        tag = r.take(1)[0]
        if tag == 0:
            while tag != 23:
                tag = r.take(1)[0]

        if tag == 7:
            if terms is not None:
                raise ValueError("duplicate symbol foundation")
            terms = r.take(4228)
            r.array(1228)
            for _ in range(r.count()):
                r.take(908)
                r.array(160)
            r.take(656)
            for _ in range(r.count()):
                r.take(932)
                r.array(160)
            if r.changed():
                symbol_count = r.count()
                for _ in range(symbol_count):
                    info = r.take(1952)
                    group = r.take(1228)
                    symbols.append(parse_symbol(info, group))
                    for _ in range(7):
                        r.array(40)
                        r.array(40)
                    r.take(80)
                r.array(4)
            if r.changed():
                r.array(392)

        elif tag == 17:
            r.array(90)
        elif tag == 23:
            routing = r.take(532)
            timezone_minutes = struct.unpack_from("<i", routing, 396)[0]
            for _ in range(r.count()):
                name_raw = r.take(268)
                name = _record_text(name_raw, 64 * 2)
                addresses = []
                for _ in range(r.count()):
                    addr_raw = r.take(148)
                    addr = _record_text(addr_raw, 128 * 2)
                    if addr and addr not in addresses:
                        addresses.append(addr)
                access_points.append({"name": name, "addresses": addresses})
        elif tag == 24:
            r.array(136)
        elif tag in (31, 36):
            r.word()
            n = r.count()
            for _ in range(n):
                rec = r.take(636 if tag == 31 else 672)
                if tag == 31:
                    orders.append(parse_order(rec))
                else:
                    positions.append(parse_position(rec))
        elif tag == 37:
            if account is not None:
                raise ValueError("duplicate account in synchronization")
            rec = r.take(ACCOUNT_REC_SIZE)
            account = {
                "login": struct.unpack_from("<Q", rec, 0)[0],
                "balance": struct.unpack_from("<d", rec, 1836)[0],
                "credit": struct.unpack_from("<d", rec, 1844)[0],
                "blocked": struct.unpack_from("<d", rec, 1928)[0],
                "leverage": struct.unpack_from("<i", rec, 2020)[0],
                "trade_flags": struct.unpack_from("<i", rec, 456)[0],
            }
        elif tag == 40:
            if r.changed():
                for _ in range(r.count()):
                    r.take(100)
                    r.array(128)
                    r.array(128)
                r.array(4)
        elif tag == 103:
            if r.changed():
                for _ in range(r.count()):
                    r.take(1240)
                    r.array(1)
                    for size in (256, 256, 292, 292):
                        r.array(size)
                r.array(8)
                r.take(16)
        elif tag == 105:
            r.array(128)
        elif tag == 120:
            for _ in range(r.count()):
                r.take(776)
                size = r.count()
                if size == 0:
                    size = r.count()
                r.take(size)
                for stride in (528, 208, 112):
                    r.array(stride)
        elif tag in (121, 128):
            for _ in range(r.count()):
                r.take(20)
                size = r.count()
                r.take(104)
                r.take(size)
        elif tag == 132:
            r.take(3084)
            r.array(1288)
        elif tag == 139:
            r.take(16)
        else:
            raise ValueError(f"unsupported synchronization tag {tag}")

    if account is None:
        raise ValueError("synchronization contains no account record")
    if r.remaining != 0:
        raise ValueError(f"{r.remaining} trailing bytes in synchronization")
    account["account_read_only"] = bool(account["trade_flags"] & 8)
    return {
        "account": account,
        "symbols": symbols,
        "orders": orders,
        "positions": positions,
        "access_points": access_points,
        "server_timezone_minutes": timezone_minutes,
    }


# ---------------------------------------------------------------- 完整登录流程

class MT5ProtocolError(Exception):
    pass


# ---------------------------------------------------------------- quotes (cmd 50 / 51)

LIVE_FIELDS = (
    (0, "bid_integer", 64, True), (1, "ask_integer", 64, True),
    (2, "last_integer", 64, True), (3, "whole_volume", 64, False),
    (4, "opaque_4", 64, True), (5, "opaque_5", 16, True),
    (6, "millisecond_component", 64, True), (7, "opaque_7", 64, True),
    (8, "fractional_volume", 64, False),
)
SNAPSHOT_ORDER = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
                  16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 27, 26,
                  28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40)


def _wrap_i64(x: int) -> int:
    x &= MASK64
    return x - (1 << 64) if x >= (1 << 63) else x


class _BitReader:
    """LSB-first bit reader; k=2 packed-integer prefix units (MT5 wire)."""

    def __init__(self, data: bytes, limit: int | None = None, k: int = 2):
        self.data = data
        self.limit = len(data) * 8 if limit is None else limit
        if self.limit > len(data) * 8 or not 1 <= k <= 8:
            raise ValueError("invalid packed stream bounds")
        self.position = 0
        self.k = k

    def bits(self, count: int) -> int:
        if count > 64 or self.position + count > self.limit:
            raise ValueError("truncated bit field")
        if count == 0:
            return 0
        byte_pos = self.position >> 3
        bit_off = self.position & 7
        self.position += count
        value = 0
        filled = 0
        idx = byte_pos
        off = bit_off
        while filled < count:
            take = min(8 - off, count - filled)
            mask = (1 << take) - 1
            chunk = (self.data[idx] >> off) & mask
            value |= chunk << filled
            filled += take
            idx += 1
            off = 0
        return value

    def _prefix(self, width: int) -> int:
        if not 1 <= self.k <= 8 or width not in (8, 16, 32, 64):
            raise ValueError("unsupported packed width")
        sentinel = (1 << self.k) - 1
        units = 0
        while True:
            digit = self.bits(self.k)
            units += digit
            if 2 * units > width:
                raise ValueError("packed integer exceeds storage width")
            if digit != sentinel:
                break
        return 2 * units

    def packed(self, width: int, signed: bool) -> int:
        length = self._prefix(width)
        value = self.bits(length)
        if signed and value & (1 << (width - 1)):
            value -= 1 << width
        return value

    def signed_magnitude(self, width: int) -> int:
        """Packed sign-magnitude integer: sign bit then the magnitude bits."""
        length = self._prefix(width)
        negative = self.bits(1) != 0
        value = self.bits(length)
        return -value if negative else value

    def strict_boundary(self) -> tuple[int, int]:
        end = 8 * (self.position // 8 + 1)
        count = end - self.position
        padding = self.bits(count)
        return count, padding


def decode_quotes(data: bytes, command: int) -> list[dict]:
    """解码 command 50 (live tick) 或 51 (market watch snapshot) 的位打包报价。"""
    if len(data) > 65536:
        raise ValueError("native quote packet exceeds 64 KiB")
    if command not in (50, 51):
        raise ValueError("quote command must be 50 or 51")
    r = _BitReader(data)
    rows = []
    while r.position < len(data) * 8:
        if len(rows) >= 5000:
            raise ValueError("quote record count exceeds maximum")
        start = r.position
        symbol_id = r.packed(32, True)
        if command == 50:
            seconds = r.packed(64, True)
            mask = r.packed(64, False)
            live = []
            ms = 0
            for bit, name, width, signed in LIVE_FIELDS:
                if mask & (1 << bit):
                    v = r.packed(width, signed)
                    if bit == 6:
                        ms = v
                    live.append((name, v))
            row = {
                "command": 50, "symbol_id": symbol_id, "seconds": seconds,
                "mask": mask, "live": live, "time_ms": _wrap_i64(seconds * 1000 + ms),
            }
            first_extension = 9
        else:
            mask = r.packed(64, False)
            seconds = r.packed(64, True)
            fields = []
            for bit in SNAPSHOT_ORDER:
                if mask & (1 << bit):
                    unsigned = 9 <= bit <= 15 or bit == 17
                    fields.append((bit, r.packed(64, not unsigned)))
            row = {
                "command": 51, "symbol_id": symbol_id, "seconds": seconds,
                "mask": mask, "fields": fields,
                "time_ms": _wrap_i64(seconds * 1000) if mask & (1 << 26) else 0,
            }
            first_extension = 41
        ext = []
        for bit in range(first_extension, 64):
            if mask & (1 << bit):
                ext.append((bit, r.packed(64, False)))
        row["extensions"] = ext
        if command == 51:
            am = []
            for bit in (62, 63):
                if mask & (1 << bit):
                    am.append((bit, r.packed(64, False)))
            row["additional_masks"] = am
        row["bits_before_padding"] = r.position - start
        row["padding_count"], row["padding_value"] = r.strict_boundary()
        rows.append(row)
    return rows


def quote_prices(row: dict, digits: int):
    """从一行 QuoteRow 里取 (bid, ask, time_ms)；缺的一侧为 None。"""
    if row["command"] == 50:
        live = dict(row["live"])
        bid_i = live.get("bid_integer")
        ask_i = live.get("ask_integer")
    else:
        fields = dict(row["fields"])
        bid_i = fields.get(0)
        ask_i = fields.get(3)
    scale = 10 ** digits
    bid = bid_i / scale if bid_i else None
    ask = ask_i / scale if ask_i else None
    return bid, ask, row.get("time_ms", 0)


def _account_from_record(rec: bytes) -> dict:
    return {
        "login": _u64_at(rec, 0),
        "balance": _f64_at(rec, 1836),
        "credit": _f64_at(rec, 1844),
        "blocked": _f64_at(rec, 1928),
        "leverage": _i32_at(rec, 2020),
        "trade_flags": _i32_at(rec, 456),
    }


def decode_update(payload: bytes) -> dict:
    """Decode a command-55 push body (not subtype 35 trade results).

    Returns {"kind": 19|31|33|7|..., ...}. Unknown kinds return {"kind": ...}.
    """
    if not payload:
        raise ValueError("empty command-55 update")
    kind = payload[0]
    r = SyncReader(payload[1:])
    if kind == 19:
        count = r.count()
        accounts = []
        for _ in range(count):
            r.take(216)
            rec = r.take(ACCOUNT_REC_SIZE)
            accounts.append(_account_from_record(rec))
        return {"kind": 19, "accounts": accounts}
    if kind == 31:
        count = r.count()
        changes = []
        for _ in range(count):
            tx = r.take(152)
            action = _i32_at(tx, 4)
            if action not in (0, 1, 2):
                raise ValueError(f"unknown transaction action {action}")
            changes.append({"change": action, "order": parse_order(r.take(636))})
        return {"kind": 31, "changes": changes}
    if kind == 33:
        count = r.count()
        changes = []
        for _ in range(count):
            tx = r.take(152)
            action = _i32_at(tx, 4)
            if action not in (0, 1, 2):
                raise ValueError(f"unknown transaction action {action}")
            deal = parse_position(r.take(672))
            position = parse_position(r.take(672))
            r.take(192)
            r.take(64)
            related_deals = [parse_position(r.take(672)) for _ in range(r.count())]
            related_positions = [parse_position(r.take(672)) for _ in range(r.count())]
            changes.append({
                "change": action, "deal": deal, "position": position,
                "related_deals": related_deals, "related_positions": related_positions,
            })
        return {"kind": 33, "changes": changes}
    if kind == 7:
        count = r.count()
        symbols = []
        for _ in range(count):
            r.take(32)
            info = r.take(1952)
            group = r.take(1228)
            symbols.append(parse_symbol(info, group))
            for _ in range(14):
                r.array(40)
            r.take(80)
        return {"kind": 7, "symbols": symbols}
    return {"kind": kind}


# ---------------------------------------------------------------- history bars (cmd 102)
# Request shape and the bit-packed container semantics follow the MIT-licensed
# broker-wire-codec reference (Jordan-Hall/broker-wire). No Rust code is imported.

def date_token(year: int, month: int, day: int) -> int:
    """Pack a calendar date as ((year-1970)<<9)|(month<<5)|day."""
    if not 1970 <= year <= 2097 or not 1 <= month <= 12 or not 1 <= day <= 31:
        raise ValueError("date outside representable fields")
    leap = (year % 4 == 0 and year % 100 != 0) or year % 400 == 0
    days = {1: 31, 2: 29 if leap else 28, 3: 31, 4: 30, 5: 31, 6: 30,
            7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
    if day > days[month]:
        raise ValueError("invalid calendar date")
    return ((year - 1970) << 9) | (month << 5) | day


def calendar_date_from_epoch(seconds: int) -> tuple[int, int, int]:
    if not 0 <= seconds < 4_039_372_800:
        raise ValueError("history time outside date-token range")
    tm = time.gmtime(seconds)
    return tm.tm_year, tm.tm_mon, tm.tm_mday


def bar_month_request(symbol: str, year: int, month: int, day: int) -> bytes:
    """Command-102 subtype-9 dated bar-history request (broker server clock)."""
    field = symbol.encode("utf-16-le")
    if len(field) > 64:
        raise ValueError("symbol exceeds 64 bytes")
    return (b"\x09" + field + b"\x00" * (64 - len(field))
            + struct.pack("<HH", 548, date_token(year, month, day)))


def _wrap_i32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


def _decode_bar_container(header: bytes, data: bytes, symbol: str, max_bars: int) -> list[dict]:
    if len(header) != 129 or struct.unpack_from("<h", header, 0)[0] != 129:
        raise ValueError("bad bar container header")
    if _record_text(header[2:66], 64) != symbol:
        raise ValueError("bar header does not match request symbol")
    size = _i32_at(header, 72)
    bits = _i32_at(header, 80)
    count = _i32_at(header, 84)
    k = header[88]
    digits = struct.unpack_from("<h", header, 93)[0]
    flags = struct.unpack_from("<H", header, 95)[0]
    price_limit = struct.unpack_from("<I", header, 97)[0]
    if size < 0 or bits < 0 or not 0 <= count <= 1_000_000 or count > max_bars or not 0 <= digits <= 12:
        raise ValueError("invalid bar header bounds")
    if flags != 0:
        raise ValueError(f"unsupported inner bar flags {flags}")
    if size > len(data):
        raise ValueError("truncated bar container data")
    reader = _BitReader(data[:size], limit=bits, k=k)
    scale = 10.0 ** digits
    bars: list[dict] = []
    time_value = 0
    open_value = 0
    close_value = 0
    anchor_flags = 0
    spread_on = False
    real_on = False
    anchored = False
    while len(bars) < count:
        tag = reader.packed(64, True)
        if tag == 2:
            if not anchored:
                raise ValueError("bar skip before anchor")
            time_value += 60 * reader.packed(64, True)
            continue
        if tag == 0:
            anchor_flags = reader.packed(64, False)
            if anchor_flags & 4:
                raise ValueError("unsupported bar anchor flag 4")
            spread_on = spread_on or bool(anchor_flags & 1)
            real_on = real_on or bool(anchor_flags & 2)
            time_value = reader.packed(64, True)
            open_value = _wrap_i32(reader.signed_magnitude(64))
            anchored = True
            run = 1
        elif tag == 1 and anchored:
            run = reader.packed(64, True)
        else:
            raise ValueError("invalid bar tag or missing anchor")
        if run == 0 and tag == 1:
            continue
        if run <= 0 or run > count - len(bars):
            raise ValueError("bar run exceeds declared count")
        for _ in range(run):
            if tag == 1:
                time_value += 60
                open_value += price_limit * reader.signed_magnitude(64) + close_value
            multiplier = 1 if tag == 0 else price_limit
            high = _wrap_i32(multiplier * reader.packed(32, True))
            low = _wrap_i32(multiplier * reader.packed(32, True))
            close_value = _wrap_i32(multiplier * reader.signed_magnitude(32 if tag == 0 else 64))
            tick_volume = reader.packed(64, False)
            spread = (reader.signed_magnitude(32) if
                      ((tag == 0 and anchor_flags & 1) or (tag == 1 and spread_on)) else 0)
            real_volume = (reader.packed(64, False) if
                           ((tag == 0 and anchor_flags & 2) or (tag == 1 and real_on)) else 0)
            extra_flags = anchor_flags >> 3
            while extra_flags:
                reader.packed(64, False)
                extra_flags &= extra_flags - 1
            bars.append({
                "time": time_value,
                "open": open_value / scale,
                "high": (open_value + high) / scale,
                "low": (open_value - low) / scale,
                "close": (open_value + close_value) / scale,
                "tick_volume": tick_volume,
                "real_volume": real_volume,
                "spread": _wrap_i32(spread),
            })
    return bars


def decode_bar_history(payload: bytes, max_bars: int = 1_000_000) -> list[dict]:
    """Decode a command-102 bar-history body into per-symbol bar lists.

    Times and prices are exactly what the broker sent (broker server clock).
    Duplicate timestamps keep the later decoded bar.
    """
    if max_bars < 0:
        raise ValueError("max_bars must not be negative")
    offset = 0
    remaining = max_bars
    results: list[dict] = []

    def take(n: int) -> bytes:
        nonlocal offset
        if n < 0 or offset + n > len(payload):
            raise ValueError("truncated bar history body")
        chunk = payload[offset:offset + n]
        offset += n
        return chunk

    while offset < len(payload):
        subtype = take(1)[0]
        symbol = _record_text(take(64), 64)
        status = _i32_at(take(4), 0)
        if subtype == 9 and status == 0:
            containers = struct.unpack_from("<H", take(2), 0)[0]
        elif subtype == 14 and status == 1:
            containers = 0
        elif subtype == 14 and status == 0:
            take(2)
            if struct.unpack_from("<H", take(2), 0)[0] != 0:
                raise ValueError("unsupported bar history mode")
            containers = 1
        else:
            raise ValueError(f"bar history subtype {subtype} status {status}")
        bars: list[dict] = []
        for _ in range(containers):
            header = take(129)
            size = _i32_at(header, 72)
            if size < 0:
                raise ValueError("invalid bar header bounds")
            decoded = _decode_bar_container(header, take(size), symbol, remaining)
            remaining -= len(decoded)
            if remaining < 0:
                raise ValueError("bar history exceeds bar limit")
            bars.extend(decoded)
        if bars:
            merged: dict[int, dict] = {}
            for bar in bars:
                merged[int(bar["time"])] = bar
            bars = [merged[t] for t in sorted(merged)]
        results.append({"symbol": symbol, "bars": bars})
    return results


def login_and_sync(host: str, port: int, login: int, password: str,
                   client_build: int, server_build_expected: int,
                   server_name: str, environment_text: str,
                   timeout: float = 30.0) -> dict:
    """完成 hello -> 密码认证 -> challenge -> sync，全程只读，不发送交易。"""
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        # 1) hello (cmd 0, seq 1): 34-byte plaintext under startup cipher.
        nonce_byte = os.urandom(1)[0]
        random_word = int.from_bytes(os.urandom(4), "little")
        hello_plain = (bytes([nonce_byte, 0]) +
                       struct.pack("<HHQ", client_build, 0x514D, login) +
                       hardware_id(login) +
                       struct.pack("<I", random_word))
        send_frame(sock, HELLO, 1, FINAL, startup_crypt(hello_plain))

        f = recv_frame(sock)
        if f.command != HELLO or f.sequence != 1 or not (f.flags & FINAL) or (f.flags & COMPRESSED):
            raise MT5ProtocolError("unexpected hello reply frame")
        challenge_plain = startup_decrypt(f.payload)
        if len(challenge_plain) != 32:
            raise MT5ProtocolError(f"challenge reply is {len(challenge_plain)} bytes, want 32")
        challenge_status = struct.unpack_from("<i", challenge_plain, 2)[0]
        if challenge_status != 0:
            raise MT5ProtocolError(f"challenge rejected with status {challenge_status}")
        server_challenge = challenge_plain[8:24]

        # 2) auth (cmd 1, seq 2)
        client_challenge = os.urandom(16)
        nonce_word = int.from_bytes(os.urandom(2), "little")
        auth_plain = (struct.pack("<H", nonce_word) +
                      challenge_response(login, password, server_challenge) +
                      client_challenge)
        send_frame(sock, AUTH, 2, FINAL, startup_crypt(auth_plain))

        f = recv_frame(sock)
        if f.command != AUTH or f.sequence != 2 or not (f.flags & FINAL) or (f.flags & COMPRESSED):
            raise MT5ProtocolError("unexpected auth reply frame")
        auth_plain = startup_decrypt(f.payload)
        if len(auth_plain) < 44:
            raise MT5ProtocolError("auth reply shorter than 44 bytes")
        auth_status = struct.unpack_from("<i", auth_plain, 4)[0]
        server_build, record_build = struct.unpack_from("<hh", auth_plain, 24)
        tlvs = parse_tlvs(auth_plain[44:])
        tag_sizes = [(t, len(v)) for t, v in tlvs]

        if auth_status != 0:
            raise MT5ProtocolError(f"authentication rejected with status {auth_status}")
        if server_build != server_build_expected:
            raise MT5ProtocolError(
                f"server build {server_build} != configured {server_build_expected}")

        # server name: exactly one tag 0 equal to expected UTF-16LE string
        names = [v for t, v in tlvs if t == 0]
        if len(names) != 1 or names[0] != server_name.encode("utf-16-le"):
            raise MT5ProtocolError("server identity tag 0 does not match .env MT5_SERVER")

        # TLV 7 -> session key.  (多次出现时后一个覆盖前一个，与参考流程一致)
        digest = password_hash(login, password)
        session_key = None
        for tag, value in tlvs:
            if tag == 7:
                session_key = derive_session_key(digest, value)
        if session_key is None:
            raise MT5ProtocolError("auth result has no session-key TLV 7")

        # challenge programs: 28 and 35 exactly once each
        t28 = [v for t, v in tlvs if t == 28]
        t35 = [v for t, v in tlvs if t == 35]
        if len(t28) != 1 or len(t35) != 1:
            raise MT5ProtocolError("missing or duplicate challenge tags 28/35")
        f28 = solve_challenge(28, t28[0])
        f35 = solve_challenge(35, t35[0])
        login_id, extended = login_value_wrapper(
            login, client_build, server_build, server_challenge, f28, f35)

        # 3) sync (cmd 12, seq 3), encrypted with SessionCipher starting at pos 0.
        out_cipher = SessionCipher(session_key)
        sync = make_sync_request(
            login, client_build, server_build, int(time.time()),
            login_id, extended, environment_text)
        send_frame(sock, ACCOUNT_STATE, 3, FINAL, out_cipher.encrypt(sync))

        # 4) receive the ACCOUNT_STATE stream; decrypt with a fresh RX cipher;
        #    decompress if the COMPRESSED flag is set; stop at FINAL.
        rx = SessionCipher(session_key)
        pieces = []
        started = time.time()
        while True:
            if time.time() - started > 150:
                raise MT5ProtocolError("sync response deadline exceeded")
            f = recv_frame(sock)
            if f.command == PING and f.payload == b"":
                continue
            if f.command != ACCOUNT_STATE or f.sequence != 3:
                raise MT5ProtocolError(
                    f"unexpected frame during synchronize (cmd {f.command}, seq {f.sequence})")
            body = rx.decrypt(f.payload)
            if f.flags & COMPRESSED:
                body = decompress_payload(body)
            pieces.append(body)
            if f.flags & FINAL:
                break
        payload = b"".join(pieces)
        state = parse_sync(payload, record_build)
        account = state["account"]
        if account["login"] != login:
            raise MT5ProtocolError("synchronized account login does not match")

        return {
            "success": True,
            "stage": "complete",
            "password_accepted": True,
            "authentication_status": auth_status,
            "server_build": server_build,
            "record_build": record_build,
            "certificate_required": False,
            "challenge_computed": True,
            "server_identity_verified": True,
            "synchronized": True,
            "account_identity_verified": True,
            "client_build": client_build,
            "account_login": account["login"],
            "balance": account["balance"],
            "credit": account["credit"],
            "leverage": account["leverage"],
            "account_read_only": account["account_read_only"],
            "symbols": len(state["symbols"]),
            "access_points": len(state["access_points"]),
            "orders": len(state["orders"]),
            "positions": len(state["positions"]),
            "synchronization_bytes": len(payload),
            "authentication_tag_sizes": tag_sizes,
        }
    finally:
        sock.close()


# ============================================================================
# 同步之后的持久会话：请求/响应、交易请求（command 108）、交易结果（55/35）
# ============================================================================

TRADE_RECORD_SIZE = 800


def _put_utf16_field(buf: bytearray, offset: int, size: int, text: str) -> None:
    raw = text.encode("utf-16-le")
    if len(raw) > size:
        raw = raw[:size - (size % 2)]
    buf[offset:offset + len(raw)] = raw


def build_trade_record(**f) -> bytes:
    """Build the canonical 800-byte command-108 trade record.

    字段顺序/偏移与 terminal64 的 trade record 一致（全小端）。
    未给出的字段为零。volume_units 的单位是 1e-8 lot（0.01 lot = 1_000_000）。
    """
    out = bytearray(800)
    struct.pack_into("<i", out, 0, int(f.get("request_id", 0)))
    struct.pack_into("<i", out, 68, int(f.get("trade_type", 0)))
    struct.pack_into("<Q", out, 72, int(f.get("login", 0)))
    _put_utf16_field(out, 288, 64, f.get("symbol", ""))
    struct.pack_into("<Q", out, 352, int(f.get("volume_units", 0)))
    struct.pack_into("<i", out, 368, int(f.get("digits", 0)))
    struct.pack_into("<q", out, 400, int(f.get("order_ticket", 0)))
    struct.pack_into("<q", out, 480, int(f.get("expiration_time", 0)))
    struct.pack_into("<i", out, 488, int(f.get("order_type", 0)))
    struct.pack_into("<i", out, 492, int(f.get("fill_policy", 0)))
    struct.pack_into("<i", out, 496, int(f.get("expiration_type", 0)))
    struct.pack_into("<i", out, 508, int(f.get("placed_type", 0)))
    struct.pack_into("<d", out, 528, float(f.get("price", 0.0)))
    struct.pack_into("<d", out, 536, float(f.get("stop_limit_price", 0.0)))
    struct.pack_into("<d", out, 544, float(f.get("stop_loss", 0.0)))
    struct.pack_into("<d", out, 552, float(f.get("take_profit", 0.0)))
    struct.pack_into("<Q", out, 560, int(f.get("deviation", 0)))
    struct.pack_into("<q", out, 600, int(f.get("expert_id", 0)))
    _put_utf16_field(out, 608, 64, f.get("comment", ""))
    struct.pack_into("<q", out, 672, int(f.get("position_ticket", 0)))
    struct.pack_into("<q", out, 680, int(f.get("opposite_position_ticket", 0)))
    return bytes(out)


def make_signed_trade_payload(record: bytes, trade_key: bytes) -> bytes:
    """0x00 + 800-byte record + TLV 85 (HMAC-SHA256 32 字节) = 838 字节。"""
    if len(record) != 800:
        raise ValueError("trade record must be exactly 800 bytes")
    sig = hmac.new(trade_key, record, hashlib.sha256).digest()
    return b"\x00" + record + bytes([85]) + struct.pack("<i", len(sig)) + sig


def lzo1x_store(data: bytes) -> bytes:
    """LZO1X literal-only（只存不压缩）编码，和 MT5 的压缩帧信封匹配。"""
    size = len(data)
    if size == 0:
        return b"\x11\x00\x00"
    out = bytearray()
    if size <= 238:
        out.append(size + 17)
    else:
        remaining = size - 18
        zeros = (remaining - 1) // 255
        final_byte = (remaining - 1) % 255
        out.append(0)
        out.extend(b"\x00" * zeros)
        out.append(final_byte + 1)
    out += data
    out += b"\x11\x00\x00"
    return bytes(out)


def make_compressed_payload(plain: bytes) -> bytes:
    """<i 解压后长度><i 压缩后长度><LZO1X store 数据>。"""
    encoded = lzo1x_store(plain)
    return struct.pack("<ii", len(plain), len(encoded)) + encoded


def parse_trade_results(payload: bytes) -> list[dict]:
    """解析 command 55 subtype 35 的 1..N 条 TradeResult。

    record stride: transaction(152) + echoed request(800) + result(260) + tail。
    """
    if len(payload) < 5 or payload[0] != 35:
        raise ValueError("not a subtype-35 trade update")
    count = struct.unpack_from("<i", payload, 1)[0]
    if count <= 0:
        raise ValueError("trade update count must be positive")
    remaining = len(payload) - 5
    if remaining % count:
        raise ValueError("trade update body not divisible by count")
    stride = remaining // count
    if stride < 1212:
        raise ValueError("trade update stride below 1212")
    out = []
    off = 5
    for _ in range(count):
        rec = payload[off:off + stride]
        request = rec[152:952]
        result = rec[952:1212]
        out.append({
            "request_id": _i32_at(request, 0),
            "status": _i32_at(result, 0),
            "deal": _u64_at(result, 4),
            "ticket": _u64_at(result, 12),
            "volume": _u64_at(result, 20),
            "price": _f64_at(result, 28),
            "comment": _record_text(result[68:68 + 64], 64),
        })
        off += stride
    return out


@dataclass
class Message:
    command: int
    sequence: int
    payload: bytes


class MT5Session:
    """一次已完成登录+sync 的 MT5 原生会话，可继续发请求/交易。"""

    def __init__(self, host: str, port: int, login: int, password: str,
                 client_build: int, server_build_expected: int,
                 server_name: str, environment_text: str,
                 timeout: float = 30.0):
        self.host = host
        self.port = port
        self.login_id = login
        self._password = password
        self.client_build = client_build
        self.server_build_expected = server_build_expected
        self.server_name = server_name
        self.environment_text = environment_text
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.next_sequence = 1
        self.tx: SessionCipher | None = None
        self.rx: SessionCipher | None = None
        self.session_key = None
        self.trade_key = None
        self.digest = None
        self.server_challenge = None
        self.server_build = None
        self.record_build = None
        self.auth_status = None
        self.tlvs: list[tuple[int, bytes]] = []
        self.state: dict = {}
        self._partial: dict[int, tuple[int, bytearray]] = {}
        self._messages: deque[Message] = deque()
        self._closed = True

    def _take_sequence(self) -> int:
        s = self.next_sequence
        self.next_sequence = s + 1
        if self.next_sequence > 0xFFFF:
            self.next_sequence = 1
        return s

    def login(self) -> "MT5Session":
        """完整 handshake + sync；与 login_and_sync 的结果一致，但保持连接。"""
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self.sock = sock
        self._closed = False
        try:
            nonce_byte = os.urandom(1)[0]
            random_word = int.from_bytes(os.urandom(4), "little")
            hello_plain = (bytes([nonce_byte, 0]) +
                           struct.pack("<HHQ", self.client_build, 0x514D, self.login_id) +
                           hardware_id(self.login_id) +
                           struct.pack("<I", random_word))
            send_frame(sock, HELLO, 1, FINAL, startup_crypt(hello_plain))
            f = recv_frame(sock)
            if f.command != HELLO or f.sequence != 1 or not (f.flags & FINAL) or (f.flags & COMPRESSED):
                raise MT5ProtocolError("unexpected hello reply frame")
            challenge_plain = startup_decrypt(f.payload)
            if len(challenge_plain) != 32:
                raise MT5ProtocolError("challenge reply must be 32 bytes")
            if struct.unpack_from("<i", challenge_plain, 2)[0] != 0:
                raise MT5ProtocolError("challenge rejected")
            self.server_challenge = challenge_plain[8:24]

            auth_plain = (struct.pack("<H", int.from_bytes(os.urandom(2), "little")) +
                          challenge_response(self.login_id, self._password, self.server_challenge) +
                          os.urandom(16))
            send_frame(sock, AUTH, 2, FINAL, startup_crypt(auth_plain))
            f = recv_frame(sock)
            if f.command != AUTH or f.sequence != 2 or not (f.flags & FINAL) or (f.flags & COMPRESSED):
                raise MT5ProtocolError("unexpected auth reply frame")
            auth_plain = startup_decrypt(f.payload)
            if len(auth_plain) < 44:
                raise MT5ProtocolError("auth reply shorter than 44 bytes")
            self.auth_status = struct.unpack_from("<i", auth_plain, 4)[0]
            self.server_build, self.record_build = struct.unpack_from("<hh", auth_plain, 24)
            self.tlvs = parse_tlvs(auth_plain[44:])
            if self.auth_status != 0:
                raise MT5ProtocolError(f"authentication rejected with status {self.auth_status}")
            if self.server_build != self.server_build_expected:
                raise MT5ProtocolError(
                    f"server build {self.server_build} != configured {self.server_build_expected}")
            names = [v for t, v in self.tlvs if t == 0]
            if len(names) != 1 or names[0] != self.server_name.encode("utf-16-le"):
                raise MT5ProtocolError("server identity tag 0 does not match")

            self.digest = password_hash(self.login_id, self._password)
            session_key = None
            trade_key = None
            for tag, value in self.tlvs:
                if tag == 7:
                    session_key = derive_session_key(self.digest, value)
                elif tag == 27:
                    trade_key = derive_trade_key(self.digest, value)
            if session_key is None:
                raise MT5ProtocolError("auth result has no session-key TLV 7")
            self.session_key = session_key
            self.trade_key = trade_key

            t28 = [v for t, v in self.tlvs if t == 28]
            t35 = [v for t, v in self.tlvs if t == 35]
            if len(t28) != 1 or len(t35) != 1:
                raise MT5ProtocolError("missing or duplicate challenge tags 28/35")
            login_id, extended = login_value_wrapper(
                self.login_id, self.client_build, self.server_build, self.server_challenge,
                solve_challenge(28, t28[0]), solve_challenge(35, t35[0]))
            self.tx = SessionCipher(session_key)
            sync = make_sync_request(
                self.login_id, self.client_build, self.server_build, int(time.time()),
                login_id, extended, self.environment_text)
            send_frame(sock, ACCOUNT_STATE, 3, FINAL, self.tx.encrypt(sync))

            self.rx = SessionCipher(session_key)
            pieces = []
            started = time.time()
            while True:
                if time.time() - started > 150:
                    raise MT5ProtocolError("sync response deadline exceeded")
                f = recv_frame(sock)
                if f.command == PING and f.payload == b"":
                    continue
                if f.command != ACCOUNT_STATE or f.sequence != 3:
                    raise MT5ProtocolError("unexpected frame during synchronize")
                body = self.rx.decrypt(f.payload)
                if f.flags & COMPRESSED:
                    body = decompress_payload(body)
                pieces.append(body)
                if f.flags & FINAL:
                    break
            self.state = parse_sync(b"".join(pieces), self.record_build)
            if self.state["account"]["login"] != self.login_id:
                raise MT5ProtocolError("synchronized account login does not match")
            self.next_sequence = 4
            return self
        except Exception:
            try:
                sock.close()
            finally:
                self._closed = True
            raise

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self._closed = True

    def close_transport(self) -> None:
        """Unblock a reader stuck on this socket (used by a session manager).

        Shutdown and close are only a safety valve; callers must stop using the
        session's cipher afterwards.  The actor normally stops by itself via its
        own stop event and calls ``close``.
        """
        sock = self.sock
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        finally:
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def summary(self) -> dict:
        account = self.state["account"]
        return {
            "success": True,
            "synchronized": True,
            "server_identity_verified": True,
            "account_identity_verified": True,
            "account_login": account["login"],
            "balance": account["balance"],
            "credit": account["credit"],
            "leverage": account["leverage"],
            "account_read_only": account["account_read_only"],
            "symbols": len(self.state["symbols"]),
            "access_points": len(self.state["access_points"]),
            "server_build": self.server_build,
            "record_build": self.record_build,
            "orders": len(self.state["orders"]),
            "positions": len(self.state["positions"]),
        }

    # ---- message reassembly ------------------------------------------------

    def _accept_frame(self, f: Frame, body: bytes) -> None:
        seq = f.sequence
        if seq in self._partial:
            cmd, buf = self._partial[seq]
            if cmd != f.command:
                raise MT5ProtocolError("command changed within a fragmented message")
            buf += body
            if f.flags & FINAL:
                del self._partial[seq]
                self._messages.append(Message(cmd, seq, bytes(buf)))
            return
        if f.flags & FINAL:
            self._messages.append(Message(f.command, seq, body))
        else:
            self._partial[seq] = (f.command, bytearray(body))

    def next_message(self, timeout: float | None = None) -> Message | None:
        """读一条完整重组后的消息；timeout=None 用 self.timeout；超时返回 None。"""
        if timeout is None:
            timeout = self.timeout
        deadline = time.monotonic() + timeout
        while True:
            if self._messages:
                return self._messages.popleft()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([self.sock], [], [], remaining)
            if not ready:
                return None
            f = recv_frame(self.sock)
            body = self.rx.decrypt(f.payload)
            if f.flags & COMPRESSED:
                body = decompress_payload(body)
            self._accept_frame(f, body)

    def wait_for(self, predicate, timeout: float = 30.0) -> Message:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MT5ProtocolError("response deadline exceeded")
            m = self.next_message(remaining)
            if m is None:
                raise MT5ProtocolError("response deadline exceeded")
            if predicate(m):
                return m
            # 非目标消息里如果有 command-55 推送，用它更新本地 state。
            if m.command == 55 and m.payload and m.payload[0] != 35:
                try:
                    self.apply_update(m.payload)
                except ValueError:
                    pass

    def apply_update(self, payload: bytes) -> dict:
        """Apply a command-55 state push (kind 19/31/33/7) to self.state."""
        upd = decode_update(payload)
        kind = upd["kind"]
        if kind == 19:
            for acct in upd["accounts"]:
                if acct["login"] == self.login_id:
                    acct = dict(acct)
                    acct["account_read_only"] = bool(acct["trade_flags"] & 8)
                    self.state["account"] = acct
        elif kind == 31:
            for ch in upd["changes"]:
                ticket = ch["order"]["ticket"]
                self.state["orders"] = [o for o in self.state["orders"] if o["ticket"] != ticket]
                if ch["change"] != 2:   # 0 add / 1 update
                    self.state["orders"].append(ch["order"])
        elif kind == 33:
            for ch in upd["changes"]:
                for p in [ch["position"], *ch["related_positions"]]:
                    self.state["positions"] = [
                        x for x in self.state["positions"] if x["ticket"] != p["ticket"]]
                    if p["volume"] > 0 and p["position"] != 0:
                        self.state["positions"].append(p)
        elif kind == 7:
            by_id = {s["id"]: i for i, s in enumerate(self.state["symbols"])}
            for sym in upd["symbols"]:
                if sym["id"] in by_id:
                    self.state["symbols"][by_id[sym["id"]]] = sym
                else:
                    self.state["symbols"].append(sym)
        return upd

    # ---- requests -----------------------------------------------------------

    def send_request(self, command: int, payload: bytes) -> int:
        """Send a request frame without waiting and return its wire sequence.

        The caller must guarantee single-thread socket ownership; the gateway
        actor uses this and correlates the later reply by ``(command, seq)``.
        """
        seq = self._take_sequence()
        self.sock.sendall(bytes([command]) + struct.pack("<iHH", len(payload), seq, FINAL) +
                          self.tx.encrypt(payload))
        return seq

    def request(self, command: int, payload: bytes, timeout: float = 30.0) -> bytes:
        seq = self.send_request(command, payload)
        m = self.wait_for(lambda x: x.command == command and x.sequence == seq, timeout)
        return m.payload

    def ping(self) -> None:
        """发送一个空 PING（没有等待响应，响应会在后续 next_message 中出现）。"""
        seq = self._take_sequence()
        send_frame(self.sock, PING, seq, FINAL, self.tx.encrypt(b""))

    def subscribe(self, symbol_ids: list[int]) -> int:
        body = b"\x09" + struct.pack("<i", len(symbol_ids)) + b"".join(
            struct.pack("<i", i) for i in symbol_ids)
        seq = self._take_sequence()
        self.sock.sendall(bytes([105]) + struct.pack("<iHH", len(body), seq, FINAL) +
                          self.tx.encrypt(body))
        return seq

    # ---- trading ------------------------------------------------------------

    def send_trade(self, record: bytes) -> int:
        """发送已签名 trade request (cmd 108)，返回 request_id (record[0:4])。"""
        if len(record) != 800:
            raise ValueError("trade record must be 800 bytes")
        if self.trade_key is None:
            raise MT5ProtocolError("no trade signing key (auth TLV 27 missing)")
        request_id = _i32_at(record, 0)
        if request_id <= 0:
            raise ValueError("request_id must be positive")
        signed = make_signed_trade_payload(record, self.trade_key)
        compressed = make_compressed_payload(signed)
        seq = self._take_sequence()
        self.sock.sendall(bytes([108]) + struct.pack("<iHH", len(compressed), seq, FINAL | COMPRESSED) +
                          self.tx.encrypt(compressed))
        return request_id

    def wait_trade_result(self, request_id: int, timeout: float = 120.0) -> dict:
        """等 request_id 对应的最终 TradeResult（status>=10004）。

        每次收到 55/35 都打印出来；其它 command（包括 push）暂不处理。
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MT5ProtocolError("trade result deadline exceeded")
            m = self.next_message(remaining)
            if m is None:
                raise MT5ProtocolError("trade result deadline exceeded")
            if m.command == 55 and m.payload and m.payload[0] == 35:
                results = parse_trade_results(m.payload)
                for r in results:
                    if r["request_id"] == request_id:
                        if r["status"] >= 10004:
                            return r
            elif m.command == 55 and m.payload and m.payload[0] != 35:
                try:
                    self.apply_update(m.payload)
                except ValueError:
                    pass

    def trade(self, record: bytes, timeout: float = 120.0) -> dict:
        request_id = self.send_trade(record)
        return self.wait_trade_result(request_id, timeout)

    def history_bars(self, symbol: str, start: int, end: int,
                     max_bars: int = 200_000, max_pages: int = 256,
                     timeout: float = 60.0) -> list[dict]:
        """Fetch M1 history over [start, end), in broker-clock Unix seconds.

        Uses command 102 subtype 9, paginating backwards by calendar month.
        Times in the returned rows remain broker-clock seconds; callers that
        need UTC subtract the server offset themselves.
        """
        if start >= end:
            return []
        before = end - 1
        pages = 0
        latest: dict[int, dict] = {}
        while True:
            year, month, day = calendar_date_from_epoch(before)
            body = self.request(102, bar_month_request(symbol, year, month, day), timeout)
            groups = decode_bar_history(body, max_bars)
            oldest = before
            found = False
            for group in groups:
                if group["symbol"] != symbol:
                    raise ValueError("bar response symbol mismatch")
                for bar in group["bars"]:
                    found = True
                    stamp = int(bar["time"])
                    oldest = min(oldest, stamp)
                    if start <= stamp < end:
                        latest[stamp] = bar
            pages += 1
            if not found or oldest <= start:
                break
            if oldest >= before:
                raise MT5ProtocolError("bar pagination made no progress")
            if pages >= max_pages:
                raise MT5ProtocolError("bar range exceeds pagination limit")
            if len(latest) > max_bars:
                raise MT5ProtocolError("bar history exceeds the requested bar limit")
            before = oldest - 1
        return [latest[t] for t in sorted(latest)]

    def find_symbol(self, name: str) -> dict | None:
        for s in self.state["symbols"]:
            if s["name"] == name:
                return s
        lowered = name.lower()
        for s in self.state["symbols"]:
            if s["name"].lower() == lowered:
                return s
        return None
