from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks.compare_intent_runs import TrustRequest, _drain, _Reader
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_authority import AuthorityLedger
from benchmarks import formal_request_drain as drain
from benchmarks.formal_request_drain import seal_simulated_drain, verify_simulated_drain
from test_formal_attempt_store import CHILD, SERVER
from test_formal_completion_observation import observed


@pytest.fixture
def trace():
    context = dict(session_id="session-1", attempt_id="attempt-1", channel_id="channel-1")
    identity = dict(**context, request_id="request-1", server=asdict(SERVER), child=asdict(CHILD))
    return (context, dict(**identity, dispatched_at=10),
            dict(**identity, event="generation_ended", ended_at=20, observed_at=21))


@pytest.mark.parametrize("terminal", ["generation_ended", "generation_cancelled"])
def test_exact_terminal_evidence_and_inclusive_deadline(trace, terminal):
    context, dispatch, event = trace
    event["event"] = terminal
    doc = verify_simulated_drain(context, dispatch, [event], timed_out_at=12, checked_at=42)
    assert doc["drain"]["elapsed_seconds"] == 30
    assert _drain(doc["drain"], asdict(SERVER), asdict(CHILD)) == "request-1"


@pytest.mark.parametrize("change", [
    {"request_id": "other"},
    {"attempt_id": "other"},
    {"channel_id": "other"},
    {"session_id": "other"},
    {"event": "client_disconnect"},
    {"event": "http_200"},
    {"ended_at": 11},
    {"observed_at": 19},
    {"observed_at": 43},
    {"ended_at": True},
    {"ended_at": float("nan")},
])
def test_unattributed_or_out_of_order_evidence_fails_closed(trace, change):
    context, dispatch, event = trace
    with pytest.raises(ClaimError):
        verify_simulated_drain(context, dispatch, [{**event, **change}], timed_out_at=12, checked_at=42)


def test_reused_process_identity_rejected(trace):
    context, dispatch, event = trace
    for process in ("server", "child"):
        reused = {**event[process], "started_utc": "2026-01-02T00:00:00+00:00"}
        with pytest.raises(ClaimError, match="process identity"):
            verify_simulated_drain(context, dispatch, [{**event, process: reused}],
                                   timed_out_at=12, checked_at=22)


def test_missing_duplicate_and_late_confirmation_rejected(trace):
    context, dispatch, event = trace
    for events in ([], [event, dict(event)]):
        with pytest.raises(ClaimError, match="Missing or ambiguous"):
            verify_simulated_drain(context, dispatch, events, timed_out_at=12, checked_at=22)
    with pytest.raises(ClaimError, match="30-second"):
        verify_simulated_drain(context, dispatch, [event], timed_out_at=12, checked_at=42.001)


def test_seal_is_hash_bound_isolated_and_write_once(tmp_path, trace):
    context, dispatch, event = trace
    ledger = AuthorityLedger(tmp_path)
    with pytest.raises(ClaimError, match="Missing or ambiguous"):
        seal_simulated_drain(ledger, context, dispatch, [], timed_out_at=12, checked_at=22)
    assert not list(tmp_path.glob("isolated-drain-*.json"))
    options = dict(timed_out_at=12, checked_at=22)
    ref = seal_simulated_drain(ledger, context, dispatch, [event], **options)
    data = _Reader(tmp_path).artifact(ref, "simulated drain")
    assert json.loads(data)["origin"] == "isolated_offline_verification"
    with pytest.raises(ClaimError, match="not from the independent"):
        ledger._observation_digest(ref["path"])
    with pytest.raises(FileExistsError):
        seal_simulated_drain(ledger, context, dispatch, [event], **options)
    assert (tmp_path / ref["path"]).read_bytes() == data


