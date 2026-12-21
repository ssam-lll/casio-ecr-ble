"""Casio Connected ECR wire protocol framing, LRC, and RX packet assembler."""

import asyncio
from typing import Optional, Tuple

from .exceptions import BusyError, CorruptPacketError, LRCError, ProtocolError

SERVICE_UUID = "0179bbd0-5351-48b5-bf6d-2167639bc867"
CHAR_UUID = "0179bbd1-5351-48b5-bf6d-2167639bc867"


def calc_lrc(data: bytes) -> int:
    """Compute XOR LRC checksum over ``data``."""
    lrc = 0
    for b in data:
        lrc ^= b
    return lrc


def make_base_packet(pkt_type: int) -> bytes:
    """Build a 6-byte control packet (STX, CTS, EOT, ETX, ACK)."""
    body = bytes([0x04, 0x00, pkt_type & 0xFF, 0x00, 0x81])
    return body + bytes([calc_lrc(body)])


def make_job_packet(job_code: str, data: Optional[bytes] = None, comp: int = ord("n")) -> bytes:
    """Build a ``J<job_code>:`` command packet."""
    payload = data or b""
    body = bytes([0x01, 0x00, 0x81, comp & 0xFF, 0x3A, ord("J")]) + job_code.encode("ascii") + b":" + payload
    body_len = len(body) + 1  # +1 for LRC
    frame = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF]) + body
    return frame + bytes([calc_lrc(frame)])


def make_job_packet2(comp: int, transfer: int, payload: bytes) -> bytes:
    """Build a ``FileAll`` transfer command packet (P = read, S = write)."""
    body_len = 6 + len(payload) + 1
    body = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF, 0x01, 0x00, 0x81, comp & 0xFF, 0x3A, transfer & 0xFF]) + payload
    return body + bytes([calc_lrc(body)])


def make_job_packet3(seq: int, text: int, chunk: bytes) -> bytes:
    """Build a ``0x02`` DATA chunk packet."""
    body_len = len(chunk) + 4
    body = bytes([body_len & 0xFF, (body_len >> 8) & 0xFF, 0x02, seq & 0xFF, text & 0xFF]) + chunk
    return body + bytes([calc_lrc(body)])


def decode_packet(pkt: bytes) -> Tuple[int, int, int, bytes]:
    """Validate and decode a complete Casio BLE frame into ``(ptype, seq, text, payload)``."""
    if len(pkt) < 6:
        raise CorruptPacketError(f"Packet too short ({len(pkt)} bytes)")
    pkt_len = pkt[0] | (pkt[1] << 8)
    if pkt_len < 4 or pkt_len > 4096 or len(pkt) != pkt_len + 2:
        raise CorruptPacketError(f"Invalid packet length header {pkt_len} for {len(pkt)}-byte frame")
    if calc_lrc(pkt[:-1]) != pkt[-1]:
        raise LRCError(f"LRC mismatch in packet: {pkt.hex(' ')}")
    ptype, seq, text, payload = pkt[2], pkt[3], pkt[4], pkt[5:-1]
    if ptype == 0xF2:
        raise BusyError("ECR returned BUSY (0xF2) — ensure mode key is in REG and no sale is in progress")
    if ptype == 0xF6:
        raise ProtocolError(f"ECR returned COMMUNICATION_END/ERR (0xF6): {payload.hex(' ')}")
    return ptype, seq, text, payload


class CasioRxAssembler:
    """Reassembles fragmented BLE GATT notifications into validated Casio protocol frames."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, _sender: int, data: bytearray) -> None:
        """Append incoming notification bytes and enqueue complete, LRC-verified frames."""
        self.buf.extend(data)
        while len(self.buf) >= 2:
            pkt_len = self.buf[0] | (self.buf[1] << 8)
            if pkt_len < 4 or pkt_len > 4096:
                self.buf.clear()
                raise CorruptPacketError(f"Invalid packet length header: {pkt_len}")
            total_len = pkt_len + 2
            if len(self.buf) < total_len:
                break
            pkt = bytes(self.buf[:total_len])
            del self.buf[:total_len]
            if calc_lrc(pkt[:-1]) != pkt[-1]:
                raise LRCError(f"LRC mismatch in RX packet: {pkt.hex(' ')}")
            self.queue.put_nowait(pkt)
