# Rebuilds dist\WristCameraLink.exe
Set-Location $PSScriptRoot
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onefile --windowed --name WristCameraLink `
    --collect-binaries libusb_package --add-data "THIRD_PARTY_LICENSES.txt;." --add-data "driver;driver" WristCameraLink.pyw
