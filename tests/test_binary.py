import struct
import unittest

from casio_ecr_ble.binary import (
    bcd_to_int,
    bcd_to_int_safe,
    decode_casio_str,
    encode_casio_str,
    export_config_bytes,
    field_offsets,
    int_to_bcd,
    pack_config_bytes,
    parse_file_all,
    parse_sales_0014,
    rle_compress_record,
    rle_decompress_record,
)
from casio_ecr_ble.exceptions import CorruptPacketError


def _make_section_i(fno: int, fields: list[tuple[int, int]]) -> bytes:
    m_pgm = len(fields)
    body = bytearray(7)
    struct.pack_into(">H", body, 0, fno)
    body[4] = m_pgm
    for fid, flen in fields:
        body.extend(struct.pack(">HB", fid, flen))
    return bytes([0x69]) + struct.pack(">H", len(body)) + bytes(body)


def _make_section_f(rec_len: int, start_rec: int, end_rec: int, records: list[bytes]) -> bytes:
    hdr = bytearray(18)
    hdr[0] = 0x66
    struct.pack_into(">III", hdr, 6, rec_len, start_rec, end_rec)
    out = bytearray(hdr)
    for rec in records:
        out.extend(rle_compress_record(rec))
    return bytes(out)


def _build_synthetic_file_all() -> bytes:
    section_h = bytearray(32)
    section_h[0] = 0x68

    # File 32: Messages (field 13: 24 bytes)
    f32_fields = [(13, 24)]
    f32_rec1 = encode_casio_str("WELCOME _SALE", 24)
    f32 = _make_section_i(32, f32_fields) + _make_section_f(24, 1, 1, [f32_rec1])

    # File 5: Departments (field 13: 16 bytes name, field 15: 4 bytes price, field 71: 1 byte tax)
    f5_fields = [(13, 16), (15, 4), (71, 1)]
    f5_rec1 = encode_casio_str("BAKERY", 16) + int_to_bcd(450, 4) + int_to_bcd(1, 1)
    f5 = _make_section_i(5, f5_fields) + _make_section_f(21, 1, 1, [f5_rec1])

    # File 4: PLUs (field 13: 16 bytes name, field 15: 4 bytes price, field 16: 2 bytes dept_link)
    f4_fields = [(13, 16), (15, 4), (16, 2)]
    f4_rec1 = encode_casio_str("CROISSANT", 16) + int_to_bcd(299, 4) + int_to_bcd(1, 2)
    f4 = _make_section_i(4, f4_fields) + _make_section_f(22, 1, 1, [f4_rec1])

    return bytes(section_h) + f32 + f5 + f4


class TestRLE(unittest.TestCase):
    def test_zeros_and_spaces_runs(self):
        raw = b"\x00" * 10 + b"ABC" + b" " * 8 + b"\x00" + b" "
        comp = rle_compress_record(raw)
        self.assertIn(b"\xfe\x0a", comp)
        self.assertIn(b"\xfd\x08", comp)
        decomp, end_pos = rle_decompress_record(comp, 0, len(raw))
        self.assertEqual(decomp, raw)
        self.assertEqual(end_pos, len(comp))

    def test_runs_over_255(self):
        raw = b"\x00" * 300 + b" " * 260
        comp = rle_compress_record(raw)
        self.assertEqual(comp, b"\xfe\xff\xfe\x2d\xfd\xff\xfd\x05")
        decomp, end_pos = rle_decompress_record(comp, 0, len(raw))
        self.assertEqual(decomp, raw)
        self.assertEqual(end_pos, len(comp))

    def test_escaped_fd_fe(self):
        raw = b"\xfd\xfe\x01\xfd\xfe"
        comp = rle_compress_record(raw)
        self.assertEqual(comp, b"\xfd\x00\xfe\x00\x01\xfd\x00\xfe\x00")
        decomp, end_pos = rle_decompress_record(comp, 0, len(raw))
        self.assertEqual(decomp, raw)
        self.assertEqual(end_pos, len(comp))

    def test_truncated_rle_raises_corrupt_packet_error(self):
        with self.assertRaises(CorruptPacketError):
            rle_decompress_record(b"\x01\x02", 0, 5)
        with self.assertRaises(CorruptPacketError):
            rle_decompress_record(b"\xfe", 0, 5)
        with self.assertRaises(CorruptPacketError):
            rle_decompress_record(b"\xfd", 0, 5)


