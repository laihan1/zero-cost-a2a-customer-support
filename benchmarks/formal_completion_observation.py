"""Authority-owned chat observation for isolated fixtures and restricted local diagnostics."""

from collections import deque
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import file_digest
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path, PureWindowsPath
import re
from select import select
import socket
import stat
from threading import Lock, Timer
from time import monotonic

import httpx

from benchmarks.compare_intent_runs import EvidenceError, TrustRequest, _Reader, _strict_json
from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_independent_monitoring import DiagnosticMonitoring
from benchmarks.formal_intent_run import FIXED_SETTINGS, MODELS, matches
from benchmarks.formal_monitor import ProcessIdentity, _number
from benchmarks.formal_windows_runner import WindowsRunner, loopback_listener_pid
from shared.exceptions import LLMResponseError
from shared.intent_classifier import INTENT_SCHEMA, intent_messages, parse_intent


_ORIGIN = "isolated_offline_verification"
_URL = "https://ollama.invalid/api/chat"
_FIXTURE_PATH = "/authority-fixture/chat"
_OLLAMA_PATH = "/api/chat"
_OLLAMA_PORT = 11434
_DIAGNOSTIC_ORIGIN = "live_diagnostic_observation"
_DIAGNOSTIC_MODELS = tuple(MODELS)
_DIAGNOSTIC_MESSAGE = "Please check the shipping status of the mug I already purchased."
_DIAGNOSTIC_EXPECTED_INTENT = "order"
_ACCEPTED_4B = ("live-model-diagnostics-79e5432376234749ba6746b6a62e59d6",
                "87a86b036e957e4a8b17f46afeabecda39507b28313eca94c78fad96e2fd35e6")
_PREDECESSOR_ARTIFACT = "accepted-4b-predecessor"
_UPSTREAM_DRAIN_ARTIFACT = "authority-upstream-drain"
_UPSTREAM_DRAIN_SECONDS = 30
_EARLY_DRAIN_TRIGGER = "attributed_in_flight_before_response_headers"
_EARLY_EVIDENCE_PREFIX = 16
_EARLY_EVIDENCE_TAIL = 48
_REQUEST_ID_HEADER = "x-authority-request-id"
_MAX_RESPONSE_BYTES = 64 * 1024


class _ResponseFramingError(ClaimError):
    def __init__(self, http_status):
        super().__init__("HTTP response framing or request correlation is invalid.")
        self.http_status = http_status


class _InjectedDiagnosticInterruption(ClaimError):
    pass


@dataclass(frozen=True)
class ObservedProcess:
    """OS observation supplied by the Authority fixture, including native start time."""

    identity: ProcessIdentity
    executable: str
    creation_filetime: int

    def __post_init__(self):
        path = PureWindowsPath(self.executable)
        if (not isinstance(self.identity, ProcessIdentity) or not path.is_absolute()
                or ".." in path.parts or path.suffix.lower() != ".exe"
                or type(self.creation_filetime) is not int or self.creation_filetime <= 0):
            raise ClaimError("Invalid observed Windows process.")
        try:
            started = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=self.creation_filetime // 10)
        except OverflowError as exc:
            raise ClaimError("Invalid native process creation time.") from exc
        if started != datetime.fromisoformat(self.identity.started_utc):
            raise ClaimError("Native process creation time differs from the observed identity.")


@dataclass(frozen=True)
class ChatAttribution:
    request_id: str
    model: str
    model_digest: str
    listener: ObservedProcess
    child: ObservedProcess
    startup: dict | None = None


def simulated_chat_grant(*, session_id, authorization_id, execution_commit, request_id,
                         model, listener, monitoring_id, message, mapping_binding):
    """Construct the exact scope the independent issuer must approve before one exchange."""
    return _chat_grant(session_id, authorization_id, execution_commit, request_id, model, listener,
                       monitoring_id, message, mapping_binding, diagnostic=False)


def _chat_grant(session_id, authorization_id, execution_commit, request_id, model, listener,
                monitoring_id, message, mapping_binding, *, diagnostic):
    if (not isinstance(listener, ObservedProcess) or not isinstance(model, str) or model not in MODELS
            or not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", request_id)
            or not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", monitoring_id)
            or not isinstance(message, str) or not message.strip() or len(message) > 400
            or not isinstance(mapping_binding, dict)
            or mapping_binding.keys() != {"supplement_sha256", "proposal_sha256"}
            or any(not matches(r"[0-9a-f]{64}", value) for value in mapping_binding.values())):
        raise ClaimError("Invalid isolated chat scope.")
    payload = _diagnostic_payload(model) if diagnostic else _chat_payload(model, message)
    scope = {"request_id": request_id, "listener": asdict(listener), "model_digest": MODELS[model][1],
             "monitoring_id": monitoring_id, "payload_sha256": sha256(json_bytes(payload))}
    return TrustRequest("simulated_chat_authorization", session_id, execution_commit, authorization_id,
                        request_id, sha256(json_bytes(scope)), (("chat-request", scope["payload_sha256"]),),
                        mapping_supplement_sha256=mapping_binding["supplement_sha256"],
                        mapping_proposal_sha256=mapping_binding["proposal_sha256"])


def _chat_payload(model, message):
    return {"model": model, "messages": [{"role": "user", "content": message}], "stream": False,
            "think": FIXED_SETTINGS["think"], "keep_alive": FIXED_SETTINGS["keep_alive"],
            "options": {key: FIXED_SETTINGS[key] for key in ("temperature", "num_ctx", "num_predict")}}


def _diagnostic_payload(model):
    payload = _chat_payload(model, _DIAGNOSTIC_MESSAGE)
    payload["messages"] = intent_messages(_DIAGNOSTIC_MESSAGE)
    payload["format"] = INTENT_SCHEMA
    return payload


def _seal(ledger, name, document):
    payload = json_bytes(document)
    publish(ledger.path.parent / name, payload)
    return {"path": name, "sha256": sha256(payload), "size_bytes": len(payload)}


def _capture_attribution(request_id, model, listener, monitor, attribution, started, ended, *, boundary=None):
    if (not isinstance(attribution, ChatAttribution) or attribution.request_id != request_id
            or attribution.model != model or attribution.model_digest != MODELS[model][1]
            or attribution.listener != listener or monitor.server != listener.identity
            or not isinstance(attribution.child, ObservedProcess)):
        raise ClaimError("Ambiguous simulated request attribution.")
    child = attribution.child
    fresh = (_monitor_allows(monitor) if boundary is None else
             boundary["fresh"] and monitor.completion_health()
             and boundary["observation"]["child"] == asdict(child.identity))
    if (child.identity.pid == listener.identity.pid or child.identity.parent_pid != listener.identity.pid
            or child.creation_filetime < listener.creation_filetime
            or not fresh
            or not any(started <= sample.acquired <= sample.received <= ended
                       and sample.server == listener.identity and sample.child == child.identity
                       and sample.adapter_id == monitor.adapter_id and not sample.reasons
                       for sample in monitor.samples())):
        raise ClaimError("Independent monitoring did not corroborate the inference process.")
    return asdict(attribution)


def observe_simulated_chat(ledger, grant, *, model, message, listener, monitor, observe, handler):
    """Own one non-streaming exchange and seal its completion or client timeout."""
    return _observe_chat(ledger, grant, model=model, message=message, listener=listener, monitor=monitor,
                         observe=observe, transport=httpx.MockTransport(handler))


