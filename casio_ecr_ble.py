#!/usr/bin/env python3
"""Casio Connected ECR BLE CLI tool (SR-S720 / PCR-T276 / SR-S820 family).

Commands:
  scan                   Discover nearby Casio Connected ECRs over BLE
  backup                 Read 0092: from ECR -> save .bin backup + export config.json
  apply <config.json>    Pack config.json onto a .bin template, write 0092:, and verify
  export <backup.bin>    Extract config.json from an offline .bin backup
  set-time               Set ECR date/time via job 0001
  sales                  Query live sales totals via job 0014
"""

import argparse
import asyncio
import json
import struct
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from bleak import BleakClient, BleakScanner

SERVICE_UUID = "0179bbd0-5351-48b5-bf6d-2167639bc867"
CHAR_UUID = "0179bbd1-5351-48b5-bf6d-2167639bc867"
HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Binary / RLE / BCD / String Serialization (Casio FileAll format)
# ---------------------------------------------------------------------------

def rle_decompress_record(data: bytes, pos: int, expected_len: int) -> Tuple[bytes, int]:
    out = bytearray()
    while len(out) < expected_len:
        b = data[pos]
        pos += 1
        if b == 0xFE:
            cnt = data[pos]
            pos += 1
            out.append(0xFE) if cnt == 0 else out.extend(b"\x00" * cnt)
        elif b == 0xFD:
            cnt = data[pos]
            pos += 1
            out.append(0xFD) if cnt == 0 else out.extend(b" " * cnt)
        else:
            out.append(b)
    if len(out) != expected_len:
        raise ValueError(f"Decompressed length {len(out)} != expected {expected_len}")
    return bytes(out), pos


def rle_compress_record(rec: bytes) -> bytes:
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
    return int("".join(f"{x:02x}" for x in b))


def bcd_to_int_safe(b: bytes) -> Optional[int]:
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
    if val < 0:
        raise ValueError(f"Negative BCD value not supported: {val}")
    s = f"{val:0{num_bytes * 2}d}"
    if len(s) > num_bytes * 2:
        raise ValueError(f"Value {val} exceeds {num_bytes * 2} BCD digits")
    return bytes.fromhex(s)


def decode_casio_str(b: bytes) -> str:
    cleaned = bytes(0x5F if x == 0xFF else (0x20 if x == 0x00 else x) for x in b)
    try:
        return cleaned.decode("cp858").rstrip(" ")
    except Exception:
        return cleaned.decode("latin1").rstrip(" ")


def encode_casio_str(s: str, length: int) -> bytes:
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
    out = {}
    off = 0
    for fid, flen in fields:
        out[fid] = (off, flen)
        off += flen
    return out


def export_config_bytes(raw: bytes) -> dict:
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


# ---------------------------------------------------------------------------
# Sales 0014 Parser
# ---------------------------------------------------------------------------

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
    return {
        "gross": _parse_qty_amt_slot(payload, 0, 22),
        "net": _parse_qty_amt_slot(payload, 22, 44),
        "cash_in_drawer": _parse_amt_slot(payload, 44, 61),
        "checks_in_drawer": _parse_amt_slot(payload, 78, 95),
        "credit_in_drawer": _parse_amt_slot(payload, 95, 112),
    }


# ---------------------------------------------------------------------------
# BLE Discovery & Wire Protocol
# ---------------------------------------------------------------------------

async def discover_casio_ecrs(timeout: float = 6.0) -> List[Tuple[str, str, Optional[int]]]:
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    found: List[Tuple[str, str, Optional[int]]] = []
    for dev, adv in devices.values():
        name = dev.name or adv.local_name or ""
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        if SERVICE_UUID in uuids or name.upper().startswith(("EY", "CASIO")):
            found.append((dev.address, name or "Casio ECR", adv.rssi))
    return found


async def resolve_addr(addr: Optional[str], timeout: float = 6.0) -> str:
    if addr:
        return addr
    print(f"No --addr specified; scanning for Casio ECRs (service {SERVICE_UUID})...")
    found = await discover_casio_ecrs(timeout=timeout)
    if not found:
        raise RuntimeError(
            "No Casio ECR found nearby. Ensure Bluetooth is enabled on both devices "
            "and the register is powered on, or pass --addr explicitly."
        )
    chosen_addr, chosen_name, rssi = found[0]
    rssi_str = f" (RSSI {rssi} dBm)" if rssi is not None else ""
    print(f"Auto-selected {chosen_name} [{chosen_addr}]{rssi_str}")
    return chosen_addr


