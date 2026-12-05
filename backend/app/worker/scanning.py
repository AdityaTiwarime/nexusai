"""Malware scanning of uploads with ClamAV (clamd over TCP, the INSTREAM command).

The worker scans the bytes before any parser touches them. A file the scanner flags is
quarantined: never parsed, its stored bytes deleted, the document marked "quarantined"
and the event audited. If the scanner can't be reached the job is retried and finally
failed: the system fails closed rather than parsing an unscanned file.

Protocol: "zINSTREAM\\0", then chunks of <4-byte big-endian length><data>, then a zero
length; clamd answers "stream: OK", "stream: <signature> FOUND" or "... ERROR".
"""

import asyncio
import struct
from dataclasses import dataclass
from typing import Protocol

from app.core.config import Settings

CHUNK = 64 * 1024


class ScanError(Exception):
    """The scanner couldn't give an answer (unreachable, timeout, error reply)."""


@dataclass(frozen=True)
class ScanResult:
    clean: bool
    signature: str | None = None


class Scanner(Protocol):
    name: str

    async def scan(self, data: bytes) -> ScanResult: ...


class ClamAVScanner:
    name = "clamav"

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    async def scan(self, data: bytes) -> ScanResult:
        try:
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port)
                try:
                    writer.write(b"zINSTREAM\0")
                    for start in range(0, len(data), CHUNK):
                        piece = data[start : start + CHUNK]
                        writer.write(struct.pack(">I", len(piece)) + piece)
                        await writer.drain()
                    writer.write(struct.pack(">I", 0))
                    await writer.drain()
                    reply = (await reader.readuntil(b"\0")).rstrip(b"\0").decode(errors="replace")
                finally:
                    writer.close()
        except (TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
            raise ScanError(f"ClamAV unavailable: {type(exc).__name__}") from exc
        return parse_reply(reply)


def parse_reply(reply: str) -> ScanResult:
    body = reply.split(":", 1)[-1].strip()
    if body == "OK":
        return ScanResult(clean=True)
    if body.endswith(" FOUND"):
        return ScanResult(clean=False, signature=body[: -len(" FOUND")].strip()[:200])
    raise ScanError(f"ClamAV error: {body[:200]}")


def build_scanner(settings: Settings) -> Scanner | None:
    if settings.malware_scanner == "clamav":
        return ClamAVScanner(
            settings.clamav_host, settings.clamav_port, settings.clamav_timeout_seconds
        )
    return None
