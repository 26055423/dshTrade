"""Pure offline checks for the self-written MT5 protocol pieces.

Run: .venv/bin/python -m unittest discover -s tests -v
"""
import json
import unittest
import hashlib
from pathlib import Path

from mt5native import (
    build_trade_record, challenge_response, decode_quotes, decompress_payload, derive_session_key,
    decode_update, hardware_id, login_value_wrapper, lzo1x_store, make_compressed_payload,
    make_signed_trade_payload, md5_with_state, parse_trade_results, password_hash,
    solve_challenge, startup_crypt,
)

HERE = Path(__file__).resolve().parent
CH = bytes.fromhex("000102030405060708090a0b0c0d0e0f")


class ProtocolVectors(unittest.TestCase):
    def test_startup_cipher(self):
        self.assertEqual(startup_crypt(b"hello").hex(), "29ba55c196")

    def test_password_and_challenge_response(self):
        self.assertEqual(password_hash(12345678, "ExamplePassword").hex(),
                         "fb4823de3770686792d6b73aec3396f9")
        self.assertEqual(challenge_response(12345678, "ExamplePassword", CH).hex(),
                         "6adecffd4d9459a1de1621b4323809c3")

    def test_hardware_id(self):
        self.assertEqual(hardware_id(12345678).hex(),
                         "cf7445431d288e5e9c813a2af6c8ea79")

    def test_md5_with_state_default(self):
        initial = bytes.fromhex("0123456789abcdeffedcba9876543210")
        self.assertEqual(md5_with_state(b"abc", initial).hex(),
                         "900150983cd24fb0d6963f7d28e17f72")

    def test_session_key(self):
        d = bytes.fromhex("fb4823de3770686792d6b73aec3396f9")
        self.assertEqual(derive_session_key(d, b"\x00").hex(),
                         "15643cc783ab813e27e8dd486ea7dfc5")

    def test_login_value_wrapper(self):
        li, ext = login_value_wrapper(12345678, 5500, 4199, CH,
                                      18446744073709551614, 81985529216486895)
        self.assertEqual(li, 18289557989361181670)
        self.assertEqual(ext, 219878749281440247)

    def test_real_server_challenge(self):
        d = json.loads((HERE / "challenge_live_fixture.json").read_text())
        self.assertEqual(solve_challenge(28, bytes.fromhex(d["tag28"])), d["answer28"])
        self.assertEqual(solve_challenge(35, bytes.fromhex(d["tag35"])), d["answer35"])

    def test_trade_record_offsets(self):
        rec = build_trade_record(
            request_id=42, login=12345678, trade_type=3, symbol="EURUSD",
            volume_units=123, digits=5, price=1.125, order_ticket=123,
            position_ticket=456, opposite_position_ticket=789,
            stop_limit_price=1.25, expiration_time=1_900_000_000,
            comment="x",
        )
        self.assertEqual(len(rec), 800)
        self.assertEqual(int.from_bytes(rec[0:4], "little"), 42)
        self.assertEqual(int.from_bytes(rec[68:72], "little"), 3)
        self.assertEqual(int.from_bytes(rec[72:80], "little"), 12345678)
        self.assertEqual(int.from_bytes(rec[400:408], "little", signed=True), 123)
        self.assertEqual(int.from_bytes(rec[672:680], "little", signed=True), 456)
        self.assertEqual(int.from_bytes(rec[680:688], "little", signed=True), 789)
        self.assertEqual(rec[288:300].decode("utf-16-le"), "EURUSD")

    def test_signed_trade_payload_and_lzo_roundtrip(self):
        rec = build_trade_record(request_id=42)
        key = bytes(range(32))
        payload = make_signed_trade_payload(rec, key)
        self.assertEqual(len(payload), 838)
        self.assertEqual(payload[0], 0)
        self.assertEqual(payload[1:801], rec)
        self.assertEqual(payload[801], 85)
        self.assertEqual(int.from_bytes(payload[802:806], "little"), 32)
        wrapped = make_compressed_payload(payload)
        self.assertEqual(decompress_payload(wrapped), payload)
        self.assertEqual(decompress_payload(make_compressed_payload(b"a" * 300)),
                         b"a" * 300)

    def test_parse_trade_result(self):
        body = bytearray(1217)
        body[0] = 35
        body[1:5] = (1).to_bytes(4, "little")
        body[157:161] = (42).to_bytes(4, "little")       # echoed request id
        body[957:961] = (10009).to_bytes(4, "little")     # result status
        body[961:969] = (100).to_bytes(8, "little")       # deal
        body[969:977] = (200).to_bytes(8, "little")       # ticket
        r = parse_trade_results(bytes(body))
        self.assertEqual((r[0]["request_id"], r[0]["deal"], r[0]["ticket"]),
                         (42, 100, 200))
        self.assertEqual(r[0]["status"], 10009)

    def test_quote_snapshot_fixture(self):
        data = bytes.fromhex("9bfe25fd1f40fc54d98f8e783f44e2fdfc8807")
        row = decode_quotes(data, 51)[0]
        fields = dict(row["fields"])
        self.assertEqual(row["mask"], 73)
        self.assertEqual(row["seconds"], 1700000000)
        self.assertEqual(fields[0], 123450)
        self.assertEqual(fields[3], 123460)
        self.assertEqual(fields[6], 123455)

    def test_command_55_order_and_position_updates(self):
        body = bytearray(5 + 788)
        body[0] = 31
        body[1:5] = (1).to_bytes(4, "little")
        body[9:13] = (0).to_bytes(4, "little")           # transaction action add
        body[157:165] = (777).to_bytes(8, "little")        # order ticket
        upd = decode_update(bytes(body))
        self.assertEqual(upd["kind"], 31)
        self.assertEqual(upd["changes"][0]["order"]["ticket"], 777)

        body = bytearray(5 + 1760)
        body[0] = 33
        body[1:5] = (1).to_bytes(4, "little")
        body[9:13] = (0).to_bytes(4, "little")
        body[157:165] = (100).to_bytes(8, "little")        # deal ticket
        body[829:837] = (200).to_bytes(8, "little")        # position ticket
        body[829 + 224:829 + 232] = (1_000_000).to_bytes(8, "little")
        body[829 + 288:829 + 296] = (200).to_bytes(8, "little")
        upd = decode_update(bytes(body))
        self.assertEqual(upd["kind"], 33)
        self.assertEqual(upd["changes"][0]["position"]["ticket"], 200)
        self.assertEqual(upd["changes"][0]["position"]["volume"], 1_000_000)

    def test_trade_records_match_rust_reference_bytes(self):
        cases = {
            "c1ed5ee1ec9f86166b6faf1e7255df3daae160c2d95548371c32541752b3dea8": dict(
                request_id=1001, trade_type=3, login=510715, symbol="EURUSD",
                volume_units=1000000, digits=5, order_type=0, fill_policy=1,
                stop_loss=1.08, take_profit=1.09, deviation=20, comment="hi"),
            "94f58c5137926089c20daf05acbf357f0ef3ce2f425306c0aee04df26278e277": dict(
                request_id=1002, trade_type=6, login=510715, symbol="EURUSD", digits=5,
                order_type=0, fill_policy=1, position_ticket=123456,
                stop_loss=1.5, take_profit=2.5),
            "e771a02f37af6a2d3538a5eef4349e5342dbc7fc3d062d11304fcfb44a82dd0c": dict(
                request_id=1003, trade_type=5, login=510715, symbol="XAUUSD",
                volume_units=1000000, digits=2, order_type=2, fill_policy=2,
                price=1000.0, stop_loss=900.0, take_profit=1100.0, comment="p"),
            "9376a521550ecea287dcc9992f491c578f0e1f996b4add3b95c387bc666c5882": dict(
                request_id=1004, trade_type=8, login=510715, symbol="XAUUSD",
                digits=2, order_type=2, order_ticket=999),
        }
        for expected, fields in cases.items():
            self.assertEqual(hashlib.sha256(build_trade_record(**fields)).hexdigest(), expected)


if __name__ == "__main__":
    unittest.main()
