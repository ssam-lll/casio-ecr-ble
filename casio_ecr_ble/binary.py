"""Binary serialization, RLE compression, BCD math, and FileAll/0014 parsers."""

import struct
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .exceptions import CorruptPacketError


def rle_decompress_record(data: bytes, pos: int, expected_len: int) -> Tuple[bytes, int]:
    """Decompress a single Casio RLE-encoded record starting at ``pos``."""
    out = bytearray()
    n = len(data)
    while len(out) < expected_len:
        if pos >= n:
            raise CorruptPacketError(
                f"Truncated RLE record at offset {pos} (decoded {len(out)} of {expected_len} bytes)"
            )
        b = data[pos]
        pos += 1
        if b == 0xFE:
            if pos >= n:
                raise CorruptPacketError(f"Truncated RLE 0xFE run count at offset {pos}")
            cnt = data[pos]
            pos += 1
            out.append(0xFE) if cnt == 0 else out.extend(b"\x00" * cnt)
        elif b == 0xFD:
            if pos >= n:
                raise CorruptPacketError(f"Truncated RLE 0xFD run count at offset {pos}")
            cnt = data[pos]
            pos += 1
            out.append(0xFD) if cnt == 0 else out.extend(b" " * cnt)
        else:
            out.append(b)
    if len(out) != expected_len:
        raise ValueError(f"Decompressed length {len(out)} != expected {expected_len}")
    return bytes(out), pos


def rle_compress_record(rec: bytes) -> bytes:
    """Compress a fixed-length record using Casio's 0xFE (0x00) / 0xFD (0x20) RLE."""
    out = bytearray()
    n = len(rec)
    i = 0
    while i < n:
        b = rec[i]
        if b == 0xFE:
            out.extend((0xFE, 0x00))
            i += 1
        elif b == 0xFD:
            out.extend((0xFD, 0x00))
            i += 1
        elif b == 0x00:
            cnt = 1
            while i + cnt < n and cnt < 255 and rec[i + cnt] == 0x00:
                cnt += 1
            out.extend((0xFE, cnt)) if cnt > 1 else out.append(0x00)
            i += cnt
        elif b == 0x20:
            cnt = 1
            while i + cnt < n and cnt < 255 and rec[i + cnt] == 0x20:
                cnt += 1
            out.extend((0xFD, cnt)) if cnt > 1 else out.append(0x20)
            i += cnt
        else:
            out.append(b)
            i += 1
    return bytes(out)


def bcd_to_int(b: bytes) -> int:
    """Convert packed BCD bytes to an integer."""
    return int("".join(f"{x:02x}" for x in b))


def bcd_to_int_safe(b: bytes) -> Optional[int]:
    """Convert packed BCD bytes to an integer, returning ``None`` on empty or invalid nibbles."""
    if not b:
        return None
    val = 0
    for byte in b:
        hi = (byte >> 4) & 0x0F
        lo = byte & 0x0F
        if hi > 9 or lo > 9:
            return None
        val = val * 100 + hi * 10 + lo
    return val


def int_to_bcd(val: int, num_bytes: int) -> bytes:
    """Encode a non-negative integer into ``num_bytes`` packed BCD bytes."""
    if val < 0:
        raise ValueError(f"Negative BCD value not supported: {val}")
    s = f"{val:0{num_bytes * 2}d}"
    if len(s) > num_bytes * 2:
        raise ValueError(f"Value {val} exceeds {num_bytes * 2} BCD digits")
    return bytes.fromhex(s)


def decode_casio_str(b: bytes) -> str:
    """Decode a Casio CP858 string field (0xFF -> '_', 0x00 -> ' ', right-stripped)."""
    cleaned = bytes(0x5F if x == 0xFF else (0x20 if x == 0x00 else x) for x in b)
    try:
        return cleaned.decode("cp858").rstrip(" ")
    except Exception:
        return cleaned.decode("latin1").rstrip(" ")


