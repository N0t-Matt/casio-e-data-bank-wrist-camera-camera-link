"""Infrared adapters: raw bytes in, raw bytes out (adapted from wqvpad, MIT).

IR speed matters. The colour watches (WQV-3/10) talk at 9600 baud and the mono
ones (WQV-1/2) at 115200, and each serial pod picks its speed from the DTR/RTS
lines, so both sides must be switched together in set_speed().
"""
from __future__ import annotations

import time
from typing import Optional

EOF = 0xC1
PAD5_VID, PAD5_PID = 0x066F, 0x4200


class TransportError(Exception):
    pass


class DriverNeeded(TransportError):
    """The PAD-5 is plugged in but Windows has no usable driver bound to it."""


class Transport:
    baud = 0

    def __init__(self) -> None:
        self._buf = bytearray()
        self._last_tx: Optional[bytes] = None

    def _write_raw(self, data: bytes) -> None:
        raise NotImplementedError

    def _read_some(self, timeout: float) -> bytes:
        raise NotImplementedError

    def set_speed(self, baud: int) -> None:
        self.baud = baud

    def close(self) -> None:
        pass

    def write(self, data: bytes) -> None:
        self._last_tx = bytes(data)
        self._write_raw(self._last_tx)

    def reset_input(self) -> None:
        self._buf.clear()

    def read_until_eof(self, timeout: float) -> bytes:
        """Bytes up to and including the next EOF, or whatever came before the line went quiet.

        `timeout` is seconds of *silence*, not total time: at 9600 baud a long
        frame takes the better part of a second to arrive.
        """
        now = time.monotonic()
        quiet_at, give_up_at = now + timeout, now + timeout + 5
        while True:
            idx = self._buf.find(EOF)
            if idx >= 0:
                chunk = bytes(self._buf[:idx + 1])
                del self._buf[:idx + 1]
                if self._is_echo(chunk):
                    continue
                return chunk
            now = time.monotonic()
            if now >= quiet_at or now >= give_up_at:
                partial = bytes(self._buf)
                self._buf.clear()
                return partial
            got = self._read_some(min(quiet_at - now, 0.05))
            if got:
                self._buf += got
                quiet_at = time.monotonic() + timeout

    def _is_echo(self, chunk: bytes) -> bool:
        """Some transceivers hear their own light; drop our own frame if it comes back."""
        if self._last_tx and chunk.lstrip(b"\xff\xc0") == self._last_tx.lstrip(b"\xff\xc0"):
            self._last_tx = None
            return True
        return False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class SerialPod(Transport):
    """Casio PAD-2/2B (a JetEye ESI-9680), PAD-1 (Parallax LiteLink) or a plain IrDA pod."""

    def __init__(self, port: str, kind: str = "pad2") -> None:
        super().__init__()
        import serial
        self.kind = kind
        try:
            self._ser = serial.serial_for_url(port, do_not_open=True)
            self._ser.baudrate = 9600
            self._ser.timeout = 0.05
            self._ser.write_timeout = 3
            self._ser.dtr = self._ser.rts = True  # the pod is powered from these lines
            self._ser.open()
        except (serial.SerialException, OSError, ValueError) as e:
            raise TransportError(f"Could not open {port}. Is another program using it?\n({e})") from e
        time.sleep(0.05)

    def set_speed(self, baud: int) -> None:
        if baud == self.baud:
            return
        s = self._ser
        s.baudrate = baud
        if self.kind == "pad2":
            # ESI-9680: DTR+RTS = 115200, RTS alone = 9600
            s.dtr, s.rts = baud == 115200, True
        elif self.kind == "pad1":
            # LiteLink: an RTS pulse resets to 115200, each DTR pulse steps down one speed
            s.dtr = s.rts = True
            time.sleep(0.02)
            s.rts = False
            time.sleep(0.002)
            s.rts = True
            time.sleep(0.002)
            for _ in range((115200, 57600, 38400, 19200, 9600).index(baud)):
                s.dtr = False
                time.sleep(0.002)
                s.dtr = True
                time.sleep(0.002)
        time.sleep(0.02)
        self.baud = baud
        self.reset_input()

    def _write_raw(self, data: bytes) -> None:
        import serial
        started = time.monotonic()
        try:
            self._ser.write(data)
            self._ser.flush()
        except (serial.SerialException, OSError) as e:
            raise TransportError(f"The serial adapter stopped responding ({e})") from e
        # USB-serial chips say "done" while bytes are still queued inside them
        left = len(data) * 10 / self.baud - (time.monotonic() - started)
        if left > 0:
            time.sleep(left)

    def _read_some(self, timeout: float) -> bytes:
        import serial
        try:
            self._ser.timeout = max(0.001, timeout)
            return self._ser.read(self._ser.in_waiting or 1)
        except (serial.SerialException, OSError) as e:
            raise TransportError(f"The serial adapter was disconnected ({e})") from e

    def reset_input(self) -> None:
        super().reset_input()
        self._ser.reset_input_buffer()

    def close(self) -> None:
        self._ser.close()


