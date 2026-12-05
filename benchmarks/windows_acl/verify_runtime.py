import ctypes
import json
import sys
from ctypes import wintypes
from pathlib import Path
import sqlite3
import httpx
import benchmarks.formal_execution
import benchmarks.formal_worker
import benchmarks.formal_launcher
import benchmarks.formal_fixture_worker
import benchmarks.formal_gpu_mapping
import benchmarks.formal_sampler_admission
import benchmarks.formal_independent_monitoring
import benchmarks.formal_request_drain

root = Path(sys.executable).resolve().parent
system = Path("C:/Windows").resolve()
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
kernel.GetCurrentProcess.restype = wintypes.HANDLE
kernel.GetModuleFileNameW.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
psapi.EnumProcessModules.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
modules = (wintypes.HMODULE * 1024)()
size = wintypes.DWORD()
if not psapi.EnumProcessModules(kernel.GetCurrentProcess(), modules, ctypes.sizeof(modules), ctypes.byref(size)) or size.value > ctypes.sizeof(modules):
    raise RuntimeError("Native module enumeration failed")
dlls = set()
for module in modules[:size.value // ctypes.sizeof(wintypes.HMODULE)]:
    name = ctypes.create_unicode_buffer(32768)
    if not 0 < kernel.GetModuleFileNameW(module, name, len(name)) < len(name):
        raise RuntimeError("Native module path unavailable")
    dlls.add(Path(name.value).resolve(strict=True))
inputs = {root / "python313._pth", Path(sys.executable), Path(__file__),
          root / "verify-runtime-acl.ps1", root / "verify-runtime-runner.ps1"}
inputs.add(root / 'authority.sid')
inputs.update(Path(p).resolve(strict=True) for p in sys.path)
inputs.update(Path(m.__file__).resolve(strict=True) for m in tuple(sys.modules.values()) if getattr(m, "__file__", None))
if (not sys.flags.isolated or not sys.flags.no_site or any(not p.is_relative_to(root) for p in inputs)
        or any(not (p.is_relative_to(root) or p.is_relative_to(system)) for p in dlls)):
    raise RuntimeError("Unexpected resolved runtime input")
runner = len(sys.argv) == 3 and sys.argv[2] == "runner"
if runner:
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    def deny(path, right):
        handle = kernel.CreateFileW(str(path), right, 7, None, 3, 0x02200000, None)
        if handle != ctypes.c_void_p(-1).value:
            kernel.CloseHandle(handle)
            raise RuntimeError(f"Unexpected access {right:#x}: {path}")
        if ctypes.get_last_error() != 5:
            raise ctypes.WinError(ctypes.get_last_error())
    for path in inputs | dlls:
        for right in (2, 4, 0x10000, 0x40000, 0x80000):
            deny(path, right)
    for parent in {parent for path in inputs | dlls for parent in path.parents}:
        deny(parent, 0x40)
        if parent != Path("C:/"):
            for right in (2, 4, 0x10000, 0x40000, 0x80000):
                deny(parent, right)
with Path(sys.argv[1]).open("x", encoding="utf-8") as file:
    json.dump({"runner_checked": runner, "input": sorted(map(str, inputs)), "dll": sorted(map(str, dlls))}, file)

