from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from dataclasses import replace
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread, Timer
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from benchmarks import formal_completion_observation as observation
from benchmarks.compare_intent_runs import _Reader
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_independent_monitoring import DiagnosticMonitoring
from benchmarks.formal_intent_run import MODELS
from benchmarks.formal_monitor import Phase
from benchmarks.formal_windows_runner import WindowsRunner
from test_formal_independent_monitoring import frame
from test_formal_attempt_store import CHILD, SERVER
from test_formal_completion_observation import observed


@pytest.mark.parametrize(("observed", "checked", "ok"), [
    (42, 42, True), (42, 42.000001, False), (42.000001, 42.000002, False), (11.999999, 12, False),
])
def test_drain_deadline_boundary(observed, checked, ok):
    window = SimpleNamespace(at=12., end_by=42.)
    assert observation._CallerDeadline.within_drain(window, observed, checked) is ok


@pytest.mark.parametrize("mode", ["attributed", "response-ready", "response-during-attribution",
                                  "response-during-delayed-metadata", "unattributed", "wrong-request"])
def test_diagnostic_trigger_prefers_response_and_requires_attribution(tmp_path, mode):
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    child = observed(CHILD, r"C:\fixture\llama-server.exe")
    ledger = AuthorityLedger(tmp_path)
    monitor = DiagnosticMonitoring(anchor=monotonic(), monitoring_id="monitor", adapter_id="fixture",
                                   server=SERVER, phase=Phase("fixture", "transition"))
    monitor.exchange_allowed = lambda: not monitor._dispatch_blocked
    monitor.early_observation_running = lambda: not monitor._dispatch_blocked
    scope = dict(session_id="fixture", authorization_id="fixture-chat", execution_commit="a" * 40,
                 request_id="request", model="qwen3:4b", listener=listener, monitoring_id=monitor.monitoring_id,
                 mapping_binding={"supplement_sha256": "b" * 64, "proposal_sha256": "c" * 64})
    natural = observation.diagnostic_chat_grant(**scope, upstream_drain=True)
    grant = observation.diagnostic_chat_grant(**scope, upstream_drain=True, early_deadline=True)
    assert grant != natural
    assert dict(grant.artifacts)["chat-request"] == dict(natural.artifacts)["chat-request"]
    with pytest.raises(ClaimError):
        observation.diagnostic_chat_grant(**scope, early_deadline=True)
    with pytest.raises(ClaimError):
        observation.diagnostic_chat_grant(**{**scope, "model": "qwen3:8b-q4_K_M"},
                                          upstream_drain=True, early_deadline=True)
    upstream, remote = socket.socketpair()
    with upstream, remote:
        hard_stops = []
        seen = []
        attrib = observation.ChatAttribution(grant.item_id, "qwen3:4b", MODELS["qwen3:4b"][1], listener, child)
        if mode == "response-ready":
            remote.sendall(b"response")

        def attribute(_progress):
            seen.append(True)
            if mode == "response-during-delayed-metadata":
                arrival = Timer(.10, remote.sendall, args=(b"response",))
                arrival.start()
                started = monotonic()
                sleep(.16)
                arrival.join()
                _progress.update(runner_attribution="verified", model="verified", context="verified")
                print(f"fixture metadata wait={monotonic()-started:.6f}s")
            if mode in ("response-during-attribution", "unattributed", "wrong-request"):
                remote.sendall(b"response")
            if mode == "unattributed":
                raise ClaimError("No unambiguous runner.")
            return replace(attrib, request_id="other") if mode == "wrong-request" else attrib

        with observation._CallerDeadline(ledger, grant, monitor, "fixture", {}, monotonic(), 15) as deadline:
            observation._FixtureHTTPTransport._wait_for_early_attribution(
                upstream, deadline, attribute, hard_stops.append)
            if mode == "attributed":
                assert len(hard_stops) == 1 and hard_stops[0] - deadline.at == pytest.approx(30)
                assert deadline.early_attribution == attrib and not monitor.exchange_allowed()
                remote.sendall(b"response")
                saved = json.loads(_Reader(tmp_path).artifact(deadline.reference, "timeout"))
                assert saved["timeout_kind"] == "diagnostic_early_caller_deadline"
                assert saved["status"] == "client_timeout"
                assert saved["trigger_attribution"]["child"] == asdict(child)
            else:
                assert not hard_stops and deadline.at is None and monitor.exchange_allowed()
            assert bool(seen) == (mode != "response-ready")
            assert upstream.recv(8) == b"response"


