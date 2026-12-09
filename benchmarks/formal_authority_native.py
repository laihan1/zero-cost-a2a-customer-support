"""Read-only Windows host and adapter observations for the Authority."""

import ctypes as c
from ctypes import wintypes as w
from datetime import datetime
import os
from pathlib import Path
import subprocess
from uuid import UUID

from benchmarks.compare_intent_runs import _strict_json
from benchmarks.formal_attempt_store import ClaimError


class _Adapter(c.Structure):
    _fields_ = [
        ("name", w.WCHAR * 128), ("vendor", w.UINT), ("device", w.UINT),
        ("subsystem", w.UINT), ("revision", w.UINT), ("dedicated", c.c_size_t),
        ("system", c.c_size_t), ("shared", c.c_size_t), ("low", w.DWORD), ("high", w.LONG),
    ]


def _com(instance, slot, result, *args):
    table = c.cast(instance, c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(result, c.c_void_p, *args)(table[slot])


def _adapter(gpu_identity, system):
    create = c.WinDLL(str(system / "dxgi.dll")).CreateDXGIFactory
    create.argtypes = (c.c_void_p, c.POINTER(c.c_void_p))
    create.restype = c.c_long
    iid = c.create_string_buffer(UUID("7b7166ec-21c7-44ae-b21a-c9ae321ae369").bytes_le)
    factory = c.c_void_p()
    if create(iid, c.byref(factory)) != 0:
        raise ClaimError("DXGI factory unavailable.")
    matches = []
    try:
        enumerate_adapter = _com(factory, 7, c.c_long, w.UINT, c.POINTER(c.c_void_p))
        for index in range(32):
            adapter = c.c_void_p()
            status = enumerate_adapter(factory, index, c.byref(adapter))
            if status & 0xffffffff == 0x887A0002:
                break
            if status != 0:
                raise ClaimError("DXGI adapter enumeration failed.")
            try:
                desc = _Adapter()
                if _com(adapter, 8, c.c_long, c.POINTER(_Adapter))(adapter, c.byref(desc)) != 0:
                    raise ClaimError("DXGI adapter description unavailable.")
                identity = dict(vendor=f"{desc.vendor:04X}", device=f"{desc.device:04X}",
                                subsystem=f"{desc.subsystem:08X}")
                if all(identity[key] == gpu_identity[key] for key in identity):
                    matches.append(dict(**identity, name=desc.name, dedicated_bytes=desc.dedicated,
                                        luid=f"0x{desc.high & 0xffffffff:08X}_0x{desc.low:08X}"))
            finally:
                _com(adapter, 2, w.ULONG)(adapter)
        else:
            raise ClaimError("DXGI adapter enumeration did not end.")
    finally:
        _com(factory, 2, w.ULONG)(factory)
    if len(matches) != 1:
        raise ClaimError("The approved DXGI adapter did not resolve uniquely.")
    return matches[0]


def powershell(command, *arguments):
    system = Path(os.environ["SystemRoot"]).resolve(strict=True) / "System32"
    # Use environment values for data so paths and names cannot alter the command.
    env = {key: os.environ[key] for key in ("SystemRoot", "TEMP", "TMP") if key in os.environ}
    env.update({f"A2A_ARG_{i}": str(value) for i, value in enumerate(arguments)})
    output = subprocess.run(
        [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile", "-NonInteractive",
         "-Command", "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + command],
        check=True, timeout=3, cwd=system, env=env, capture_output=True,
    )
    return _strict_json(output.stdout, "Windows Authority observation")


def observe_current(proposal):
    """Re-observe the approved hardware without querying or loading any model."""
    system = Path(os.environ["SystemRoot"]).resolve(strict=True) / "System32"
    gpu = _adapter(proposal["gpu"], system)
    current = powershell(
        "$g=@(Get-CimInstance Win32_VideoController | Where-Object PNPDeviceID -CEQ $env:A2A_ARG_0);"
        "if($g.Count -ne 1){throw 'Approved PCI device not unique'};"
        "$o=Get-CimInstance Win32_OperatingSystem;"
        "$c=Get-CimInstance Win32_Processor;"
        "$b=$o.LastBootUpTime.ToUniversalTime().ToString('o');"
        "$p=(& (Join-Path $env:SystemRoot 'System32/powercfg.exe') /getactivescheme | Out-String).Trim();"
        "if($LASTEXITCODE -ne 0){throw 'Power plan unavailable'};"
        "@{host=$env:COMPUTERNAME;pci=$g[0].PNPDeviceID;driver=$g[0].DriverVersion;boot_utc=$b;"
        "power=$p;cpu=$c.Name;os=@{Caption=$o.Caption;Version=$o.Version;BuildNumber=$o.BuildNumber;"
        "TotalVisibleMemorySize=$o.TotalVisibleMemorySize}}|ConvertTo-Json -Compress",
        proposal["pci"],
    )
    if datetime.fromisoformat(current["boot_utc"]) == datetime.fromisoformat(proposal["boot_utc"]):
        current["boot_utc"] = proposal["boot_utc"]
    return {**current, "gpu": gpu, "current_luid": gpu["luid"]}
