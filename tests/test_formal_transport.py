import json
import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import pytest

from benchmarks import formal_intent_run as formal
from benchmarks import formal_transport as transport


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = {
    "protocol_version": "1.0",
    "session_id": "test-session",
    "slot_id": "round-1-4b",
    "attempt_id": "test-attempt",
    "channel_id": "test-channel",
    "expires_at_utc": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
}
CHILD = """
import json, os, socket, sys, time
from benchmarks import formal_intent_run as formal
from benchmarks import formal_transport as transport

context, mode = json.loads(sys.argv[1]), sys.argv[2]
if mode == 'wrong_secret':
    os.environ['FORMAL_TRANSPORT_SECRET'] = '0' * 64
if mode == 'wrong_binding':
    context['session_id'] = 'different-session'
if mode == 'no_connect':
    time.sleep(60)
try:
    with transport.connect_runner(context) as channel:
        assert 'FORMAL_TRANSPORT_SECRET' not in os.environ
        assert 'FORMAL_TRANSPORT_PORT' not in os.environ
        if mode == 'linger':
            time.sleep(60)
        elif mode != 'disconnect':
            control = formal.FormalControl(context, channel.exchange)
            assert control.ollama_version == '0.40.19'
            assert control.before_case(1, 'intent-001')
            assert not control.after_case({
                'case_id': 'intent-001', 'status': 'failure',
                'classification_latency_ms': 1.0, 'predicted_intent': None,
                'error_category': 'llm_timeout',
            })
            assert control.stop_reason == 'server_drain_unconfirmed'
except (OSError, ValueError):
    if mode not in ('wrong_secret', 'wrong_binding'):
        raise
"""


def launch(mode, **kwargs):
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    return transport.launch_runner(
        [sys.executable, "-B", "-c", CHILD, json.dumps(CONTEXT), mode],
        CONTEXT, env=env, cwd=ROOT, **kwargs,
    )


@contextmanager
def tcp_pair():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as runner:
            parent, _ = listener.accept()
            with parent:
                runner.setblocking(False)
                parent.setblocking(False)
                yield runner, parent


def request(kind="finish", **fields):
    return {
        "kind": kind, "request_id": uuid4().hex, "attempt_id": CONTEXT["attempt_id"],
        "channel_id": CONTEXT["channel_id"], **fields,
    }


@pytest.mark.parametrize(("mode", "stage"), [("wrong_secret", "hmac"), ("no_connect", "accept"),
                                             ("disconnect", "peer")])
def test_lifecycle_failure_and_cleanup_events(mode, stage):
    events = []

    def observer(name, status):
        events.append((name, status))
        # Diagnostics cannot replace the primary failure or skip cleanup.
        raise RuntimeError("unavailable observer")

    def verify_peer(*_):
        raise OSError("synthetic peer rejection")

    with pytest.raises((OSError, ValueError)):
        with launch(mode, timeout=1.5, observer=observer, verify_peer=verify_peer):
            pytest.fail("Unexpected authenticated handoff")
    assert ("listener_ready", "ok") in events
    assert ("spawn", "ok") in events
    assert (stage, "failed") in events
    assert ("listener", "closed") in events
    if stage != "accept":
        assert ("connection", "closed") in events
    else:
        assert ("terminate", "ok") in events
    assert all(set(event) <= {
        "listener_create", "listener_ready", "spawn", "listener", "accept", "hmac", "peer",
        "connection", "wait", "terminate", "wait_after_terminate", "begin", "ok", "closed", "failed",
    } for event in events)


def test_spawn_failure_reports_and_closes_listener():
    events = []

    def spawn(*_, **__):
        raise OSError("native spawn failed")

    with pytest.raises(OSError, match="native spawn failed"):
        with transport.launch_runner([], CONTEXT, env={}, spawn=spawn, observer=lambda *row: events.append(row)):
            pytest.fail("Unexpected native handoff")
    assert events[-2:] == [("spawn", "failed"), ("listener", "closed")]


def test_observed_socket_close_failure_preserves_failure():
    events = []

    class Unclosed:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            raise OSError("close failed")

        def fileno(self):
            return 10

    with pytest.raises(OSError, match="close failed"):
        with transport._observed_socket(Unclosed(), lambda *row: events.append(row), "connection"):
            pass
    assert events == [("connection", "unconfirmed")]