class TestBCD(unittest.TestCase):
    def test_bcd_to_int(self):
        self.assertEqual(bcd_to_int(b"\x00\x12\x34"), 1234)
        self.assertEqual(bcd_to_int(b"\x99\x00"), 9900)

    def test_bcd_to_int_safe(self):
        self.assertEqual(bcd_to_int_safe(b"\x00\x45\x67"), 4567)
        self.assertIsNone(bcd_to_int_safe(b""))
        self.assertIsNone(bcd_to_int_safe(b"\xff\x00"))
        self.assertIsNone(bcd_to_int_safe(b"\x1a\x00"))
        self.assertIsNone(bcd_to_int_safe(b"\xa1\x00"))

    def test_int_to_bcd(self):
        self.assertEqual(int_to_bcd(1234, 4), b"\x00\x00\x12\x34")
        self.assertEqual(int_to_bcd(0, 2), b"\x00\x00")
        with self.assertRaises(ValueError):
            int_to_bcd(-1, 2)
        with self.assertRaises(ValueError):
            int_to_bcd(10000, 2)


class TestCasioStrings(unittest.TestCase):
    def test_double_width_and_padding(self):
        encoded = encode_casio_str("HI_1", 8)
        self.assertEqual(encoded, b"HI\xff1    ")
        self.assertEqual(decode_casio_str(encoded), "HI_1")

    def test_decode_null_bytes_as_spaces(self):
        self.assertEqual(decode_casio_str(b"TEST\x00\x00\x00"), "TEST")

    def test_encode_truncates_to_length(self):
        self.assertEqual(encode_casio_str("ABCDEF", 4), b"ABCD")


class TestFileAllRoundTrip(unittest.TestCase):
    def test_field_offsets(self):
        self.assertEqual(field_offsets([(13, 16), (15, 4), (71, 1)]), {13: (0, 16), 15: (16, 4), 71: (20, 1)})

    def test_parse_export_pack_round_trip(self):
        raw = _build_synthetic_file_all()
        section_h, files = parse_file_all(raw)
        self.assertEqual(len(section_h), 32)
        self.assertEqual([f["fno"] for f in files], [32, 5, 4])

        cfg = export_config_bytes(raw)
        self.assertEqual(cfg["messages"], [{"record": 1, "text": "WELCOME _SALE"}])
        self.assertEqual(cfg["departments"], [{"record": 1, "name": "BAKERY", "price": 450, "tax": 1}])
        self.assertEqual(cfg["plus"], [{"record": 1, "name": "CROISSANT", "price": 299, "dept_link": 1}])

        new_cfg = {
            "messages": [{"record": 1, "text": "THANK YOU_!"}],
            "departments": [{"record": 1, "name": "COFFEE", "price": 325, "tax": 2}],
            "plus": [{"record": 1, "name": "ESPRESSO", "price": 250, "dept_link": 1}],
        }
        packed = pack_config_bytes(raw, new_cfg, update_timestamp=False)
        self.assertEqual(export_config_bytes(packed), new_cfg)


class TestSales0014(unittest.TestCase):
    def test_valid_sales_payload(self):
        payload = bytearray(112)
        # gross: qty=12, amt=3450
        payload[12:17] = int_to_bcd(12, 5)
        payload[17:22] = int_to_bcd(3450, 5)
        # net: qty=10, amt=3000
        payload[22 + 12 : 22 + 17] = int_to_bcd(10, 5)
        payload[22 + 17 : 22 + 22] = int_to_bcd(3000, 5)
        # cash_in_drawer: 2000
        payload[44 + 12 : 44 + 17] = int_to_bcd(2000, 5)
        # checks_in_drawer: 500
        payload[78 + 12 : 78 + 17] = int_to_bcd(500, 5)
        # credit_in_drawer: 500
        payload[95 + 12 : 95 + 17] = int_to_bcd(500, 5)

        parsed = parse_sales_0014(bytes(payload))
        self.assertEqual(
            parsed,
            {
                "gross": {"qty": 12, "amt": 3450},
                "net": {"qty": 10, "amt": 3000},
                "cash_in_drawer": 2000,
                "checks_in_drawer": 500,
                "credit_in_drawer": 500,
            },
        )

    def test_empty_ff_slots(self):
        payload = bytes([0xFF] * 112)
        self.assertEqual(
            parse_sales_0014(payload),
            {
                "gross": None,
                "net": None,
                "cash_in_drawer": None,
                "checks_in_drawer": None,
                "credit_in_drawer": None,
            },
        )

    def test_short_payload(self):
        self.assertEqual(
            parse_sales_0014(b"\x00" * 10),
            {
                "gross": None,
                "net": None,
                "cash_in_drawer": None,
                "checks_in_drawer": None,
                "credit_in_drawer": None,
            },
        )


if __name__ == "__main__":
    unittest.main()