def calc_lrc(data: bytes) -> int:
    lrc = 0
    for b in data:
        lrc ^= b
    return lrc


def make_base_packet(pkt_type: int) -> bytes:
    body = bytes([0x04, 0x00, pkt_type & 0xFF, 0x00, 0x81])
    return body + bytes([calc_lrc(body)])


def make_job_packet(job_code: str, data: Optional[bytes] = None, comp: int = ord("n")) -> bytes:
    payload = data or b""
    body = bytes([0x01, 0x00, 0x81, comp & 0xFF, 0x3A, ord("J")]) + job_code.encode("ascii") + b":" + payload
    body_len = len(body) + 1  # +1 for LRC
    frame = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF]) + body
    return frame + bytes([calc_lrc(frame)])


def make_job_packet2(comp: int, transfer: int, payload: bytes) -> bytes:
    body_len = 6 + len(payload) + 1
    body = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF, 0x01, 0x00, 0x81, comp & 0xFF, 0x3A, transfer & 0xFF]) + payload
    return body + bytes([calc_lrc(body)])


def make_job_packet3(seq: int, text: int, chunk: bytes) -> bytes:
    body_len = len(chunk) + 4
    body = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF, 0x02, seq & 0xFF, text & 0xFF]) + chunk
    return body + bytes([calc_lrc(body)])


class CasioRxAssembler:
    def __init__(self) -> None:
        self.buf = bytearray()
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, _sender: int, data: bytearray) -> None:
        self.buf.extend(data)
        while len(self.buf) >= 2:
            pkt_len = self.buf[0] | (self.buf[1] << 8)
            total_len = pkt_len + 2
            if len(self.buf) < total_len:
                break
            pkt = bytes(self.buf[:total_len])
            del self.buf[:total_len]
            if calc_lrc(pkt[:-1]) != pkt[-1]:
                print(f"WARN: LRC mismatch in RX packet: {pkt.hex(' ')}")
            self.queue.put_nowait(pkt)


async def send_chunked(client: BleakClient, pkt: bytes) -> None:
    for i in range(0, len(pkt), 57):
        await client.write_gatt_char(CHAR_UUID, pkt[i : i + 57], response=False)
        await asyncio.sleep(0.05)


async def recv_packet(rx: CasioRxAssembler, timeout: float = 15.0) -> Tuple[int, int, int, bytes]:
    pkt = await asyncio.wait_for(rx.queue.get(), timeout=timeout)
    ptype, seq, text, payload = pkt[2], pkt[3], pkt[4], pkt[5:-1]
    if ptype == 0xF2:
        raise RuntimeError("ECR returned BUSY (0xF2) — ensure mode key is in REG and no sale is in progress")
    if ptype == 0xF6:
        raise RuntimeError(f"ECR returned COMMUNICATION_END/ERR (0xF6): {payload.hex(' ')}")
    return ptype, seq, text, payload


async def ble_read_0092(addr: str) -> bytes:
    rx = CasioRxAssembler()
    buf = bytearray()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise RuntimeError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet2(ord("c"), ord("P"), b"0092:"))
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after JOB2(P)")

        await send_chunked(client, make_base_packet(0x08))  # EOT
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after EOT")

        while True:
            await send_chunked(client, make_base_packet(0x07))  # CTS
            ptype, _, text, data = await recv_packet(rx)
            if ptype != 0x02:
                raise RuntimeError(f"Expected DATA (0x02), got 0x{ptype:02X}")
            buf.extend(data)
            if text in (0x80, 0x81):
                break

        await send_chunked(client, make_base_packet(0xF0))  # ACK
        await recv_packet(rx)  # EOT
        await send_chunked(client, make_base_packet(0xF0))  # ACK
        await recv_packet(rx)  # CTS / ETX
        await send_chunked(client, make_base_packet(0x03))  # ETX
        await recv_packet(rx)  # ACK
        await client.stop_notify(CHAR_UUID)
    return bytes(buf)