def test_owned_child_and_formal_control_round_trip():
    with launch("control") as (channel, child):
        assert child.poll() is None
        for kind, status, extra in (
            ("hello", "ready", dict(ollama_version="0.40.19", monitoring_ready=True,
                                    attempt_claimed=True, context_verified=True)),
            ("permit", "permit", {"permit_id": "permit-1"}),
            ("dispatch", "pause", {}),
            ("resume_dispatch", "ready", {}),
            ("outcome", "ack", {}),
            ("drain", "stop", {"reason": "server_drain_unconfirmed"}),
        ):
            body = channel.receive(3)
            assert body["kind"] == kind
            keys = ["kind", "request_id", "attempt_id", "channel_id"]
            if status in ("permit", "ready", "ack") and kind != "hello":
                keys.extend(key for key in ("sequence", "case_id", "permit_id") if key in body)
            channel.reply({**{key: body[key] for key in keys}, "status": status, **extra}, 3)
    assert child.returncode == 0
    with pytest.raises(formal.FormalControlError):
        formal.open_coordinator(CONTEXT)


@pytest.mark.parametrize("mode", ["wrong_secret", "wrong_binding"])
def test_rejects_unauthenticated_child(mode):
    with pytest.raises((transport.TransportError, ConnectionError)):
        with launch(mode):
            pytest.fail("Unauthenticated channel accepted")


@pytest.mark.parametrize("change", transport._BINDINGS)
def test_all_binding_fields_affect_authenticated_identity(change):
    assert transport._context_identity(CONTEXT) != transport._context_identity(
        {**CONTEXT, change: "different"},
    )


def test_parent_authentication_failure_consumes_bootstrap(monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2)
        monkeypatch.setenv("FORMAL_TRANSPORT_PORT", str(listener.getsockname()[1]))
        monkeypatch.setenv("FORMAL_TRANSPORT_SECRET", "a" * 64)

        def impostor():
            conn, _ = listener.accept()
            with conn:
                conn.setblocking(False)
                deadline = monotonic() + 2
                transport._receive(conn, deadline)
                transport._send(conn, {"parent_nonce": "b" * 64, "proof": "c" * 64}, deadline)

        peer = Thread(target=impostor)
        peer.start()
        try:
            with pytest.raises(transport.TransportError):
                transport.connect_runner(CONTEXT)
        finally:
            peer.join(3)
        assert not peer.is_alive()
        assert all(key not in os.environ for key in transport._BOOTSTRAP)
        with pytest.raises(transport.TransportError):
            transport.connect_runner(CONTEXT)


def test_authentication_transcript_cannot_be_replayed():
    identity = transport._context_identity(CONTEXT)
    secret = b"x" * 32
    nonce = "a" * 64
    proofs = []
    for exchange_number in range(2):
        with tcp_pair() as (runner, parent):
            def send_replay():
                deadline = monotonic() + 2
                transport._send(runner, {"identity": identity, "runner_nonce": nonce}, deadline)
                challenge = transport._receive(runner, deadline)
                proof = transport._proof(secret, "runner", identity, nonce, challenge["parent_nonce"])
                proofs.append(proof)
                transport._send(runner, {"proof": proofs[0]}, deadline)

            peer = Thread(target=send_replay)
            peer.start()
            try:
                if exchange_number == 0:
                    transport._authenticate(parent, secret, identity, monotonic() + 2, parent=True)
                else:
                    with pytest.raises(transport.TransportError):
                        transport._authenticate(parent, secret, identity, monotonic() + 2, parent=True)
            finally:
                peer.join(3)
            assert not peer.is_alive()
    assert proofs[0] != proofs[1]


def test_request_replay_closes_coordinator():
    with tcp_pair() as (runner, parent):
        channel = transport.CoordinatorChannel(parent, CONTEXT, transport._context_identity(CONTEXT))
        body = request(attempted=200)
        transport._send(runner, body, monotonic() + 2)
        assert channel.receive(2) == body
        channel.reply({**body, "status": "complete"}, 2)
        transport._receive(runner, monotonic() + 2)
        transport._send(runner, body, monotonic() + 2)
        with pytest.raises(transport.TransportError):
            channel.receive(2)
        assert parent.fileno() == -1