def _fixture_scope(grant, port, *, echo=True):
    if not isinstance(grant, TrustRequest) or type(port) is not int or not 49152 <= port <= 65535:
        raise ClaimError("An Authority fixture on an ephemeral IPv4 loopback port is required.")
    endpoint = f"http://127.0.0.1:{port}{_FIXTURE_PATH}"
    digest = sha256(endpoint.encode("ascii")) if echo else sha256(json_bytes([endpoint, False]))
    return replace(grant, artifacts=(*grant.artifacts, ("isolated-loopback-fixture", digest)))


def isolated_loopback_chat_grant(*, port, echo=True, **scope):
    """Bind a simulated grant to the isolated fixture endpoint as well as its request."""
    return _fixture_scope(simulated_chat_grant(**scope), port, echo=echo)


def diagnostic_chat_grant(*, session_id, authorization_id, execution_commit, request_id,
                          model, listener, monitoring_id, mapping_binding, predecessor_sha256=None,
                          upstream_drain=False, early_deadline=False):
    """Construct the separate exact grant for one fixed Ollama diagnostic."""
    grant = _chat_grant(session_id, authorization_id, execution_commit, request_id, model, listener,
                        monitoring_id, _DIAGNOSTIC_MESSAGE, mapping_binding, diagnostic=True)
    endpoint = f"http://127.0.0.1:{_OLLAMA_PORT}{_OLLAMA_PATH}"
    controls = {"timeout": FIXED_SETTINGS["timeout"], "expected_intent": _DIAGNOSTIC_EXPECTED_INTENT}
    predecessor = ()
    if predecessor_sha256 is not None:
        if model != _DIAGNOSTIC_MODELS[1] or predecessor_sha256 != _ACCEPTED_4B[1]:
            raise ClaimError("Cross-session predecessor is outside the accepted diagnostic scope.")
        predecessor = ((_PREDECESSOR_ARTIFACT, predecessor_sha256),)
    if upstream_drain:
        if model != _DIAGNOSTIC_MODELS[0]:
            raise ClaimError("Upstream drain is restricted to the fixed 4B diagnostic.")
        controls["upstream_drain_seconds"] = _UPSTREAM_DRAIN_SECONDS
    if early_deadline:
        if not upstream_drain:
            raise ClaimError("Early caller deadlines require the restricted upstream drain diagnostic.")
        controls["diagnostic_deadline_trigger"] = _EARLY_DRAIN_TRIGGER
    artifacts = ((_UPSTREAM_DRAIN_ARTIFACT, sha256(json_bytes(controls))),) if upstream_drain else ()
    return replace(grant, kind="live_diagnostic_chat_authorization",
                   artifacts=(*grant.artifacts, ("local-ollama-diagnostic", sha256(endpoint.encode("ascii"))),
                              ("diagnostic-controls", sha256(json_bytes(controls))), *predecessor, *artifacts))


def _monitor_allows(monitor):
    return (monitor.exchange_allowed() if isinstance(monitor, DiagnosticMonitoring)
            else monitor.state().permits_allowed)


class _CallerDeadline:
    """Latch the caller outcome without interrupting the retained upstream socket."""

    def __init__(self, ledger, grant, monitor, prefix, binding, started, seconds):
        self.ledger, self.grant, self.monitor = ledger, grant, monitor
        self.prefix, self.binding = prefix, binding
        self.started = started
        self.due = started + seconds
        self.end_by = self.due + _UPSTREAM_DRAIN_SECONDS
        self.kind = ("production_caller_deadline" if seconds == FIXED_SETTINGS["timeout"]
                     else "isolated_early_caller_deadline")
        self.at = self.reference = self.error = None
        self.early_attribution = None
        self._early_first = []
        self._early_tail = deque(maxlen=_EARLY_EVIDENCE_TAIL)
        self._early_evaluations = 0
        self._finished = False
        self._lock = Lock()
        self._timer = Timer(max(0, self.due - monitor.clock()), self._expire)
        self._timer.daemon = True

    def start(self):
        self._timer.start()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        if not self._finished:
            self.finish(self.monitor.clock())

    def _expire(self):
        with self._lock:
            if not self._finished and self.at is None:
                self._record(self.monitor.clock())

    def trigger_early(self, attribution, response_ready, arm_hard_stop):
        with self._lock:
            if (self._finished or self.at is not None or not self.monitor.exchange_allowed()
                    or not isinstance(attribution, ChatAttribution) or attribution.request_id != self.grant.item_id
                    or attribution.model != _DIAGNOSTIC_MODELS[0] or attribution.listener.identity != self.monitor.server
                    or response_ready()):
                return False
            now = self.monitor.clock()
            if not self.started <= now < self.due:
                return False
            self.end_by = now + _UPSTREAM_DRAIN_SECONDS
            arm_hard_stop(self.end_by)
            self.kind = "diagnostic_early_caller_deadline"
            self.early_attribution = attribution
            self._record(now)
            return True

    def _record(self, at):
        self.at = at
        self.monitor.block_diagnostic_dispatch()
        try:
            self.ledger.block_diagnostic_dispatch(self.grant.session_id)
            self.reference = _seal(self.ledger, f"{self.prefix}-caller-timeout.json", {
                **self.binding, "status": "client_timeout", "timeout_kind": self.kind,
                "timed_out_at": at, "scheduled_at": self.due, "drain_deadline": self.end_by,
                **({"diagnostic_trigger": _EARLY_DRAIN_TRIGGER,
                    "trigger_attribution": asdict(self.early_attribution)} if self.early_attribution else {}),
            })
        except Exception as exc:
            self.error = exc
            self.monitor.sampler_failed("caller_timeout_evidence_unavailable")

    def finish(self, observed_at):
        with self._lock:
            if self.at is None and observed_at >= self.due:
                self._record(self.monitor.clock())
            self._finished = True
        self._timer.cancel()
        self._timer.join()

    def within_drain(self, completed_at, checked_at):
        return self.at is not None and self.at <= completed_at <= checked_at <= self.end_by

    def record_early_evaluation(self, row):
        self._early_evaluations += 1
        if len(self._early_first) < _EARLY_EVIDENCE_PREFIX:
            self._early_first.append(row)
        else:
            self._early_tail.append(row)

    def early_evaluation_evidence(self):
        rows = self._early_first + list(self._early_tail)
        return {"evaluation_count": self._early_evaluations,
                "omitted_count": self._early_evaluations - len(rows),
                "final_decision": rows[-1]["decision"] if rows else "not_evaluated",
                "evaluations": rows}


class _FixtureHTTPStream(httpx.SyncByteStream):
    def __init__(self, response, connection, deadline):
        self.response = response
        self.connection = connection
        self.deadline = deadline

    def __iter__(self):
        try:
            while chunk := self.response.read(8192):
                yield chunk
        except TimeoutError as exc:
            raise httpx.ReadTimeout("Fixture response timed out.") from exc
        except (HTTPException, OSError) as exc:
            raise httpx.ReadError("Fixture response was incomplete.") from exc

    def close(self):
        self.deadline.cancel()
        self.response.close()
        self.connection.close()


