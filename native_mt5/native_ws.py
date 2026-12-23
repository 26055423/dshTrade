"""Minimal RFC 6455 WebSocket server primitives (standard library only).

This module only knows about the WebSocket transport: the upgrade handshake,
masked client frames, fragmented text messages, ping/pong/close, and a bounded
bounded output queue drained by a single writer thread.  It has no knowledge of
``tongpin-local.v1`` commands and never logs payloads or credentials.

The gateway uses exactly one active connection.  ``accept_websocket`` validates
the request line, ``Host``, ``Origin`` and subprotocol and does not negotiate any
extensions (including ``permessage-deflate``).  Every failure sends a small HTTP
error response and raises :class:`WSError`.
"""
from __future__ import annotations

import base64
import hashlib
import queue
import socket
import struct
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_CLIENT_MESSAGE = 32768
MAX_OUTPUT_BYTES = 512 * 1024
MAX_HEADER_BYTES = 8192

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WSError(Exception):
    """A protocol or handshake failure.

    ``code`` is a WebSocket close code for post-upgrade errors.  During the
    handshake ``http_status`` carries the HTTP status to send instead.
    """

    def __init__(self, code: int = 1002, message: str = "WebSocket error",
                 http_status: int | None = None):
        self.code = int(code)
        self.message = str(message)
        self.http_status = http_status
        super().__init__(self.message)


def _plain(status: int, reason: str, body: bytes = b"") -> bytes:
    if not body:
        body = (reason + "\n").encode("utf-8")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Connection: close\r\n"
        "Cache-Control: no-store\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "\r\n"
    )
    return head.encode("iso-8859-1") + body


def send_http_error(sock, status: int, reason: str, body: str = "") -> None:
    """Best-effort plain HTTP error response for a socket that failed upgrade."""

    try:
        sock.sendall(_plain(status, reason, body.encode("utf-8") if body else b""))
    except OSError:
        pass
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _read_request_head(sock, timeout: float) -> tuple[str, bytes]:
    deadline = time.monotonic() + max(0.01, float(timeout))
    data = bytearray()
    while b"\r\n\r\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WSError(1002, "handshake timeout", http_status=408)
        if len(data) > MAX_HEADER_BYTES:
            raise WSError(1002, "request headers too large", http_status=431)
        try:
            sock.settimeout(remaining)
            chunk = sock.recv(4096)
        except socket.timeout:
            raise WSError(1002, "handshake timeout", http_status=408) from None
        except OSError:
            raise WSError(1002, "handshake read failed", http_status=400) from None
        if not chunk:
            raise WSError(1002, "connection closed during handshake", http_status=400)
        data.extend(chunk)
    head, _separator, rest = bytes(data).partition(b"\r\n\r\n")
    try:
        text = head.decode("iso-8859-1")
    except UnicodeDecodeError:  # pragma: no cover - iso-8859-1 always decodes
        raise WSError(1002, "invalid request head", http_status=400) from None
    return text, rest


def _header_map(lines: list[str]) -> dict[str, list[str]]:
    headers: dict[str, list[str]] = {}
    for line in lines:
        if ":" not in line:
            raise WSError(1002, "malformed header", http_status=400)
        name, value = line.split(":", 1)
        name = name.strip().lower()
        if not name:
            raise WSError(1002, "malformed header", http_status=400)
        headers.setdefault(name, []).append(value.strip())
    return headers


def _one(headers: dict[str, list[str]], name: str) -> str:
    values = headers.get(name, [])
    if len(values) != 1:
        raise WSError(1002, f"missing or duplicate {name}", http_status=400)
    return values[0]


def _token_list(value: str) -> list[str]:
    return [item.strip().lower() for item in value.split(",") if item.strip()]


