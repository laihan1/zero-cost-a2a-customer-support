"""Validate and seal simulated request-specific completion observations."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from time import monotonic

import httpx

from benchmarks.compare_intent_runs import EvidenceError, TrustRequest, _Reader
from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_completion_observation import (
    ObservedProcess, _FixtureHTTPTransport, _InjectedDiagnosticInterruption, _ORIGIN, _REQUEST_ID_HEADER,
    _diagnostic_payload, _native_observation, _seal, isolated_loopback_chat_grant,
)
from benchmarks.formal_intent_run import matches
from benchmarks.formal_monitor import _number, _process
from benchmarks.formal_windows_runner import WindowsRunner


_SCOPE = ("session_id", "attempt_id", "channel_id")
_BINDING = (*_SCOPE, "request_id", "server", "child")
_DISPATCH_FIELDS = {*_BINDING, "dispatched_at"}
_TERMINAL_FIELDS = {*_BINDING, "event", "ended_at", "observed_at"}
_MAX_DRAIN_SECONDS = 30
_TIMEOUT_PAYLOAD_SHA256 = "60af8184cdcf75c0c0eb80d0628155519798e6f26ef6c5c291d074042f3c419a"
_FIXTURE_WORKER = "import sys; sys.stdin.buffer.readline(); sys.stdin.buffer.read()"


def verify_simulated_drain(context, dispatch, events, *, timed_out_at, checked_at):
    """Require one matching server terminal event on the Authority's monotonic clock."""
    if (not isinstance(context, dict) or not isinstance(dispatch, dict)
            or dispatch.keys() != _DISPATCH_FIELDS
            or any(not matches(r"[A-Za-z0-9_-]{1,128}", dispatch[key]) for key in (*_SCOPE, "request_id"))
            or any(dispatch[key] != context.get(key) for key in _SCOPE)):
        raise ClaimError("Invalid simulated dispatch binding.")
    try:
        server, child = (_process(dispatch[key]) for key in ("server", "child"))
        if (child.pid == server.pid or child.parent_pid != server.pid
                or datetime.fromisoformat(child.started_utc) < datetime.fromisoformat(server.started_utc)):
            raise ValueError("Unattributed inference child.")
    except (TypeError, ValueError) as exc:
        raise ClaimError("Invalid simulated inference process identity.") from exc
    if (not isinstance(events, (tuple, list))
            or any(not isinstance(row, dict) or row.keys() != _TERMINAL_FIELDS for row in events)):
        raise ClaimError("Malformed simulated terminal evidence.")
    matching = [row for row in events if row["request_id"] == dispatch["request_id"]]
    if len(matching) != 1:
        raise ClaimError("Missing or ambiguous simulated request termination.")
    event = matching[0]
    if (any(event[key] != dispatch[key] for key in _BINDING)
            or event["event"] not in ("generation_ended", "generation_cancelled")):
        raise ClaimError("Terminal evidence differs from the simulated request or process identity.")
    times = (dispatch["dispatched_at"], timed_out_at, event["ended_at"], event["observed_at"], checked_at)
    if (not all(_number(value) for value in times)
            or not times[0] <= times[1] <= times[2] <= times[3] <= times[4]
            or checked_at - timed_out_at > _MAX_DRAIN_SECONDS):
        raise ClaimError("Simulated request drain time is invalid or outside the 30-second limit.")
    return {
        "origin": "isolated_offline_verification",
        "scope": {key: dispatch[key] for key in _SCOPE},
        "drain": {"request_id": dispatch["request_id"], "server": asdict(server), "child": asdict(child),
                  "elapsed_seconds": checked_at - timed_out_at, "event": event["event"]},
        "timing": dict(zip(("dispatched_at", "timed_out_at", "ended_at", "observed_at", "checked_at"), times)),
    }


def seal_simulated_drain(ledger, context, dispatch, events, *, timed_out_at, checked_at):
    """Publish only a verified isolated observation under the existing Authority root."""
    if not isinstance(ledger, AuthorityLedger):
        raise ClaimError("A protected Authority ledger is required.")
    document = verify_simulated_drain(context, dispatch, events, timed_out_at=timed_out_at, checked_at=checked_at)
    identity = sha256(json_bytes([document["scope"], document["drain"]["request_id"]]))
    name = f"isolated-drain-{identity}.json"
    payload = json_bytes(document)
    publish(ledger.path.parent / name, payload)
    return {"path": name, "size_bytes": len(payload), "sha256": sha256(payload)}