class _FixtureHTTPTransport(httpx.BaseTransport):
    """One direct local TCP exchange, pinned to the retained fixture process handle."""

    def __init__(self, port, process, listener, monitor, *, diagnostic=False, echo=True, isolated_interrupt=None):
        if diagnostic and isolated_interrupt is not None:
            raise ClaimError("Isolated interruption cannot target Ollama.")
        self.port = port
        self.path = _OLLAMA_PATH if diagnostic else _FIXTURE_PATH
        self.url = f"http://127.0.0.1:{port}{self.path}"
        self.process = process
        self.listener = listener
        self.monitor = monitor
        self.diagnostic = diagnostic
        self.echo = echo
        self.used = False
        self.isolated_interrupt = isolated_interrupt
        self.upstream_deadline = None
        self.sent_at = None
        self.early_deadline = None

    def handle_request(self, request):
        if self.used or request.method != "POST" or str(request.url) != self.url:
            raise ClaimError("Unexpected isolated HTTP exchange.")
        self.used = True
        timeout = FIXED_SETTINGS["timeout"]
        end_by = monotonic() + timeout if self.upstream_deadline is None else self.upstream_deadline
        connection = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        deadline = None
        try:
            connection.connect()
            remaining = end_by - monotonic()
            if remaining <= 0:
                raise TimeoutError("Isolated HTTP connection timed out.")
            deadline = Timer(remaining, self._interrupt, args=(connection.sock,))
            deadline.daemon = True
            deadline.start()
            if self.upstream_deadline is not None:
                connection.sock.settimeout(remaining)
            peer = (self.process.identify(connection.sock, exclusive=True) if self.diagnostic
                    else self.process.identify(connection.sock))
            if (peer["pid"] != self.listener.identity.pid
                    or peer["creation_filetime"] != self.listener.creation_filetime
                    or PureWindowsPath(peer["executable"]) != PureWindowsPath(self.listener.executable)):
                raise ClaimError("Live loopback fixture differs from the approved listener.")
            if not _monitor_allows(self.monitor) or monotonic() >= end_by:
                raise ClaimError("Independent monitoring or the deadline denied fixture dispatch.")
            headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
            if self.echo:
                headers[_REQUEST_ID_HEADER] = request.headers[_REQUEST_ID_HEADER]
            connection.request("POST", self.path, body=request.content, headers=headers)
            if self.upstream_deadline is not None:
                self.sent_at = self.monitor.clock()
            if self.early_deadline is not None:
                controller, attribute = self.early_deadline

                def arm_hard_stop(end):
                    nonlocal deadline
                    deadline.cancel()
                    deadline = Timer(max(0, end - monotonic()), self._interrupt, args=(connection.sock,))
                    deadline.daemon = True
                    deadline.start()

                self._wait_for_early_attribution(connection.sock, controller, attribute, arm_hard_stop)
            if self.isolated_interrupt is not None:
                # Give a response already ready to read precedence over injected interruption.
                trigger = self.isolated_interrupt
                if trigger.arm(request) and monotonic() < end_by and not select([connection.sock], [], [], 0)[0]:
                    trigger.interrupt(connection.sock)
                    raise _InjectedDiagnosticInterruption("injected_diagnostic_interruption")
            response = connection.getresponse()
            length = response.headers.get_all("Content-Length", [])
            encoding = response.headers.get_all("Transfer-Encoding", [])
            framed = (len(length) == 1 and not encoding) or (not length and encoding == ["chunked"])
            if (not framed or (self.echo and
                               response.headers.get_all(_REQUEST_ID_HEADER, []) != [request.headers[_REQUEST_ID_HEADER]])):
                response.close()
                raise _ResponseFramingError(response.status)
            return httpx.Response(response.status, headers=response.getheaders(),
                                  stream=_FixtureHTTPStream(response, connection, deadline))
        except (HTTPException, OSError) as exc:
            if deadline is not None:
                deadline.cancel()
            connection.close()
            raise httpx.ReadError("Isolated HTTP exchange failed.") from exc
        except BaseException:
            if deadline is not None:
                deadline.cancel()
            connection.close()
            raise

    @staticmethod
    def _wait_for_early_attribution(stream, controller, attribute, arm_hard_stop):
        monitor = controller.monitor
        while True:
            started = monitor.clock()
            row = {"started_at": started, "ended_at": None, "monitoring_eligible": None,
                   "runner_attribution": "not_checked", "model": "not_checked", "context": "not_checked",
                   "response_readable": None, "decision": None}

            def response_ready(wait=0):
                row["response_readable"] = bool(select([stream], [], [], wait)[0])
                return row["response_readable"]

            remaining = controller.due - started
            if controller.at is not None or remaining <= 0:
                decision = "caller_deadline"
            elif not monitor.early_observation_running():
                decision = "monitoring_stopped"
            elif response_ready(min(.05, remaining)):
                decision = "response_ready"
            else:
                row["monitoring_eligible"] = monitor.exchange_allowed()
                if controller.at is not None or monitor.clock() >= controller.due:
                    decision = "caller_deadline"
                elif not monitor.early_observation_running():
                    decision = "monitoring_stopped"
                elif not row["monitoring_eligible"]:
                    decision = "monitoring_temporarily_ineligible"
                else:
                    try:
                        attribution = attribute(row)
                    except (OSError, ValueError, TypeError, KeyError):
                        attribution = None
                    if response_ready():
                        decision = "response_ready"
                    elif attribution is not None and controller.trigger_early(attribution, response_ready, arm_hard_stop):
                        decision = "triggered"
                    elif row["response_readable"]:
                        decision = "response_ready"
                    else:
                        decision = "attribution_unverified" if attribution is None else "trigger_gate_denied"
            row.update(ended_at=monitor.clock(), decision=decision)
            controller.record_early_evaluation(row)
            if decision in {"triggered", "response_ready", "monitoring_stopped", "caller_deadline"}:
                return

    @staticmethod
    def _interrupt(stream):
        try:
            stream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def observe_isolated_loopback_chat(ledger, grant, *, port, process, model, message, listener, monitor, observe, echo=True):
    """Exercise Authority-owned TCP/HTTP against a fixture, with live routes locked."""
    _fixture_scope(grant, port, echo=echo)
    if not isinstance(process, WindowsRunner):
        raise ClaimError("A retained Windows fixture listener handle is required.")
    transport = _FixtureHTTPTransport(port, process, listener, monitor, echo=echo)
    return _observe_chat(ledger, grant, model=model, message=message, listener=listener, monitor=monitor,
                         observe=observe, transport=transport, port=port, echo=echo)


def _isolated_upstream_grant(grant, port, deadline):
    if (type(port) is not int or not 1 <= port <= 65535 or port == _OLLAMA_PORT
            or not _number(deadline) or not 0 < deadline < FIXED_SETTINGS["timeout"]):
        raise ClaimError("Invalid isolated upstream drain scope.")
    fixture = _fixture_scope(replace(grant, kind="simulated_chat_authorization"), port)
    return replace(fixture, artifacts=(*fixture.artifacts,
                                       ("isolated-early-caller-deadline", sha256(json_bytes(deadline)))))


def isolated_upstream_drain_grant(*, port, caller_deadline, **scope):
    return _isolated_upstream_grant(diagnostic_chat_grant(**scope, upstream_drain=True), port, caller_deadline)


def observe_isolated_upstream_drain(ledger, grant, *, port, process, listener, monitor, observe, caller_deadline):
    if (not isinstance(process, WindowsRunner) or type(monitor) is not DiagnosticMonitoring
            or grant.kind != "simulated_chat_authorization"):
        raise ClaimError("A native isolated fixture and diagnostic monitor are required.")
    transport = _FixtureHTTPTransport(port, process, listener, monitor)
    return _observe_chat(ledger, grant, model=_DIAGNOSTIC_MODELS[0], message=_DIAGNOSTIC_MESSAGE,
                         listener=listener, monitor=monitor, observe=observe, transport=transport,
                         diagnostic=True, port=port, caller_deadline=caller_deadline)


def _diagnostic_name(grant, model):
    key = sha256(json_bytes([grant.execution_commit, grant.session_id, model]))
    return f"diagnostic-chat-{key}"