@pytest.mark.parametrize(("native_delay", "metadata_delay", "metadata_available", "failed_at", "decision"), [
    (.035, .050, True, None, "triggered"),
    (.080, .150, True, None, "triggered"),
    (.080, .290, True, None, "triggered"),
    (.080, .450, True, None, "response_ready"),
    (.035, .120, False, None, "response_ready"),
    (.035, .500, False, None, "response_ready"),
    (.035, .050, True, .8, "monitoring_stopped"),
])
def test_replay_observed_gap_and_runner_ready_window(
        tmp_path, monkeypatch, native_delay, metadata_delay, metadata_available, failed_at, decision):
    """Replay acquisition gaps and nonzero native and metadata latency independently."""
    now = [0.]
    ready_at, response_at = 4.009624, 4.4292159
    formal_gaps = ((.6644562, .9646527), (1.6724782, 1.9495086),
                   (2.6570719, 3.0397165), (3.6663033, 3.9427396))
    monitor = SimpleNamespace(clock=lambda: now[0], server=SERVER, sampler_failed=lambda _: None)
    monitor.early_observation_running = lambda: failed_at is None or now[0] < failed_at
    monitor.exchange_allowed = lambda: monitor.early_observation_running() and not any(
        start <= now[0] < end for start, end in formal_gaps)
    monitor.block_diagnostic_dispatch = lambda: None

    def response_select(_read, _write, _error, wait):
        now[0] = max(now[0], min(now[0] + wait, response_at))
        return ([object()] if now[0] >= response_at else [], [], [])

    monkeypatch.setattr(observation, "select", response_select)
    ledger = AuthorityLedger(tmp_path)
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    child = observed(CHILD, r"C:\fixture\llama-server.exe")
    grant = observation.diagnostic_chat_grant(
        session_id="replay", authorization_id="replay", execution_commit="a" * 40, request_id="replay",
        model="qwen3:4b", listener=listener, monitoring_id="replay",
        mapping_binding={"supplement_sha256": "b" * 64, "proposal_sha256": "c" * 64},
        upstream_drain=True, early_deadline=True,
    )
    attribution = observation.ChatAttribution(grant.item_id, "qwen3:4b", MODELS["qwen3:4b"][1], listener, child)
    checked = []

    def attribute(row):
        started = now[0]
        now[0] += native_delay
        # Creation and the first eligible sample alone do not establish listener-port attribution.
        if started < 1.1667019 or now[0] < ready_at:
            row["runner_attribution"] = "unverified"
            raise ClaimError("Fixture runner port not yet attributable.")
        row["runner_attribution"] = "verified"
        checked.append(now[0])
        now[0] += metadata_delay
        row.update(model="verified" if metadata_available else "metadata_unavailable",
                   context="verified" if metadata_available else "metadata_unavailable")
        if not metadata_available:
            raise OSError("Fixture /api/ps unavailable")
        return attribution

    deadline = observation._CallerDeadline(ledger, grant, monitor, "fixture", {}, 0., 15.)
    observation._FixtureHTTPTransport._wait_for_early_attribution(object(), deadline, attribute, lambda _: None)
    trace = deadline.early_evaluation_evidence()
    assert trace["final_decision"] == decision
    assert any(row["decision"] == "monitoring_temporarily_ineligible" for row in trace["evaluations"])
    if decision == "triggered":
        assert ready_at < deadline.at < response_at
        assert trace["evaluations"][-1]["model"] == trace["evaluations"][-1]["context"] == "verified"
    elif decision == "response_ready":
        assert deadline.at is None and checked
    else:
        assert deadline.at is None and not checked
    print(f"replay native={native_delay:.3f}s metadata={metadata_delay:.3f}s available={metadata_available} "
          f"decision={decision} at={now[0]:.6f}s")


def test_early_evaluation_evidence_keeps_first_and_last_decisions():
    monitor = SimpleNamespace(clock=lambda: 0.)
    deadline = observation._CallerDeadline(None, None, monitor, "fixture", {}, 0., 15.)
    for index in range(200):
        deadline.record_early_evaluation({"started_at": index, "decision": f"decision-{index}"})
    trace = deadline.early_evaluation_evidence()
    assert trace["evaluation_count"] == 200
    assert trace["omitted_count"] == 136
    assert [row["started_at"] for row in trace["evaluations"]] == [*range(16), *range(152, 200)]
    assert trace["final_decision"] == "decision-199"


@pytest.mark.skipif(os.name != "nt", reason="Windows native fixture identities")
@pytest.mark.parametrize("mode", ["normal", "drained", "malformed", "incomplete", "wrong-id",
                                  "ambiguous", "lost", "monitor-failed"])