@dataclass(frozen=True)
class SimulatedProcessHandle:
    """Fixture values for observations a retained native handle would supply."""

    process: ObservedProcess
    active_request_ids: tuple[str, ...]
    active_observed_at: float
    termination_requested_at: float
    exit_confirmed_at: float
    wait_signaled: bool
    exit_code: int


def _timeout_document(ledger, reference):
    if not isinstance(ledger, AuthorityLedger):
        raise ClaimError("server_drain_unconfirmed")
    try:
        reader = _Reader(ledger.path.parent)
        document = json.loads(reader.artifact(reference, "simulated client timeout"))
        grant = document["grant"]
        attribution = document["attribution"]
        identity = sha256(json_bytes([grant["execution_commit"], grant["session_id"], grant["item_id"]]))
        if (reference["path"] != f"isolated-chat-{identity}-client_timeout.json"
                or document["origin"] != _ORIGIN or document["status"] != "client_timeout"
                or document["response_sha256"] is not None or grant["kind"] != "simulated_chat_authorization"
                or grant["item_id"] != attribution["request_id"]
                or document["model_digest"] != attribution["model_digest"]):
            raise ValueError("Not a matching Authority timeout.")
        dispatch = json.loads(reader.read(f"isolated-chat-{identity}-dispatch.json"))
        if dispatch != {key: document[key] for key in ("origin", "grant", "model", "model_digest", "monitoring_id")}:
            raise ValueError("Timeout differs from the reserved exchange.")
        original = TrustRequest(**{**grant, "artifacts": tuple(map(tuple, grant["artifacts"]))})
        if not ledger.verify_simulated_chat_consumption(original):
            raise ValueError("Original simulated chat grant was not consumed.")
        return document, identity
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise ClaimError("server_drain_unconfirmed") from exc


def _termination_grant(document, reference, authorization_id):
    grant = document["grant"]
    if (not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", authorization_id)
            or authorization_id.casefold() == grant["authorization_id"].casefold()):
        raise ClaimError("server_drain_unconfirmed")
    return TrustRequest(
        "simulated_termination_authorization", grant["session_id"], grant["execution_commit"],
        authorization_id, grant["item_id"], reference["sha256"],
        ((reference["path"], reference["sha256"]),),
        mapping_supplement_sha256=grant["mapping_supplement_sha256"],
        mapping_proposal_sha256=grant["mapping_proposal_sha256"],
    )


def simulated_termination_grant(ledger, timeout_reference, *, authorization_id):
    """Bind a separate fixture grant to the exact protected timeout bytes."""
    document, _ = _timeout_document(ledger, timeout_reference)
    return _termination_grant(document, timeout_reference, authorization_id)


def seal_simulated_process_exit(ledger, timeout_reference, grant, handle, *, checked_at):
    """Accept only mock native exit evidence; never signal or open an OS process."""
    document, identity = _timeout_document(ledger, timeout_reference)
    if (not isinstance(grant, TrustRequest)
            or grant != _termination_grant(document, timeout_reference, grant.authorization_id)
            or type(handle) is not SimulatedProcessHandle
            or not isinstance(handle.process, ObservedProcess)
            or asdict(handle.process) != document["attribution"]["child"]
            or handle.active_request_ids != (grant.item_id,)):
        raise ClaimError("server_drain_unconfirmed")
    times = (document["observed_at"], handle.termination_requested_at, handle.exit_confirmed_at, checked_at)
    if (not all(_number(value) for value in (*times, handle.active_observed_at))
            or handle.active_observed_at != handle.termination_requested_at
            or not times[0] <= times[1] <= times[2] <= times[3]
            or checked_at - times[0] > _MAX_DRAIN_SECONDS):
        raise ClaimError("server_drain_unconfirmed")
    if not ledger.consume(grant):
        raise ClaimError("server_drain_unconfirmed")
    if handle.wait_signaled is not True or type(handle.exit_code) is not int or not 0 <= handle.exit_code <= 0xffffffff:
        raise ClaimError("server_drain_unconfirmed")
    path = f"isolated-exit-{identity}.json"
    try:
        return _seal(ledger, path, {
            "origin": _ORIGIN, "status": "original_process_exit_confirmed", "warm_attempt_invalid": True,
            "timeout": timeout_reference, "authorization_id": grant.authorization_id,
            "request_id": grant.item_id, "mock_handle": asdict(handle), "checked_at": checked_at,
            "elapsed_seconds": checked_at - times[0],
        })
    except (OSError, ValueError) as exc:
        raise ClaimError("server_drain_unconfirmed") from exc


