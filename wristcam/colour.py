"""Casio WQV-3 / WQV-10 download protocol.

Adapted from wqvpad and partlyhuman's wqv-blink firmware (both MIT), the latter
worked out from recorded WQV Link sessions and proven on real watches.

  1. We find the watch and connect, then ask it to swap roles and hang up.
  2. The watch calls us back and becomes the one in charge.
  3. The watch pushes every photo to us as a JPEG.

The control byte is ordinary IrLAP: bits 1-3 number the sender's data frame,
bits 5-7 say which frame it expects next, bit 4 hands over the turn to speak.
Tracking those numbers lets us recover when a frame is lost or garbled.
"""
from __future__ import annotations

import collections
import random
import time
from typing import Callable, Optional

from .frame import Check, Frame, FrameError, Link

CHECK = Check.CRC16
BAUD = 9600
SESH = 0xC1  # placeholder for the session number

WATCH_ADDR = bytes((0x19, 0x36, 0x66, 0xBE))
WATCH_IDS = {b"CASIO WIC 2411/IR": 3, b"CASIO WIC 2412/IR": 10}

SESSION_BEGIN = bytes((0x80, 0x03, 0x01, 0x00))
SESSION_NEGOTIATE = bytes((0x80, 0x03, 0x02, 0x01))
SESSION_IDENT = bytes((0x83, SESH, 0x01, 0x00, 0x0E))
SESSION_END = bytes((0x83, SESH, 0x02, 0x01))
SWAP_ROLES = {3: bytes((0x03, SESH, 0, 0, 0x01)), 10: bytes((0x03, SESH, 0, 0, 0x01, 0, 0))}

CLIENT_SESSION_BEGIN = bytes((0x80, 0x01, 0x01, 0x00))
CLIENT_REPLY_BEGIN = bytes((0x81, 0x00, 0x81, 0x00))
CLIENT_REPLY_ASSIGN = bytes((0x83, SESH, 0x81, 0x00, 0x0E))  # 0E = 14 packets of credit
INITIAL_CREDIT = 0x0E
GRANT = 6

# Link settings we offer. "01 01 02" = 9600 baud only.
QOS_CONNECT = bytes.fromhex("010102 820101 83013f 84010f 850180 86028003 080107")
QOS_ACCEPT = bytes.fromhex("010102 820101 83013f 84010f 850180 86028003 080104")
IAS_REPLIES = (bytes.fromhex("01008400000100050100000009"),
               bytes.fromhex("0100840000010005020006000106010101"))
NICKNAME = b"WRISTCAM"

RINF_EXTRA = bytes.fromhex("000010ffff11ffff")
RCMD_EXTRA = bytes.fromhex("00002000010001")
RIMG_EXTRA = bytes.fromhex("000000010101080006000207080006000640 04b0050003c0040003000320 025802 80"
                           "01e0014000f003c4200401c42005000018 00")
RPL0 = bytes.fromhex("0000 0000 00 20 03ff 0038 10c1 0034 5840 0000 002e 0800 7403 0000 0000 0800 7403 1000"
                     "0000 0008 0008 00 00 0001 52504c30 0000 000e 0100 0000 0000 0000 0000 0000 0000")
HOST_IDENT = bytes.fromhex("0000001101301004080074030000000008007403100000001 1".replace(" ", "")) \
    + b"fr:1\r\nid:LINK QW2411       \r\n"
CHUNK_MAGIC = bytes((0x00, 0x20, 0x03, 0xFF))
CHUNK_HEADER = 18
APP_CMD = 44


class ProtocolError(Exception):
    pass


def fill(cmd: bytes, session: int) -> bytes:
    return cmd.replace(bytes((SESH,)), bytes((session,)))


def make_response(data: bytes) -> bytes:
    """Answer an RIMG / RINF / RCMD request the way WQV Link did."""
    if len(data) < APP_CMD:
        raise ProtocolError("request from the watch was too short")
    extra, shift = {b"RINF": (RINF_EXTRA, -0x0C), b"RCMD": (RCMD_EXTRA, -0x0D),
                    b"RIMG": (RIMG_EXTRA, 0x20)}[data[-4:]]
    r = bytearray(data[:APP_CMD])
    r[0], r[1] = data[1], data[0]
    r[0x2B], r[0x0F] = 0x01, 0x40
    r[0x18], r[0x20] = data[0x20], data[0x18]
    for k in (0x09, 0x0D, 0x13):
        r[k] = (data[k] + shift) & 0xFF
    return bytes(r) + b"BDY0" + len(extra).to_bytes(4, "big") + extra


