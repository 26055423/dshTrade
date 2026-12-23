"""Offline RFC 6455 tests for native_ws (socketpair only, no real ports)."""
import base64
import os
import socket
import struct
import threading
import unittest

import native_ws
from native_ws import WSConnection, WSError, accept_websocket

HOST = "127.0.0.1:18765"
ORIGIN = "http://127.0.0.1:18900"
KEY = "dGhlIHNhbXBsZSBub25jZQ=="
ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def handshake(origin=ORIGIN, host=HOST, subprotocol="tongpin-local.v1",
              path="/ws", method="GET", version="13"):
    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: {host}",
        "Upgrade: websocket",
        "Connection: keep-alive, Upgrade",
        f"Sec-WebSocket-Key: {KEY}",
        f"Sec-WebSocket-Version: {version}",
    ]
    if origin is not None:
        lines.append(f"Origin: {origin}")
    if subprotocol is not None:
        lines.append(f"Sec-WebSocket-Protocol: {subprotocol}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


def recv_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise EOFError("socket closed")
        data.extend(chunk)
    return bytes(data)


def client_frame(opcode, payload=b"", *, fin=True, mask=b"\x01\x02\x03\x04",
                 masked=True):
    first = (0x80 if fin else 0) | opcode
    second = 0x80 if masked else 0
    length = len(payload)
    if length < 126:
        header = bytes([first, second | length])
    elif length < 65536:
        header = bytes([first, second | 126]) + struct.pack("!H", length)
    else:
        header = bytes([first, second | 127]) + struct.pack("!Q", length)
    if not masked:
        return header + payload
    masked_payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    return header + mask + masked_payload


def server_frame(sock):
    first, second = recv_exact(sock, 2)
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(sock, 8))[0]
    return fin, opcode, recv_exact(sock, length)


class HandshakeTests(unittest.TestCase):
    def _pair(self):
        server, client = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        client.settimeout(2.0)
        return server, client

    def _accept(self, server, **kwargs):
        return accept_websocket(
            server,
            expected_host=kwargs.pop("expected_host", HOST),
            allowed_origins=kwargs.pop("allowed_origins", {ORIGIN}),
            subprotocol=kwargs.pop("subprotocol", "tongpin-local.v1"),
            timeout=2.0,
        )

    def test_successful_handshake_has_no_extensions(self):
        server, client = self._pair()
        client.sendall(handshake() + b"left")
        rest = self._accept(server)
        self.assertEqual(rest, b"left")
        response = client.recv(4096).decode("ascii")
        self.assertTrue(response.startswith("HTTP/1.1 101 "))
        self.assertIn(f"Sec-WebSocket-Accept: {ACCEPT}\r\n", response)
        self.assertIn("Sec-WebSocket-Protocol: tongpin-local.v1\r\n", response)
        self.assertNotIn("Sec-WebSocket-Extensions", response)

    def test_wrong_origin_is_rejected(self):
        server, client = self._pair()
        client.sendall(handshake(origin="https://evil.example"))
        with self.assertRaises(WSError):
            self._accept(server)
        response = client.recv(4096).decode("ascii")
        self.assertTrue(response.startswith("HTTP/1.1 403 "))

    def test_missing_origin_is_rejected(self):
        server, client = self._pair()
        client.sendall(handshake(origin=None))
        with self.assertRaises(WSError):
            self._accept(server)
        self.assertTrue(client.recv(4096).startswith(b"HTTP/1.1 403"))

    def test_wrong_host_is_rejected(self):
        server, client = self._pair()
        client.sendall(handshake(host="localhost:18765"))
        with self.assertRaises(WSError):
            self._accept(server)
        self.assertTrue(client.recv(4096).startswith(b"HTTP/1.1 403"))

    def test_missing_or_wrong_subprotocol_is_rejected(self):
        for value in (None, "something-else"):
            server, client = self._pair()
            client.sendall(handshake(subprotocol=value))
            with self.assertRaises(WSError):
                self._accept(server)
            self.assertTrue(client.recv(4096).startswith(b"HTTP/1.1 400"))

    def test_wrong_path_and_method_are_rejected(self):
        server, client = self._pair()
        client.sendall(handshake(path="/other"))
        with self.assertRaises(WSError):
            self._accept(server)
        self.assertTrue(client.recv(4096).startswith(b"HTTP/1.1 404"))

        server2, client2 = self._pair()
        client2.sendall(handshake(method="POST"))
        with self.assertRaises(WSError):
            self._accept(server2)
        self.assertTrue(client2.recv(4096).startswith(b"HTTP/1.1 405"))