def isolated_timeout_grant(*, port, **scope):
    if not 1 <= port <= 65535 or port == 11434 or scope.get("model") != "qwen3:4b":
        raise ClaimError("Timeout fixture requires the fixed 4B payload and an isolated port.")
    grant = isolated_loopback_chat_grant(port=port, **scope)
    return replace(grant, artifacts=tuple(
        (key, _TIMEOUT_PAYLOAD_SHA256 if key == "chat-request" else value) for key, value in grant.artifacts
    ) + (("isolated-timeout-fixture", _TIMEOUT_PAYLOAD_SHA256),))


def isolated_conditional_termination_grant(chat, *, authorization_id):
    """Approve one isolated termination in advance, conditional on the later sealed event."""
    if (chat.kind != "simulated_chat_authorization"
            or dict(chat.artifacts).get("isolated-timeout-fixture") != _TIMEOUT_PAYLOAD_SHA256
            or authorization_id.casefold() == chat.authorization_id.casefold()):
        raise ClaimError("server_drain_unconfirmed")
    binding = sha256(json_bytes(asdict(chat)))
    return replace(chat, kind="isolated_conditional_termination_authorization", authorization_id=authorization_id,
                   index_sha256=binding, artifacts=(("isolated-timeout-dispatch", binding),))


class _DisposableWork:
    """One worker owned by this Authority, with a private pipe and no work listener."""

    def __init__(self, stack, request_id):
        executable = str(Path(sys.executable).resolve(strict=True))
        self.process = subprocess.Popen([executable, "-I", "-B", "-c", _FIXTURE_WORKER], stdin=subprocess.PIPE)
        stack.callback(self._finish)
        creation = WindowsRunner.from_spawned_process(self.process, executable)
        self.handle = stack.enter_context(creation.isolated_cleanup_handle())
        self.identity = _native_observation(self.handle)
        if self.identity.identity.parent_pid != os.getpid():
            raise ClaimError("server_drain_unconfirmed")
        self.request_id = request_id
        self.process.stdin.write(request_id.encode("ascii") + b"\n")
        self.process.stdin.flush()

    def _finish(self):
        self.process.stdin.close()
        self.process.wait(timeout=3)

    def verify(self, request_id):
        if (request_id != self.request_id or self.process.stdin.closed or self.handle.poll() is not None
                or _native_observation(self.handle) != self.identity):
            raise ClaimError("server_drain_unconfirmed")


class _IsolatedInterruption:
    def __init__(self, stack, monitor, request_id, active, *, clock=monotonic):
        self.stack, self.monitor, self.request_id, self.active = stack, monitor, request_id, active
        self.clock = clock
        self.work = None
        self.at = None

    def arm(self, request):
        if (request.headers.get(_REQUEST_ID_HEADER) != self.request_id
                or sha256(request.content) != _TIMEOUT_PAYLOAD_SHA256 or not self.active(self.request_id)):
            return False
        self.work = _DisposableWork(self.stack, self.request_id)
        return self.active(self.request_id)

    def interrupt(self, stream):
        self.work.verify(self.request_id)
        if not self.active(self.request_id) or not self.monitor.exchange_allowed():
            raise ClaimError("server_drain_unconfirmed")
        self.at = self.clock()
        self.monitor.sampler_failed("diagnostic_drain_required")
        stream.shutdown(socket.SHUT_RDWR)


def _settle_isolated_exit(ledger, chat, termination, trigger, event, reference):
    """Verify a retained native exit without extending the interruption deadline."""
    work = trigger.work
    deadline = trigger.at + _MAX_DRAIN_SECONDS
    if (termination is None
            or termination != isolated_conditional_termination_grant(chat, authorization_id=termination.authorization_id)
            or event["runner"] != asdict(work.identity) or not trigger.active(chat.item_id)):
        raise ClaimError("server_drain_unconfirmed")
    work.verify(chat.item_id)
    if (trigger.clock() >= deadline
            or _Reader(ledger.path.parent).artifact(reference, "isolated timeout") != json_bytes(event)
            or not ledger.consume_isolated_termination(termination, reference)):
        raise ClaimError("server_drain_unconfirmed")
    work.verify(chat.item_id)
    issued = trigger.clock()
    if issued >= deadline or not trigger.active(chat.item_id):
        raise ClaimError("server_drain_unconfirmed")
    work.handle.terminate()
    remaining = deadline - trigger.clock()
    if remaining < 0:
        raise ClaimError("server_drain_unconfirmed")
    code = work.handle.wait(remaining)
    confirmed = trigger.clock()
    if not 0 <= confirmed - trigger.at <= _MAX_DRAIN_SECONDS or type(code) is not int or not 0 <= code <= 0xffffffff:
        raise ClaimError("server_drain_unconfirmed")
    return {"status": "original_process_exit_confirmed", "warm_attempt_invalid": True,
            "authorization_id": termination.authorization_id, "exit_code": code,
            "termination_requested_at": issued, "exit_confirmed_at": confirmed}


