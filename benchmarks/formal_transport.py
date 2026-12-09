"""Bounded, single-peer loopback transport for benchmark control messages.

This module does not enable the formal CLI or attest execution readiness.
"""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import select
import socket
import struct
import subprocess
from contextlib import contextmanager
from threading import Lock
from time import monotonic


MAX_PAYLOAD = 16 * 1024
_HEADER = struct.Struct("!I")
_BOOTSTRAP = ("FORMAL_TRANSPORT_PORT", "FORMAL_TRANSPORT_SECRET")
_BINDINGS = ("session_id", "slot_id", "attempt_id", "channel_id")
_COMMON = ("kind", "request_id", "attempt_id", "channel_id")
_CASE = ("sequence", "case_id")
_DISPATCH = (*_CASE, "permit_id")
_REQUEST_FIELDS = {
    "hello": ("context",),
    "permit": _CASE,
    "resume": _CASE,
    "dispatch": _DISPATCH,
    "resume_dispatch": _DISPATCH,
    "outcome": (*_DISPATCH, "outcome", "boundary_stop"),
    "drain": _DISPATCH,
    "finish": ("attempted",),
}
_REPLY_FIELDS = {
    "hello": ("ready", ("monitoring_ready", "attempt_claimed", "context_verified", "ollama_version")),
    "permit": ("permit", _DISPATCH),
    "resume": ("permit", _DISPATCH),
    "dispatch": ("ready", _DISPATCH),
    "resume_dispatch": ("ready", _DISPATCH),
    "outcome": ("ack", _DISPATCH),
    "drain": ("drained", (*_DISPATCH, "completion_verified")),
    "finish": ("complete", ("attempted",)),
}


class TransportError(ValueError):
    """The control peer or its frame failed validation."""


def _require(condition):
    if not condition:
        raise TransportError("Invalid formal transport message.")


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _fields(message, *names):
    _require(type(message) is dict and message.keys() == set(names))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _reject_constant(_value):
    raise TransportError("Non-finite JSON number.")