def accept_websocket(
    sock,
    *,
    expected_host: str,
    allowed_origins: set[str] | frozenset[str],
    subprotocol: str = "tongpin-local.v1",
    timeout: float = 5.0,
    path: str = "/ws",
) -> bytes:
    """Validate and answer an RFC 6455 upgrade; return any leftover bytes.

    Leftover bytes are data sent by the client immediately after its HTTP
    request; the caller must pass them to :class:`WSConnection` so no complete
    frame is lost.
    """

    try:
        text, rest = _read_request_head(sock, timeout)
        lines = text.split("\r\n")
        if not lines or not lines[0]:
            raise WSError(1002, "empty request", http_status=400)
        parts = lines[0].split(" ")
        if len(parts) != 3:
            raise WSError(1002, "malformed request line", http_status=400)
        method, target, version = parts
        if method != "GET":
            raise WSError(1002, "method not allowed", http_status=405)
        if version not in ("HTTP/1.1", "HTTP/1.0"):
            raise WSError(1002, "HTTP/1.1 required", http_status=400)
        request_path = target.split("?", 1)[0]
        if request_path != path:
            raise WSError(1002, "not found", http_status=404)
        headers = _header_map(lines[1:])
        host = _one(headers, "host")
        if host != expected_host:
            raise WSError(1002, "host not allowed", http_status=403)
        if "origin" not in headers:
            raise WSError(1002, "origin required", http_status=403)
        origin = _one(headers, "origin")
        if origin not in allowed_origins:
            raise WSError(1002, "origin not allowed", http_status=403)
        upgrade = _one(headers, "upgrade")
        if "websocket" not in _token_list(upgrade):
            raise WSError(1002, "upgrade required", http_status=426)
        connection = _one(headers, "connection")
        if "upgrade" not in _token_list(connection):
            raise WSError(1002, "upgrade required", http_status=426)
        key = _one(headers, "sec-websocket-key")
        try:
            decoded = base64.b64decode(key.encode("ascii"), validate=True)
        except Exception:
            raise WSError(1002, "invalid websocket key", http_status=400) from None
        if len(decoded) != 16:
            raise WSError(1002, "invalid websocket key", http_status=400)
        ws_version = _one(headers, "sec-websocket-version")
        if ws_version != "13":
            raise WSError(1002, "unsupported websocket version", http_status=426)
        offered = headers.get("sec-websocket-protocol", [])
        if not offered:
            raise WSError(1002, "subprotocol required", http_status=400)
        protocols: list[str] = []
        for value in offered:
            protocols.extend(item.strip() for item in value.split(",") if item.strip())
        if subprotocol not in protocols:
            raise WSError(1002, "unsupported subprotocol", http_status=400)
        accept = base64.b64encode(
            hashlib.sha1((key + GUID).encode("ascii")).digest()
        ).decode("ascii")
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            f"Sec-WebSocket-Protocol: {subprotocol}\r\n"
            "\r\n"
        )
        sock.settimeout(float(timeout))
        sock.sendall(response.encode("ascii"))
        return rest
    except WSError as error:
        send_http_error(sock, error.http_status or 400,
                        _reason(error.http_status or 400), error.message)
        raise
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        raise WSError(1002, "handshake failed", http_status=400) from None


def _reason(status: int) -> str:
    return {
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        408: "Request Timeout",
        426: "Upgrade Required",
        431: "Request Header Fields Too Large",
        503: "Service Unavailable",
    }.get(status, "Bad Request")