def encode_casio_str(s: str, length: int) -> bytes:
    """Encode a string into a fixed-length Casio CP858 field ('_' -> 0xFF)."""
    raw = bytearray(s.encode("cp858"))
    for idx, ch in enumerate(raw):
        if ch == 0x5F:  # '_' -> 0xFF (Casio double-width prefix)
            raw[idx] = 0xFF
    if len(raw) > length:
        raw = raw[:length]
    elif len(raw) < length:
        raw.extend(b" " * (length - len(raw)))
    return bytes(raw)


def parse_file_all(data: bytes):
    """Parse a Casio ``0092:`` ``FileAll`` binary image into ``(section_h, files)``."""
    if len(data) < 32 or data[0] != 0x68:
        raise ValueError("Invalid SectionH header")
    section_h = bytearray(data[:32])
    pos = 32
    files = []
    while pos < len(data):
        if data[pos] != 0x69:
            raise ValueError(f"Expected SectionI (0x69) at {pos}, got {data[pos]:#x}")
        sec_i_len = struct.unpack_from(">H", data, pos + 1)[0]
        fno = struct.unpack_from(">H", data, pos + 3)[0]
        m_pgm = data[pos + 7]
        sec_i_raw = data[pos : pos + sec_i_len + 3]
        fields = []
        fpos = pos + 10
        for _ in range(m_pgm):
            fid = struct.unpack_from(">H", data, fpos)[0]
            flen = data[fpos + 2]
            fields.append((fid, flen))
            fpos += 3
        pos += sec_i_len + 3

        blocks = []
        while pos < len(data) and data[pos] == 0x66:
            sec_f_hdr = bytearray(data[pos : pos + 18])
            rec_len = struct.unpack_from(">I", data, pos + 6)[0]
            start_rec = struct.unpack_from(">I", data, pos + 10)[0]
            end_rec = struct.unpack_from(">I", data, pos + 14)[0]
            pos += 18
            recs: Dict[int, bytearray] = {}
            for rno in range(start_rec, end_rec + 1):
                rec_bytes, pos = rle_decompress_record(data, pos, rec_len)
                recs[rno] = bytearray(rec_bytes)
            blocks.append({
                "header": sec_f_hdr,
                "start_rec": start_rec,
                "end_rec": end_rec,
                "records": recs,
            })
        files.append({"fno": fno, "section_i_raw": sec_i_raw, "fields": fields, "blocks": blocks})
    if pos != len(data):
        raise ValueError(f"Trailing bytes: parsed {pos} of {len(data)}")
    return section_h, files


def field_offsets(fields: List[Tuple[int, int]]) -> Dict[int, Tuple[int, int]]:
    """Compute ``{field_id: (byte_offset, field_len)}`` from a FileAll field descriptor list."""
    out = {}
    off = 0
    for fid, flen in fields:
        out[fid] = (off, flen)
        off += flen
    return out


def export_config_bytes(raw: bytes) -> dict:
    """Extract receipt messages, departments, and PLUs from raw ``FileAll`` bytes."""
    _, files = parse_file_all(raw)
    cfg = {"messages": [], "departments": [], "plus": []}
    for f in files:
        fno = f["fno"]
        foff = field_offsets(f["fields"])
        if fno == 32:
            off, flen = foff[13]
            for blk in f["blocks"]:
                for rno, rec in sorted(blk["records"].items()):
                    cfg["messages"].append({"record": rno, "text": decode_casio_str(bytes(rec[off : off + flen]))})
        elif fno == 5:
            c_off, c_len = foff[13]
            p_off, p_len = foff[15]
            t_off, t_len = foff[71]
            for blk in f["blocks"]:
                for rno, rec in sorted(blk["records"].items()):
                    cfg["departments"].append({
                        "record": rno,
                        "name": decode_casio_str(bytes(rec[c_off : c_off + c_len])),
                        "price": bcd_to_int(bytes(rec[p_off : p_off + p_len])),
                        "tax": bcd_to_int(bytes(rec[t_off : t_off + t_len])),
                    })
        elif fno == 4:
            c_off, c_len = foff[13]
            p_off, p_len = foff[15]
            l_off, l_len = foff[16]
            for blk in f["blocks"]:
                for rno, rec in sorted(blk["records"].items()):
                    cfg["plus"].append({
                        "record": rno,
                        "name": decode_casio_str(bytes(rec[c_off : c_off + c_len])),
                        "price": bcd_to_int(bytes(rec[p_off : p_off + p_len])),
                        "dept_link": bcd_to_int(bytes(rec[l_off : l_off + l_len])),
                    })
    return cfg


