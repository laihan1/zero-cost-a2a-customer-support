"""Native lifetime and socket ownership checks for the isolated Windows Runner."""

import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import socket
import struct
import subprocess
from types import SimpleNamespace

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

class _ProcessEntry(c.Structure):
    _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                ("heap", c.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                ("image", w.WCHAR * 260)]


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

    @classmethod
    def from_spawned_process(cls, process, executable):
        """Borrow the creation handle. Its lifetime is owned by Popen."""
        handle = process._handle
        pid = _api("kernel32", "GetProcessId", w.DWORD, w.HANDLE)(handle)
        if not pid or pid != process.pid:
            raise ClaimError("Windows creation handle does not match the spawned PID.")
        return cls(SimpleNamespace(process=handle, pid=pid), executable)

    @contextmanager
    def isolated_cleanup_handle(self):
        """Duplicate the creation handle with query, synchronize and terminate rights."""
        current = _api("kernel32", "GetCurrentProcess", w.HANDLE)()
        handle = w.HANDLE()
        duplicate = _api("kernel32", "DuplicateHandle", w.BOOL, w.HANDLE, w.HANDLE, w.HANDLE,
                         c.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD)
        _checked(duplicate, current, self._handle, current, c.byref(handle), 0x101001, False, 0)
        retained = WindowsRunner(SimpleNamespace(process=handle, pid=self.pid), self.executable)
        try:
            yield retained
        finally:
            retained.close()

    def close(self):
        _checked(_api("kernel32", "CloseHandle", w.BOOL, w.HANDLE), self._handle)

    @classmethod
    @contextmanager
    def existing(cls, pid):
        """Retain a query-only handle to an existing local process."""
        if os.name != "nt" or type(pid) is not int or not 0 < pid <= 0xffffffff:
            raise ClaimError("Invalid Windows process identity.")
        open_process = _api("kernel32", "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        handle = open_process(0x1000 | 0x100000, False, pid)
        if not handle:
            raise c.WinError(c.get_last_error())
        process = cls(SimpleNamespace(process=handle, pid=pid), None)
        try:
            yield process
        finally:
            process.close()

    def observe(self):
        """Read the native identity and parent while the same process is alive."""
        identity = self._identity()
        parent = _parent_pid(self.pid)
        if self.poll() is not None:
            raise ClaimError("Windows process exited during identity observation.")
        return {**identity, "parent_pid": parent}

    def _identity(self):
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
        executable = str(Path(image.value).resolve(strict=True))
        if ((self.executable is not None and Path(executable) != Path(self.executable))
                or started > datetime.now(UTC) or self.poll() is not None):
            raise ClaimError("Authenticated loopback peer differs from the live Windows Runner.")
        return {"pid": self.pid, "started_utc": started.isoformat(), "creation_filetime": ticks,
                "executable": executable}

    def user_sid(self):
        token = w.HANDLE()
        open_token = _api("advapi32", "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
        info = _api("advapi32", "GetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, c.c_void_p,
                    w.DWORD, c.POINTER(w.DWORD))
        convert = _api("advapi32", "ConvertSidToStringSidW", w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
        _checked(open_token, self._handle, 0x0008, c.byref(token))
        try:
            size = w.DWORD()
            info(token, 1, None, 0, c.byref(size))
            if not 0 < size.value <= 65536:
                raise ClaimError("Unable to query the peer process account.")
            user = c.create_string_buffer(size.value)
            _checked(info, token, 1, user, size.value, c.byref(size))
            sid = w.LPWSTR()
            _checked(convert, c.cast(user, c.POINTER(c.c_void_p))[0], c.byref(sid))
            try:
                return sid.value
            finally:
                _api("kernel32", "LocalFree", w.HANDLE, w.HANDLE)(c.cast(sid, w.HANDLE))
        finally:
            _checked(_api("kernel32", "CloseHandle", w.BOOL, w.HANDLE), token)

    def identify(self, connection, *, exclusive=False):
        """Bind the authenticated socket's exact TCP tuple to the retained process."""
        identity = self._identity()
        if _socket_owner(connection, exclusive=exclusive) != self.pid or self.poll() is not None:
            raise ClaimError("Authenticated loopback peer differs from the live Windows Runner.")
        return identity


def _parent_pid(pid):
    snapshot = _api("kernel32", "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)(2, 0)
    if snapshot == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        args = (w.HANDLE, c.POINTER(_ProcessEntry))
        first = _api("kernel32", "Process32FirstW", w.BOOL, *args)
        following = _api("kernel32", "Process32NextW", w.BOOL, *args)
        entry = _ProcessEntry(size=c.sizeof(_ProcessEntry))
        found = first(snapshot, c.byref(entry))
        while found:
            if entry.pid == pid:
                return entry.parent
            found = following(snapshot, c.byref(entry))
        if c.get_last_error() != 18:
            raise c.WinError(c.get_last_error())
        raise ClaimError("Process is missing from the native parent snapshot.")
    finally:
        _checked(_api("kernel32", "CloseHandle", w.BOOL, w.HANDLE), snapshot)


def _windows_tcp_rows(table_class):
    table = _api("iphlpapi", "GetExtendedTcpTable", w.DWORD, c.c_void_p, c.POINTER(w.DWORD),
                 w.BOOL, w.ULONG, c.c_int, w.ULONG)
    size = w.DWORD()
    for _ in range(4):
        buffer = c.create_string_buffer(size.value) if size.value else None
        status = table(buffer, c.byref(size), False, socket.AF_INET, table_class, 0)
        if status == 0 and buffer is not None:
            break
        if status != 122:
            raise OSError(status, "Windows TCP owner query failed.")
    else:
        raise ClaimError("Windows TCP owner table did not stabilize.")
    count, = struct.unpack_from("<I", buffer)
    for state, local, local_port, remote, remote_port, pid in struct.iter_unpack("<6I", memoryview(buffer)[4:4 + count * 24]):
        local_endpoint = socket.inet_ntoa(struct.pack("<I", local)), socket.ntohs(local_port & 65535)
        remote_endpoint = socket.inet_ntoa(struct.pack("<I", remote)), socket.ntohs(remote_port & 65535)
        yield state, local_endpoint, remote_endpoint, pid


def _socket_owner(connection, *, exclusive=False):
    source, destination = connection.getpeername(), connection.getsockname()
    matches = []
    peers = 0
    for state, local_endpoint, remote_endpoint, pid in _windows_tcp_rows(4):
        if state == 5 and local_endpoint == source:
            peers += 1
            if remote_endpoint == destination:
                matches.append(pid)
    if len(matches) != 1 or (exclusive and peers != 1):
        raise ClaimError("Authenticated loopback peer has no unique Windows process owner.")
    return matches[0]


def loopback_listener_pid(port):
    """Find the unique native PID listening at a specific IPv4 loopback port."""
    owners = [pid for state, local, _, pid in _windows_tcp_rows(3)
              if state == 2 and local == ("127.0.0.1", port)]
    if len(owners) != 1:
        raise ClaimError("Inference port has no unique loopback listener.")
    return owners[0]


def verify_authority_socket(connection, expected_sid):
    """Authenticate the coordinator's Windows account on this established TCP tuple."""
    pid = _socket_owner(connection)
    with WindowsRunner.existing(pid) as authority:
        if authority.user_sid() != expected_sid or _socket_owner(connection) != pid or authority.poll() is not None:
            raise ClaimError("Coordinator socket is not owned by the protected Authority account.")
