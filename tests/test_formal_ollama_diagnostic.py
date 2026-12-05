import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from time import monotonic
from types import SimpleNamespace
import unicodedata

import httpx
import pytest

from benchmarks import formal_completion_observation as diagnostic
from benchmarks.compare_intent_runs import _Reader
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_independent_monitoring import DiagnosticMonitoring
from benchmarks.formal_intent_run import FIXED_SETTINGS, MODELS
from benchmarks.formal_monitor import Phase
from benchmarks.score_intents import load_approved_cases
from shared import llm_client
from shared.config import LLMConfig
from shared.intent_classifier import INTENT_SCHEMA, classify_intent, intent_messages
from test_formal_attempt_store import CHILD, SERVER
from test_formal_completion_observation import observed
from test_formal_diagnostic_predecessor import predecessor
from test_formal_independent_monitoring import frame


def test_production_http_payload_exactly_matches_fixed_diagnostic(monkeypatch):
    requests = []
    mock_response = {"model": "qwen3:4b", "done": True, "done_reason": "stop",
                     "message": {"content": '{"intent":"order"}'}}

    def observe(request):
        requests.append(request)
        return httpx.Response(200, json=mock_response)

    def async_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(observe), **kwargs)

    monkeypatch.setattr(llm_client, "httpx", SimpleNamespace(
        AsyncClient=async_client, TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
        HTTPStatusError=httpx.HTTPStatusError,
    ))
    monkeypatch.setattr(llm_client, "load_llm_config", lambda: LLMConfig(model="qwen3:4b", **FIXED_SETTINGS))
    assert asyncio.run(classify_intent(diagnostic._DIAGNOSTIC_MESSAGE)) == "order"
    request, = requests
    payload = json.loads(request.content)
    assert payload == diagnostic._diagnostic_payload("qwen3:4b")
    assert payload["messages"][1]["content"] == "Please check the shipping status of the mug I already purchased."
    assert payload["options"] == {"num_predict": 64, "num_ctx": 2048, "temperature": 0}
    assert payload["think"] is payload["stream"] is False and payload["keep_alive"] == "10m"
    assert request.extensions["timeout"]["read"] == 15


def test_fixed_message_not_in_approved_dataset_v1():
    def normalize(message):
        return " ".join(unicodedata.normalize("NFKC", message).casefold().split())

    cases = load_approved_cases()
    assert len(cases) == 200
    fixed = normalize(diagnostic._DIAGNOSTIC_MESSAGE)
    assert all(normalize(case["message"]) != fixed for case in cases)


