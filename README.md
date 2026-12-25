# Wrist Camera Link

Gets the photos off a Casio wrist camera on Windows 11, with no virtual machine and no Casio software.
Made for the WQV-10; it also covers the WQV-3, WQV-1 and WQV-2.

**Tested on real hardware:** a WQV-10 with a PAD-5 adapter on Windows 11. The other watches and adapters have only
been tested against simulated ones, so reports are welcome.

Download `WristCameraLink.exe` from the [Releases page](../../releases/latest) and run it; there is nothing to install.
Windows may warn that the publisher is unknown, because the file is not signed. **Try it with a pretend watch** shows how it works without any hardware.

## You need an infrared adapter

The watch only speaks infrared, so the PC needs one of these:

| Adapter | Plugs into | Setup |
| --- | --- | --- |
| Casio PAD-5 | USB, straight into the PC | One-time setup, offered by the app. It uses the WinUSB driver that is part of Windows. |
| Casio PAD-2 / PAD-2B | 9-pin serial, or a USB-to-RS-232 cable | Pick its COM port. FTDI-based cables are the safest choice. |
| Casio PAD-1 | Same as PAD-2 | Pick its COM port. |

## Getting photos

1. Choose the adapter and press **Get photos**.
2. On the watch, press D until you reach IR mode, choose the PC icon and press F. It shows REMOTE.
3. Hold the watch within 10 cm (4 in) of the adapter, facing it.

Photos are saved with their date and title. Nothing is deleted from the watch, and photos you already
have are not saved twice. The colour watches send at 9600 baud, so allow several seconds per photo.

If it fails, look at `last_transfer_log.txt` in the photo folder. It records the conversation with the
watch, including titles, but only the first few bytes of each large packet of picture data.

## Not included

Sending pictures to the watch, setting its clock and changing calendar colours.

## Credits

The protocol was worked out by [Marcus Groeber](https://mgroeber.de/wqvprot.html) and Roger Braunstein
([wqv-blink](https://github.com/partlyhuman/wqv-blink)), with adapter work from
[wqvpad](https://github.com/cloakedkeys/wqvpad). See `THIRD_PARTY_LICENSES.txt`. Not affiliated with Casio.

## Building it

You need Windows and Python 3.11. In PowerShell, from this folder:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python WristCameraLink.pyw
```

The last line runs the app from source. `.venv\Scripts\python -m pytest` runs the tests, and
`powershell -ExecutionPolicy Bypass -File build.ps1` creates `dist\WristCameraLink.exe`.

## Licence

MIT. See `LICENSE`. The ready-made .exe also contains other software, listed in `EXE_LICENSES.txt`.
