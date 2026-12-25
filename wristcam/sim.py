"""Pretend watches, for the demo and the tests.

The colour watch behaves like a real IrLAP station: it takes turns, numbers its
frames, repeats what was lost, and only sends while it has packet credit. Its
messages follow the traces recorded in wqv-blink. It is still only a model:
the real watch is the final test.
"""
from __future__ import annotations

import collections
import io
import random
import time
from typing import Optional

from . import colour as P
from .engine import MONO_BAUD
from .frame import Check, Frame, decode, encode
from .photos import MONO_RECORD, H, W
from .transport import Transport


class SimTransport(Transport):
    """An adapter wired to a pretend watch, over air that can lose frames."""

    def __init__(self, watch, loss: float = 0.0, seed: int = 1, echo: bool = False, realtime: float = 0.0) -> None:
        super().__init__()
        self.watch, self.loss, self.echo, self.realtime = watch, loss, echo, realtime
        self.rng = random.Random(seed)
        self.rx: collections.deque = collections.deque()
        self.silent_reads = 0
        self.lost = 0

    def _through_air(self, wire: bytes) -> bytes:
        if self.rng.random() < self.loss:
            self.lost += 1
            if self.rng.random() < 0.5:
                return b""
            bad = bytearray(wire)
            bad[len(bad) // 2] ^= 0x10
            return bytes(bad)
        return wire

    def _deliver(self, frames) -> None:
        for wire in frames or ():
            self.rx.append(self._through_air(wire))

    def _write_raw(self, data: bytes) -> None:
        if self.echo:
            self.rx.append(data)
        self.silent_reads = 0
        if self.baud != self.watch.baud:
            return                      # wrong speed: the watch sees only noise
        if self.realtime:
            time.sleep(len(data) * 10 / self.baud * self.realtime)
        f = decode(self._through_air(data), self.watch.check)
        if f.ok:
            self._deliver(self.watch.on_frame(f))

    def _read_some(self, timeout: float) -> bytes:
        if self.rx:
            data = self.rx.popleft()
            if self.realtime:
                time.sleep(len(data) * 10 / self.baud * self.realtime)
            return data
        time.sleep(min(timeout, 0.001))
        self.silent_reads += 1
        if self.silent_reads >= 8:      # the watch's own patience runs out too
            self.silent_reads = 0
            self._deliver(self.watch.on_silence())
        return b""


class SimError(AssertionError):
    pass


def need(ok: bool, what: str, got=None) -> None:
    if not ok:
        raise SimError(f"pretend watch: {what} ({got})")


def app_request(session: int, name: bytes) -> bytes:
    d = bytearray.fromhex("09030000002003FF003E107DE1003A580000000034080074031000000008007403000000000008000800800002"
                          "434D4430000000060000000100405748543000000006010052494D47")
    d[0] = session
    d[-4:] = name
    return bytes(d)


def file_announcement(session: int, name: bytes) -> bytes:
    d = bytearray(0x60)
    d[0:6] = bytes((session, 3, 0, 0, 0, 0x20))
    d[0x31] = 0x2A
    d[0x42:0x46] = b"FIL0"
    d[0x4C:0x58] = name
    return bytes(d)


class ColourWatch:
    baud = P.BAUD
    check = Check.CRC16
    HP, WP = 0x70, 0x71

    def __init__(self, jpegs: list[bytes], model: int = 10, frame_size: int = 250, chunk_size: int = 1000,
                 vanish_after: Optional[int] = None) -> None:
        self.jpegs, self.model = jpegs, model
        self.frame_size, self.chunk_size = frame_size, chunk_size
        self.vanish_after = vanish_after    # walk out of range after this many data frames
        self.finished = False
        self.min_credit = 99
        self.replies: list[bytes] = []
        self.sent = 0
        self._restart()

    def _restart(self) -> None:
        self.primary = False
        self.vs = self.vr = 0
        self.inbox: collections.deque = collections.deque()
        self.credit = 0
        self.script = self._run()
        next(self.script)

    def on_frame(self, f: Frame):
        if self.finished:
            return []
        if not self.primary and f.addr == 0xFF and f.ctrl == 0x3F:
            self._restart()                 # someone new is calling
        return self._step(f)

    def on_silence(self):
        return self._step(None) if self.primary and not self.finished else []

    def _step(self, f):
        if self.vanish_after is not None and self.sent >= self.vanish_after:
            return []
        try:
            return self.script.send(f)
        except StopIteration:
            return []

    @staticmethod
    def F(addr, ctrl, data=b""):
        return encode(addr, ctrl, data, Check.CRC16, repeat_bof=5)

    # --- while the watch is in charge -----------------------------------------
    def _handle(self, f: Frame) -> None:
        if f.addr == self.HP and not f.ctrl & 1:
            if (f.ctrl >> 1) & 7 == self.vr:
                self.vr = (self.vr + 1) & 7
                self.inbox.append(f.data)

    def _poll(self):
        f = yield [self.F(self.WP, self.vr << 5 | 0x11)]
        while f is None or f.addr != self.HP:
            f = yield [self.F(self.WP, self.vr << 5 | 0x11)]
        self._handle(f)
        return f

    def _say(self, data: bytes, costs_credit: bool = True):
        if costs_credit:
            self._collect_credit()
            need(self.credit > 0, "ran out of packet credit; the real watch would stall here")
            self.credit -= 1
            self.min_credit = min(self.min_credit, self.credit)
        self.sent += 1
        while True:
            f = yield [self.F(self.WP, self.vr << 5 | 0x10 | self.vs << 1, data)]
            if f is None or f.addr != self.HP:
                f = yield from self._poll()
            else:
                self._handle(f)
            if f.ctrl >> 5 == (self.vs + 1) & 7:
                self.vs = (self.vs + 1) & 7
                return

    def _collect_credit(self) -> None:
        for d in [d for d in self.inbox if len(d) == 3 and d[0] == 3]:
            self.credit += d[2]
            self.inbox.remove(d)

    def _hear(self):
        while True:
            self._collect_credit()
            if self.inbox:
                return self.inbox.popleft()
            yield from self._poll()

    # --- the whole conversation -----------------------------------------------
    def _run(self):
        F = self.F
        ident = f"CASIO WIC 241{1 if self.model == 3 else 2}/IR".encode()
        # 1. the PC finds us, connects, and asks us to swap roles. It is in charge here.
        wp = host = session = None
        outbox: collections.deque = collections.deque()
        steps = ["begin", "negotiate", "ident", "swap", "end"]
        f = yield []
        while True:
            if f.addr == 0xFF and f.ctrl == 0x3F:
                host = f.data[1:5]
                reply = b"\x01" + P.WATCH_ADDR + host + b"\x01\x05\x00\x84\x04\x00" + ident
                f = yield [F(0xFE, 0xBF, reply)] if f.data[-2] == 2 else []
                continue
            if f.addr == 0xFF and f.ctrl == 0x93:
                need(f.data[:8] == host + P.WATCH_ADDR, "bad connect request", f)
                need(f.data[9:12] == b"\x01\x01\x02", "must agree on 9600 baud", f)
                wp = f.data[8]
                self.vs = self.vr = 0
                f = yield [F(wp, 0x73, P.WATCH_ADDR + host)]
                continue
            if wp is None or f.addr != wp + 1:
                f = yield []
                continue
            if f.ctrl == 0x53:
                need("swap" not in steps, "hung up before asking to swap roles", steps)
                break
            if outbox and f.ctrl >> 5 == (self.vs + 1) & 7:
                outbox.popleft()
                self.vs = (self.vs + 1) & 7
            need(f.ctrl >> 5 == self.vs, "acknowledged something we never sent", f)
            if not f.ctrl & 1 and (f.ctrl >> 1) & 7 == self.vr:
                self.vr = (self.vr + 1) & 7
                step = steps.pop(0)
                if step == "ident":
                    session = f.data[1]
                need(f.data == {"begin": P.SESSION_BEGIN, "negotiate": P.SESSION_NEGOTIATE,
                                "ident": P.fill(P.SESSION_IDENT, session or 0),
                                "swap": P.fill(P.SWAP_ROLES[self.model], session or 0),
                                "end": P.fill(P.SESSION_END, session or 0)}[step], step, f)
                if step == "begin":
                    outbox.append(b"\x83\x00\x81\x00")
                elif step == "ident":
                    outbox.append(bytes((0x80 | session, 0x03, 0x81, 0x00, 0x01)))
                elif step == "swap":
                    outbox.append(bytes((session,)) + bytes.fromhex("03010C100400002580110103000104"))
                    outbox.append(bytes((session,)) + bytes.fromhex("0300000D"))
            f = yield [F(wp, self.vr << 5 | 0x10 | self.vs << 1, outbox[0]) if outbox
                       else F(wp, self.vr << 5 | 0x11)]

        # 2. we call the PC
        self.primary = True
        xid = b"\x01" + P.WATCH_ADDR + b"\xff\xff\xff\xff\x01"
        f = yield [F(wp, 0x73)]
        found = None
        while found is None:
            for slot in range(6):
                if f is None or not (f.addr == 0xFE and f.ctrl == 0xBF):
                    f = yield [F(0xFF, 0x3F, xid + bytes((slot, 0)))]
                if f and f.addr == 0xFE and f.ctrl == 0xBF:
                    found = f.data[1:5]
        self.vs = self.vr = 0
        self.inbox.clear()
        frames = [F(0xFF, 0x3F, xid + b"\xff\x00\x8c\x04\x00" + ident)]
        while True:
            f = yield frames + [F(0xFF, 0x93, P.WATCH_ADDR + found + bytes((self.HP,))
                                  + bytes.fromhex("01013F82010183013F8401018501808601030801FF"))]
            if f and f.addr == self.HP and f.ctrl == 0x73:
                break
            frames = []
        need(f.data[:8] == found + P.WATCH_ADDR, "accept is addressed wrongly", f)
        yield from self._say(P.CLIENT_SESSION_BEGIN, False)
        need((yield from self._hear()) == P.CLIENT_REPLY_BEGIN, "session begin reply")
        for ask, answer in zip(("000184000001000501", "0001840000010005020006"), P.IAS_REPLIES):
            yield from self._say(bytes.fromhex(ask), False)
            need((yield from self._hear()) == answer, "IAS answer")
        S = 0x09
        yield from self._say(bytes((0x80 | S, 0x03, 0x01, 0x00, 0x01)), False)
        d = yield from self._hear()
        need(d[:4] == bytes((0x83, S, 0x81, 0x00)), "session number reply", d)
        self.credit = d[4]
        yield from self._say(bytes((S, 3, 0, 3, 0, 1, 4)))
        yield from self._say(bytes((S, 3, 0, 0x0C)) + bytes.fromhex("10040000258011010320010C"))

        # 3. photos
        yield from self._say(bytes((S,)) + bytes.fromhex(
            "0300000010000101341004000000000000000008007403000000001166723A330D0A69643A434153494F2057494320"
            "323431312F495220202020200D0A10020000"))
        d = yield from self._hear()
        need(d[:2] == bytes((3, S)) and b"id:LINK QW2411" in d, "PC identity", d)
        go = bytes((S, 3, 1))
        yield from self._say(go, False)
        for name in (b"RIMG", b"RINF", b"RCMD"):
            req = app_request(S, name)
            yield from self._say(req)
            need((yield from self._hear()) == P.make_response(req), name)
            yield from self._say(go, False)
        for n, jpeg in enumerate(self.jpegs):
            name = b"CIMG%04d.JPG" % (n + 1)
            yield from self._say(file_announcement(S, name))
            head, rest = jpeg[:40], jpeg[40:]
            yield from self._say(bytes((S, 3, 0, 0)) + bytes(range(0x20)) + head)
            chunks = [rest[i:i + self.chunk_size] for i in range(0, len(rest), self.chunk_size)]
            for c, chunk in enumerate(chunks):
                flags = 1 | (0x40 if c == 0 else 0) | (0x80 if c == len(chunks) - 1 else 0)
                body = P.CHUNK_MAGIC + bytes((1, 0xFA, 0x10, flags)) + len(chunk).to_bytes(2, "big") \
                    + (c + 1).to_bytes(4, "big") + (len(chunks) - c).to_bytes(4, "big") + chunk
                for i in range(0, len(body), self.frame_size):
                    yield from self._say(bytes((S, 3, 0, 0)) + body[i:i + self.frame_size])
            d = yield from self._hear()
            need(d[:2] == bytes((3, S)) and b"RPL0" in d and name in d, "file reply", d)
            self.replies.append(d)
            yield from self._say(go, False)
        yield from self._say(bytes((S, 3, 0, 0, 0, 0x30)))
        self.finished = True
        yield []


class MonoWatch:
    """WQV-1 / WQV-2, adapted from wqvpad's simulator (MIT)."""
    baud = MONO_BAUD
    check = Check.SUM16

    def __init__(self, records: list[bytes]) -> None:
        self.data, self.count = b"".join(records), len(records)
        self.stage, self.offset = "idle", 0
        self.next_get, self.ret = 0x31, 0x42
        self.last: tuple = (None, [])
        self.closed = False

    def on_silence(self):
        return []

    def on_frame(self, f: Frame):
        def r(ctrl, data=b"", addr=None):
            return [encode(self.sid if addr is None else addr, ctrl, data, Check.SUM16)]
        c = f.ctrl
        if f.addr == 0xFF and c == 0xB3:
            return r(0xA3, bytes((12, 34, 56, 0)), 0xFF)
        if f.addr == 0xFF and c == 0x93:
            self.sid, self.stage = f.data[4], "addressed"
            return r(0x63)
        if self.stage == "addressed" and c == 0x11:
            return r(0x01)
        if c == 0x10:
            self.stage = "counted"
            return r(0x21)
        if self.stage == "counted" and c == 0x11:
            return r(0x20, bytes((0x07, 0xFA, 0x1C, 0x3D, self.count)))
        if c == 0x32:
            self.stage = "pump"
            return r(0x41)
        if self.stage == "pump" and c & 0x1F == 0x11:
            if c == self.last[0]:
                return self.last[1]
            if c != self.next_get:
                return []
            chunk = self.data[self.offset:self.offset + 180]
            self.offset += len(chunk)
            self.last = (c, r(self.ret, b"\x05" + chunk))
            self.next_get = (c + 0x20) & 0xFF
            self.ret = 0x40 if self.ret >= 0x4E else self.ret + 2
            return self.last[1]
        if c == 0x54:
            return r(0x61)
        if c == 0x53:
            self.closed = True
            return r(0x63)
        return []


# ------------------------------------------------------------------- sample photos
def sample_jpegs(n: int = 3) -> list[bytes]:
    """176x144 drawings carrying Casio's own title/date block, as the watch sends them."""
    from PIL import Image, ImageDraw
    skies = [("#f6a35c", "#5b3a78"), ("#8fd0f0", "#2f6f4f"), ("#1b2550", "#0c1020"), ("#f3d9a4", "#9c5a3c")]
    out = []
    for i in range(n):
        sky, land = skies[i % len(skies)]
        im = Image.new("RGB", (176, 144), sky)
        d = ImageDraw.Draw(im)
        d.ellipse((110 - i * 25, 20 + i * 6, 140 - i * 25, 50 + i * 6), fill="#fff3c4")
        d.polygon([(0, 144), (0, 100), (50, 60 + i * 8), (95, 105), (135, 75), (176, 110), (176, 144)], fill=land)
        d.text((8, 126), f"DEMO {i + 1}", fill="white")
        b = io.BytesIO()
        im.save(b, "JPEG", quality=80)
        j = b.getvalue()
        block = f"DEMO {i + 1}".encode().ljust(24) + bytes((1, 12, 24 + i % 6, 10 + i % 12, 15))
        app0_end = 4 + int.from_bytes(j[4:6], "big")
        out.append(j[:app0_end] + b"\xff\xe2" + (len(block) + 2).to_bytes(2, "big") + block + j[app0_end:])
    return out


def mono_record(title: str, when: tuple, seed: int) -> bytes:
    shade = [min(15, abs((x + seed * 9) % 60 - 30) // 4 + y // 15) for y in range(H) for x in range(W)]
    px = bytes(shade[i] | shade[i + 1] << 4 for i in range(0, W * H, 2))
    rec = title.encode().ljust(24) + bytes(when) + px
    assert len(rec) == MONO_RECORD
    return rec