@pytest.mark.parametrize(("content", "done_reason", "rejection", "cross_session"), [
    ('{"intent":"order"}', "stop", None, False),
    ('{"intent":"order"}', "length", "done_reason_not_stop", False),
    ('{"intent":"order","intent":"order"}', "stop", "invalid_structured_intent", False),
    ('{"intent":"order","extra":1}', "stop", "invalid_structured_intent", False),
    ('{"intent":"refund"}', "stop", "unexpected_diagnostic_intent", False),
    ('{"intent":"order"}', "stop", None, True),
])
def test_restricted_diagnostic_authority_exchange_with_no_echo(
        tmp_path, monkeypatch, content, done_reason, rejection, cross_session, request):
    accepted = request.getfixturevalue("predecessor") if cross_session else None
    prior_grant = accepted.bind() if cross_session else None
    ledger = accepted.ledger if cross_session else AuthorityLedger(tmp_path)
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    runner = observed(CHILD, r"C:\fixture\llama-server.exe")
    model = "qwen3:8b-q4_K_M" if cross_session else "qwen3:4b"
    clock = [0.25]
    monitor = DiagnosticMonitoring(anchor=0, monitoring_id="monitor", adapter_id="fixture",
                                   server=SERVER, phase=Phase("diagnostic", "transition"), clock=lambda: clock[0])
    mapping = {"supplement_sha256": "d"*64, "proposal_sha256": "e"*64}
    monitor._sampler = SimpleNamespace(returncode=None)
    monitor._last_mapping_review = monotonic()
    monitor._mapping_expiry = datetime.now(UTC) + timedelta(minutes=1)
    monitor._mapping_binding = mapping
    monitor._collection_context = {"session_id": "fixture-session", "execution_commit": "a"*40}
    peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})
    assert monitor.ingest(frame(peer, 0, child=None, child_status="absent"))
    if cross_session:
        monitor._collection_context.update(session_id=prior_grant.session_id,
                                           **accepted.monitor._collection_context)
        monitor._mapping_checks = accepted.monitor._mapping_checks
    scope = {"session_id": monitor._collection_context["session_id"], "execution_commit": "a"*40,
             "authorization_id": "live-fixture", "request_id": "fixture-1",
             "model": model, "listener": listener, "monitoring_id": monitor.monitoring_id, "mapping_binding": mapping}
    if cross_session:
        same_session = diagnostic.diagnostic_chat_grant(**{**scope, "authorization_id": "no-predecessor"})
        ledger.issue(same_session, datetime.now(UTC) + timedelta(minutes=1))
        with pytest.raises(ClaimError, match="no protected completion"):
            diagnostic.observe_ollama_diagnostic(ledger, same_session, model=model, listener=listener, monitor=monitor)
        assert ledger.pending_diagnostic_chat(same_session)
        scope["predecessor_sha256"] = dict(prior_grant.artifacts)[diagnostic._PREDECESSOR_ARTIFACT]
    grant = diagnostic.diagnostic_chat_grant(**scope)
    calls = []
    model_info = {"name": model, "digest": MODELS[model][1], "size": MODELS[model][0],
                  "details": {"format": "gguf", "quantization_level": "Q4_K_M"}, "context_length": 2048}

    @contextmanager
    def existing(pid):
        process = {SERVER.pid: listener, CHILD.pid: runner}[pid]
        yield SimpleNamespace(poll=lambda: None, observe=lambda: {
            **process.identity.__dict__, "creation_filetime": process.creation_filetime,
            "executable": process.executable,
        })

    def metadata(_handle, _listener, resource):
        if resource == "/api/tags":
            return [model_info]
        assert resource == "/api/ps"
        return [{**model_info, "size": 12345}] if calls else []

    def transport(port, process, approved, live_monitor, *, diagnostic, echo):
        assert port == 11434 and diagnostic and not echo
        assert approved == listener and live_monitor is monitor

        def handler(request):
            assert str(request.url) == "http://127.0.0.1:11434/api/chat"
            body = json.loads(request.content)
            assert body["messages"] == intent_messages(diagnostic_message)
            assert body["format"] == INTENT_SCHEMA
            assert request.content == json_bytes(body)
            assert sha256(request.content) == dict(grant.artifacts)["chat-request"]
            assert body["stream"] is False and body["model"] == model
            assert ledger.verify_simulated_chat_consumption(grant) is False
            assert not ledger.pending_diagnostic_chat(grant)
            calls.append(request)
            clock[0] = 1.25
            assert monitor.ingest(frame(peer, 1))
            return httpx.Response(200, json={"model": model, "done": True, "done_reason": done_reason,
                                             "message": {"content": content}})

        fixture = httpx.MockTransport(handler)
        fixture.url = "http://127.0.0.1:11434/api/chat"
        return fixture

    diagnostic_message = diagnostic._DIAGNOSTIC_MESSAGE
    monkeypatch.setattr(diagnostic.WindowsRunner, "existing", existing)
    monkeypatch.setattr(diagnostic, "_ollama_model_metadata", metadata)
    monkeypatch.setattr(diagnostic, "_FixtureHTTPTransport", transport)
    monkeypatch.setattr(diagnostic, "_model_blob_digest", lambda _: "sha256:" + "a"*64)
    monkeypatch.setattr(diagnostic, "_StartupLog", lambda *_: lambda *_times: {
        "started_utc": CHILD.started_utc, "port": 55550, "executable": runner.executable,
    })
    monkeypatch.setattr(diagnostic, "loopback_listener_pid", lambda _: CHILD.pid)

    def run(selected=grant):
        return diagnostic.observe_ollama_diagnostic(ledger, selected, model=model, listener=listener, monitor=monitor)

    with pytest.raises(ClaimError, match="grant"):
        run()
    expiry = datetime.now(UTC) + timedelta(minutes=1)
    ledger.issue(grant, expiry)
    wrong = replace(grant, kind="simulated_chat_authorization", authorization_id="fixture-only")
    ledger.issue(wrong, expiry)
    with pytest.raises(ClaimError, match="scope"):
        run(wrong)
    for key, value in (("num_predict", 128), ("num_predict", 256), ("think", True), ("num_ctx", 4096),
                       ("temperature", .5), ("timeout", 30), ("keep_alive", "4m")):
        with monkeypatch.context() as mutation:
            mutation.setitem(diagnostic.FIXED_SETTINGS, key, value)
            with pytest.raises(ClaimError, match="grant"):
                run()
    for key, value in (("_DIAGNOSTIC_MESSAGE", "Another message"), ("INTENT_SCHEMA", {"type": "object"})):
        with monkeypatch.context() as mutation:
            mutation.setattr(diagnostic, key, value)
            with pytest.raises(ClaimError, match="grant"):
                run()
    assert not calls and ledger.pending_diagnostic_chat(grant)
    if rejection is not None:
        with pytest.raises(ClaimError, match=rejection):
            run()
        path, = tmp_path.glob("*-rejected.json")
        record = json.loads(path.read_bytes())
        assert record["reason"] == rejection and record["http_status"] == 200
        assert record["response_sha256"] and len(calls) == 1
        assert record["completion_metadata"]["done_reason"] == done_reason
        assert not list(tmp_path.glob("*-completed.json")) and not monitor.exchange_allowed()
        return
    ref = run()
    record = json.loads(_Reader(ledger.path.parent).artifact(ref, "diagnostic completion"))
    assert len(calls) == 1 and record["origin"] == "live_diagnostic_observation"
    assert record["attribution"]["request_id"] == grant.item_id
    assert record["completion_metadata"]["intent"] == "order"
    assert record["attribution"]["child"]["creation_filetime"] == runner.creation_filetime
    assert not ledger.admit_launch(grant)
    with pytest.raises(ClaimError):
        ledger._observation_digest(ref["path"])
    with pytest.raises(ClaimError):
        run()
    assert len(calls) == 1