def _usb_backend():
    import libusb_package
    return libusb_package.get_libusb1_backend()


def find_pad5():
    import usb.core
    return usb.core.find(idVendor=PAD5_VID, idProduct=PAD5_PID, backend=_usb_backend())


def pad5_plugged_in() -> bool:
    """Ask Windows itself: libusb does not list a device that has no driver."""
    import ctypes
    cfgmgr = ctypes.windll.cfgmgr32
    wanted = f"USB\\VID_{PAD5_VID:04X}&PID_{PAD5_PID:04X}"
    by_id_and_present = 0x001 | 0x100
    size = ctypes.c_ulong()
    if cfgmgr.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), wanted, by_id_and_present) or size.value < 2:
        return False
    ids = ctypes.create_unicode_buffer(size.value)
    return cfgmgr.CM_Get_Device_ID_ListW(wanted, ids, size, by_id_and_present) == 0 and bool(ids.value)


class Pad5(Transport):
    """Casio PAD-5: SigmaTel STIr4200 USB chip, driven directly through WinUSB/libusb.

    In SIR mode the chip only turns bytes into light and back. Register values
    are the ones documented by the Linux stir4200 driver.
    """
    EP_OUT, EP_IN = 0x01, 0x82
    MODE, PDCLK, CTRL1, CTRL2, FIFOCTL, DPLL = 1, 2, 3, 4, 5, 8
    CLOCKS = {9600: 0x77, 19200: 0x3B, 38400: 0x1D, 57600: 0x13, 115200: 0x09}

    def __init__(self) -> None:
        super().__init__()
        import usb.core
        import usb.util
        self._usb = usb
        self.dev = find_pad5()
        if self.dev is None:
            if pad5_plugged_in():
                raise DriverNeeded("The PAD-5 is plugged in, but Windows has no driver for it yet.")
            raise TransportError("No PAD-5 found. Plug it straight into a USB port on the PC.")
        try:
            self.dev.set_configuration()
            usb.util.claim_interface(self.dev, 0)
            ep = usb.util.find_descriptor(self.dev.get_active_configuration()[(0, 0)],
                                          bEndpointAddress=self.EP_IN)
            self._packet = ep.wMaxPacketSize if ep is not None else 64
        except (usb.core.USBError, NotImplementedError) as e:
            raise DriverNeeded(f"The PAD-5 is plugged in, but Windows has no driver for it yet. ({e})") from e

    def _reg(self, reg: int, value: int) -> None:
        self.dev.ctrl_transfer(0x40, 0x03, value & 0xFF, reg, None, 200)

    def set_speed(self, baud: int) -> None:
        if baud == self.baud:
            return
        try:
            self._reg(self.CTRL1, 0x01)              # reset the modulator
            self._reg(self.DPLL, 0x15)
            self._reg(self.PDCLK, self.CLOCKS[baud])
            self._reg(self.MODE, 0x20 | 0x08 | 0x02)  # SIR, fast receive, not in reset
            self._reg(self.CTRL1, 0x80)              # pulse the transceiver's shutdown line
            self._reg(self.CTRL1, 0x00)              # full transmit power
            self._reg(self.CTRL2, 1 << 5)            # receiver sensitivity
        except self._usb.core.USBError as e:
            raise TransportError(f"The PAD-5 did not accept its settings. Unplug it and try again. ({e})") from e
        self.baud = baud
        self.reset_input()

    def _write_raw(self, data: bytes) -> None:
        try:
            self.dev.write(self.EP_OUT, b"\x55\xaa" + len(data).to_bytes(2, "little") + data, 2000)
            self._wait_sent()
        except self._usb.core.USBError as e:
            raise TransportError(f"The PAD-5 stopped responding ({e})") from e

    def _wait_sent(self) -> None:
        """Reading while the chip is still transmitting confuses it."""
        deadline, prev = time.monotonic() + 3, 0x1FFF
        while time.monotonic() < deadline:
            status, lsb, msb = self.dev.ctrl_transfer(0xC0, 0x01, 0, self.FIFOCTL, 3, 200)
            count = (msb & 0x1F) << 8 | lsb
            if not status & 0x10 or status & 0x04:  # no longer sending, or empty
                return
            if count > prev:
                break
            prev = count
            time.sleep(max(0.001, count * 8 / self.baud))
        self._reg(self.FIFOCTL, 0x08)
        self._reg(self.FIFOCTL, 0x00)

    def _read_some(self, timeout: float) -> bytes:
        try:
            return bytes(self.dev.read(self.EP_IN, self._packet, max(1, int(timeout * 1000))))
        except self._usb.core.USBTimeoutError:
            return b""
        except self._usb.core.USBError as e:
            raise TransportError(f"The PAD-5 was disconnected ({e})") from e

    def close(self) -> None:
        try:
            self._reg(self.CTRL1, 0x18)  # power the transceiver down
        except Exception:
            pass
        self._usb.util.dispose_resources(self.dev)


def list_serial_ports() -> list[tuple[str, str]]:
    from serial.tools import list_ports
    return sorted((p.device, p.description or "") for p in list_ports.comports())
