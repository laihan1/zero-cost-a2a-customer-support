"""Native lifetime and socket ownership checks for the isolated Windows Runner."""

import ctypes as c
from ctypes import wintypes as w
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import socket
import struct
import subprocess

from benchmarks.formal_attempt_store import ClaimError


class _StartupInfo(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        *[(name, w.DWORD) for name in (
            "x", "y", "width", "height", "columns", "rows", "fill", "flags",
        )],
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_bytes", c.c_void_p),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def _api(dll, name, result, *arguments):
    function = getattr(c.WinDLL(dll, use_last_error=True), name)
    function.argtypes = arguments
    function.restype = result
    return function


def _checked(function, *arguments):
    if not function(*arguments):
        raise c.WinError(c.get_last_error())


class WindowsRunner:
    """Retain the original credentialed process handle until exit is verified."""

    def __init__(self, info, executable):
        self.pid = info.pid
        self.executable = executable
        self._handle = info.process

    @classmethod
    def spawn(cls, argv, *, env, cwd, password):
        if os.name != "nt":
            raise ClaimError("Cross-account Runner requires Windows.")
        command = subprocess.list2cmdline(argv)
        if len(command.encode("utf-16-le")) >= 2048:
            raise ClaimError("Cross-account Runner command exceeds the Windows logon limit.")
        environment = c.create_unicode_buffer("\0".join(
            f"{key}={value}" for key, value in sorted(env.items(), key=lambda item: item[0].upper())
        ) + "\0")
        startup = _StartupInfo(cb=c.sizeof(_StartupInfo))
        info = _ProcessInfo()
        create = _api("advapi32", "CreateProcessWithLogonW", w.BOOL, w.LPCWSTR, w.LPCWSTR,
                      w.LPCWSTR, w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD, c.c_void_p,
                      w.LPCWSTR, c.POINTER(_StartupInfo), c.POINTER(_ProcessInfo))
        close = _api("kernel32", "CloseHandle", w.BOOL, w.HANDLE)
        try:
            _checked(create, "a2a_runner", ".", password, 0, argv[0], c.create_unicode_buffer(command),
                     0x400, environment, str(cwd), c.byref(startup), c.byref(info))
        finally:
            c.memset(environment, 0, c.sizeof(environment))
        close(info.thread)
        return cls(info, argv[0])

    def _wait(self, milliseconds):
        wait = _api("kernel32", "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        status = wait(self._handle, milliseconds)
        if status == 258:
            return None
        if status != 0:
            raise c.WinError(c.get_last_error())
        code = w.DWORD()
        read = _api("kernel32", "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
        _checked(read, self._handle, c.byref(code))
        return code.value

    def poll(self):
        return self._wait(0)

    def wait(self, timeout):
        code = self._wait(int(timeout * 1000))
        if code is None:
            raise subprocess.TimeoutExpired("isolated Windows Runner", timeout)
        return code

    def terminate(self):
        terminate = _api("kernel32", "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
        if not terminate(self._handle, 1):
            error = c.get_last_error()
            if self.poll() is None:
                raise c.WinError(error)

    kill = terminate

    def close(self):
        _checked(_api("kernel32", "CloseHandle", w.BOOL, w.HANDLE), self._handle)

    def identify(self, connection):
        """Bind the authenticated socket's exact TCP tuple to the retained process."""
        if self.poll() is not None:
            raise ClaimError("Windows Runner exited before its identity was verified.")
        times = [w.FILETIME() for _ in range(4)]
        read = _api("kernel32", "GetProcessTimes", w.BOOL, w.HANDLE, *[c.POINTER(w.FILETIME)] * 4)
        _checked(read, self._handle, *(c.byref(value) for value in times))
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        started = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks // 10)
        image = c.create_unicode_buffer(32768)
        size = w.DWORD(len(image))
        query = _api("kernel32", "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD,
                     w.LPWSTR, c.POINTER(w.DWORD))
        _checked(query, self._handle, 0, image, c.byref(size))
        if (Path(image.value).resolve(strict=True) != Path(self.executable)
                or started > datetime.now(UTC) or _socket_owner(connection) != self.pid
                or self.poll() is not None):
            raise ClaimError("Authenticated loopback peer differs from the live Windows Runner.")
        return {"pid": self.pid, "started_utc": started.isoformat(), "creation_filetime": ticks,
                "executable": self.executable}


def _socket_owner(connection):
    table = _api("iphlpapi", "GetExtendedTcpTable", w.DWORD, c.c_void_p, c.POINTER(w.DWORD),
                 w.BOOL, w.ULONG, c.c_int, w.ULONG)
    size = w.DWORD()
    # TCP_TABLE_OWNER_PID_CONNECTIONS includes established IPv4 connections.
    for _ in range(4):
        buffer = c.create_string_buffer(size.value) if size.value else None
        status = table(buffer, c.byref(size), False, socket.AF_INET, 4, 0)
        if status == 0 and buffer is not None:
            break
        if status != 122:
            raise OSError(status, "Windows TCP owner query failed.")
    else:
        raise ClaimError("Windows TCP owner table did not stabilize.")
    source, destination = connection.getpeername(), connection.getsockname()
    matches = []
    count, = struct.unpack_from("<I", buffer)
    for state, local, local_port, remote, remote_port, pid in struct.iter_unpack(
            "<6I", memoryview(buffer)[4:4 + count * 24]):
        local_endpoint = socket.inet_ntoa(struct.pack("<I", local)), socket.ntohs(local_port & 65535)
        remote_endpoint = socket.inet_ntoa(struct.pack("<I", remote)), socket.ntohs(remote_port & 65535)
        if state == 5 and local_endpoint == source and remote_endpoint == destination:
            matches.append(pid)
    if len(matches) != 1:
        raise ClaimError("Authenticated loopback peer has no unique Windows process owner.")
    return matches[0]
