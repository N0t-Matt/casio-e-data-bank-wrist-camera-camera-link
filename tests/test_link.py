import pytest
from PIL import Image

from wristcam import colour, engine, sim, transport
from wristcam.frame import Cancelled, Check, crc16_x25, decode, encode


def get(watch, tmp_path, family="colour", **kw):
    seen, logs = [], []
    cb = engine.Callbacks(photo=lambda p, new: seen.append((p, new)), log=logs.append)
    t = sim.SimTransport(watch, **kw)
    r = engine.download(t, tmp_path, family, cb, wait=20, gap=0, timeout=0.03, pause=0)
    return r, seen, logs, t


def same_picture(path, jpeg):
    sos = jpeg.index(b"\xff\xda")
    return path.read_bytes().endswith(jpeg[sos:])


def test_standard_crc_and_escaping():
    assert crc16_x25(b"123456789") == 0x906E
    for check in Check:
        wire = encode(0xC0, 0x7D, bytes(range(256)), check, 10)
        f = decode(b"\xff\x00" + wire, check)
        assert wire.count(b"\xc1") == 1 and f.ok and (f.addr, f.ctrl, f.data) == (0xC0, 0x7D, bytes(range(256)))
        assert not decode(wire[:20] + b"\x55" + wire[21:], check).ok


@pytest.mark.parametrize("model", [3, 10])
@pytest.mark.parametrize("chunk,frame", [(1000, 250), (300, 64), (5000, 90), (64, 300), (2000, 1000)])
def test_colour_download(tmp_path, model, chunk, frame):
    jpegs = sim.sample_jpegs(4)
    w = sim.ColourWatch(jpegs, model, frame, chunk)
    r, seen, *_ = get(w, tmp_path)
    assert (r.model, r.received, r.new, r.damaged) == (f"WQV-{model}", 4, 4, []) and w.finished
    assert all(same_picture(p, j) for (p, _), j in zip(seen, jpegs)) and len(w.replies) == 4
    ex = Image.open(seen[0][0]).getexif()
    assert ex[0x010E] == "DEMO 1" and ex[0x0132] == "2001:12:24 10:15:00" and ex[0x0110] == f"WQV-{model}"


def test_never_starves_the_watch_of_credit(tmp_path):
    w = sim.ColourWatch(sim.sample_jpegs(30), frame_size=80)
    get(w, tmp_path)
    assert w.finished and w.sent > 800 and w.min_credit >= 1


@pytest.mark.parametrize("seed", range(100))
def test_colour_survives_bad_reception(tmp_path, seed):
    jpegs = sim.sample_jpegs(4)
    w = sim.ColourWatch(jpegs, frame_size=120)
    r, seen, _, t = get(w, tmp_path, loss=0.06, seed=seed)
    assert t.lost > 0 and r.received == 4 and r.damaged == []
    assert all(same_picture(p, j) for (p, _), j in zip(seen, jpegs))


def test_photo_reply_has_the_length_it_declares():
    r = colour.make_file_reply(sim.file_announcement(5, b"CIMG0001.JPG"))
    at = r.index(b"RPL0") + 4
    assert int.from_bytes(r[at:at + 4], "big") == len(r) - at - 4 == 14
    assert r[:2] == b"\x03\x05" and r.endswith(b"CIMG0001.JPG")


def test_adapter_that_hears_itself(tmp_path):
    assert get(sim.ColourWatch(sim.sample_jpegs(2)), tmp_path, echo=True)[0].received == 2


def test_second_transfer_does_not_duplicate(tmp_path):
    jpegs = sim.sample_jpegs(3)
    get(sim.ColourWatch(jpegs[:2]), tmp_path)
    r, seen, *_ = get(sim.ColourWatch(jpegs), tmp_path)
    assert (r.received, r.new) == (3, 1) and len(list(tmp_path.iterdir())) == 3


def test_losing_the_watch_keeps_finished_photos(tmp_path):
    jpegs = sim.sample_jpegs(4)
    w = sim.ColourWatch(jpegs, vanish_after=60)
    with pytest.raises(engine.TransferFailed):
        get(w, tmp_path)
    kept = list(tmp_path.iterdir())
    assert 1 <= len(kept) < 4 and all(p.suffix == ".jpg" for p in kept)
    for p in kept:
        Image.open(p).load()