def pack_config_bytes(template_raw: bytes, cfg: dict, update_timestamp: bool = True) -> bytes:
    """Pack ``cfg`` onto a ``FileAll`` binary template and return re-compressed bytes."""
    section_h, files = parse_file_all(template_raw)
    if update_timestamp:
        section_h[5:10] = bytes.fromhex(datetime.now().strftime("%y%m%d%H%M"))

    msg_map = {m["record"]: m for m in cfg.get("messages", [])}
    dept_map = {d["record"]: d for d in cfg.get("departments", [])}
    plu_map = {p["record"]: p for p in cfg.get("plus", [])}

    out = bytearray(section_h)
    for f in files:
        fno = f["fno"]
        foff = field_offsets(f["fields"])
        out.extend(f["section_i_raw"])
        for blk in f["blocks"]:
            out.extend(blk["header"])
            for rno in range(blk["start_rec"], blk["end_rec"] + 1):
                rec = blk["records"][rno]
                if fno == 32 and rno in msg_map:
                    off, flen = foff[13]
                    rec[off : off + flen] = encode_casio_str(msg_map[rno]["text"], flen)
                elif fno == 5 and rno in dept_map:
                    d = dept_map[rno]
                    c_off, c_len = foff[13]
                    p_off, p_len = foff[15]
                    t_off, t_len = foff[71]
                    rec[c_off : c_off + c_len] = encode_casio_str(d["name"], c_len)
                    rec[p_off : p_off + p_len] = int_to_bcd(int(d["price"]), p_len)
                    rec[t_off : t_off + t_len] = int_to_bcd(int(d["tax"]), t_len)
                elif fno == 4 and rno in plu_map:
                    p = plu_map[rno]
                    c_off, c_len = foff[13]
                    p_off, p_len = foff[15]
                    l_off, l_len = foff[16]
                    rec[c_off : c_off + c_len] = encode_casio_str(p["name"], c_len)
                    rec[p_off : p_off + p_len] = int_to_bcd(int(p["price"]), p_len)
                    rec[l_off : l_off + l_len] = int_to_bcd(int(p["dept_link"]), l_len)
                out.extend(rle_compress_record(bytes(rec)))
    return bytes(out)


def _parse_qty_amt_slot(payload: bytes, start: int, end: int) -> Optional[dict]:
    if len(payload) < end:
        return None
    slot = payload[start:end]
    if slot[0] == 0xFF:
        return None
    qty = bcd_to_int_safe(slot[12:17])
    amt = bcd_to_int_safe(slot[17:22])
    if qty is None and amt is None:
        return None
    return {"qty": qty or 0, "amt": amt or 0}


def _parse_amt_slot(payload: bytes, start: int, end: int) -> Optional[int]:
    if len(payload) < end:
        return None
    slot = payload[start:end]
    if slot[0] == 0xFF:
        return None
    return bcd_to_int_safe(slot[12:17])


def parse_sales_0014(payload: bytes) -> dict:
    """Decode a ``job 0014`` live-sales response payload into structured totals."""
    return {
        "gross": _parse_qty_amt_slot(payload, 0, 22),
        "net": _parse_qty_amt_slot(payload, 22, 44),
        "cash_in_drawer": _parse_amt_slot(payload, 44, 61),
        "checks_in_drawer": _parse_amt_slot(payload, 78, 95),
        "credit_in_drawer": _parse_amt_slot(payload, 95, 112),
    }