def _native_observation(process):
    info = process.observe()
    identity = ProcessIdentity(info["pid"], info["started_utc"], info["parent_pid"])
    return ObservedProcess(identity, info["executable"], info["creation_filetime"])


def observe_ollama_listener(server):
    """Acquire a read-only native observation of the monitor's listener PID."""
    if not isinstance(server, ProcessIdentity):
        raise ClaimError("A monitor-attributed Windows listener is required.")
    with WindowsRunner.existing(server.pid) as handle:
        listener = _native_observation(handle)
    if listener.identity != server or PureWindowsPath(listener.executable).name.lower() != "ollama.exe":
        raise ClaimError("Native Ollama listener and independent monitor disagree.")
    return listener


def _ollama_model_metadata(listener_handle, listener, resource, *, field="models"):
    """Read metadata from the same pinned listener without generating or changing residency."""
    connection = HTTPConnection("127.0.0.1", _OLLAMA_PORT, timeout=3)
    try:
        connection.connect()
        peer = listener_handle.identify(connection.sock)
        if peer["creation_filetime"] != listener.creation_filetime:
            raise ClaimError("Ollama metadata connection differs from the approved listener.")
        connection.request("GET", resource)
        with connection.getresponse() as response:
            data = response.read(_MAX_RESPONSE_BYTES + 1)
            if response.status != 200 or len(data) > _MAX_RESPONSE_BYTES:
                raise ClaimError("Ollama model metadata is unavailable.")
        value = _strict_json(data, "Ollama model metadata")[field]
        if field == "version":
            if not isinstance(value, str) or not value:
                raise ClaimError("Ollama server version is invalid.")
            return value
        models = value
        if not isinstance(models, list) or any(not isinstance(model, dict) for model in models):
            raise ClaimError("Ollama model metadata is invalid.")
        return models
    except (HTTPException, OSError, TypeError, KeyError) as exc:
        raise ClaimError("Ollama model metadata is unavailable.") from exc
    finally:
        connection.close()


def _matches_model(record, model):
    size, digest = MODELS[model]
    details = record.get("details")
    return ((record.get("name"), record.get("digest"), record.get("size")) == (model, digest, size)
            and isinstance(details, dict) and str(details.get("format", "")).lower() == "gguf"
            and details.get("quantization_level") == "Q4_K_M")


def _model_blob_digest(model):
    name, tag = model.split(":")
    path = Path.home() / ".ollama/models/manifests/registry.ollama.ai/library" / name / tag
    if path.resolve(strict=True) != path:
        raise ClaimError("Installed diagnostic model manifest redirects.")
    with path.open("rb") as stream:
        data = stream.read(_MAX_RESPONSE_BYTES + 1)
    if len(data) > _MAX_RESPONSE_BYTES:
        raise ClaimError("Installed diagnostic model manifest exceeds the evidence bound.")
    manifest = _strict_json(data, "installed diagnostic model manifest")
    digests = [layer["digest"] for layer in manifest["layers"]
               if layer["mediaType"] == "application/vnd.ollama.image.model"]
    if len(digests) != 1 or not matches(r"sha256:[0-9a-f]{64}", digests[0]):
        raise ClaimError("Installed diagnostic model has no unique inference blob.")
    return digests[0]