async def ble_write_0092(addr: str, data: bytes) -> None:
    chunks = [data[i : i + 74] for i in range(0, len(data), 74)]
    num_chunks = len(chunks)
    rx = CasioRxAssembler()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise RuntimeError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet2(ord("c"), ord("S"), b"0092:"))
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after JOB2(S)")

        await send_chunked(client, make_base_packet(0x08))  # EOT(cmd)
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after EOT(cmd)")
        if (await recv_packet(rx))[0] != 0x07:
            raise RuntimeError("Expected CTS after EOT(cmd)")

        for idx, chunk in enumerate(chunks):
            text = 0x81 if num_chunks == 1 else (0x01 if idx == 0 else (0x80 if idx == num_chunks - 1 else 0x00))
            await send_chunked(client, make_job_packet3(idx % 256, text, chunk))
            if (await recv_packet(rx))[0] != 0xF0:
                raise RuntimeError(f"Expected ACK for chunk {idx}")
            if (idx + 1) % 25 == 0:
                print(f"  Sent {idx + 1}/{num_chunks} chunks...")

        await send_chunked(client, make_base_packet(0x08))  # EOT(data)
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after EOT(data)")
        if (await recv_packet(rx, timeout=30.0))[0] != 0x07:
            raise RuntimeError("Expected CTS after EOT(data)")

        await send_chunked(client, make_base_packet(0x03))  # ETX
        await recv_packet(rx)  # ACK
        await client.stop_notify(CHAR_UUID)


async def ble_run_job(addr: str, job_code: str, payload: Optional[bytes] = None) -> bytes:
    rx = CasioRxAssembler()
    rx_data = bytearray()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise RuntimeError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet(job_code, payload))
        ptype, _, text, data = await recv_packet(rx)
        if ptype == 0xF5:
            await client.stop_notify(CHAR_UUID)
            return data
        if ptype != 0xF0:
            raise RuntimeError(f"Expected ACK/0xF5 after job {job_code}, got 0x{ptype:02X}")

        await send_chunked(client, make_base_packet(0x08))  # EOT
        if (await recv_packet(rx))[0] != 0xF0:
            raise RuntimeError("Expected ACK after EOT")

        while True:
            ptype, _, text, data = await recv_packet(rx)
            if ptype == 0x07:  # CTS -> ready to close
                break
            if ptype == 0x02:  # DATA response
                rx_data.extend(data)
                await send_chunked(client, make_base_packet(0xF0))  # ACK
                if text in (0x80, 0x81):
                    continue
            elif ptype == 0x08:  # EOT
                await send_chunked(client, make_base_packet(0xF0))
                break

        await send_chunked(client, make_base_packet(0x03))  # ETX
        await recv_packet(rx)  # ACK
        await client.stop_notify(CHAR_UUID)
    return bytes(rx_data)


# ---------------------------------------------------------------------------
# CLI Commands
# ---------------------------------------------------------------------------

def cmd_scan(args) -> None:
    print(f"Scanning {args.timeout:.1f}s for Casio ECRs (service {SERVICE_UUID})...")
    found = asyncio.run(discover_casio_ecrs(timeout=args.timeout))
    if not found:
        print("No matching Casio ECRs found.")
        return
    for addr, name, rssi in found:
        rssi_str = f"  RSSI={rssi} dBm" if rssi is not None else ""
        print(f"  {addr}  {name}{rssi_str}")


def cmd_backup(args) -> None:
    addr = asyncio.run(resolve_addr(args.addr))
    print(f"Reading 0092: from {addr}...")
    raw = asyncio.run(ble_read_0092(addr))
    args.out.write_bytes(raw)
    cfg = export_config_bytes(raw)
    args.json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {len(raw)} bytes -> {args.out}")
    print(f"Exported {len(cfg['messages'])} messages, {len(cfg['departments'])} depts, {len(cfg['plus'])} PLUs -> {args.json}")


def cmd_export(args) -> None:
    raw = args.backup.read_bytes()
    cfg = export_config_bytes(raw)
    args.json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Exported {len(cfg['messages'])} messages, {len(cfg['departments'])} depts, {len(cfg['plus'])} PLUs -> {args.json}")


