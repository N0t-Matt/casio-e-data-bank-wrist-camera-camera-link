"""Finds the watch, downloads its photos and saves them. No user interface in here."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import colour, mono
from .frame import Cancelled, Link
from .photos import PhotoWriter
from .transport import Transport

MONO_BAUD = 115200


class NoWatch(Exception):
    pass


class TransferFailed(Exception):
    """The link broke. Photos received before that are already saved."""


@dataclass
class Callbacks:
    status: Callable[[str], None] = lambda text: None
    progress: Callable[[str, float], None] = lambda text, fraction: None
    photo: Callable[[Path, bool], None] = lambda path, is_new: None
    log: Optional[Callable[[str], None]] = None
    cancelled: Callable[[], bool] = lambda: False


@dataclass
class Result:
    model: str = ""
    received: int = 0
    new: int = 0
    damaged: list[str] = field(default_factory=list)


def download(transport: Transport, outdir: Path, family: str = "colour", cb: Optional[Callbacks] = None,
             wait: float = 120.0, gap: float = 0.01, timeout: float = 1.0, pause: float = 0.4) -> Result:
    """family: "colour" (WQV-3/10), "mono" (WQV-1/2) or "auto"."""
    cb = cb or Callbacks()
    writer = PhotoWriter(outdir)
    result = Result()

    def link(check):
        return Link(transport, check, gap=gap, default_timeout=timeout, log=cb.log, cancelled=cb.cancelled)

    def saved(path: Path, is_new: bool) -> None:
        result.received += 1
        result.new += is_new
        cb.photo(path, is_new)

    def on_jpeg(data: bytes, model: int) -> None:
        path, is_new = writer.save_jpeg(data, model)
        if not data.startswith(b"\xff\xd8") or b"\xff\xd9" not in data[-64:]:
            result.damaged.append(path.name)
        saved(path, is_new)

    def try_colour() -> bool:
        transport.set_speed(colour.BAUD)
        s = colour.ColourSession(
            link(colour.CHECK), status=cb.status, on_file=on_jpeg,
            progress=lambda i, f: cb.progress(f"Photo {i + 1}", f))
        if not s.find_watch():
            return False
        result.model = f"WQV-{s.model}"
        s.run()
        return True

    def try_mono() -> bool:
        transport.set_speed(MONO_BAUD)
        s = mono.Wqv12Session(link(mono.CHECK), progress=lambda stage, done, total: cb.progress(
            "Photos" if stage == "download" else "Connecting", done / total if total else 1.0))
        if not s.open_session():
            return False
        result.model = "WQV-1/2"
        cb.status("Found your WQV-1/2. Receiving photos - keep the watch still.")
        photos, _ = s.run()
        for p in photos:
            saved(*writer.save_mono(p))
        return True

    attempts = {"colour": [try_colour], "mono": [try_mono], "auto": [try_colour, try_mono]}[family]
    cb.status("Looking for the watch...")
    deadline = time.monotonic() + wait
    trouble = ""
    while time.monotonic() < deadline:
        for attempt in attempts:
            try:
                if attempt():
                    return result
            except (colour.ProtocolError, mono.ProtocolError) as e:
                if cb.log:
                    cb.log(f"!! {e}")
                if result.received:
                    raise TransferFailed(str(e)) from e
                trouble = str(e)    # not into the photos yet, so simply try again
                cb.status(f"Heard the watch, but {trouble}. Trying again...")
            transport.reset_input()
        end = time.monotonic() + pause
        while time.monotonic() < end:
            if cb.cancelled():
                raise Cancelled()
            time.sleep(0.05)
    if trouble:
        raise TransferFailed(trouble)
    raise NoWatch()