class _FormalModelStore:
    """Pin the approved service directory and its verified model files."""

    def __init__(self, path, identity):
        if (not isinstance(path, str) or not path or not isinstance(identity, dict)
                or identity.keys() != {"device", "inode"}
                or type(identity["device"]) is not int or identity["device"] < 0
                or type(identity["inode"]) is not int or identity["inode"] <= 0):
            raise ClaimError("Formal model store binding is missing or invalid.")
        self.root = Path(path)
        self.identity = (identity["device"], identity["inode"])
        self._check_root()
        self._models = {model: self._verify_model(model, digest) for model, (_, digest) in MODELS.items()}
        self._check_root()

    @staticmethod
    def _checked_stat(path):
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ClaimError("Formal model store path contains a reparse point.")
        return info

    def _check_root(self):
        try:
            if not self.root.is_absolute() or ".." in self.root.parts:
                raise ClaimError("Formal model store must be an absolute canonical path.")
            for parent in reversed(self.root.parents):
                self._checked_stat(parent)
            info = self._checked_stat(self.root)
            if (self.root.resolve(strict=True) != self.root or not stat.S_ISDIR(info.st_mode)
                    or (info.st_dev, info.st_ino) != self.identity):
                raise ClaimError("Formal model store directory identity differs from approval.")
        except OSError as exc:
            raise ClaimError("Formal model store is unavailable.") from exc

    def _file_stat(self, path):
        try:
            if not path.is_relative_to(self.root):
                raise ClaimError("Formal model file escapes the approved store.")
            for parent in reversed(path.parents):
                if parent.is_relative_to(self.root):
                    self._checked_stat(parent)
            info = self._checked_stat(path)
            if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
                raise ClaimError("Formal model file is not a canonical regular file.")
            return info
        except OSError as exc:
            raise ClaimError("Formal model file is unavailable.") from exc

    @staticmethod
    def _fingerprint(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _verify_file(self, path, *, manifest=False):
        initial = self._file_stat(path)
        expected = self._fingerprint(initial)
        try:
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(initial, opened) or opened.st_size != initial.st_size:
                    raise ClaimError("Formal model file changed before verification.")
                if manifest:
                    data = stream.read(_MAX_RESPONSE_BYTES + 1)
                    if len(data) > _MAX_RESPONSE_BYTES:
                        raise ClaimError("Formal model manifest exceeds the evidence bound.")
                    value = data
                else:
                    if stream.read(4) != b"GGUF":
                        raise ClaimError("Formal model blob is not GGUF.")
                    stream.seek(0)
                    value = file_digest(stream, "sha256").hexdigest()
                if self._fingerprint(os.fstat(stream.fileno())) != self._fingerprint(opened):
                    raise ClaimError("Formal model file changed during verification.")
        except OSError as exc:
            raise ClaimError("Formal model file could not be verified.") from exc
        if self._fingerprint(self._file_stat(path)) != expected:
            raise ClaimError("Formal model file was replaced during verification.")
        return value, expected

    @staticmethod
    def _layers(data):
        try:
            manifest = _strict_json(data, "formal model manifest")
            layers = manifest["layers"]
            if (type(manifest["schemaVersion"]) is not int or manifest["schemaVersion"] != 2
                    or not isinstance(layers, list) or any(not isinstance(layer, dict) for layer in layers)):
                raise ClaimError("Formal model manifest has invalid layers.")
            return layers
        except (EvidenceError, KeyError, TypeError) as exc:
            raise ClaimError("Formal model manifest is invalid.") from exc

    def _verify_model(self, model, digest):
        name, tag = model.split(":")
        tag_path = self.root / "manifests/registry.ollama.ai/library" / name / tag
        data, fingerprint = self._verify_file(tag_path, manifest=True)
        files = {tag_path: fingerprint}
        layers = self._layers(data)
        manifest_type = "application/vnd.docker.distribution.manifest.v2+json"
        model_type = "application/vnd.ollama.image.model"
        references = [layer for layer in layers if layer.get("mediaType") == manifest_type]
        if sha256(data) != digest:
            # Ollama may expose the digest of the manifest selected by the tag.
            if len(references) != 1 or references[0].get("digest") != f"sha256:{digest}":
                raise ClaimError("Formal tag does not select the frozen model manifest.")
            selected = self.root / "blobs" / f"sha256-{digest}"
            data, files[selected] = self._verify_file(selected, manifest=True)
            if (sha256(data) != digest or type(references[0].get("size")) is not int
                    or references[0]["size"] != len(data)):
                raise ClaimError("Frozen selected model manifest differs from approval.")
            selected_layers = self._layers(data)
            outer_models = [layer for layer in layers if layer.get("mediaType") == model_type]
            if outer_models and outer_models != [
                layer for layer in selected_layers if layer.get("mediaType") == model_type
            ]:
                raise ClaimError("Formal tag and selected manifest disagree on the model blob.")
            layers = selected_layers
        models = [layer for layer in layers if layer.get("mediaType") == model_type]
        if (any(layer.get("mediaType") == manifest_type for layer in layers) or len(models) != 1
                or not matches(r"sha256:[0-9a-f]{64}", models[0].get("digest"))
                or type(models[0].get("size")) is not int):
            raise ClaimError("Frozen model manifest does not identify a unique GGUF blob.")
        blob = self.root / "blobs" / models[0]["digest"].replace(":", "-")
        actual, files[blob] = self._verify_file(blob)
        if f"sha256:{actual}" != models[0]["digest"] or files[blob][2] != models[0]["size"]:
            raise ClaimError("Formal GGUF blob fingerprint or size differs from its manifest.")
        return blob, files

    def blob(self, model):
        self._check_root()
        if model not in self._models:
            raise ClaimError("Formal model is outside the approved store binding.")
        blob, files = self._models[model]
        for path, fingerprint in files.items():
            if self._fingerprint(self._file_stat(path)) != fingerprint:
                raise ClaimError("Verified formal model file changed.")
        return blob


class _StartupLog:
    def __init__(self, path, blob, *, blob_path=None):
        if path.resolve(strict=True) != path:
            raise ClaimError("Ollama startup log redirects.")
        self.path = path
        self.blob = blob
        self.blob_path = blob_path
        self.initial = path.stat()

    def __call__(self, started_utc, ended_utc):
        return _startup_in_exchange(self.read(), self.blob, started_utc, ended_utc, blob_path=self.blob_path)

    def read(self):
        with self.path.open("rb") as stream:
            current = os.fstat(stream.fileno())
            if (self.path.resolve(strict=True) != self.path or not os.path.samestat(self.initial, current)
                    or current.st_size < self.initial.st_size):
                raise ClaimError("Ollama startup log changed during the exchange.")
            stream.seek(self.initial.st_size)
            data = stream.read(512 * 1024 + 1)
        if len(data) > 512 * 1024:
            raise ClaimError("Ollama startup segment exceeds the evidence bound.")
        return data


def _startup_in_exchange(data, blob, started_utc, ended_utc, *, blob_path=None):
    records = [line for line in data.decode("utf-8").splitlines() if 'msg="starting llama-server"' in line]
    if len(records) != 1:
        raise ClaimError("The exchange has no unique model startup record.")
    line = records[0]
    stamp = datetime.fromisoformat(line.split(" ", 1)[0].removeprefix("time="))
    if not datetime.fromisoformat(started_utc) <= stamp <= datetime.fromisoformat(ended_utc):
        raise ClaimError("Model startup is outside the exchange window.")
    command, _ = json.JSONDecoder().raw_decode(line.split(" cmd=", 1)[1])
    arguments = command.split(" --model ")
    ports = re.findall(r"(?<!\S)--port\s+(\d+)(?=\s|$)", command)
    blobs = re.findall(r"sha256-([0-9a-f]{64})(?=[\s\"]|$)", arguments[-1].split(" --port ", 1)[0])
    if (len(arguments) != 2 or len(ports) != 1 or not 1 <= int(ports[0]) <= 65535
            or blobs != [blob.removeprefix("sha256:")]):
        raise ClaimError("Model startup does not identify the approved blob and a unique port.")
    if blob_path is not None:
        # Go's command log can contain a model path with unquoted spaces.
        blob_end = arguments[1].find(blob_path.name) + len(blob_path.name)
        observed = PureWindowsPath(arguments[1][:blob_end].strip('"'))
        if observed != PureWindowsPath(blob_path) or ".." in observed.parts:
            raise ClaimError("Model startup blob path differs from the approved service model store.")
    return {"started_utc": stamp.astimezone(UTC).isoformat(), "port": int(ports[0]),
            "executable": arguments[0].strip('"'), "model_blob_digest": blob,
            "log_segment_sha256": sha256(data)}


def _diagnostic_attribution(request_id, model, listener, listener_handle, monitor, started, ended, startup,
                            *, progress=None):
    if _native_observation(listener_handle) != listener:
        raise ClaimError("Ollama listener identity changed during diagnostic.")
    samples = [sample for sample in monitor.samples() if started <= sample.acquired <= sample.received <= ended]
    children = {sample.child for sample in samples if sample.child is not None}
    if len({child.pid for child in children}) != len(children) or not samples or not samples[-1].child:
        raise ClaimError("The diagnostic has no unambiguous monitored inference child.")
    inference = samples[-1].child
    startup_time = datetime.fromisoformat(startup["started_utc"])
    if (abs((datetime.fromisoformat(inference.started_utc) - startup_time).total_seconds()) > 1
            or any(datetime.fromisoformat(child.started_utc) >= startup_time for child in children - {inference})
            or loopback_listener_pid(startup["port"]) != inference.pid):
        raise ClaimError("Model startup cannot be bound to a unique monitored inference child.")
    with WindowsRunner.existing(inference.pid) as process:
        child = _native_observation(process)
        if loopback_listener_pid(startup["port"]) != child.identity.pid or process.poll() is not None:
            raise ClaimError("The startup port no longer belongs to the original process.")
    if (child.identity != inference or child.identity.parent_pid != listener.identity.pid
            or PureWindowsPath(child.executable) != PureWindowsPath(startup["executable"])
            or not any(item["native_identity"] == {
                **asdict(child.identity), "executable": child.executable, "creation_filetime": child.creation_filetime
            } for item in monitor.child_observations())):
        raise ClaimError("Native runner identity was not corroborated during the exchange.")
    if progress is not None:
        progress.update(runner_attribution="verified", model="metadata_unavailable", context="metadata_unavailable")
    residents = _ollama_model_metadata(listener_handle, listener, "/api/ps")
    if progress is not None:
        model_matches = (len(residents) == 1 and residents[0].get("name") == model
                         and residents[0].get("digest") == MODELS[model][1])
        progress.update(model="verified" if model_matches else "unverified",
                        context=("verified" if residents[0].get("context_length") == FIXED_SETTINGS["num_ctx"]
                                 else "unverified") if model_matches else "not_checked")
    if (len(residents) != 1 or residents[0].get("name") != model
            or residents[0].get("digest") != MODELS[model][1]
            or residents[0].get("context_length") != FIXED_SETTINGS["num_ctx"]):
        raise ClaimError("Resident diagnostic model identity or actual context differs.")
    return ChatAttribution(request_id, model, MODELS[model][1], listener, child, startup)


def _verify_cross_session_predecessor(ledger, grant, monitor):
    session, digest = _ACCEPTED_4B
    root = ledger.path.parent.parent / session
    first = _DIAGNOSTIC_MODELS[0]
    try:
        if (root.resolve(strict=True) != root or root == ledger.path.parent
                or getattr(root.lstat(), "st_file_attributes", 0) & 0x400
                or dict(grant.artifacts).get(_PREDECESSOR_ARTIFACT) != digest):
            raise ClaimError("Predecessor location or grant binding differs.")
        reader = _Reader(root)
        result = _strict_json(reader.read("operator-result.json", digest=digest), "predecessor result")
        model, = result["models"]
        completion, monitoring, backend = (
            _strict_json(reader.artifact(model[key], key), key)
            for key in ("completion", "monitoring", "backend")
        )
        evidence = _strict_json(reader.artifact(monitoring["pre_cleanup"], "pre-cleanup"), "pre-cleanup")
        stored = completion["grant"]
        recorded_grant = TrustRequest(**{**stored, "artifacts": tuple(map(tuple, stored["artifacts"]))})
        observed = completion["attribution"]["listener"]
        listener = ObservedProcess(ProcessIdentity(**observed["identity"]), observed["executable"],
                                   observed["creation_filetime"])
        expected = diagnostic_chat_grant(
            session_id=session, authorization_id=model["chat_grant"], execution_commit=grant.execution_commit,
            request_id=model["request_id"], model=first, listener=listener,
            monitoring_id=completion["monitoring_id"], mapping_binding=monitor._mapping_binding,
        )
        dispatch = _strict_json(reader.read(f"{_diagnostic_name(expected, first)}-dispatch.json"),
                                "predecessor dispatch")
        context = monitoring["context"]
        mapping = monitor._mapping_binding
        monitor_grant = TrustRequest(
            "live_diagnostic_monitor_authorization", session, grant.execution_commit, model["monitoring_grant"],
            context["attempt_id"], sha256(json_bytes(context)), (("calibration", context["calibration_sha256"]),),
            context["slot_id"], mapping["supplement_sha256"], mapping["proposal_sha256"],
        )
        boundary = completion["monitoring_completion_boundary"]
        sample = boundary["observation"]
        child = completion["attribution"]["child"]
        cleanup = monitoring["sampler_cleanup"]
        before_dispatch = datetime.fromisoformat(completion["dispatched_utc"])
        if not (
            result["origin"] == completion["origin"] == monitoring["origin"] == _DIAGNOSTIC_ORIGIN
            and result["verified_requests"] == result["diagnostic_authorizations_issued"] == 1
            and result["approved_payload_sha256"] == dict(expected.artifacts)["chat-request"]
            and model["model"] == completion["model"] == first and recorded_grant == expected
            and all(dispatch[key] == completion[key] for key in
                    ("origin", "grant", "model", "model_digest", "monitoring_id", "monitoring_context_sha256"))
            and completion["model_digest"] == MODELS[first][1]
            and completion["status"] == "completed" and completion["http_status"] == 200
            and completion["completion_metadata"] == {
                "api_error_present": False, "content_nonempty": True, "done": True,
                "done_reason": "stop", "intent": _DIAGNOSTIC_EXPECTED_INTENT, "model": first,
            }
            and matches(r"[0-9a-f]{64}", completion["response_sha256"])
            and 0 < completion["observed_at"] - completion["dispatched_at"] <= FIXED_SETTINGS["timeout"]
            and monitoring["context"]["session_id"] == session
            and monitoring["context"]["execution_commit"] == grant.execution_commit
            and monitoring["context"]["monitoring_id"] == completion["monitoring_id"]
            and monitoring["context"]["calibration_sha256"] == monitor._collection_context["calibration_sha256"]
            and monitoring["context_sha256"] == completion["monitoring_context_sha256"]
            == sha256(json_bytes(monitoring["context"]))
            and monitoring["mapping_binding"] == monitor._mapping_binding
            and monitoring["mapping_checks"][-1]["current"] == monitor._mapping_checks[-1]["current"]
            and monitoring["final_health"]["stop_reason"] is evidence["health"]["stop_reason"] is None
            and evidence["context"] == monitoring["context"]
            and evidence["samples"] == monitoring["samples"]
            and evidence["supplemental_observations"] == monitoring["supplemental_observations"]
            and sample in monitoring["supplemental_observations"] and sample["child"] == child["identity"]
            and boundary["fresh"] is True and boundary["at"] == completion["observed_at"]
            and sample["acquired"] <= sample["received"] <= sample["identity_checked_at"] <= boundary["at"]
            and 0 <= boundary["age_seconds"] < 1
            and float(boundary["age_seconds"]) == float(boundary["at"]) - float(sample["acquired"])
            and cleanup["identity"] == evidence["sampler_identity"]
            and cleanup["owner"] == evidence["owner"]
            and cleanup["owner"]["session_id"] == session
            and cleanup["owner"]["authorization_id"] == model["monitoring_grant"]
            and (cleanup["outcome"], cleanup["exit_code"]) in {("normal_exit", 0), ("forced_exit", 1)}
            and backend["origin"] == _DIAGNOSTIC_ORIGIN and backend["child"] == child["identity"]
            and backend["backend"] == "ROCm HIP" and backend["offloaded_layers"] == [37, 37]
            and backend["actual_context"] == FIXED_SETTINGS["num_ctx"]
            and AuthorityLedger.verify_retained_diagnostic_consumption(
                root, recorded_grant, dispatched_at=before_dispatch)
            and AuthorityLedger.verify_retained_diagnostic_consumption(
                root, monitor_grant, dispatched_at=before_dispatch)
        ):
            raise ClaimError("Accepted predecessor records do not reconcile.")
    except (OSError, EvidenceError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ClaimError("Protected cross-session predecessor could not be verified.") from exc


def observe_ollama_diagnostic(ledger, grant, *, model, listener, monitor):
    return _observe_ollama_diagnostic(ledger, grant, model=model, listener=listener, monitor=monitor)


def observe_ollama_upstream_drain(ledger, grant, *, listener, monitor, early_deadline=False):
    """Observe one separately authorized 4B caller deadline with its original live exchange."""
    return _observe_ollama_diagnostic(ledger, grant, model=_DIAGNOSTIC_MODELS[0], listener=listener,
                                      monitor=monitor, upstream_drain=True, early_deadline=early_deadline)


def _observe_ollama_diagnostic(ledger, grant, *, model, listener, monitor, upstream_drain=False,
                               early_deadline=False):
    """Run one authorized diagnostic. No callers issue live grants automatically."""
    if (not isinstance(ledger, AuthorityLedger) or not isinstance(grant, TrustRequest)
            or grant.kind != "live_diagnostic_chat_authorization" or model not in _DIAGNOSTIC_MODELS
            or type(monitor) is not DiagnosticMonitoring
            or not isinstance(listener, ObservedProcess) or listener.identity != monitor.server
            or PureWindowsPath(listener.executable).name.lower() != "ollama.exe"
            or not monitor.exchange_allowed()
            or monitor._mapping_binding != {"supplement_sha256": grant.mapping_supplement_sha256,
                                            "proposal_sha256": grant.mapping_proposal_sha256}):
        raise ClaimError("Restricted diagnostic scope or monitoring is unavailable.")
    scope = monitor._collection_context
    if (scope is None or scope["session_id"] != grant.session_id
            or scope["execution_commit"] != grant.execution_commit):
        raise ClaimError("Diagnostic monitor belongs to another session.")
    predecessor = dict(grant.artifacts).get(_PREDECESSOR_ARTIFACT)
    expected = diagnostic_chat_grant(
        session_id=grant.session_id, authorization_id=grant.authorization_id,
        execution_commit=grant.execution_commit, request_id=grant.item_id, model=model,
        listener=listener, monitoring_id=monitor.monitoring_id, mapping_binding=monitor._mapping_binding,
        predecessor_sha256=predecessor, upstream_drain=upstream_drain, early_deadline=early_deadline,
    )
    if grant != expected or not ledger.pending_diagnostic_chat(grant):
        raise ClaimError("The exact live diagnostic grant is unavailable.")
    if monitor.samples()[-1].child is not None:
        raise ClaimError("The diagnostic requires a verified nonresident baseline.")
    if predecessor is not None:
        _verify_cross_session_predecessor(ledger, grant, monitor)
    elif model == _DIAGNOSTIC_MODELS[1]:
        prior = ledger.path.parent / f"{_diagnostic_name(grant, _DIAGNOSTIC_MODELS[0])}-completed.json"
        if prior.resolve() != prior or not prior.is_file():
            raise ClaimError("The first diagnostic has no protected completion.")
        prior_record = _strict_json(prior.read_bytes(), "first diagnostic completion")
        if (prior_record.get("origin") != _DIAGNOSTIC_ORIGIN or prior_record.get("status") != "completed"
                or prior_record.get("model") != _DIAGNOSTIC_MODELS[0]
                or not matches(r"[0-9a-f]{64}", prior_record.get("response_sha256"))
                or prior_record.get("grant", {}).get("session_id") != grant.session_id
                or prior_record.get("grant", {}).get("execution_commit") != grant.execution_commit):
            raise ClaimError("The first diagnostic completion does not match this session.")
        monitoring_id = prior_record.get("monitoring_context_sha256")
        if not matches(r"[0-9a-f]{64}", monitoring_id):
            raise ClaimError("The first diagnostic has no matching monitoring seal.")
        protected_monitor = ledger.path.parent / f"diagnostic-monitor-{monitoring_id}.json"
        if protected_monitor.resolve() != protected_monitor or not protected_monitor.is_file():
            raise ClaimError("The first diagnostic has no matching monitoring seal.")
        record = _strict_json(protected_monitor.read_bytes(), "first diagnostic monitoring seal")
        if (record.get("origin") != _DIAGNOSTIC_ORIGIN
                or record.get("context_sha256") != monitoring_id
                or record["context"]["session_id"] != grant.session_id
                or record["context"]["execution_commit"] != grant.execution_commit
                or record["context"]["monitoring_id"] != prior_record["monitoring_id"]
                or record["final_health"]["stop_reason"] is not None):
            raise ClaimError("The first diagnostic has no successful monitoring seal.")
    with WindowsRunner.existing(listener.identity.pid) as handle:
        if _native_observation(handle) != listener:
            raise ClaimError("Ollama listener differs from the approved native identity.")
        tags = _ollama_model_metadata(handle, listener, "/api/tags")
        if (sum(_matches_model(item, model) for item in tags) != 1
                or _ollama_model_metadata(handle, listener, "/api/ps")):
            raise ClaimError("Approved model identity or nonresidency could not be confirmed.")
        startup_log = _StartupLog(Path(os.environ["LOCALAPPDATA"]) / "Ollama/server.log", _model_blob_digest(model))
        transport = _FixtureHTTPTransport(_OLLAMA_PORT, handle, listener, monitor, diagnostic=True, echo=False)
        try:
            return _observe_chat(ledger, grant, model=model, message=_DIAGNOSTIC_MESSAGE, listener=listener,
                                 monitor=monitor,
                                 observe=lambda request_id, start, end, startup, **options: _diagnostic_attribution(
                                     request_id, model, listener, handle, monitor, start, end, startup, **options),
                                 transport=transport, diagnostic=True, startup_log=startup_log,
                                 caller_deadline=FIXED_SETTINGS["timeout"] if upstream_drain else None,
                                 early_deadline=early_deadline)
        except Exception:
            monitor.sampler_failed("diagnostic_completion_unverified")
            raise


def _completion_metadata(body, model, *, diagnostic=False):
    """Return a bounded description and the first failed response predicate."""
    try:
        response = _strict_json(bytes(body), "chat response")
    except EvidenceError:
        return {}, "malformed_response"
    if not isinstance(response, dict):
        return {}, "malformed_response"
    message = response.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    actual_model = response.get("model")
    metadata = {
        "model": actual_model if isinstance(actual_model, str) and actual_model in MODELS else None,
        "done": response.get("done") if type(response.get("done")) is bool else None,
        "done_reason": response.get("done_reason") if response.get("done_reason") in ("stop", "length", "load", "unload") else None,
        "content_nonempty": isinstance(content, str) and bool(content.strip()),
        "api_error_present": "error" in response,
    }
    if metadata["api_error_present"]:
        return metadata, "api_error"
    if actual_model != model:
        return metadata, "model_mismatch"
    if metadata["done"] is not True:
        return metadata, "done_not_true"
    if metadata["done_reason"] != "stop":
        return metadata, "done_reason_not_stop"
    if not metadata["content_nonempty"]:
        return metadata, "invalid_chat_content"
    if diagnostic:
        try:
            metadata["intent"] = parse_intent(content)
        except LLMResponseError:
            return metadata, "invalid_structured_intent"
        if metadata["intent"] != _DIAGNOSTIC_EXPECTED_INTENT:
            return metadata, "unexpected_diagnostic_intent"
    return metadata, None


def _observe_chat(ledger, grant, *, model, message, listener, monitor, observe, transport, port=None, echo=True,
                  diagnostic=False, startup_log=None, caller_deadline=None, early_deadline=False):
    if not isinstance(ledger, AuthorityLedger) or not isinstance(grant, TrustRequest):
        raise ClaimError("A protected Authority ledger and a scoped grant are required.")
    mapping_binding = {"supplement_sha256": grant.mapping_supplement_sha256,
                       "proposal_sha256": grant.mapping_proposal_sha256}
    scope = dict(
        session_id=grant.session_id, authorization_id=grant.authorization_id,
        execution_commit=grant.execution_commit, request_id=grant.item_id, model=model,
        listener=listener, monitoring_id=monitor.monitoring_id, mapping_binding=mapping_binding,
    )
    if early_deadline and (not diagnostic or port is not None or startup_log is None
                           or caller_deadline != FIXED_SETTINGS["timeout"]):
        raise ClaimError("Early deadline requires the separately bound live 4B drain scope.")
    expected = (diagnostic_chat_grant(**scope, predecessor_sha256=dict(grant.artifacts).get(_PREDECESSOR_ARTIFACT),
                                     upstream_drain=caller_deadline is not None, early_deadline=early_deadline)
                if diagnostic else simulated_chat_grant(message=message, **scope))
    url = _URL
    if diagnostic or port is not None:
        url = transport.url
    if port is not None:
        expected = (_isolated_upstream_grant(expected, port, caller_deadline)
                    if caller_deadline is not None else _fixture_scope(expected, port, echo=echo))
    if grant != expected or monitor.server != listener.identity or not _monitor_allows(monitor):
        raise ClaimError("Simulated exchange scope or independent monitoring differs.")
    payload = _diagnostic_payload(model) if diagnostic else _chat_payload(model, message)
    request_options = {"json": payload}
    headers = {_REQUEST_ID_HEADER: grant.item_id}
    if diagnostic:
        request_body = json_bytes(payload)
        if sha256(request_body) != dict(grant.artifacts)["chat-request"]:
            raise ClaimError("Diagnostic HTTP request bytes do not match the authorization.")
        request_options = {"content": request_body}
        headers["Content-Type"] = "application/json"
    if not ledger.consume(grant):
        raise ClaimError("Simulated chat authorization is unavailable or replayed.")
    # Reserve the request before dispatch, including across grants for the same request.
    identity = sha256(json_bytes([grant.execution_commit, grant.session_id, grant.item_id]))
    prefix = _diagnostic_name(grant, model) if diagnostic and port is None else f"isolated-chat-{identity}"
    binding = {"origin": _DIAGNOSTIC_ORIGIN if diagnostic and port is None else _ORIGIN,
               "grant": asdict(grant), "model": model, "model_digest": MODELS[model][1],
               "monitoring_id": monitor.monitoring_id}
    if diagnostic:
        binding["monitoring_context_sha256"] = sha256(json_bytes(monitor._collection_context))
    _seal(ledger, f"{prefix}-dispatch.json", binding)
    headers_at = status_code = reason = body_finished_at = body_finished_utc = completion_boundary = None
    body = bytearray()
    complete_body = False
    status = "completed"
    controller = None
    if caller_deadline is not None:
        controller = _CallerDeadline(ledger, grant, monitor, prefix, binding, monitor.clock(), caller_deadline)
        transport.upstream_deadline = controller.end_by
    with (controller or nullcontext()), httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                      timeout=FIXED_SETTINGS["timeout"]) as client:
        started_utc = datetime.now(UTC).isoformat()
        started = controller.started if controller is not None else monitor.clock()
        if early_deadline:
            def attribute_in_flight(progress):
                current = monitor.clock()
                progress["runner_attribution"] = "unverified"
                startup = startup_log(started_utc, datetime.now(UTC).isoformat())
                attributed = observe(grant.item_id, started, current, startup, progress=progress)
                progress["runner_attribution"] = "monitor_corroboration_unverified"
                _capture_attribution(grant.item_id, model, listener, monitor, attributed, started, current)
                progress["runner_attribution"] = "verified"
                return attributed

            transport.early_deadline = (controller, attribute_in_flight)
        try:
            with client.stream("POST", url, headers=headers, **request_options) as response:
                headers_at = monitor.clock()
                status_code = response.status_code
                if response.headers.get("content-encoding", "identity") != "identity":
                    reason = "invalid_response_framing"
                else:
                    for chunk in response.iter_bytes():
                        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                            body.extend(chunk[:_MAX_RESPONSE_BYTES - len(body)])
                            reason = "response_too_large"
                            break
                        body.extend(chunk)
                    else:
                        if diagnostic:
                            body_finished_at = monitor.clock()
                            body_finished_utc = datetime.now(UTC).isoformat()
                            if controller is not None:
                                controller.finish(body_finished_at)
                        advertised = response.headers.get("content-length")
                        complete_body = advertised is None or (
                            advertised.isascii() and advertised.isdecimal()
                            and len(advertised) <= 5 and int(advertised) == len(body)
                        )
                        if not complete_body:
                            reason = "invalid_response_framing"
                        elif diagnostic:
                            completion_boundary = monitor.completion_boundary(body_finished_at)
        except httpx.TimeoutException:
            if diagnostic:
                reason = "server_drain_unconfirmed"
            else:
                status = "client_timeout"
        except httpx.HTTPError:
            reason = "server_drain_unconfirmed" if diagnostic else "Simulated upstream exchange did not complete."
        except _ResponseFramingError as exc:
            status_code = exc.http_status
            reason = "invalid_response_framing_or_correlation"
        except ClaimError:
            reason = "transport_gate_rejected"
        ended = monitor.clock() if body_finished_at is None else body_finished_at
        ended_utc = body_finished_utc or datetime.now(UTC).isoformat()
        if controller is not None and not controller._finished:
            controller.finish(ended)
    metadata = {}
    if complete_body:
        metadata, validation = _completion_metadata(body, model, diagnostic=diagnostic)
        reason = reason or (validation if status_code == 200 or validation == "api_error" else "unexpected_http_status")
    evidence = {**binding, "dispatched_at": started, "headers_at": headers_at, "observed_at": ended,
                "dispatched_utc": started_utc, "observed_utc": ended_utc, "http_status": status_code,
                "response_sha256": sha256(body) if complete_body else None,
                "response_prefix_sha256": sha256(body) if body and not complete_body else None,
                "response_bytes_observed": len(body), "completion_metadata": metadata}
    if diagnostic:
        evidence["monitoring_completion_boundary"] = completion_boundary
    if early_deadline:
        evidence["early_trigger_evaluation"] = controller.early_evaluation_evidence()
    startup = None
    if startup_log is not None:
        try:
            startup = startup_log(started_utc, ended_utc)
        except (OSError, ValueError, TypeError, KeyError):
            reason = reason or "startup_attribution_unconfirmed"

    if controller is not None and controller.at is not None:
        attribution = None
        try:
            if (reason is not None or controller.error is not None or not complete_body
                    or controller.reference is None or not controller.within_drain(ended, ended)
                    or transport.sent_at is None or transport.sent_at > controller.at
                    or completion_boundary is None or not completion_boundary["fresh"]):
                raise ClaimError("server_drain_unconfirmed")
            observation = observe(grant.item_id, started, ended, startup)
            attribution = _capture_attribution(grant.item_id, model, listener, monitor, observation,
                                               started, ended, boundary=completion_boundary)
            early = controller.early_attribution
            if early is not None and (observation.child != early.child
                                      or any(observation.startup.get(key) != early.startup.get(key) for key in
                                             ("port", "started_utc", "model_blob_digest", "executable"))):
                raise ClaimError("server_drain_unconfirmed")
            if (not any(started <= row.acquired <= row.received <= controller.at
                        and row.child == observation.child.identity and not row.reasons for row in monitor.samples())
                    or not monitor.completion_health() or not controller.within_drain(ended, monitor.clock())):
                raise ClaimError("server_drain_unconfirmed")
        except (OSError, ValueError, TypeError, KeyError):
            monitor.sampler_failed("server_drain_unconfirmed")
            return _seal(ledger, f"{prefix}-drain.json", {
                **evidence, "status": "server_drain_unconfirmed", "caller_timeout": controller.reference,
                "reason": reason or "terminal_attribution_or_deadline_unconfirmed",
            })
        return _seal(ledger, f"{prefix}-drain.json", {
            **evidence, "status": "original_exchange_drained", "caller_timeout": controller.reference,
            "drain_elapsed_seconds": ended - controller.at, "attribution": attribution,
        })

    def reject(reason_code):
        monitor.sampler_failed("diagnostic_completion_unverified" if diagnostic else "isolated_completion_unverified")
        children = monitor.child_observations() if diagnostic else []
        _seal(ledger, f"{prefix}-rejected.json", {**evidence, "status": "rejected", "reason": reason_code,
                                                "startup": startup, "observed_children": children})

    if reason is not None:
        reject(reason)
        raise ClaimError(reason)
    if (not _number(started) or not _number(ended) or ended < started
            or (headers_at is not None and (not _number(headers_at) or not started <= headers_at <= ended))):
        reject("invalid_authority_timing")
        raise ClaimError("Invalid Authority exchange timing.")
    if diagnostic and (completion_boundary is None or not completion_boundary["fresh"]):
        reject("diagnostic_monitoring_stale_at_completion")
        raise ClaimError("diagnostic_monitoring_stale_at_completion")
    try:
        observation = observe(grant.item_id, started, ended, startup) if diagnostic else observe(grant.item_id)
        attribution = _capture_attribution(grant.item_id, model, listener, monitor, observation, started, ended,
                                           boundary=completion_boundary)
    except (OSError, ValueError, TypeError, KeyError):
        reject("process_or_monitoring_attribution_unconfirmed")
        raise
    document = {**evidence, "status": status, "attribution": attribution}
    return _seal(ledger, f"{prefix}-{status}.json", document)
