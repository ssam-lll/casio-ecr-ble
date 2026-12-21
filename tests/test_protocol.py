import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from casio_ecr_ble.cli import cmd_apply
from casio_ecr_ble.exceptions import BusyError, CorruptPacketError, LRCError, ProtocolError, VerificationError
from casio_ecr_ble.protocol import (
    CasioRxAssembler,
    calc_lrc,
    decode_packet,
    make_base_packet,
    make_job_packet,
    make_job_packet2,
    make_job_packet3,
)
from tests.test_binary import _build_synthetic_file_all


def _make_raw_frame(ptype: int, seq: int = 0x00, text: int = 0x81, payload: bytes = b"") -> bytes:
    body_len = 4 + len(payload)
    body = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF, ptype & 0xFF, seq & 0xFF, text & 0xFF]) + payload
    return body + bytes([calc_lrc(body)])


class TestProtocol(unittest.TestCase):
    def test_calc_lrc(self):
        self.assertEqual(calc_lrc(b"\x04\x00\x06\x00\x81"), 0x04 ^ 0x00 ^ 0x06 ^ 0x00 ^ 0x81)

    def test_packet_builders_have_valid_lrc_and_length(self):
        for pkt in (
            make_base_packet(0x06),
            make_job_packet("0014"),
            make_job_packet("0001", b"260101:120000:"),
            make_job_packet2(ord("c"), ord("P"), b"0092:"),
            make_job_packet3(3, 0x81, b"hello"),
        ):
            pkt_len = pkt[0] | (pkt[1] << 8)
            self.assertEqual(len(pkt), pkt_len + 2)
            self.assertEqual(calc_lrc(pkt[:-1]), pkt[-1])

    def test_assembler_fragmented_chunks(self):
        rx = CasioRxAssembler()
        pkt = make_job_packet3(7, 0x80, b"fragmented-payload")
        # Feed 1 byte at a time until the last byte
        for i in range(len(pkt) - 1):
            rx.feed(0, bytearray([pkt[i]]))
            self.assertTrue(rx.queue.empty())
        rx.feed(0, bytearray([pkt[-1]]))
        self.assertEqual(rx.queue.qsize(), 1)
        self.assertEqual(rx.queue.get_nowait(), pkt)

    def test_assembler_rejects_invalid_lrc(self):
        rx = CasioRxAssembler()
        bad = bytearray(make_base_packet(0xF0))
        bad[-1] ^= 0xFF
        with self.assertRaises(LRCError):
            rx.feed(0, bad)
        self.assertTrue(rx.queue.empty())

    def test_assembler_rejects_invalid_length_headers(self):
        rx = CasioRxAssembler()
        # pkt_len = 3 (< 4)
        with self.assertRaises(CorruptPacketError):
            rx.feed(0, bytearray(b"\x03\x00\xf0\x00\x81"))
        self.assertEqual(len(rx.buf), 0)

        # pkt_len = 4097 (> 4096)
        with self.assertRaises(CorruptPacketError):
            rx.feed(0, bytearray(b"\x01\x10\xf0\x00\x81"))
        self.assertEqual(len(rx.buf), 0)

    def test_decode_packet_errors(self):
        # Bad LRC
        bad_lrc = bytearray(make_base_packet(0xF0))
        bad_lrc[-1] ^= 0x01
        with self.assertRaises(LRCError):
            decode_packet(bytes(bad_lrc))

        # Corrupt length header (<4 or >4096 or short frame)
        with self.assertRaises(CorruptPacketError):
            decode_packet(b"\x04\x00\xf0")
        with self.assertRaises(CorruptPacketError):
            decode_packet(b"\x03\x00\xf0\x00\x81\x00")
        with self.assertRaises(CorruptPacketError):
            decode_packet(b"\x01\x10\xf0\x00\x81\x00")

        # 0xF2 -> BusyError
        with self.assertRaises(BusyError):
            decode_packet(_make_raw_frame(0xF2))

        # 0xF6 -> ProtocolError
        with self.assertRaises(ProtocolError):
            decode_packet(_make_raw_frame(0xF6, payload=b"\x01\x02"))


class TestCmdApplyVerification(unittest.TestCase):
    def test_cmd_apply_raises_verification_error_on_mismatch(self):
        template_raw = _build_synthetic_file_all()
        desired_cfg = {
            "messages": [{"record": 1, "text": "NEW MSG"}],
            "departments": [{"record": 1, "name": "BAKERY", "price": 450, "tax": 1}],
            "plus": [{"record": 1, "name": "CROISSANT", "price": 299, "dept_link": 1}],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            tpl_path = tmp_path / "backup.bin"
            cfg_path.write_text(json.dumps(desired_cfg), encoding="utf-8")
            tpl_path.write_bytes(template_raw)

            args = SimpleNamespace(addr="AA:BB:CC:DD:EE:FF", config=cfg_path, template=tpl_path)
            with (
                patch("casio_ecr_ble.cli.ble_write_0092", new=AsyncMock(return_value=None)),
                patch("casio_ecr_ble.cli.ble_read_0092", new=AsyncMock(return_value=template_raw)),
                patch("casio_ecr_ble.cli.asyncio.sleep", new=AsyncMock(return_value=None)),
            ):
                with self.assertRaises(VerificationError):
                    cmd_apply(args)


if __name__ == "__main__":
    unittest.main()
