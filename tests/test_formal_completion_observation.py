from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from benchmarks.compare_intent_runs import EvidenceError, _Reader
from benchmarks.formal_attempt_store import ClaimError, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_completion_observation import (
    ChatAttribution, ObservedProcess, observe_simulated_chat, simulated_chat_grant,
)
from benchmarks.formal_intent_run import MODELS
from benchmarks.formal_monitor import ResourceMonitor, Phase
from benchmarks.formal_request_drain import (
    SimulatedProcessHandle, seal_simulated_process_exit, simulated_termination_grant,
)
from test_formal_attempt_store import CHILD, SERVER
from test_formal_independent_monitoring import frame


def observed(identity, executable):
    epoch = datetime(1601, 1, 1, tzinfo=UTC)
    elapsed = datetime.fromisoformat(identity.started_utc) - epoch
    ticks = (elapsed.days * 86400 + elapsed.seconds) * 10_000_000 + elapsed.microseconds * 10
    return ObservedProcess(identity, executable, ticks)


def payload(**changes):
    return {**{"model": "qwen3:4b", "done": True, "done_reason": "stop",
               "message": {"content": "simulated"}}, **changes}


@pytest.fixture
def exchange(tmp_path):
    ledger = AuthorityLedger(tmp_path)
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    child = observed(CHILD, r"C:\fixture\runner.exe")
    model = "qwen3:4b"
    attribution = ChatAttribution("request-one", model, MODELS[model][1], listener, child)
    clock = [0.25]
    monitor = ResourceMonitor(anchor=0, monitoring_id="monitor-one", adapter_id="fixture",
                              server=SERVER, phase=Phase("formal", "resident", CHILD), clock=lambda: clock[0])
    peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})
    assert monitor.ingest(frame(peer, 0))
    scope = dict(session_id="session-one", authorization_id="auth-one", execution_commit="a"*40,
                 request_id=attribution.request_id, model=model, listener=listener, monitoring_id=monitor.monitoring_id,
                 message="Synthetic non-dataset message",
                 mapping_binding={"supplement_sha256": "d"*64, "proposal_sha256": "e"*64})
    grant = simulated_chat_grant(**scope)
    expires = datetime.now(UTC) + timedelta(minutes=1)
    ledger.issue(grant, expires)

    def run(result, *, observation=attribution, auth=grant, fail_monitor=False, message=scope["message"]):
        def handler(request):
            assert request.method == "POST" and str(request.url) == "https://ollama.invalid/api/chat"
            body = json.loads(request.content)
            assert body["stream"] is False and body["options"]["num_ctx"] == 2048
            clock[0] = 1.25
            assert monitor.ingest(frame(peer, 1))
            if fail_monitor:
                monitor.sampler_failed("fixture interruption")
            if isinstance(result, Exception):
                raise result
            return result

        return observe_simulated_chat(ledger, auth, model=model, message=message, listener=listener,
                                      monitor=monitor, observe=lambda _: observation, handler=handler)

    return SimpleNamespace(ledger=ledger, run=run, grant=grant, child=child, attribution=attribution,
                           expires=expires, scope=scope)


def test_authority_owns_response_and_seals_hash_once(exchange):
    response = httpx.Response(200, json=payload())
    ref = exchange.run(response)
    record = json.loads(_Reader(exchange.ledger.path.parent).artifact(ref, "completion"))
    assert record["status"] == "completed" and record["origin"] == "isolated_offline_verification"
    assert record["attribution"]["request_id"] == exchange.grant.item_id
    assert record["attribution"]["child"]["creation_filetime"] == exchange.child.creation_filetime
    assert record["response_sha256"] == sha256(response.content)
    with pytest.raises(ClaimError, match="replayed"):
        exchange.run(response)
    second = simulated_chat_grant(**{**exchange.scope, "authorization_id": "auth-two"})
    exchange.ledger.issue(second, exchange.expires)
    with pytest.raises(FileExistsError):
        exchange.run(response, auth=second)


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://other.invalid/api/chat"}),
    httpx.Response(200, content=b'{"done":true'),
    httpx.Response(200, json=payload(), headers={"Content-Length": "9999"}),
    httpx.Response(200, json=payload(model="qwen3:8b-q4_K_M")),
    httpx.Response(200, json=payload(done=False)),
    httpx.Response(200, json=payload(done_reason="unload")),
    httpx.Response(200, json=payload(message={"content": "  "})),
    httpx.ReadError("simulated connection closure"),
])
def test_incomplete_or_unrelated_exchange_has_no_completion_seal(exchange, response):
    with pytest.raises((ClaimError, EvidenceError)):
        exchange.run(response)
    assert not list(exchange.ledger.path.parent.glob("*-completed.json"))


def test_wrong_request_and_summary_cannot_supply_attribution(exchange):
    wrong = replace(exchange.attribution, request_id="other-request")
    with pytest.raises(ClaimError, match="attribution"):
        exchange.run(httpx.Response(200, json=payload()), observation=wrong)


