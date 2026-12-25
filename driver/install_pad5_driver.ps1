# Gives the Casio PAD-5 (USB 066F:4200) the WinUSB driver that ships with Windows.
# This does what Device Manager's "Let me pick from a list" does, for that one device only.
#   -DryRun   only look; changes nothing and needs no administrator rights
# Undo: Device Manager > right-click the PAD-5 > Uninstall device.
param([switch]$DryRun, [string]$Log)
$ErrorActionPreference = 'Stop'

function Say($text) {
    Write-Output $text
    if ($Log) { Add-Content -LiteralPath $Log -Value $text -Encoding utf8 }
}

Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class Pad5Setup {
    [StructLayout(LayoutKind.Sequential)]
    struct DevInfo { public int cbSize; public Guid ClassGuid; public uint DevInst; public IntPtr Reserved; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct InstallParams {
        public int cbSize; public uint Flags; public uint FlagsEx; public IntPtr hwndParent;
        public IntPtr InstallMsgHandler; public IntPtr InstallMsgHandlerContext; public IntPtr FileQueue;
        public IntPtr ClassInstallReserved; public uint Reserved;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string DriverPath;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct DrvInfo {
        public int cbSize; public uint DriverType; public IntPtr Reserved;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Description;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string MfgName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string ProviderName;
        public System.Runtime.InteropServices.ComTypes.FILETIME DriverDate; public ulong DriverVersion;
    }

    const string S = "setupapi.dll";
    [DllImport(S, SetLastError = true)]
    static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid cls, IntPtr hwnd);
    [DllImport(S, SetLastError = true)]
    static extern IntPtr SetupDiCreateDeviceInfoList(IntPtr cls, IntPtr hwnd);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiOpenDeviceInfoW(IntPtr set, string id, IntPtr hwnd, uint flags, ref DevInfo dev);
    [DllImport(S, SetLastError = true)]
    static extern bool SetupDiDestroyDeviceInfoList(IntPtr set);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiSetDeviceRegistryPropertyW(IntPtr set, ref DevInfo dev, uint prop, byte[] buf, uint size);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiGetDeviceInstallParamsW(IntPtr set, IntPtr dev, ref InstallParams p);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiSetDeviceInstallParamsW(IntPtr set, IntPtr dev, ref InstallParams p);
    [DllImport(S, SetLastError = true)]
    static extern bool SetupDiBuildDriverInfoList(IntPtr set, IntPtr dev, uint type);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiEnumDriverInfoW(IntPtr set, IntPtr dev, uint type, uint index, ref DrvInfo drv);
    [DllImport(S, SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetupDiSetSelectedDriverW(IntPtr set, IntPtr dev, ref DrvInfo drv);
    [DllImport("newdev.dll", SetLastError = true)]
    static extern bool DiInstallDevice(IntPtr hwnd, IntPtr set, IntPtr dev, ref DrvInfo drv, uint flags, out bool reboot);

    const uint CLASSDRIVER = 1, ENUMSINGLEINF = 0x00010000, ALLOWEXCLUDEDDRVS = 0x800, SPDRP_CLASSGUID = 8;

    static void Check(bool ok, string what) {
        if (!ok) { var e = new Win32Exception(); throw new Exception(what + ": " + e.Message + " (0x" + e.NativeErrorCode.ToString("X") + ")"); }
    }

    static DrvInfo Find(IntPtr set, IntPtr dev, string inf, string model) {
        var p = new InstallParams(); p.cbSize = Marshal.SizeOf(typeof(InstallParams));
        Check(SetupDiGetDeviceInstallParamsW(set, dev, ref p), "read install settings");
        p.Flags |= ENUMSINGLEINF; p.DriverPath = inf;
        p.FlagsEx |= ALLOWEXCLUDEDDRVS;     // Windows hides this driver from manual selection
        Check(SetupDiSetDeviceInstallParamsW(set, dev, ref p), "choose " + inf);
        Check(SetupDiBuildDriverInfoList(set, dev, CLASSDRIVER), "list drivers");
        for (uint i = 0; ; i++) {
            var d = new DrvInfo(); d.cbSize = Marshal.SizeOf(typeof(DrvInfo));
            if (!SetupDiEnumDriverInfoW(set, dev, CLASSDRIVER, i, ref d)) break;
            if (d.Description == model) return d;
        }
        throw new Exception("\"" + model + "\" is not in " + inf);
    }

    public static string Look(string cls, string inf, string model) {
        var g = new Guid(cls);
        IntPtr set = SetupDiCreateDeviceInfoList(ref g, IntPtr.Zero);
        Check(set != new IntPtr(-1), "open the driver list");
        try { var d = Find(set, IntPtr.Zero, inf, model); return d.Description + " from " + d.ProviderName; }
        finally { SetupDiDestroyDeviceInfoList(set); }
    }

    public static bool Install(string id, string cls, string inf, string model) {
        IntPtr set = SetupDiCreateDeviceInfoList(IntPtr.Zero, IntPtr.Zero);
        Check(set != new IntPtr(-1), "open the device list");
        IntPtr ptr = IntPtr.Zero;
        try {
            var dev = new DevInfo(); dev.cbSize = Marshal.SizeOf(typeof(DevInfo));
            Check(SetupDiOpenDeviceInfoW(set, id, IntPtr.Zero, 0, ref dev), "open the PAD-5");
            byte[] name = System.Text.Encoding.Unicode.GetBytes(cls + "\0");
            Check(SetupDiSetDeviceRegistryPropertyW(set, ref dev, SPDRP_CLASSGUID, name, (uint)name.Length), "set the device type");
            bool done = false;
            try {
                dev.ClassGuid = new Guid(cls);
                ptr = Marshal.AllocHGlobal(dev.cbSize);
                Marshal.StructureToPtr(dev, ptr, false);
                var drv = Find(set, ptr, inf, model);
                Check(SetupDiSetSelectedDriverW(set, ptr, ref drv), "select the driver");
                bool reboot;
                Check(DiInstallDevice(IntPtr.Zero, set, ptr, ref drv, 0, out reboot), "install the driver");
                done = true;
                return reboot;
            } finally {
                if (!done) SetupDiSetDeviceRegistryPropertyW(set, ref dev, SPDRP_CLASSGUID, null, 0);
            }
        } finally {
            if (ptr != IntPtr.Zero) Marshal.FreeHGlobal(ptr);
            SetupDiDestroyDeviceInfoList(set);
        }
    }
}
'@

$usbDeviceClass = '{88BAE032-5A81-49f0-BC3D-A4FF138216D6}'
$inf = Join-Path $env:SystemRoot 'INF\winusb.inf'
$model = 'WinUsb Device'

try {
    $found = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_066F&PID_4200\*' })
    if ($found.Count -ne 1) { throw "Expected exactly one PAD-5 plugged in, found $($found.Count)." }
    $id = $found[0].InstanceId
    $service = (Get-PnpDeviceProperty -InstanceId $id -KeyName DEVPKEY_Device_Service).Data
    Say "Device: $($found[0].FriendlyName) [$id], current driver: $(if ($service) { $service } else { 'none' })"
    Say "Driver: $([Pad5Setup]::Look($usbDeviceClass, $inf, $model))"
    if ($DryRun) { Say 'Dry run: nothing was changed.'; exit 0 }
    if ($service -eq 'WinUSB') { Say 'Already set up.'; exit 0 }

    # Programs find a WinUSB device by an interface ID, which Microsoft says to put here
    $key = "HKLM:\SYSTEM\CurrentControlSet\Enum\$id\Device Parameters"
    if (-not (Test-Path -LiteralPath $key)) { New-Item -Path $key | Out-Null }
    New-ItemProperty -LiteralPath $key -Name DeviceInterfaceGUIDs -PropertyType MultiString `
        -Value @('{6E45736A-2B1B-4078-B772-B3AF2B6FDE1C}') -Force | Out-Null

    $reboot = [Pad5Setup]::Install($id, $usbDeviceClass, $inf, $model)
    Say "Installed.$(if ($reboot) { ' Windows asks for a restart.' })"
    exit 0
} catch {
    Say "FAILED: $($_.Exception.Message)"
    exit 1
}