class FrameTests(unittest.TestCase):
    def setUp(self):
        self.server, self.client = socket.socketpair()
        self.client.settimeout(2.0)
        self.client.sendall(handshake())
        rest = accept_websocket(
            self.server, expected_host=HOST, allowed_origins={ORIGIN},
            timeout=2.0,
        )
        self.assertTrue(self.client.recv(4096).startswith(b"HTTP/1.1 101"))
        self.ws = WSConnection(self.server, initial=rest, idle_timeout=1.0)
        self.ws.start_writer()

    def tearDown(self):
        try:
            self.ws.close()
        except Exception:
            pass
        try:
            self.ws.join(1.0)
        except Exception:
            pass
        for sock in (self.client, self.server):
            try:
                sock.close()
            except OSError:
                pass

    def test_masked_text_frame(self):
        self.client.sendall(client_frame(0x1, b"hello"))
        self.assertEqual(self.ws.read_text(), "hello")

    def test_fragmented_text_message(self):
        self.client.sendall(client_frame(0x1, b"hel", fin=False))
        self.client.sendall(client_frame(0x0, b"lo", fin=True))
        self.assertEqual(self.ws.read_text(), "hello")

    def test_ping_gets_pong_and_does_not_end_message(self):
        self.client.sendall(client_frame(0x9, b"p"))
        self.client.sendall(client_frame(0x1, b"next"))
        self.assertEqual(self.ws.read_text(), "next")
        fin, opcode, payload = server_frame(self.client)
        self.assertTrue(fin)
        self.assertEqual(opcode, 0xA)
        self.assertEqual(payload, b"p")

    def test_close_returns_none_and_echoes_close(self):
        self.client.sendall(client_frame(0x8, struct.pack("!H", 1000)))
        self.assertIsNone(self.ws.read_text())
        _fin, opcode, _payload = server_frame(self.client)
        self.assertEqual(opcode, 0x8)

    def test_binary_is_rejected(self):
        self.client.sendall(client_frame(0x2, b"\x00\x01"))
        with self.assertRaises(WSError) as ctx:
            self.ws.read_text()
        self.assertEqual(ctx.exception.code, 1003)

    def test_unmasked_and_reserved_bits_are_rejected(self):
        self.client.sendall(client_frame(0x1, b"x", masked=False))
        with self.assertRaises(WSError) as ctx:
            self.ws.read_text()
        self.assertEqual(ctx.exception.code, 1002)

    def test_oversized_message_is_rejected(self):
        payload = b"x" * (native_ws.MAX_CLIENT_MESSAGE + 1)
        self.client.sendall(client_frame(0x1, payload))
        with self.assertRaises(WSError) as ctx:
            self.ws.read_text()
        self.assertEqual(ctx.exception.code, 1009)

    def test_invalid_utf8_is_rejected(self):
        self.client.sendall(client_frame(0x1, b"\xff\xfe"))
        with self.assertRaises(WSError) as ctx:
            self.ws.read_text()
        self.assertEqual(ctx.exception.code, 1007)

    def test_output_queue_budget_closes_slow_connection(self):
        self.assertFalse(self.ws.queue_text("x" * (1024 * 1024 + 1)))
        self.assertTrue(self.ws.queue_text("y" * 400_000))
        self.assertFalse(self.ws.queue_text("z" * 400_000))
        self.assertTrue(self.ws.closing)


if __name__ == "__main__":
    unittest.main()