def make_file_reply(data: bytes) -> bytes:
    """Build the "got it" answer to a file announcement."""
    if len(data) < 0x4C + 12:
        raise ProtocolError("file announcement from the watch was too short")
    r = bytearray(RPL0)
    r[0], r[1] = data[1], data[0]
    r[0x29] = data[0x31]
    r[0x36:0x42] = data[0x4C:0x4C + 12]
    return bytes(r)


class ColourSession:
    def __init__(self, link: Link, status: Optional[Callable[[str], None]] = None,
                 progress: Optional[Callable[[int, float], None]] = None,
                 on_file: Optional[Callable[[bytes, int], None]] = None,
                 rng: Optional[random.Random] = None,
                 discovery_slot: float = 0.07, callback_timeout: float = 15.0) -> None:
        self.link = link
        self.status = status or (lambda *_: None)
        self.progress = progress or (lambda *_: None)
        self.on_file = on_file or (lambda *_: None)
        self.rng = rng or random.Random()
        self.discovery_slot = discovery_slot
        self.callback_timeout = callback_timeout
        self.our_port = self.watch_port = 0xFF
        self.model = 0
        self.session = 0
        self.vr = 0                 # number of the next data frame we expect
        self.vs = 0                 # number of the oldest data frame the watch has not confirmed
        self.unsent: collections.deque[bytes] = collections.deque()  # that frame, then any waiting behind it
        self.accept: Optional[bytes] = None
        self.credit = 0
        self.frame = Frame()

    # ------------------------------------------------------------- link layer
    def recv(self, timeout: Optional[float] = None) -> Frame:
        f = self.frame = self.link.recv(timeout)
        if f.ok and f.addr == self.watch_port and f.ctrl & 3 != 3 and self.unsent \
                and f.ctrl >> 5 == (self.vs + 1) & 7:
            self.unsent.popleft()       # the watch has it
            self.vs = (self.vs + 1) & 7
        return f

    def _reset_numbers(self) -> None:
        self.vr = self.vs = 0
        self.unsent.clear()

    def _poll(self) -> None:
        """Acknowledge what we have; also how to say "I missed that"."""
        self.link.send(self.our_port, (self.vr << 5) | 0x11, repeat_bof=10)

    def send_ack(self) -> None:
        """Take our turn with nothing new to say. Anything the watch missed goes first."""
        if self.unsent:
            self.link.send(self.our_port, (self.vr << 5) | 0x10 | (self.vs << 1), self.unsent[0], repeat_bof=10)
        else:
            self._poll()

    def send_data(self, data: bytes) -> None:
        self.unsent.append(data)
        self.send_ack()

    def _next(self, want_data: bool, timeout: Optional[float] = None) -> Frame:
        """Wait for a new data frame, or (want_data=False) for our turn to speak."""
        errors = polls = 0
        while errors < 10 and polls < 60:
            f = self.recv(timeout)
            if not f.ok:
                errors += 1
                self._poll()        # invites the watch to resend
                continue
            if f.addr == 0xFF and f.ctrl == 0x93 and self.accept is not None:
                polls += 1          # it never heard us accept the connection
                self.link.send(self.our_port, 0x73, self.accept, repeat_bof=10)
                continue
            if f.addr != self.watch_port:
                errors += 1
                continue
            if f.ctrl in (0x53, 0x43):
                self.link.send(self.our_port, 0x73, repeat_bof=10)
                raise ProtocolError("the watch hung up")
            if f.ctrl & 1:
                polls += 1
                if not want_data and not self.unsent:
                    return f
                self.send_ack()
                continue
            if (f.ctrl >> 1) & 7 != self.vr:  # one we already have: our reply got lost
                polls += 1
                if f.ctrl & 0x10:
                    self.send_ack()
                continue
            if not want_data:
                raise ProtocolError(f"the watch sent data out of turn ({f})")
            self.vr = (self.vr + 1) & 7
            return f
        raise ProtocolError("lost contact with the watch")

    def recv_data(self, timeout: Optional[float] = None) -> bytes:
        return self._next(True, timeout).data

    def wait_turn(self) -> None:
        self._next(False)

    def S(self, cmd: bytes) -> bytes:
        return fill(cmd, self.session)

    # ------------------------------------------------------------- 1. we call the watch
    def find_watch(self) -> bool:
        """One quick round of "anyone there?". On success self.model is set."""
        self.watch_port = self.rng.randrange(1, 0x20) << 1  # even, and never needs escaping
        self.our_port = self.watch_port + 1
        self.host_addr = self._rand4()
        for slot in range(6):
            self.link.send(0xFF, 0x3F, b"\x01" + self.host_addr + b"\xff\xff\xff\xff\x01"
                           + bytes((slot, 0)), repeat_bof=11)
            f = self.recv(self.discovery_slot)
            if f.ok and f.addr == 0xFE and f.ctrl == 0xBF:
                self.model = WATCH_IDS.get(f.data[15:32], 0)
                if self.model:
                    return True
                raise ProtocolError(f"something answered, but it is not a WQV-3/10: {f.data[15:]!r}")
        return False

    def _rand4(self) -> bytes:
        return bytes(self.rng.randrange(256) & 0x3E for _ in range(4))

    def _exchange(self, want_data: bool = False, tries: int = 6) -> Optional[Frame]:
        """While we are in charge: get the watch's answer, repeating whatever was lost.

        Returns None if it stays silent or has already hung up and is calling us.
        """
        for _ in range(tries):
            f = self.recv()
            if f.ok and f.addr == 0xFF:
                return None
            if not f.ok or f.addr != self.watch_port or f.ctrl == 0x73:
                self._poll()            # "say that again?"
                continue
            fresh = not f.ctrl & 1 and (f.ctrl >> 1) & 7 == self.vr
            if fresh:
                self.vr = (self.vr + 1) & 7
            if fresh or (f.ctrl & 1 and not want_data and not self.unsent):
                return f
            self.send_ack()
        return None

    def _require(self, what: str, want_data: bool = False) -> Frame:
        f = self._exchange(want_data)
        if f is None:
            raise ProtocolError(f"no answer to {what}")
        return f

    def connect_and_swap(self) -> None:
        self._reset_numbers()
        for _ in range(4):
            self.link.send(0xFF, 0x93, self.host_addr + WATCH_ADDR + bytes((self.watch_port,)) + QOS_CONNECT,
                           repeat_bof=10)
            f = self.recv()
            if f.ok and f.addr == self.watch_port and f.ctrl == 0x73:
                break
        else:
            raise ProtocolError("no answer to the connection request")

        self.send_data(SESSION_BEGIN)
        self._require("session start")
        self.send_data(SESSION_NEGOTIATE)
        self._require("session negotiation")
        self.session = self.rng.randrange(0x4, 0xF)
        self.send_data(self.S(SESSION_IDENT))
        if len(self._require("the session number", want_data=True).data) < 2:
            raise ProtocolError("the watch did not confirm the session")
        self.send_ack()
        self._require("acknowledgement")

        self.send_data(self.S(SWAP_ROLES[self.model]))
        self._require("the role swap")
        # From here the watch may hang up by itself at any moment
        for step in (self.send_ack, self.send_ack, lambda: self.send_data(self.S(SESSION_END)), self.send_ack):
            step()
            if self._exchange(tries=3) is None:
                break
        for _ in range(3):
            if self.frame.ok and self.frame.addr == 0xFF:
                return                  # already calling us back
            self.link.send(self.our_port, 0x53, repeat_bof=10)
            f = self.recv()
            if f.ok and f.addr == self.watch_port and f.ctrl in (0x73, 0x1F):
                return

    # ------------------------------------------------------------- 2. the watch calls back
    def answer_watch(self) -> None:
        hello = b"\x01" + self._rand4() + WATCH_ADDR + b"\x01\x05\x00\x84\x25\x00" + NICKNAME + b"\x00"
        deadline = time.monotonic() + self.callback_timeout
        replied = False
        while True:
            if time.monotonic() > deadline:
                raise ProtocolError("the watch did not call back")
            f = self.recv(0.5)
            if not f.ok or f.addr != 0xFF:
                continue
            if f.ctrl == 0x3F and len(f.data) > 10 and f.data[1:5] == WATCH_ADDR:
                slot = f.data[10]
                if slot == 0:
                    replied = False     # a new round of "anyone there?"
                if slot != 0xFF and not replied:
                    self.link.send(0xFE, 0xBF, hello, repeat_bof=10)
                    replied = True
            elif f.ctrl == 0x93 and f.data[:4] == WATCH_ADDR and len(f.data) >= 9:
                break
        self.our_port = f.data[8]
        self.watch_port = self.our_port + 1
        self._reset_numbers()
        self.accept = f.data[4:8] + WATCH_ADDR + QOS_ACCEPT
        self.link.send(self.our_port, 0x73, self.accept, repeat_bof=10)

        if self.recv_data() != CLIENT_SESSION_BEGIN:
            raise ProtocolError("unexpected session start from the watch")
        self.accept = None
        self.send_data(CLIENT_REPLY_BEGIN)

        queries = 0
        while True:
            d = self.recv_data()
            if len(d) == 5 and 0x80 < d[0] <= 0x8F:
                self.session = d[0] & 0xF
                self.credit = INITIAL_CREDIT
                self.send_data(self.S(CLIENT_REPLY_ASSIGN))
                break
            if d[:3] != b"\x00\x01\x84" or queries >= len(IAS_REPLIES):
                raise ProtocolError("unexpected question while connecting")
            self.send_data(IAS_REPLIES[queries])
            queries += 1

        for kind in (0x03, 0x0C):
            if self.recv_data()[:4] != bytes((self.session, 0x03, 0x00, kind)):
                raise ProtocolError("unexpected session settings")
            self.credit -= 1
            self.send_ack()

    # ------------------------------------------------------------- 3. photos
    def _app_packet(self) -> bytes:
        """Next application packet, skipping bare credit notes."""
        while True:
            d = self.recv_data()
            if d[:2] != bytes((self.session, 0x03)):
                raise ProtocolError("packet from another session")
            if len(d) > 3:
                return d
            self.send_ack()

    def _ack_packet(self) -> None:
        """Acknowledge a packet, topping up the watch's allowance of packets when due."""
        self.credit -= 1
        ctrl = self.frame.ctrl
        # The first test is WQV Blink's proven rhythm; the second is a safety net
        if ctrl % 0xF > 8 or self.credit <= 2:
            self.credit += GRANT
            self.send_data(bytes((0x03, self.session, GRANT)))
        else:
            self.send_ack()

    def _expect_next(self) -> None:
        if self.recv_data() != bytes((self.session, 0x03, 0x01)):
            raise ProtocolError("the watch did not ask for the next step")
        self.send_ack()

    def receive_photos(self) -> int:
        if self._app_packet()[3:6] != b"\x00\x00\x10":
            raise ProtocolError("the watch did not identify itself")
        self.credit -= 1
        self.send_ack()
        self.wait_turn()
        self.send_data(bytes((0x03, self.session)) + HOST_IDENT)
        self._expect_next()

        for name in (b"RIMG", b"RINF", b"RCMD"):
            d = self._app_packet()
            if d[-4:] != name:
                raise ProtocolError(f"expected {name.decode()} from the watch")
            self.credit -= 1
            self.send_data(make_response(d))
            self._expect_next()

        count = 0
        while True:
            d = self._app_packet()
            self.credit -= 1
            if d[3:6] == b"\x00\x00\x30":
                self.send_ack()
                self._goodbye()
                return count
            if d[3:6] != b"\x00\x00\x20":
                raise ProtocolError("expected a photo announcement")
            reply = make_file_reply(d)
            self._plain_or_grant()
            data = self._receive_file(count)
            count += 1
            self.on_file(data, self.model)
            self.wait_turn()
            self.send_data(reply)
            self._expect_next()

    def _plain_or_grant(self) -> None:
        if self.credit <= 2:
            self.credit += GRANT
            self.send_data(bytes((0x03, self.session, GRANT)))
        else:
            self.send_ack()

    def _receive_file(self, index: int) -> bytes:
        self.progress(index, 0.0)
        first = self._app_packet()
        self.credit -= 1
        start = first.find(b"\xff\xd8\xff")
        buf = bytearray(first[start:] if start >= 0 else b"")
        self._plain_or_grant()
        while True:
            payload = self._app_packet()[4:]
            if len(payload) < CHUNK_HEADER or payload[:4] != CHUNK_MAGIC:
                raise ProtocolError("photo data arrived out of step")
            final = bool(payload[7] & 0x80)
            size = int.from_bytes(payload[8:10], "big")
            number = int.from_bytes(payload[10:14], "big")
            total = max(1, number + int.from_bytes(payload[14:18], "big") - 1)
            payload, got = payload[CHUNK_HEADER:], 0
            while True:
                buf += payload
                got += len(payload)
                self.progress(index, min(1.0, max(0.0, (number - 1 + got / max(1, size)) / total)))
                if self.frame.ctrl & 0x10:
                    self._ack_packet()
                else:
                    self.credit -= 1    # more frames follow before it is our turn
                if got >= size:
                    break
                payload = self._app_packet()[4:]
            if final:
                return bytes(buf)

    def _goodbye(self) -> None:
        """Everything is saved already; answer politely until the watch hangs up."""
        for _ in range(8):
            f = self.recv(0.6)
            if f.error is FrameError.TIMEOUT:
                return
            if f.ok and f.addr == self.watch_port:
                if f.ctrl in (0x53, 0x43):
                    self.link.send(self.our_port, 0x73, repeat_bof=10)
                    return
                if not f.ctrl & 1 and (f.ctrl >> 1) & 7 == self.vr:
                    self.vr = (self.vr + 1) & 7
                self.send_ack()

    def run(self) -> int:
        """Everything after find_watch(). Returns the number of photos received."""
        self.status(f"Found your WQV-{self.model}. Connecting...")
        self.connect_and_swap()
        self.status("Waiting for the watch to call back...")
        self.answer_watch()
        self.status("Connected. Receiving photos - keep the watch still.")
        return self.receive_photos()