def test_no_watch_and_cancel(tmp_path):
    class Nobody(sim.MonoWatch):
        def on_frame(self, f):
            return []
    t = sim.SimTransport(Nobody([]))
    with pytest.raises(engine.NoWatch):
        engine.download(t, tmp_path, "auto", wait=0.3, gap=0, timeout=0.02, pause=0)
    with pytest.raises(Cancelled):
        engine.download(t, tmp_path, "auto", engine.Callbacks(cancelled=lambda: True))


@pytest.mark.parametrize("loss", [0, 0.05])
def test_mono_download_found_automatically(tmp_path, loss):
    recs = [sim.mono_record(f"PIC {i}", (1, 6, 1 + i, 9, 30), i) for i in range(3)]
    r, seen, *_ = get(sim.MonoWatch(recs), tmp_path, "auto", loss=loss)
    assert r.model == "WQV-1/2" and r.received == 3
    im = Image.open(seen[0][0])
    assert im.size == (120, 120) and im.info["Title"] == "PIC 0"


def test_frames_are_not_cut_off_while_still_arriving():
    class Slow(transport.Transport):
        data = list(encode(1, 2, b"x" * 40, Check.CRC16))

        def _read_some(self, timeout):
            import time
            time.sleep(0.003)
            return bytes((self.data.pop(0),)) if self.data else b""
    assert decode(Slow().read_until_eof(0.05), Check.CRC16).ok   # takes far longer than 0.05 s in total


# ------------------------------------------------------------------ adapters
class Lines:
    """Stands in for a COM port and records speed and control-line changes."""
    def __init__(self):
        self.__dict__["log"] = []

    def __setattr__(self, k, v):
        self.__dict__[k] = v
        self.log.append((k, v))

    def open(self): pass
    def close(self): pass
    def reset_input_buffer(self): pass


@pytest.fixture
def port(monkeypatch):
    import serial
    p = Lines()
    monkeypatch.setattr(serial, "serial_for_url", lambda *a, **k: p)
    return p


def test_pad2_speed_lines(port):
    pod = transport.SerialPod("COM9", "pad2")
    pod.set_speed(9600)
    assert (port.baudrate, port.dtr, port.rts) == (9600, False, True)
    pod.set_speed(115200)
    assert (port.baudrate, port.dtr, port.rts) == (115200, True, True)


def test_pad1_speed_lines(port):
    pod = transport.SerialPod("COM9", "pad1")
    port.log.clear()
    pod.set_speed(9600)
    assert port.log.count(("rts", False)) == 1 and port.log.count(("dtr", False)) == 4
    assert port.baudrate == 9600 and port.dtr and port.rts


def test_pad5_registers_and_framing():
    import usb.core

    class Dev:
        regs, out, rx = [], [], [b"\xc0\x01", b"\x02\xc1"]

        def ctrl_transfer(self, bm, req, value, index, data, timeout):
            if bm == 0xC0:
                return bytes((0x04, 0, 0))
            self.regs.append((index, value))

        def write(self, ep, data, timeout): self.out.append((ep, data))

        def read(self, ep, size, timeout):
            if self.rx:
                return self.rx.pop(0)
            raise usb.core.USBTimeoutError("t")
    pad = transport.Pad5.__new__(transport.Pad5)
    transport.Transport.__init__(pad)
    pad._usb, pad.dev, pad._packet = usb, Dev(), 64
    pad.reset_input = lambda: None
    pad.set_speed(9600)
    # The same sequence as change_speed() in the Linux stir4200 driver, with the 9600 clock
    assert pad.dev.regs == [(3, 1), (8, 0x15), (2, 0x77), (1, 0x2A), (3, 0x80), (3, 0), (4, 0x20)]
    pad.write(b"hello")
    assert pad.dev.out == [(1, b"\x55\xaa\x05\x00hello")]
    assert pad.read_until_eof(0.05) == b"\xc0\x01\x02\xc1"


@pytest.mark.parametrize("plugged,error", [(True, transport.DriverNeeded), (False, transport.TransportError)])
def test_pad5_without_a_driver_is_not_reported_as_missing(monkeypatch, plugged, error):
    monkeypatch.setattr(transport, "find_pad5", lambda: None)
    monkeypatch.setattr(transport, "pad5_plugged_in", lambda: plugged)
    with pytest.raises(transport.TransportError) as e:
        transport.Pad5()
    assert type(e.value) is error
