"""Custom exceptions for casio_ecr_ble."""


class CasioECRError(Exception):
    """Base exception for all Casio ECR BLE errors."""


class ProtocolError(CasioECRError):
    """Wire-protocol framing, state, or device-returned error."""


class LRCError(ProtocolError):
    """Packet LRC checksum mismatch."""


class CorruptPacketError(ProtocolError):
    """Malformed packet length header or truncated RLE/binary payload."""


class BusyError(ProtocolError):
    """ECR returned BUSY (0xF2) — ensure mode key is in REG and no sale is in progress."""


class VerificationError(CasioECRError):
    """Post-write read-back verification failed."""


class DiscoveryError(CasioECRError):
    """No matching Casio ECR found during BLE discovery."""