def _encode(message):
    try:
        return json.dumps(
            message, allow_nan=False, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise TransportError("Invalid JSON message.") from exc


def _decode(payload):
    try:
        message = json.loads(
            payload.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject_constant,
        )
        _require(type(message) is dict)
        # Also reject numeric overflow and escaped lone surrogates anywhere in the frame.
        _encode(message)
        return message
    except (ValueError, RecursionError) as exc:
        raise TransportError("Invalid JSON frame.") from exc


def _deadline(timeout):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise TransportError("Invalid transport timeout.")
    return monotonic() + timeout


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Formal transport deadline expired.")
    return remaining


def _wait(sock, deadline, *, write=False):
    readable, writable, exceptional = select.select(
        [] if write else [sock], [sock] if write else [], [sock], _remaining(deadline),
    )
    _remaining(deadline)
    if exceptional:
        raise OSError("Formal transport socket failed.")
    if not (readable or writable):
        raise TimeoutError("Formal transport deadline expired.")


def _read_exact(sock, size, deadline):
    data = bytearray()
    while len(data) < size:
        _wait(sock, deadline)
        try:
            chunk = sock.recv(size - len(data))
        except BlockingIOError:
            continue
        if not chunk:
            raise ConnectionError("Formal transport peer disconnected.")
        data.extend(chunk)
    return data


def _receive(sock, deadline):
    size, = _HEADER.unpack(_read_exact(sock, _HEADER.size, deadline))
    _require(0 < size <= MAX_PAYLOAD)
    message = _decode(_read_exact(sock, size, deadline))
    _remaining(deadline)
    return message


def _send(sock, message, deadline):
    data = _encode(message)
    _require(0 < len(data) <= MAX_PAYLOAD)
    pending = memoryview(_HEADER.pack(len(data)) + data)
    while pending:
        _wait(sock, deadline, write=True)
        try:
            count = sock.send(pending)
        except BlockingIOError:
            continue
        if not count:
            raise ConnectionError("Formal transport peer disconnected.")
        pending = pending[count:]
    _remaining(deadline)


def _context_identity(context):
    _require(all(_identifier(context.get(key)) for key in _BINDINGS))
    _require(context.get("protocol_version") == "1.0")
    return hashlib.sha256(_encode(context)).hexdigest()


def _proof(secret, role, identity, runner_nonce, parent_nonce):
    transcript = _encode(["formal-tcp-v1", role, identity, runner_nonce, parent_nonce])
    return hmac.digest(secret, transcript, "sha256").hex()


def _authenticate(sock, secret, identity, deadline, *, parent):
    if parent:
        hello = _receive(sock, deadline)
        _fields(hello, "identity", "runner_nonce")
        _require(hello["identity"] == identity and _hex(hello["runner_nonce"], 64))
        runner_nonce = hello["runner_nonce"]
        parent_nonce = secrets.token_hex(32)
        _send(sock, {
            "parent_nonce": parent_nonce,
            "proof": _proof(secret, "parent", identity, runner_nonce, parent_nonce),
        }, deadline)
        reply = _receive(sock, deadline)
        _fields(reply, "proof")
        role = "runner"
    else:
        runner_nonce = secrets.token_hex(32)
        _send(sock, {"identity": identity, "runner_nonce": runner_nonce}, deadline)
        reply = _receive(sock, deadline)
        _fields(reply, "parent_nonce", "proof")
        parent_nonce = reply["parent_nonce"]
        _require(_hex(parent_nonce, 64))
        role = "parent"
    expected = _proof(secret, role, identity, runner_nonce, parent_nonce)
    _require(_hex(reply["proof"], 64) and hmac.compare_digest(reply["proof"], expected))
    if parent:
        _send(sock, {"proof": _proof(secret, "accepted", identity, runner_nonce, parent_nonce)}, deadline)
    else:
        _send(sock, {"proof": _proof(secret, "runner", identity, runner_nonce, parent_nonce)}, deadline)
        accepted = _receive(sock, deadline)
        _fields(accepted, "proof")
        expected = _proof(secret, "accepted", identity, runner_nonce, parent_nonce)
        _require(_hex(accepted["proof"], 64) and hmac.compare_digest(accepted["proof"], expected))


def _validate_request(request, identity, binding):
    _require(type(request) is dict and isinstance(request.get("kind"), str))
    kind = request["kind"]
    _require(kind in _REQUEST_FIELDS)
    _fields(request, *_COMMON, *_REQUEST_FIELDS[kind])
    _require(_hex(request["request_id"], 32))
    _require((request["attempt_id"], request["channel_id"]) == binding)
    if "sequence" in request:
        sequence = request["sequence"]
        _require(type(sequence) is int and 1 <= sequence <= 200)
        _require(request["case_id"] == f"intent-{sequence:03d}")
    if "permit_id" in request:
        _require(_identifier(request["permit_id"]))
    if kind == "hello":
        _require(type(request["context"]) is dict and _context_identity(request["context"]) == identity)
    if kind == "finish":
        _require(type(request["attempted"]) is int and request["attempted"] == 200)
    if kind == "outcome":
        outcome = request["outcome"]
        _fields(outcome, "status", "error_category", "classification_latency_ms", "predicted_intent")
        latency = outcome["classification_latency_ms"]
        _require(type(latency) in (int, float) and latency >= 0)
        _require(request["boundary_stop"] in (None, "consecutive_failures"))
        if outcome["status"] == "success":
            _require(outcome["predicted_intent"] in ("order", "refund", "product", "support"))
            _require(outcome["error_category"] is None)
        else:
            _require(outcome["status"] == "failure" and outcome["predicted_intent"] is None)
            _require(outcome["error_category"] in (
                "llm_disabled", "llm_unavailable", "llm_timeout", "llm_response_error", "llm_http_error",
                "classification_deadline",
            ))


def _validate_reply(reply, request):
    _require(type(reply) is dict and all(reply.get(key) == request[key] for key in _COMMON))
    kind = request["kind"]
    status = reply.get("status")
    success, fields = _REPLY_FIELDS[kind]
    if status == success:
        _fields(reply, *_COMMON, "status", *fields)
    elif status == "stop":
        _fields(reply, *_COMMON, "status", "reason")
        _require(_identifier(reply["reason"]))
    else:
        _fields(reply, *_COMMON, "status")
        _require(status == "pause" and kind in ("permit", "dispatch"))
    for key in ("sequence", "case_id", "permit_id", "attempted"):
        if key in reply:
            if key in request:
                _require(type(reply[key]) is type(request[key]) and reply[key] == request[key])
            else:
                _require(key == "permit_id" and _identifier(reply[key]))
    for key in ("monitoring_ready", "attempt_claimed", "context_verified", "completion_verified"):
        if key in reply:
            _require(type(reply[key]) is bool)
    if "ollama_version" in reply:
        _require(isinstance(reply["ollama_version"], str) and len(reply["ollama_version"]) <= 128)


class _Channel:
    def __init__(self, sock, context, identity):
        self._socket = sock
        self._identity = identity
        self._binding = context["attempt_id"], context["channel_id"]
        self._seen = set()
        self._pending = None
        self._closed = False

    def close(self):
        self._closed = True
        try:
            self._socket.close()
        finally:
            observer = getattr(self, "_close_observer", None)
            if observer is not None:
                _observe(observer, "connection", "closed" if self._socket.fileno() == -1 else "unconfirmed")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def _accept_request(self, request):
        _validate_request(request, self._identity, self._binding)
        request_id = request["request_id"]
        _require(request_id not in self._seen and len(self._seen) < 2048)
        self._seen.add(request_id)


class RunnerChannel(_Channel):
    """Runner side. Use exchange as the FormalControl callable."""

    def __init__(self, sock, context, identity):
        super().__init__(sock, context, identity)
        self._exchange_lock = Lock()

    def exchange(self, request, timeout):
        if not self._exchange_lock.acquire(blocking=False):
            self.close()
            raise TransportError("Concurrent formal transport request.")
        try:
            _require(not self._closed and self._pending is None)
            self._pending = request
            deadline = _deadline(timeout)
            self._accept_request(request)
            _send(self._socket, request, deadline)
            reply = _receive(self._socket, deadline)
            _validate_reply(reply, request)
            _remaining(deadline)
            self._pending = None
            return reply
        except BaseException:
            self.close()
            raise
        finally:
            self._exchange_lock.release()


class CoordinatorChannel(_Channel):
    """Parent side. Each receive must be followed by one correlated reply."""

    def receive(self, timeout):
        try:
            _require(not self._closed and self._pending is None)
            deadline = _deadline(timeout)
            request = _receive(self._socket, deadline)
            self._accept_request(request)
            _remaining(deadline)
            self._pending = request
            return request
        except BaseException:
            self.close()
            raise

    def reply(self, message, timeout):
        try:
            _require(not self._closed and self._pending is not None)
            deadline = _deadline(timeout)
            _validate_reply(message, self._pending)
            _send(self._socket, message, deadline)
            self._pending = None
        except BaseException:
            self.close()
            raise


def _observe(observer, stage, status):
    """Report fixed labels only. Observers must be nonblocking and cannot authorize messages."""
    if observer is not None:
        try:
            observer(stage, status)
        except Exception:
            pass


@contextmanager
def _observed_stage(observer, stage):
    _observe(observer, stage, "begin")
    try:
        yield
    except BaseException:
        _observe(observer, stage, "failed")
        raise
    else:
        _observe(observer, stage, "ok")


@contextmanager
def _observed_socket(sock, observer, name):
    try:
        with sock:
            yield sock
    finally:
        if observer is not None:
            _observe(observer, name, "closed" if sock.fileno() == -1 else "unconfirmed")


def connect_runner(context, *, timeout=5.0, verify_peer=None, observer=None):
    """Consume the bootstrap environment once and authenticate the live parent."""
    port_text, secret_text = (os.environ.pop(key, "") for key in _BOOTSTRAP)
    _require(port_text.isascii() and port_text.isdecimal() and len(port_text) <= 5)
    port = int(port_text)
    _require(1 <= port <= 65535 and _hex(secret_text, 64))
    deadline = _deadline(timeout)
    identity = _context_identity(context)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with _observed_stage(observer, "connect"):
            sock.settimeout(_remaining(deadline))
            sock.connect(("127.0.0.1", port))
        sock.setblocking(False)
        with _observed_stage(observer, "hmac"):
            _authenticate(sock, bytes.fromhex(secret_text), identity, deadline, parent=False)
        if verify_peer is not None:
            with _observed_stage(observer, "peer"):
                verify_peer(sock)
        if observer is not None:
            _remaining(deadline)
        channel = RunnerChannel(sock, context, identity)
        if observer is not None:
            channel._close_observer = observer
        return channel
    except BaseException:
        try:
            sock.close()
        finally:
            if observer is not None:
                _observe(observer, "connection", "closed" if sock.fileno() == -1 else "unconfirmed")
        raise


def _reap(child, timeout, observer=None):
    try:
        with _observed_stage(observer, "wait"):
            child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with _observed_stage(observer, "terminate"):
            child.terminate()
        try:
            with _observed_stage(observer, "wait_after_terminate"):
                child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with _observed_stage(observer, "kill"):
                child.kill()
            with _observed_stage(observer, "wait_after_kill"):
                child.wait(timeout=timeout)


@contextmanager
def launch_runner(argv, context, *, env, cwd=None, timeout=5.0, cleanup_timeout=1.0,
                  spawn=None, verify_peer=None, observer=None):
    """Own one child and its authenticated socket, with caller-supplied environment.

    The caller owns domain checks. This helper never starts a benchmark on its own.
    """
    _deadline(cleanup_timeout)
    deadline = _deadline(timeout)
    identity = _context_identity(context)
    secret = secrets.token_bytes(32)
    child = None
    conn = None
    connection_owned = False
    primary = None
    try:
        with _observed_stage(observer, "listener_create"):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        with _observed_socket(listener, observer, "listener"):
            if os.name == "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            with _observed_stage(observer, "listener_ready"):
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.setblocking(False)
            child_env = {key: value for key, value in env.items() if key.upper() not in _BOOTSTRAP}
            child_env.update(zip(_BOOTSTRAP, (str(listener.getsockname()[1]), secret.hex())))
            # The socket and secret are dedicated to this one launched child.
            try:
                with _observed_stage(observer, "spawn"):
                    if observer is not None:
                        _remaining(deadline)
                    if spawn is None:
                        child = subprocess.Popen(
                            argv, env=child_env, cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                        )
                    else:
                        child = spawn(argv, env=child_env, cwd=cwd)
            finally:
                child_env.clear()
            with _observed_stage(observer, "accept"):
                _wait(listener, deadline)
                conn, address = listener.accept()
        with _observed_socket(conn, observer, "connection"):
            connection_owned = True
            _require(address[0] == "127.0.0.1")
            conn.setblocking(False)
            with _observed_stage(observer, "hmac"):
                _authenticate(conn, secret, identity, deadline, parent=True)
            if verify_peer is not None:
                with _observed_stage(observer, "peer"):
                    verify_peer(child, conn)
            if observer is not None:
                _remaining(deadline)
            del secret
            with CoordinatorChannel(conn, context, identity) as channel:
                yield channel, child
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if observer is not None and conn is not None and not connection_owned:
            try:
                conn.close()
            except OSError:
                _observe(observer, "connection", "unconfirmed")
            else:
                _observe(observer, "connection", "closed" if conn.fileno() == -1 else "unconfirmed")
        if child is not None:
            try:
                try:
                    _reap(child, cleanup_timeout, observer)
                finally:
                    if spawn is not None:
                        with _observed_stage(observer, "handle_close"):
                            child.close()
            except (OSError, subprocess.TimeoutExpired) as exc:
                if primary is None:
                    raise
                primary.add_note(f"Formal runner cleanup failed: {type(exc).__name__}")