def observe_isolated_timeout(ledger, chat, termination, *, port, process, listener, monitor, scope, active,
                             terminal_events=None):
    """Exercise the diagnostic timeout contract on an Authority-owned fixture only."""
    expected = isolated_timeout_grant(port=port, listener=listener, **scope)
    payload = json_bytes(_diagnostic_payload("qwen3:4b"))
    if (chat != expected or sha256(payload) != _TIMEOUT_PAYLOAD_SHA256 or not monitor.exchange_allowed()
            or not isinstance(process, WindowsRunner) or listener.identity.pid != os.getpid()
            or _native_observation(process) != listener
            or not ledger.consume(chat)):
        raise ClaimError("server_drain_unconfirmed")
    key = sha256(json_bytes([chat.session_id, chat.item_id]))
    binding = {"origin": _ORIGIN, "grant": asdict(chat), "payload_sha256": _TIMEOUT_PAYLOAD_SHA256,
               "listener": asdict(listener)}
    dispatch = _seal(ledger, f"isolated-timeout-{key}-dispatch.json", binding)
    with ExitStack() as stack:
        trigger = _IsolatedInterruption(stack, monitor, chat.item_id, active)
        transport = _FixtureHTTPTransport(port, process, listener, monitor, isolated_interrupt=trigger)
        try:
            with httpx.Client(transport=transport, trust_env=False, follow_redirects=False) as client:
                dispatched_at = trigger.clock()
                response = client.post(transport.url, content=payload, headers={_REQUEST_ID_HEADER: chat.item_id})
            return _seal(ledger, f"isolated-timeout-{key}-normal.json", {
                **binding, "dispatch": dispatch, "status": "completed_without_injection",
                "http_status": response.status_code, "response_sha256": sha256(response.content),
            })
        except _InjectedDiagnosticInterruption:
            event = {**binding, "dispatch": dispatch, "kind": "injected_diagnostic_interruption",
                     "interrupted_at": trigger.at, "deadline": trigger.at + _MAX_DRAIN_SECONDS,
                     "runner": asdict(trigger.work.identity), "ownership": "disposable_private_one_request_worker"}
            reference = _seal(ledger, f"isolated-timeout-{key}-event.json", event)
            try:
                result = None
                if terminal_events is not None:
                    context = {"session_id": chat.session_id, "attempt_id": chat.item_id,
                               "channel_id": scope["monitoring_id"]}
                    request = {**context, "request_id": chat.item_id, "server": asdict(listener.identity),
                               "child": asdict(trigger.work.identity.identity), "dispatched_at": dispatched_at}
                    events = terminal_events(request)
                    if events:
                        drained = verify_simulated_drain(context, request, events, timed_out_at=trigger.at,
                                                        checked_at=trigger.clock())
                        result = {"status": "request_terminal_event_verified", "terminal": drained,
                                  "warm_attempt_invalid": False}
                if result is None:
                    result = _settle_isolated_exit(ledger, chat, termination, trigger, event, reference)
            except (ValueError, OSError, subprocess.TimeoutExpired, EvidenceError):
                result = {"status": "server_drain_unconfirmed"}
            return _seal(ledger, f"isolated-timeout-{key}-drain.json",
                         {"origin": _ORIGIN, "event": reference, "subsequent_dispatch_blocked": True, **result})
        except (httpx.HTTPError, OSError, ClaimError):
            monitor.sampler_failed("diagnostic_drain_required")
            return _seal(ledger, f"isolated-timeout-{key}-drain.json",
                         {"origin": _ORIGIN, "dispatch": dispatch, "status": "server_drain_unconfirmed",
                          "subsequent_dispatch_blocked": True})


def observe_ollama_timeout_diagnostic():
    """The deployed Ollama listener does not provide independently enforceable work admission."""
    raise ClaimError("server_drain_unconfirmed: exclusive Ollama work admission is unavailable")