def cmd_apply(args) -> None:
    addr = asyncio.run(resolve_addr(args.addr))
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    template = args.template.read_bytes()
    payload = pack_config_bytes(template, cfg, update_timestamp=True)
    print(f"Writing {len(payload)} bytes to {addr} (0092:)...")
    asyncio.run(ble_write_0092(addr, payload))
    print("Write complete. Waiting 2s and verifying read-back...")
    asyncio.run(asyncio.sleep(2.0))
    verify_raw = asyncio.run(ble_read_0092(addr))
    verify_cfg = export_config_bytes(verify_raw)
    assert verify_cfg["messages"] == cfg["messages"], "Messages mismatch after read-back!"
    assert verify_cfg["departments"] == cfg["departments"], "Departments mismatch after read-back!"
    assert verify_cfg["plus"] == cfg["plus"], "PLUs mismatch after read-back!"
    print("Verification PASSED: ECR configuration matches config.json!")


def cmd_set_time(args) -> None:
    addr = asyncio.run(resolve_addr(args.addr))
    now = datetime.now()
    payload = f"{now:%y%m%d}:{now:%H%M%S}:".encode("ascii")
    print(f"Setting ECR date/time on {addr} to {now:%Y-%m-%d %H:%M:%S} (job 0001)...")
    asyncio.run(ble_run_job(addr, "0001", payload))
    print("Date/time updated.")


def cmd_sales(args) -> None:
    addr = asyncio.run(resolve_addr(args.addr))
    print(f"Querying live sales totals from {addr} (job 0014)...")
    raw = asyncio.run(ble_run_job(addr, "0014"))
    parsed = parse_sales_0014(raw)
    if parsed["gross"] is not None:
        print(f"  Gross Sales:      {parsed['gross']['amt']:,}  ({parsed['gross']['qty']} items)")
    if parsed["net"] is not None:
        print(f"  Net Sales:        {parsed['net']['amt']:,}  ({parsed['net']['qty']} items)")
    if parsed["cash_in_drawer"] is not None:
        print(f"  Cash in Drawer:   {parsed['cash_in_drawer']:,}")
    if parsed["checks_in_drawer"] is not None:
        print(f"  Checks in Drawer: {parsed['checks_in_drawer']:,}")
    if parsed["credit_in_drawer"] is not None:
        print(f"  Credit in Drawer: {parsed['credit_in_drawer']:,}")
    if args.raw:
        print(f"Raw ({len(raw)} bytes): {raw.hex(' ')}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Casio Connected ECR BLE CLI (SR-S720 / PCR-T276 / SR-S820)")
    ap.add_argument("--addr", default=None, help="BLE MAC/UUID address (auto-discovers first Casio ECR if omitted)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Discover nearby Casio Connected ECRs")
    p_scan.add_argument("--timeout", type=float, default=6.0, help="Scan duration in seconds (default: 6.0)")

    p_bak = sub.add_parser("backup", help="Read 0092: from ECR and export config.json")
    p_bak.add_argument("--out", type=Path, default=HERE / "backup_0092.bin")
    p_bak.add_argument("--json", type=Path, default=HERE / "config.json")

    p_exp = sub.add_parser("export", help="Export config.json from an offline .bin backup")
    p_exp.add_argument("backup", type=Path, help="Input .bin backup file")
    p_exp.add_argument("--json", type=Path, default=HERE / "config.json")

    p_app = sub.add_parser("apply", help="Apply config.json to ECR and verify read-back")
    p_app.add_argument("config", type=Path)
    p_app.add_argument("--template", type=Path, default=HERE / "backup_0092.bin")

    sub.add_parser("set-time", help="Set ECR clock to PC time (job 0001)")

    p_sales = sub.add_parser("sales", help="Read live sales totals (job 0014)")
    p_sales.add_argument("--raw", action="store_true", help="Also print raw hex response")

    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "backup":
        cmd_backup(args)
    elif args.cmd == "export":
        cmd_export(args)
    elif args.cmd == "apply":
        cmd_apply(args)
    elif args.cmd == "set-time":
        cmd_set_time(args)
    elif args.cmd == "sales":
        cmd_sales(args)


if __name__ == "__main__":
    main()
