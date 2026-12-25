"""Frame layer shared by every Casio WQV watch (adapted from wqvpad, MIT).

    BOF(C0) address control data... check(2 bytes) EOF(C1)

C0, C1 and 7D inside a frame are sent as 7D, byte XOR 20h.
WQV-1/2 use a plain 16-bit sum; WQV-3/10 use the standard IrDA CRC.
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass
from typing import Callable, Optional

BOF, EOF, ESC, XOR = 0xC0, 0xC1, 0x7D, 0x20


class Check(enum.Enum):
    SUM16 = "sum16"
    CRC16 = "crc16"


class FrameError(enum.Enum):
    OK = 0
    TIMEOUT = 1
    MALFORMED = 2
    CHECK_FAIL = 3


def crc16_x25(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def encode(addr: int, ctrl: int, data: bytes = b"", check: Check = Check.SUM16, repeat_bof: int = 1) -> bytes:
    body = bytes((addr & 0xFF, ctrl & 0xFF)) + bytes(data)
    if check is Check.SUM16:
        body += (sum(body) & 0xFFFF).to_bytes(2, "big")
    else:
        body += crc16_x25(body).to_bytes(2, "little")
    out = bytearray([BOF] * max(1, repeat_bof))
    for b in body:
        out += bytes((ESC, b ^ XOR)) if b in (BOF, EOF, ESC) else bytes((b,))
    out.append(EOF)
    return bytes(out)


@dataclass
class Frame:
    error: FrameError = FrameError.OK
    addr: int = 0
    ctrl: int = 0
    data: bytes = b""

    @property
    def ok(self) -> bool:
        return self.error is FrameError.OK

    def __str__(self) -> str:
        if not self.ok:
            return f"<{self.error.name}>"
        return f"{self.addr:02x} {self.ctrl:02x} [{len(self.data)} bytes]"


def decode(raw: bytes, check: Check) -> Frame:
    """Decode one frame ending in EOF. Leading noise and repeated BOFs are skipped."""
    start = raw.rfind(bytes((BOF,)))  # an unescaped BOF can never occur inside a body
    if start < 0 or not raw.endswith(bytes((EOF,))):
        return Frame(FrameError.MALFORMED)
    body, esc = bytearray(), False
    for b in raw[start + 1:-1]:
        if esc:
            body.append(b ^ XOR)
            esc = False
        elif b == ESC:
            esc = True
        else:
            body.append(b)
    if esc or len(body) < 4:
        return Frame(FrameError.MALFORMED)
    payload, chk = bytes(body[:-2]), bytes(body[-2:])
    good = (sum(payload) & 0xFFFF).to_bytes(2, "big") if check is Check.SUM16 \
        else crc16_x25(payload).to_bytes(2, "little")
    if chk != good:
        return Frame(FrameError.CHECK_FAIL)
    return Frame(FrameError.OK, payload[0], payload[1], payload[2:])


def _describe(data: bytes) -> str:
    """Log form: enough to debug the protocol without storing whole photos."""
    return data.hex(" ") if len(data) <= 72 else f"{data[:24].hex(' ')} ... ({len(data)} bytes)"


class Cancelled(Exception):
    pass


@dataclass
class Link:
    """Sends and receives frames over a transport, with logging and pacing."""
    transport: "object"
    check: Check
    gap: float = 0.01               # pause before each reply; the watch misses instant ones
    default_timeout: float = 1.0
    log: Optional[Callable[[str], None]] = None
    cancelled: Callable[[], bool] = lambda: False
    _last_rx: float = 0.0

    def send(self, addr: int, ctrl: int, data: bytes = b"", repeat_bof: int = 1) -> None:
        if self.cancelled():
            raise Cancelled()
        wait = self.gap - (time.monotonic() - self._last_rx)
        if wait > 0:
            time.sleep(wait)
        if self.log:
            self.log(f"PC    > {addr:02x} {ctrl:02x} {_describe(bytes(data))}")
        self.transport.write(encode(addr, ctrl, data, self.check, repeat_bof))

    def recv(self, timeout: Optional[float] = None) -> Frame:
        if self.cancelled():
            raise Cancelled()
        raw = self.transport.read_until_eof(self.default_timeout if timeout is None else timeout)
        self._last_rx = time.monotonic()
        if raw.endswith(bytes((EOF,))):
            f = decode(raw, self.check)
        else:
            f = Frame(FrameError.TIMEOUT if not raw else FrameError.MALFORMED)
        if self.log and (f.ok or raw):
            self.log(f"WATCH < {f.addr:02x} {f.ctrl:02x} {_describe(f.data)}" if f.ok
                     else f"WATCH < <{f.error.name}> {_describe(raw)}")
        return f