@pytest.mark.skipif(os.name != "nt", reason="Windows retained native process handles")
@pytest.mark.parametrize("interrupt", [True, False])
def test_isolated_windows_timeout_transport(tmp_path, interrupt):
    entered, release = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/authority-fixture/chat"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert drain.sha256(body) == drain._TIMEOUT_PAYLOAD_SHA256
            entered.set()
            if interrupt:
                release.wait(5)
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header(drain._REQUEST_ID_HEADER, self.headers[drain._REQUEST_ID_HEADER])
            self.end_headers()
            self.wfile.write(b"{}")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            ledger = AuthorityLedger(tmp_path)
            monitor = Mock()
            monitor.state.return_value.permits_allowed = True
            monitor.exchange_allowed.side_effect = lambda: not monitor.sampler_failed.called
            monitor.sampler_failed.side_effect = lambda _: setattr(monitor.state.return_value, "permits_allowed", False)
            scope = dict(session_id="fixture", authorization_id="chat-fixture", execution_commit="a"*40,
                         request_id="work", model="qwen3:4b", monitoring_id="monitor", message="fixture",
                         mapping_binding={"supplement_sha256": "b"*64, "proposal_sha256": "c"*64})
            with drain.WindowsRunner.existing(os.getpid()) as handle:
                listener = drain._native_observation(handle)
                grant = drain.isolated_timeout_grant(port=server.server_port, listener=listener, **scope)
                termination = drain.isolated_conditional_termination_grant(grant, authorization_id="conditional")
                for request in (grant, termination):
                    ledger.issue(request, datetime.now(UTC)+timedelta(minutes=1))
                options = dict(port=server.server_port, process=handle, listener=listener, monitor=monitor,
                               scope=scope, active=lambda _: interrupt and entered.wait(2) and not release.is_set())
                ref = drain.observe_isolated_timeout(ledger, grant, termination, **options)
                assert not ledger.consume(termination)
                with pytest.raises(ClaimError):
                    drain.observe_isolated_timeout(ledger, grant, termination, **options)
                result = json.loads(_Reader(tmp_path).artifact(ref, "isolated result"))
                if interrupt:
                    assert result["status"] == "original_process_exit_confirmed"
                    assert result["exit_code"] == 1 and result["warm_attempt_invalid"]
                    event = json.loads(_Reader(tmp_path).artifact(result["event"], "isolated event"))
                    assert event["kind"] == "injected_diagnostic_interruption"
                    assert event["runner"]["identity"]["parent_pid"] == os.getpid()
                    assert result["exit_confirmed_at"] - event["interrupted_at"] <= 30
                    assert not monitor.exchange_allowed()
                else:
                    assert result["status"] == "completed_without_injection"
                    monitor.sampler_failed.assert_not_called()
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("fault", [None, "missing", "revoked", "expired", "replayed", "wrong_runner", "shared", "late"])
def test_conditional_exit_rejects_unverified_or_late_operations(tmp_path, fault):
    ledger = AuthorityLedger(tmp_path)
    chat = TrustRequest("simulated_chat_authorization", "fixture", "a"*40, "chat", "request", "b"*64,
                        (("isolated-timeout-fixture", drain._TIMEOUT_PAYLOAD_SHA256),))
    cond = drain.isolated_conditional_termination_grant(chat, authorization_id="conditional")
    ledger.issue(cond, datetime.now(UTC)+timedelta(minutes=1))
    ledger.issue(chat, datetime.now(UTC)+timedelta(minutes=1))
    assert ledger.consume(chat)
    identity = observed(CHILD, r"C:\fixture\python.exe")
    work = SimpleNamespace(identity=identity, verify=Mock(), handle=Mock())
    work.handle.wait.return_value = 1
    trigger = SimpleNamespace(work=work, at=10., active=lambda _: fault != "shared",
                              clock=Mock(side_effect=[11., 12., 13., 41. if fault == "late" else 40.]))
    event = {"runner": asdict(identity) if fault != "wrong_runner" else {},
             "grant": asdict(chat), "origin": "isolated_offline_verification",
             "kind": "injected_diagnostic_interruption"}
    reference = drain._seal(ledger, "event.json", event)
    if fault == "revoked":
        assert ledger.revoke_isolated_termination(cond)
    elif fault == "expired":
        with ledger._connect() as db:
            db.execute("UPDATE grants SET expires=? WHERE id=?", ("2025-01-01T00:00:00+00:00", cond.authorization_id))
    elif fault == "replayed":
        assert ledger.consume_isolated_termination(cond, reference)
    if fault is None:
        result = drain._settle_isolated_exit(ledger, chat, cond, trigger, event, reference)
        assert result["exit_confirmed_at"] == 40 and result["warm_attempt_invalid"]
        assert not ledger.consume_isolated_termination(cond, reference)
        return
    with pytest.raises(ClaimError, match="server_drain_unconfirmed"):
        drain._settle_isolated_exit(ledger, chat, None if fault == "missing" else cond, trigger, event, reference)
    assert work.handle.terminate.called == (fault == "late")


def test_live_timeout_requires_exclusive_admission():
    with pytest.raises(ClaimError, match="exclusive Ollama work admission"):
        drain.observe_ollama_timeout_diagnostic()