def test_original_upstream_exchange_survives_caller_deadline(tmp_path, mode):
    blocked = Event()
    requests = []
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                received = self.rfile.read(int(self.headers["Content-Length"]))
                assert received == observation.json_bytes(observation._diagnostic_payload("qwen3:4b"))
                requests.append(self.headers[observation._REQUEST_ID_HEADER])
                sleep(max(0, anchor + 1.05 - monotonic()))
                now = monotonic()
                assert monitor.ingest(frame(peer, 1, monotonic=now, server=asdict(listener.identity),
                                            child=asdict(child.identity)))
                if mode != "normal":
                    assert blocked.wait(2)
                    if mode == "lost":
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    if mode == "monitor-failed":
                        monitor.sampler_failed("fixture_interruption")
                response = b'{"model":"qwen3:4b","done":true,"done_reason":"stop","message":{"content":"{\\"intent\\":\\"order\\"}"}}'
                if mode == "malformed":
                    response = b'{"done":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(response) + (4 if mode == "incomplete" else 0)))
                self.send_header(observation._REQUEST_ID_HEADER, "replacement" if mode == "wrong-id" else requests[0])
                self.end_headers()
                self.wfile.write(response)
            except Exception as exc:
                errors.append(exc)

    executable = str(Path(sys.executable).resolve(strict=True))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, subprocess.Popen(
            [executable, "-I", "-B", "-c", "import sys; sys.stdin.buffer.read()"],
            stdin=subprocess.PIPE) as worker:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with WindowsRunner.existing(os.getpid()) as handle, WindowsRunner.existing(worker.pid) as runner:
                listener, child = (observation._native_observation(process) for process in (handle, runner))
                anchor = monotonic() - .87
                monitor = DiagnosticMonitoring(anchor=anchor, monitoring_id="fixture", adapter_id="fixture",
                                               server=listener.identity, phase=Phase("fixture", "transition"))
                monitor._sampler = SimpleNamespace(returncode=None)
                monitor._last_mapping_review = monotonic()
                monitor._mapping_expiry = datetime.now(UTC) + timedelta(minutes=1)
                monitor._collection_context = {"session_id": "fixture", "execution_commit": "a" * 40}
                peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})
                assert monitor.ingest(frame(peer, 0, monotonic=monotonic(), server=asdict(listener.identity),
                                            child=None, child_status="absent"))
                gate = monitor.block_diagnostic_dispatch

                def block():
                    gate()
                    blocked.set()

                monitor.block_diagnostic_dispatch = block
                ledger = AuthorityLedger(tmp_path)
                port = server.server_port
                scope = dict(session_id="fixture", authorization_id="first", execution_commit="a" * 40,
                             request_id="request-one", model="qwen3:4b", listener=listener,
                             monitoring_id=monitor.monitoring_id,
                             mapping_binding={"supplement_sha256": "b" * 64, "proposal_sha256": "c" * 64})
                grant = observation.isolated_upstream_drain_grant(port=port, caller_deadline=.65, **scope)
                ledger.issue(grant, datetime.now(UTC) + timedelta(minutes=1))

                def attribute(request_id, *_):
                    return observation.ChatAttribution("replacement" if mode == "ambiguous" else request_id,
                                                       "qwen3:4b", MODELS["qwen3:4b"][1],
                                                       observation._native_observation(handle),
                                                       observation._native_observation(runner))

                options = dict(port=port, process=handle, listener=listener, monitor=monitor,
                               observe=attribute, caller_deadline=.65)
                ref = observation.observe_isolated_upstream_drain(ledger, grant, **options)
                reader = _Reader(tmp_path)
                result = json.loads(reader.artifact(ref, "result"))
                assert requests == ["request-one"] and not errors
                if mode == "normal":
                    assert result["status"] == "completed"
                    assert not list(tmp_path.glob("*-caller-timeout.json"))
                else:
                    caller = reader.artifact(result["caller_timeout"], "caller timeout")
                    timeout = json.loads(caller)
                    assert timeout["status"] == "client_timeout"
                    assert timeout["timeout_kind"] == "isolated_early_caller_deadline"
                    assert (tmp_path / result["caller_timeout"]["path"]).read_bytes() == caller
                    assert not list(tmp_path.glob("*-completed.json"))
                    assert not monitor.exchange_allowed()
                    fresh = observation.isolated_upstream_drain_grant(
                        port=port, caller_deadline=.65, **{**scope, "authorization_id": "second", "request_id": "retry"})
                    ledger.issue(fresh, datetime.now(UTC) + timedelta(minutes=1))
                    assert not ledger.consume(fresh)
                    with pytest.raises(ClaimError):
                        observation.observe_isolated_upstream_drain(ledger, fresh, **options)
                    if mode == "drained":
                        assert result["status"] == "original_exchange_drained"
                        assert result["attribution"]["child"] == asdict(child)
                        assert 0 <= result["drain_elapsed_seconds"] <= 30
                    else:
                        assert result["status"] == "server_drain_unconfirmed"
                        if mode == "monitor-failed":
                            assert "fixture_interruption" in monitor.state().details
        finally:
            worker.stdin.close()
            server.shutdown()
            thread.join(3)
