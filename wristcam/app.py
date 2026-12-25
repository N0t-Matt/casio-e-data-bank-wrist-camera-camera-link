"""The Wrist Camera Link window."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from . import engine, sim, transport
from .frame import Cancelled

SETTINGS = Path.home() / ".wristcam.json"
ADAPTERS = {"Casio PAD-5 (USB)": "pad5", "Casio PAD-2 / PAD-2B (serial)": "pad2",
            "Casio PAD-1 (serial)": "pad1", "Other serial infrared pod": "serial"}
WATCHES = {"WQV-3 / WQV-10 (colour)": "colour", "WQV-1 / WQV-2 (black and white)": "mono", "Not sure": "auto"}
STEPS = ("On the watch, press D until you reach IR mode, choose the PC icon, then press F. "
         "It shows REMOTE. Hold it within 10 cm (4 in) of the adapter, facing it.")
DRIVER_HELP = """The PAD-5 is plugged in, but it needs a one-time setup.

This gives it the WinUSB driver that is already part of Windows. Nothing is downloaded and no other device is touched. Windows will ask for your permission; choose Yes.

Set it up now?"""

BG, PANEL, INK, DIM, ACCENT = "#14171c", "#1d2229", "#eef1f5", "#98a3b3", "#f2a33a"
THUMB = (176, 144)


def driver_script() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "driver" / "install_pad5_driver.ps1"


def driver_command(elevate: bool = True) -> list[str]:
    shell = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass"]
    if not elevate:
        return shell + ["-File", str(driver_script())]
    script = str(driver_script()).replace("'", "''")
    return shell + ["-Command", "try { $p = Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -Wait "
                    "-PassThru -ErrorAction Stop -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',"
                    f"'\"{script}\"'; exit $p.ExitCode }} catch {{ exit 2 }}"]


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Wrist Camera Link")
        self.geometry("980x640")
        self.minsize(820, 540)
        self.configure(bg=BG)
        self.events: queue.Queue = queue.Queue()
        self.stop = threading.Event()
        self.worker: threading.Thread | None = None
        self.cards: list[tk.Frame] = []
        self.thumbs: list = []          # Tk drops images nobody holds on to
        self.saved = self._load_settings()
        self._style()
        self._build()
        self.refresh_ports()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(80, self._pump)

    # ---------------------------------------------------------------- settings
    @staticmethod
    def _load_settings() -> dict:
        try:
            data = json.loads(SETTINGS.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_settings(self) -> None:
        data = {"adapter": self.adapter.get(), "port": self.port.get(), "watch": self.watch.get(),
                "folder": self.folder.get()}
        try:
            SETTINGS.write_text(json.dumps(data, indent=2), "utf-8")
        except OSError:
            pass

    # ---------------------------------------------------------------- layout
    def _style(self) -> None:
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=PANEL, foreground=INK, font=("Segoe UI", 10), bordercolor="#39414d",
                    lightcolor=PANEL, darkcolor=PANEL, troughcolor=BG)
        s.configure("Dim.TLabel", foreground=DIM)
        s.configure("TCombobox", fieldbackground=BG, background=PANEL, arrowcolor=INK)
        s.map("TCombobox", fieldbackground=[("readonly", BG)], foreground=[("disabled", DIM), ("readonly", INK)])
        s.configure("TButton", background="#2b323c", padding=7)
        s.map("TButton", background=[("active", "#37404c"), ("disabled", PANEL)], foreground=[("disabled", DIM)])
        s.configure("Go.TButton", background=ACCENT, foreground="#1b1406", font=("Segoe UI Semibold", 12), padding=11)
        s.map("Go.TButton", background=[("active", "#ffb958")], foreground=[("disabled", "#1b1406")])
        s.configure("Horizontal.TProgressbar", background=ACCENT)
        s.configure("Vertical.TScrollbar", background="#2b323c", arrowcolor=DIM)
        s.map("Vertical.TScrollbar", background=[("disabled", BG), ("active", "#37404c")])
        self.option_add("*TCombobox*Listbox.background", BG)
        self.option_add("*TCombobox*Listbox.foreground", INK)

    def _build(self) -> None:
        side = ttk.Frame(self, padding=18, width=310)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        ttk.Label(side, text="Wrist Camera Link", font=("Segoe UI Semibold", 16)).pack(anchor="w", pady=(0, 14))

        def choice(label: str, values, saved_key: str) -> ttk.Combobox:
            ttk.Label(side, text=label, style="Dim.TLabel").pack(anchor="w")
            box = ttk.Combobox(side, values=list(values), state="readonly")
            box.set(self.saved[saved_key] if self.saved.get(saved_key) in values else next(iter(values), ""))
            box.pack(fill="x", pady=(2, 10))
            return box

        self.watch = choice("Watch", WATCHES, "watch")
        self.adapter = choice("Infrared adapter", ADAPTERS, "adapter")
        self.adapter.bind("<<ComboboxSelected>>", lambda _e: self.refresh_ports())
        self.port = choice("COM port", [], "port")
        self.port.configure(postcommand=self.refresh_ports)

        ttk.Label(side, text="Save photos in", style="Dim.TLabel").pack(anchor="w")
        self.folder = tk.StringVar(value=self.saved.get("folder")
                                   or str(Path.home() / "Pictures" / "Casio Wrist Camera"))
        ttk.Label(side, textvariable=self.folder, wraplength=270).pack(anchor="w", pady=(2, 6))
        row = ttk.Frame(side)
        row.pack(fill="x", pady=(0, 16))
        ttk.Button(row, text="Change...", command=self.pick_folder).pack(side="left", expand=True, fill="x")
        ttk.Button(row, text="Open folder", command=self.open_folder).pack(
            side="left", expand=True, fill="x", padx=(8, 0))

        self.go = ttk.Button(side, text="Get photos", style="Go.TButton", command=self.toggle)
        self.go.pack(fill="x")
        self.status = tk.StringVar(value=STEPS)
        ttk.Label(side, textvariable=self.status, wraplength=270, justify="left").pack(anchor="w", pady=(14, 8))
        self.bar = ttk.Progressbar(side, maximum=1.0)
        self.bar.pack(fill="x")
        self.demo = ttk.Button(side, text="Try it with a pretend watch", command=lambda: self.start(demo=True))
        self.demo.pack(side="bottom", fill="x")

        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = tk.Frame(self.canvas, bg=BG)
        self.canvas.create_window(12, 12, window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda _e: self._arrange())
        self.bind_all("<MouseWheel>", self._wheel)

    def _wheel(self, e) -> None:
        if self.grid_frame.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")

    def _arrange(self) -> None:
        columns = max(1, (self.canvas.winfo_width() - 12) // (THUMB[0] + 22))
        for i, card in enumerate(self.cards):
            card.grid(row=i // columns, column=i % columns, padx=6, pady=6, sticky="n")

    # ---------------------------------------------------------------- actions
    def refresh_ports(self) -> None:
        serial_kind = ADAPTERS[self.adapter.get()] != "pad5"
        names = [f"{dev} - {desc}" for dev, desc in transport.list_serial_ports()] if serial_kind else []
        self.port.configure(values=names, state="readonly" if serial_kind else "disabled")
        if self.port.get() not in names:
            self.port.set(names[0] if names else ("No COM ports found" if serial_kind else "Not needed"))

    def pick_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.folder.get(), title="Where should photos be saved?")
        if chosen:
            self.folder.set(str(Path(chosen)))
            self._save_settings()

    def open_folder(self) -> None:
        path = Path(self.folder.get())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def toggle(self) -> None:
        if self.worker and self.worker.is_alive():
            self.stop.set()
            self.status.set("Stopping...")
        else:
            self.start()

    def start(self, demo: bool = False) -> None:
        if self.worker and self.worker.is_alive():
            return
        self._save_settings()
        for card in self.cards:
            card.destroy()
        self.cards.clear()
        self.thumbs.clear()
        self.bar["value"] = 0
        self.stop.clear()
        self.go.configure(text="Stop")
        self.demo.state(["disabled"])
        args = (demo, ADAPTERS[self.adapter.get()], self.port.get().split(" ")[0],
                WATCHES[self.watch.get()], Path(self.folder.get()))
        self.worker = threading.Thread(target=self._work, args=args, daemon=True)
        self.worker.start()

    # ---------------------------------------------------------------- worker thread: only talks via the queue
    def _work(self, demo: bool, kind: str, port: str, family: str, folder: Path) -> None:
        post = self.events.put
        log = None
        try:
            if demo:
                folder = Path(tempfile.mkdtemp(prefix="wristcam_demo_"))
                family = "colour"
                pod = sim.SimTransport(sim.ColourWatch(sim.sample_jpegs(4)), realtime=0.12)
            elif kind == "pad5":
                pod = transport.Pad5()
            else:
                if not port.upper().startswith("COM"):
                    raise transport.TransportError(
                        "No COM port found. Plug in the serial adapter and choose its port.")
                pod = transport.SerialPod(port, kind)
            folder.mkdir(parents=True, exist_ok=True)
            log = open(folder / "last_transfer_log.txt", "w", encoding="utf-8")
            began = time.monotonic()
            log.write(f"adapter={'demo' if demo else kind} watch={family}\n")
            cb = engine.Callbacks(
                status=lambda t: post(("status", t if t != "Looking for the watch..." or demo
                                       else "Looking for the watch... " + STEPS)),
                progress=lambda t, f: post(("progress", t, f)),
                photo=lambda p, new: post(("photo", p, new)),
                log=lambda t: log.write(f"{time.monotonic() - began:8.3f} {t}\n"),
                cancelled=self.stop.is_set)
            with pod:
                r = engine.download(pod, folder, family, cb)
            text = f"Done. {r.received} photos on the {r.model}, {r.new} new."
            if demo:
                text = f"Demo finished: {r.received} pretend photos. Your watch was not involved."
            if r.damaged:
                text += f" {len(r.damaged)} may be incomplete: {', '.join(r.damaged)}"
            post(("done", text))
        except transport.DriverNeeded:
            post(("driver",))
        except Cancelled:
            post(("done", "Stopped. Photos already received are saved."))
        except engine.NoWatch:
            post(("done", "No answer from the watch. Check that it shows REMOTE, bring it closer, keep it out of "
                          "bright light, and try a fresh battery if IR mode will not start."))
        except engine.TransferFailed as e:
            post(("done", f"The link broke: {e}. Photos already received are saved. Hold the watch still, "
                          "press F on it again and retry."))
        except transport.TransportError as e:
            post(("done", str(e)))
        except Exception as e:  # last resort: tell the user instead of dying silently
            post(("done", f"Something went wrong: {type(e).__name__}: {e}"))
        finally:
            if log:
                log.close()

    # ---------------------------------------------------------------- back on the window's thread
    def _pump(self) -> None:
        while True:
            try:
                kind, *rest = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self.status.set(rest[0])
            elif kind == "progress":
                self.bar["value"] = rest[1]
                self.status.set(f"{rest[0]}: {rest[1]:.0%}")
            elif kind == "photo":
                self._add_card(*rest)
            elif kind == "driver_result":
                self.go.state(["!disabled"])
                if rest[0]:
                    self.start()
                else:
                    self.status.set("The PAD-5 was not set up. Unplug it, plug it back in, press Get photos again "
                                    "and choose Yes when Windows asks.")
            else:
                self.go.configure(text="Get photos")
                self.demo.state(["!disabled"])
                self.bar["value"] = 0
                if kind == "done":
                    self.status.set(rest[0])
                else:
                    self.status.set("The PAD-5 needs a one-time driver setup.")
                    if messagebox.askyesno("PAD-5 driver", DRIVER_HELP):
                        self._set_up_driver()
        self.after(80, self._pump)

    def _set_up_driver(self) -> None:
        self.go.state(["disabled"])
        self.status.set("Setting up the PAD-5. Choose Yes when Windows asks for permission.")

        def run() -> None:
            try:
                done = subprocess.run(driver_command(), creationflags=subprocess.CREATE_NO_WINDOW)
                self.events.put(("driver_result", done.returncode == 0))
            except OSError:
                self.events.put(("driver_result", False))
        threading.Thread(target=run, daemon=True).start()

    def _add_card(self, path: Path, is_new: bool) -> None:
        card = tk.Frame(self.grid_frame, bg=PANEL, cursor="hand2")
        try:
            with Image.open(path) as im:
                im = im.convert("RGB")
                im.thumbnail(THUMB)
            photo = ImageTk.PhotoImage(im)
            self.thumbs.append(photo)
            picture = tk.Label(card, image=photo, bg=PANEL, width=THUMB[0], height=THUMB[1])
        except Exception:
            picture = tk.Label(card, text="Cannot preview", bg=PANEL, fg=DIM, width=24, height=9)
        picture.pack()
        caption = tk.Label(card, text=path.stem + ("" if is_new else "\nalready saved"), bg=PANEL,
                           fg=INK if is_new else DIM, font=("Segoe UI", 9), wraplength=THUMB[0])
        caption.pack(pady=4)
        for w in (card, picture, caption):
            w.bind("<Button-1>", lambda _e: os.startfile(path))
        self.cards.append(card)
        self._arrange()

    def on_close(self) -> None:
        self._save_settings()
        self.stop.set()
        if self.worker:
            self.worker.join(3)     # lets the adapter close cleanly
        self.destroy()


def self_test() -> None:
    """WristCameraLink.exe --self-test: exits with 0 if every bundled part works."""
    if transport._usb_backend() is None:
        raise SystemExit("libusb is missing")
    if not driver_script().is_file():
        raise SystemExit("the PAD-5 setup script is missing")
    transport.find_pad5()
    transport.list_serial_ports()
    with tempfile.TemporaryDirectory() as d:
        r = engine.download(sim.SimTransport(sim.ColourWatch(sim.sample_jpegs(2))), Path(d), gap=0, timeout=0.05)
        if (r.received, r.damaged) != (2, []):
            raise SystemExit("pretend transfer failed")
        window = App()
        for p in Path(d).glob("*.jpg"):
            window._add_card(p, True)
        window.update()
        shown = len(window.thumbs)
        window.destroy()
    if shown != 2:
        raise SystemExit("could not show photos")


def main() -> None:
    if "--self-test" in sys.argv:
        self_test()
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    App().mainloop()