@pytest.mark.parametrize("fault", ["none", "port_owner", "later_child", "pid_reuse", "native_mismatch"])
def test_startup_binds_only_the_unique_inference_runner(monkeypatch, fault):
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    runner = observed(CHILD, r"C:\fixture\llama-server.exe")
    created = datetime.fromisoformat(CHILD.started_utc)
    helper_a = replace(CHILD, pid=101, started_utc=(created - timedelta(milliseconds=300)).isoformat())
    helper_b = replace(CHILD, pid=102, started_utc=(created - timedelta(milliseconds=100)).isoformat())
    if fault == "later_child":
        helper_b = replace(helper_b, started_utc=created.isoformat())
    if fault == "pid_reuse":
        helper_b = replace(helper_b, pid=CHILD.pid)
    clock = [0.25]
    monitor = DiagnosticMonitoring(anchor=0, monitoring_id="monitor", adapter_id="fixture",
                                   server=SERVER, phase=Phase("diagnostic", "transition"), clock=lambda: clock[0])
    monitor._sampler = SimpleNamespace(returncode=None)
    monitor._last_mapping_review = monotonic()
    monitor._mapping_expiry = datetime.now(UTC) + timedelta(minutes=1)
    peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})

    def native(process):
        return {**process.identity.__dict__, "creation_filetime": process.creation_filetime,
                "executable": process.executable}

    @contextmanager
    def handle(pid):
        if pid == helper_a.pid:
            raise OSError("Transient child already exited")
        process = (observed(helper_b, runner.executable)
                   if pid == helper_b.pid and clock[0] == 1.25 else runner)
        yield SimpleNamespace(observe=lambda: native(process), poll=lambda: None)

    monkeypatch.setattr(diagnostic.WindowsRunner, "existing", handle)
    monkeypatch.setattr(diagnostic, "loopback_listener_pid", lambda _: helper_a.pid if fault == "port_owner" else CHILD.pid)
    monkeypatch.setattr(diagnostic, "_ollama_model_metadata", lambda *_: [{
        "name": "qwen3:4b", "digest": MODELS["qwen3:4b"][1], "context_length": 2048,
    }])
    for slot, process in enumerate((helper_a, helper_b, CHILD)):
        clock[0] = slot + .25
        assert monitor.ingest(frame(peer, slot, child=process.__dict__))
    if fault == "native_mismatch":
        monitor._children[CHILD]["creation_filetime"] += 1
    info = monitor.child_observations()
    assert len(info) == 3 and all(item["role"] == "unclassified" for item in info)
    assert info[0]["native_identity"] is None
    startup = {"started_utc": created.isoformat(), "port": 55550, "executable": runner.executable}
    if fault == "none":
        attributed = diagnostic._diagnostic_attribution(
            "fixture", "qwen3:4b", listener, SimpleNamespace(observe=lambda: native(listener)),
            monitor, 0, clock[0], startup,
        )
        assert attributed.child == runner and attributed.startup == startup
    else:
        with pytest.raises(ClaimError):
            diagnostic._diagnostic_attribution(
                "fixture", "qwen3:4b", listener, SimpleNamespace(observe=lambda: native(listener)),
                monitor, 0, clock[0], startup,
            )


def test_startup_evidence_rejects_competing_launch_or_wrong_blob():
    blob = "a" * 64
    command = fr'C:\fixture space\llama-server.exe --model C:\models\sha256-{blob} --port 55550 --offline'
    row = ('time=2026-01-01T00:01:00.001+00:00 level=INFO msg="starting llama-server" cmd=' +
           json.dumps(command) + "\n").encode()
    bounds = ("2026-01-01T00:00:59+00:00", "2026-01-01T00:01:02+00:00")
    assert diagnostic._startup_in_exchange(row, "sha256:"+blob, *bounds)["port"] == 55550
    with pytest.raises(ClaimError, match="unique"):
        diagnostic._startup_in_exchange(row + row, "sha256:"+blob, *bounds)
    with pytest.raises(ClaimError, match="approved blob"):
        diagnostic._startup_in_exchange(row, "sha256:" + "b"*64, *bounds)
    with pytest.raises(ClaimError, match="outside"):
        diagnostic._startup_in_exchange(row, "sha256:"+blob, "2026-01-01T00:01:01+00:00", bounds[1])
