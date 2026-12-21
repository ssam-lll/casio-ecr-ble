"""BLE GATT transport operations using bleak."""

import asyncio
from typing import List, Optional, Tuple

from bleak import BleakClient, BleakScanner

from .exceptions import DiscoveryError, ProtocolError
from .protocol import (
    CHAR_UUID,
    SERVICE_UUID,
    CasioRxAssembler,
    decode_packet,
    make_base_packet,
    make_job_packet,
    make_job_packet2,
    make_job_packet3,
)


async def discover_casio_ecrs(timeout: float = 6.0) -> List[Tuple[str, str, Optional[int]]]:
    """Scan for nearby Casio Connected ECRs advertising the Casio GATT service or name prefix."""
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    found: List[Tuple[str, str, Optional[int]]] = []
    for dev, adv in devices.values():
        name = dev.name or adv.local_name or ""
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        if SERVICE_UUID in uuids or name.upper().startswith(("EY", "CASIO")):
            found.append((dev.address, name or "Casio ECR", adv.rssi))
    return found


async def resolve_addr(addr: Optional[str], timeout: float = 6.0) -> str:
    """Return ``addr`` if provided, or auto-discover and select the first matching Casio ECR."""
    if addr:
        return addr
    print(f"No --addr specified; scanning for Casio ECRs (service {SERVICE_UUID})...")
    found = await discover_casio_ecrs(timeout=timeout)
    if not found:
        raise DiscoveryError(
            "No Casio ECR found nearby. Ensure Bluetooth is enabled on both devices "
            "and the register is powered on, or pass --addr explicitly."
        )
    chosen_addr, chosen_name, rssi = found[0]
    rssi_str = f" (RSSI {rssi} dBm)" if rssi is not None else ""
    print(f"Auto-selected {chosen_name} [{chosen_addr}]{rssi_str}")
    return chosen_addr


async def send_chunked(client: BleakClient, pkt: bytes) -> None:
    """Write ``pkt`` to ``CHAR_UUID`` in 57-byte write-without-response chunks."""
    for i in range(0, len(pkt), 57):
        await client.write_gatt_char(CHAR_UUID, pkt[i : i + 57], response=False)
        await asyncio.sleep(0.05)


async def recv_packet(rx: CasioRxAssembler, timeout: float = 15.0) -> Tuple[int, int, int, bytes]:
    """Wait for and decode the next assembled packet from ``rx``."""
    pkt = await asyncio.wait_for(rx.queue.get(), timeout=timeout)
    return decode_packet(pkt)


async def ble_read_0092(addr: str) -> bytes:
    """Read the full ``0092:`` ``FileAll`` image from the ECR at ``addr``."""
    rx = CasioRxAssembler()
    buf = bytearray()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise ProtocolError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet2(ord("c"), ord("P"), b"0092:"))
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after JOB2(P)")

        await send_chunked(client, make_base_packet(0x08))  # EOT
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after EOT")

        while True:
            await send_chunked(client, make_base_packet(0x07))  # CTS
            ptype, _, text, data = await recv_packet(rx)
            if ptype != 0x02:
                raise ProtocolError(f"Expected DATA (0x02), got 0x{ptype:02X}")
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
    """Write a packed ``0092:`` ``FileAll`` image to the ECR at ``addr``."""
    chunks = [data[i : i + 74] for i in range(0, len(data), 74)]
    num_chunks = len(chunks)
    rx = CasioRxAssembler()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise ProtocolError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet2(ord("c"), ord("S"), b"0092:"))
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after JOB2(S)")

        await send_chunked(client, make_base_packet(0x08))  # EOT(cmd)
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after EOT(cmd)")
        if (await recv_packet(rx))[0] != 0x07:
            raise ProtocolError("Expected CTS after EOT(cmd)")

        for idx, chunk in enumerate(chunks):
            text = 0x81 if num_chunks == 1 else (0x01 if idx == 0 else (0x80 if idx == num_chunks - 1 else 0x00))
            await send_chunked(client, make_job_packet3(idx % 256, text, chunk))
            if (await recv_packet(rx))[0] != 0xF0:
                raise ProtocolError(f"Expected ACK for chunk {idx}")
            if (idx + 1) % 25 == 0:
                print(f"  Sent {idx + 1}/{num_chunks} chunks...")

        await send_chunked(client, make_base_packet(0x08))  # EOT(data)
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after EOT(data)")
        if (await recv_packet(rx, timeout=30.0))[0] != 0x07:
            raise ProtocolError("Expected CTS after EOT(data)")

        await send_chunked(client, make_base_packet(0x03))  # ETX
        await recv_packet(rx)  # ACK
        await client.stop_notify(CHAR_UUID)


async def ble_run_job(addr: str, job_code: str, payload: Optional[bytes] = None) -> bytes:
    """Execute a Casio ECR job command (e.g. ``0001`` or ``0014``) and return response bytes."""
    rx = CasioRxAssembler()
    rx_data = bytearray()
    async with BleakClient(addr, timeout=20.0) as client:
        await client.start_notify(CHAR_UUID, rx.feed)
        await send_chunked(client, make_base_packet(0x06))  # STX
        ptype, _, _, _ = await recv_packet(rx)
        if ptype not in (0xF0, 0x07):
            raise ProtocolError(f"Unexpected STX response: 0x{ptype:02X}")

        await send_chunked(client, make_job_packet(job_code, payload))
        ptype, _, text, data = await recv_packet(rx)
        if ptype == 0xF5:
            await client.stop_notify(CHAR_UUID)
            return data
        if ptype != 0xF0:
            raise ProtocolError(f"Expected ACK/0xF5 after job {job_code}, got 0x{ptype:02X}")

        await send_chunked(client, make_base_packet(0x08))  # EOT
        if (await recv_packet(rx))[0] != 0xF0:
            raise ProtocolError("Expected ACK after EOT")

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