def build_frame(opcode: int, payload: bytes = b"") -> bytes:
    """Build one unmasked server frame (FIN set)."""

    payload = bytes(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


class WSConnection:
    """One upgraded connection with its own writer thread.

    ``queue_text`` never writes the socket directly; the writer thread owns all
    writes so control frames, replies and close frames keep their order.
    """

    def __init__(self, sock, *, initial: bytes = b"", idle_timeout: float = 90.0):
        self._sock = sock
        self._buffer = bytearray(initial)
        self._idle_timeout = float(idle_timeout)
        self._send_queue: queue.Queue = queue.Queue()
        self._queue_lock = threading.Lock()
        self._queued_bytes = 0
        self._closing = threading.Event()
        self._closed = threading.Event()
        self._writer: threading.Thread | None = None
        self._close_sent = False

    # -- reading ---------------------------------------------------------
    def _recv_exact(self, count: int) -> bytes:
        if count <= 0:
            return b""
        data = bytearray()
        if self._buffer:
            take = min(count, len(self._buffer))
            data.extend(self._buffer[:take])
            del self._buffer[:take]
        while len(data) < count:
            try:
                chunk = self._sock.recv(count - len(data))
            except socket.timeout:
                raise WSError(1001, "client idle timeout") from None
            except OSError:
                raise WSError(1006, "connection closed") from None
            if not chunk:
                raise WSError(1006, "connection closed")
            data.extend(chunk)
        return bytes(data)

    def read_text(self, max_bytes: int = MAX_CLIENT_MESSAGE,
                  timeout: float | None = None) -> str | None:
        """Return one complete text message, or ``None`` for a clean close."""

        if self._closing.is_set() or self._closed.is_set():
            return None
        try:
            self._sock.settimeout(
                self._idle_timeout if timeout is None else float(timeout)
            )
        except OSError:
            return None
        fragments: bytearray | None = None
        while True:
            if self._closing.is_set() or self._closed.is_set():
                return None
            try:
                first, second = self._recv_exact(2)
            except WSError as error:
                if error.code == 1006 and self._closing.is_set():
                    return None
                raise
            fin = bool(first & 0x80)
            rsv = first & 0x70
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if rsv:
                raise WSError(1002, "reserved bits must be zero")
            if not masked:
                raise WSError(1002, "client frames must be masked")
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if opcode >= 0x8:
                if not fin or length > 125:
                    raise WSError(1002, "invalid control frame")
            else:
                if opcode not in (OP_TEXT, OP_BINARY, OP_CONTINUATION):
                    raise WSError(1002, "unknown opcode")
                if length > max_bytes:
                    raise WSError(1009, "message too large")
            mask = self._recv_exact(4)
            payload = self._recv_exact(length)
            payload = bytes(byte ^ mask[index % 4]
                            for index, byte in enumerate(payload))
            if opcode == OP_CLOSE:
                if len(payload) == 1:
                    raise WSError(1002, "invalid close payload")
                self._queue_control(OP_CLOSE, payload[:125])
                self._closing.set()
                return None
            if opcode == OP_PING:
                self._queue_control(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_BINARY:
                raise WSError(1003, "binary messages are not supported")
            if opcode == OP_TEXT:
                if fragments is not None:
                    raise WSError(1002, "new data frame inside fragmented message")
                if fin:
                    try:
                        return payload.decode("utf-8")
                    except UnicodeDecodeError:
                        raise WSError(1007, "invalid UTF-8") from None
                fragments = bytearray(payload)
            else:  # continuation
                if fragments is None:
                    raise WSError(1002, "unexpected continuation frame")
                fragments.extend(payload)
                if len(fragments) > max_bytes:
                    raise WSError(1009, "message too large")
                if fin:
                    try:
                        return bytes(fragments).decode("utf-8")
                    except UnicodeDecodeError:
                        raise WSError(1007, "invalid UTF-8") from None
                    finally:
                        fragments = None

    # -- writing ---------------------------------------------------------
    def start_writer(self) -> None:
        if self._writer is not None:
            return
        self._writer = threading.Thread(
            target=self._writer_loop, name="native-ws-writer", daemon=True
        )
        self._writer.start()

    def _writer_loop(self) -> None:
        try:
            while True:
                item = self._send_queue.get()
                if item is None:
                    break
                with self._queue_lock:
                    self._queued_bytes = max(0, self._queued_bytes - len(item))
                try:
                    self._sock.sendall(item)
                except OSError:
                    break
        finally:
            self._closed.set()
            self._closing.set()
            try:
                self._sock.close()
            except OSError:
                pass

    def _put_frame(self, frame: bytes) -> bool:
        with self._queue_lock:
            if self._closing.is_set() or self._closed.is_set():
                return False
            if self._queued_bytes + len(frame) > MAX_OUTPUT_BYTES:
                self._closing.set()
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self._send_queue.put(None)
                return False
            self._queued_bytes += len(frame)
            self._send_queue.put(frame)
            return True

    def _queue_control(self, opcode: int, payload: bytes) -> bool:
        frame = build_frame(opcode, bytes(payload)[:125])
        return self._put_frame(frame)

    def queue_text(self, text: str) -> bool:
        """Queue one JSON text message for the writer thread."""

        if not isinstance(text, str):
            raise TypeError("text must be a string")
        payload = text.encode("utf-8")
        # The browser drops messages larger than 1 MiB.  Keep the queue budget
        # as the primary bound; a single oversized frame is simply not queued.
        if len(payload) > 1024 * 1024:
            return False
        return self._put_frame(build_frame(OP_TEXT, payload))

    def close(self, code: int = 1000, reason: str = "") -> None:
        """Queue a close frame (once) and stop the reader/writer."""

        if self._closing.is_set():
            return
        self._closing.set()
        payload = struct.pack("!H", int(code) & 0xFFFF) + str(reason or "").encode(
            "utf-8")[:123]
        frame = build_frame(OP_CLOSE, payload)
        with self._queue_lock:
            if self._queued_bytes + len(frame) <= MAX_OUTPUT_BYTES:
                self._queued_bytes += len(frame)
                self._send_queue.put(frame)
            self._send_queue.put(None)
        try:
            self._sock.shutdown(socket.SHUT_RD)
        except OSError:
            pass

    def join(self, timeout: float = 2.0) -> None:
        writer = self._writer
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout)

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def closing(self) -> bool:
        return self._closing.is_set()