@pytest.mark.parametrize("body", [
    b'{"same":1,"same":2}', b'{"nested":{"same":1,"same":2}}', b'{"n":NaN}',
    b'{"n":1e10000}', b'{"s":"\\ud800"}', b'{"x":"\xff"}', b'[1]', b'{', b'{}',
])
def test_rejects_malformed_json(body):
    with tcp_pair() as (runner, parent):
        runner.sendall(transport._HEADER.pack(len(body)) + body)
        channel = transport.CoordinatorChannel(parent, CONTEXT, transport._context_identity(CONTEXT))
        with pytest.raises(transport.TransportError):
            channel.receive(1)
        assert parent.fileno() == -1


@pytest.mark.parametrize("size", [0, transport.MAX_PAYLOAD + 1])
def test_rejects_invalid_frame_size_before_reading_body(size):
    with tcp_pair() as (runner, parent):
        runner.sendall(transport._HEADER.pack(size))
        channel = transport.CoordinatorChannel(parent, CONTEXT, transport._context_identity(CONTEXT))
        with pytest.raises(transport.TransportError):
            channel.receive(1)
        assert parent.fileno() == -1


@pytest.mark.parametrize("data", [b"\x00", transport._HEADER.pack(10) + b"{"])
def test_incomplete_header_or_body_expires_and_closes(data):
    with tcp_pair() as (runner, parent):
        runner.sendall(data)
        channel = transport.CoordinatorChannel(parent, CONTEXT, transport._context_identity(CONTEXT))
        with pytest.raises(TimeoutError):
            channel.receive(0.1)
        assert parent.fileno() == -1


def test_slow_header_and_body_share_exchange_deadline():
    with tcp_pair() as (runner, parent):
        ready = Event()
        errors = []

        def trickle():
            try:
                body = transport._receive(parent, monotonic() + 2)
                reply = transport._encode({**body, "status": "complete"})
                ready.set()
                for byte in transport._HEADER.pack(len(reply)) + reply:
                    parent.send(bytes((byte,)))
                    if finished.wait(0.035):
                        break
            except ConnectionError:
                pass
            except BaseException as exc:
                errors.append(exc)

        finished = Event()
        peer = Thread(target=trickle)
        peer.start()
        channel = transport.RunnerChannel(runner, CONTEXT, transport._context_identity(CONTEXT))
        start = monotonic()
        try:
            with pytest.raises(TimeoutError):
                channel.exchange(request(attempted=200), 0.3)
            assert monotonic() - start < 1.5
            assert ready.is_set()
            assert runner.fileno() == -1
        finally:
            finished.set()
            peer.join(3)
        assert not peer.is_alive()
        assert not errors


def test_blocked_socket_write_obeys_deadline():
    with tcp_pair() as (runner, parent):
        runner.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        before = monotonic()
        deadline = before + 0.2
        with pytest.raises(TimeoutError):
            while True:
                transport._send(runner, {"data": "x" * 16000}, deadline)
        assert monotonic() - before < 1.5


@pytest.mark.parametrize("field,value", [
    ("request_id", "f" * 32), ("attempt_id", "other"), ("channel_id", "other"),
    ("kind", "permit"), ("attempted", 200.0), ("extra", True),
])
def test_reply_correlation_and_exact_schema(field, value):
    with tcp_pair() as (runner, parent):
        body = request(attempted=200)
        transport._send(parent, {**body, "status": "complete", field: value}, monotonic() + 2)
        channel = transport.RunnerChannel(runner, CONTEXT, transport._context_identity(CONTEXT))
        with pytest.raises(transport.TransportError):
            channel.exchange(body, 1)
        assert runner.fileno() == -1


def test_disconnection_and_owned_process_cleanup():
    with launch("disconnect") as (channel, child):
        with pytest.raises(ConnectionError):
            channel.receive(2)
    assert child.returncode == 0


def test_stuck_child_is_terminated_on_exit():
    with launch("linger", cleanup_timeout=0.15) as (_, child):
        assert child.poll() is None
    assert child.returncode is not None


def test_bootstrap_timeout_cleans_owned_child(monkeypatch):
    children = []
    popen = subprocess.Popen

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(transport.subprocess, "Popen", track)
    with pytest.raises(TimeoutError):
        with launch("no_connect", timeout=0.2, cleanup_timeout=0.15):
            pytest.fail("Unconnected child accepted")
    (child,) = children
    assert child.poll() is not None