def test_failed_monitor_prevents_completion(exchange):
    with pytest.raises(ClaimError, match="monitoring"):
        exchange.run(httpx.Response(200, json=payload()), fail_monitor=True)


@pytest.mark.parametrize(("body", "reason"), [
    (payload(model="qwen3:8b-q4_K_M"), "model_mismatch"),
    (payload(model=["unexpected"]), "model_mismatch"),
    (payload(done=1), "done_not_true"),
    (payload(done_reason="length"), "done_reason_not_stop"),
    (payload(message={"content": " "}), "invalid_chat_content"),
    (payload(error="private error text"), "api_error"),
    (b'{"done":', "malformed_response"),
    (b'{"done":true,"done":false}', "malformed_response"),
])
def test_rejected_response_seals_exact_body_hash_and_safe_reason(exchange, body, reason):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    response = httpx.Response(200, content=raw)
    with pytest.raises(ClaimError, match=reason):
        exchange.run(response)
    path, = exchange.ledger.path.parent.glob("*-rejected.json")
    document = json.loads(path.read_bytes())
    assert document["status"] == "rejected" and document["reason"] == reason
    assert document["http_status"] == 200 and document["response_sha256"] == sha256(raw)
    assert document["response_bytes_observed"] == len(raw)
    assert document["response_prefix_sha256"] is None
    assert not list(exchange.ledger.path.parent.glob("*-completed.json"))
    assert b"private error text" not in path.read_bytes()
    assert b'"content":' not in path.read_bytes()
    if reason == "done_reason_not_stop":
        assert document["completion_metadata"]["done_reason"] == "length"


def test_truncated_body_is_sealed_only_as_partial_hash(exchange):
    raw = b'{"done":true}'
    with pytest.raises(ClaimError, match="framing"):
        exchange.run(httpx.Response(200, content=raw, headers={"Content-Length": "50"}))
    path, = exchange.ledger.path.parent.glob("*-rejected.json")
    evidence = json.loads(path.read_bytes())
    assert evidence["response_sha256"] is None
    assert evidence["response_prefix_sha256"] == sha256(raw)


def test_grant_binds_exact_message_before_consumption(exchange):
    with pytest.raises(ClaimError, match="scope"):
        exchange.run(httpx.Response(200, json=payload()), message="Changed fixture")
    assert exchange.ledger.consume(exchange.grant)


def fallback(exchange):
    receipt = exchange.run(httpx.ReadTimeout("simulated client timeout"))
    grant = simulated_termination_grant(exchange.ledger, receipt, authorization_id="terminate-one")
    handle = SimulatedProcessHandle(exchange.child, (exchange.grant.item_id,), 2, 2, 20, True, 1)
    return receipt, grant, handle


def test_exclusive_native_mock_exit_invalidates_warm_attempt(exchange):
    receipt, grant, handle = fallback(exchange)
    with pytest.raises(ClaimError, match="server_drain_unconfirmed"):
        seal_simulated_process_exit(exchange.ledger, receipt, grant, handle, checked_at=31.25)
    exchange.ledger.issue(grant, exchange.expires)
    ref = seal_simulated_process_exit(exchange.ledger, receipt, grant, handle, checked_at=31.25)
    record = json.loads(_Reader(exchange.ledger.path.parent).artifact(ref, "mock native exit"))
    assert record["warm_attempt_invalid"] is True
    assert record["elapsed_seconds"] == 30
    with pytest.raises(ClaimError, match="server_drain_unconfirmed"):
        seal_simulated_process_exit(exchange.ledger, receipt, grant, handle, checked_at=31.25)


@pytest.mark.parametrize("fault", ["reused_pid", "wrong_executable", "shared", "stale_activity",
                                   "no_signal", "late", "wrong_grant"])
def test_exit_fallback_fails_closed(exchange, fault):
    receipt, grant, handle = fallback(exchange)
    exchange.ledger.issue(grant, exchange.expires)
    checked = 22
    if fault == "reused_pid":
        handle = replace(handle, process=replace(exchange.child, creation_filetime=exchange.child.creation_filetime + 1))
    elif fault == "wrong_executable":
        handle = replace(handle, process=replace(exchange.child, executable=r"C:\fixture\other.exe"))
    elif fault == "shared":
        handle = replace(handle, active_request_ids=(*handle.active_request_ids, "another-request"))
    elif fault == "stale_activity":
        handle = replace(handle, active_observed_at=1.5)
    elif fault == "no_signal":
        handle = replace(handle, wait_signaled=False)
    elif fault == "late":
        checked = 31.251
    else:
        grant = exchange.grant
    with pytest.raises(ClaimError, match="server_drain_unconfirmed"):
        seal_simulated_process_exit(exchange.ledger, receipt, grant, handle, checked_at=checked)
    assert not list(exchange.ledger.path.parent.glob("isolated-exit-*.json"))
