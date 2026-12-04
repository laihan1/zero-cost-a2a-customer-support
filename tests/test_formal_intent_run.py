import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from benchmarks import formal_intent_run as formal
from benchmarks import run_intent_benchmark as runner
from benchmarks import score_intents as scorer
from shared.config import load_llm_config


REAL_DEADLINE = runner.classify_with_deadline


class SyntheticCoordinator:
    def __init__(self):
        self.claims = set()
        self.requests = []
        self.change = lambda request, reply: reply

    def exchange(self, request, timeout):
        self.requests.append(request)
        kind = request["kind"]
        reply = {key: request[key] for key in (
            "kind", "request_id", "attempt_id", "channel_id",
            "sequence", "case_id", "permit_id", "attempted",
        ) if key in request}
        if kind == "hello":
            attempt = request["attempt_id"]
            reply.update(status="ready", monitoring_ready=True, context_verified=True,
                         attempt_claimed=attempt not in self.claims, ollama_version="0.40.19")
            self.claims.add(attempt)
        elif kind in ("permit", "resume"):
            reply.update(status="permit", permit_id=f"permit-{request['sequence']}")
        elif kind in ("dispatch", "resume_dispatch"):
            reply.update(status="ready")
        elif kind == "outcome":
            reply.update(status="ack")
        elif kind == "drain":
            assert 0 < timeout <= 30
            reply.update(status="drained", completion_verified=True)
        elif kind == "finish":
            reply.update(status="complete")
        else:
            raise AssertionError(kind)
        return self.change(request, reply)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = load_llm_config({"LLM_ENABLED": "true"})
    size, digest = formal.MODELS[config.model]
    context = {
        "protocol_version": "1.0", "protocol_sha256": formal.PROTOCOL_SHA256,
        "dataset_sha256": runner.APPROVED_SHA256, "execution_commit": "a" * 40,
        "session_id": "synthetic-session", "slot_id": "round-1-4b", "attempt_id": "attempt-1",
        "candidate": {"tag": config.model, "size_bytes": size, "digest": digest,
                      "format": "GGUF", "quantization": "Q4_K_M"},
        "effective_config": asdict(config), "calibration_sha256": "b" * 64,
        "monitoring_id": "synthetic-monitor", "channel_id": "synthetic-channel",
        "expires_at_utc": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    for key in asdict(config):
        monkeypatch.delenv(f"LLM_{key.upper()}", raising=False)
    monkeypatch.setenv("LLM_ENABLED", "false")
    monkeypatch.setenv("LLM_MODEL", "previous-model")
    path = tmp_path / "context.json"
    directory = tmp_path / "results"
    monkeypatch.setattr(runner, "RESULTS_DIR", directory)
    monkeypatch.setattr(runner, "git_output", lambda *args: "a" * 40 if args[0] == "rev-parse" else "")
    monkeypatch.setattr(runner, "ollama_version", Mock(side_effect=AssertionError("Live version request")))
    monkeypatch.setattr(runner, "detect_intent", Mock(side_effect=AssertionError("Keyword fallback")))
    classify = AsyncMock(return_value="order")
    monkeypatch.setattr(runner, "classify_with_deadline", classify)
    peer = SyntheticCoordinator()
    return context, path, directory, classify, peer


def arguments(path):
    return ["--mode", "llm", "--model", "qwen3:4b", "--full-dataset",
            "--limit", "200", "--formal-context", str(path)]


def activate(setup, monkeypatch):
    context, path, _, _, peer = setup
    path.write_text(json.dumps(context), encoding="utf-8")
    monkeypatch.setattr(formal, "open_coordinator", lambda context: peer.exchange)
    return arguments(path)


def result(directory):
    (path,) = directory.rglob("intent-*.json")
    raw = path.read_bytes()
    score = scorer.score_result(raw, path.name, scorer.load_approved_cases())
    return json.loads(raw), score["evaluation_eligibility"]["status"]


@pytest.mark.parametrize("edit", [
    lambda args: args[:4] + args[5:7],
    lambda args: args[:5] + args[7:],
    lambda args: args[:6] + ["199"] + args[7:],
    lambda args: args[:6] + ["201"] + args[7:],
    lambda args: args[:7],
    lambda args: ["--mode", "keyword"] + args[2:],
    lambda args: args[:4] + args[5:],
    lambda args: args[:4] + ["--full-data"] + args[5:],
    lambda args: args[:3] + ["other"] + args[4:],
    lambda args: args[:2] + args[4:],
])
def test_cli_rejects_incomplete_opt_in(setup, edit):
    _, path, directory, classify, _ = setup
    with pytest.raises(SystemExit, match="2"):
        runner.main(edit(arguments(path)))
    classify.assert_not_called()
    assert not directory.exists()


@pytest.mark.parametrize("field,value", [
    ("protocol_version", "2.0"), ("protocol_sha256", "0" * 64),
    ("dataset_sha256", "0" * 64), ("execution_commit", "0" * 40),
    ("candidate", {}), ("effective_config", {}), ("calibration_sha256", None),
    ("slot_id", []), ("monitoring_id", ""), ("channel_id", ""),
    ("expires_at_utc", "2000-01-01T00:00:00Z"), ("expires_at_utc", None),
])
def test_context_mismatch_prevents_handshake(setup, monkeypatch, field, value):
    context, _, directory, classify, peer = setup
    context[field] = value
    args = activate(setup, monkeypatch)
    with pytest.raises(SystemExit, match="2"):
        runner.main(args)
    assert peer.requests == []
    classify.assert_not_called()
    assert not directory.exists()


@pytest.mark.parametrize("content", ["{", "[]", '{"attempt_id":"a","attempt_id":"b"}'])
def test_malformed_context(setup, content):
    _, path, directory, classify, _ = setup
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit, match="2"):
        runner.main(arguments(path))
    classify.assert_not_called()
    assert not directory.exists()


def test_real_cli_has_no_coordinator(setup, capsys):
    context, path, directory, classify, _ = setup
    path.write_text(json.dumps(context), encoding="utf-8")
    with pytest.raises(SystemExit, match="2"):
        runner.main(arguments(path))
    assert "coordinator unavailable" in capsys.readouterr().err
    classify.assert_not_called()
    assert not directory.exists()


@pytest.mark.parametrize("problem", ["dirty", "settings", "protocol"])
def test_local_evidence_mismatch(setup, monkeypatch, tmp_path, problem):
    _, _, directory, classify, peer = setup
    if problem == "dirty":
        monkeypatch.setattr(runner, "git_output", lambda *args: "a" * 40 if args[0] == "rev-parse" else " M file")
    elif problem == "settings":
        monkeypatch.setenv("LLM_NUM_CTX", "4096")
    else:
        (tmp_path / "benchmarks").mkdir()
        (tmp_path / "benchmarks" / "FORMAL_COMPARISON_PROTOCOL.md").write_bytes(b"drift")
        monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    with pytest.raises(SystemExit, match="2"):
        runner.main(activate(setup, monkeypatch))
    assert peer.requests == []
    classify.assert_not_called()
    assert not directory.exists()


@pytest.mark.parametrize("change", [
    {"monitoring_ready": False}, {"request_id": "invalid"}, {"context_verified": False},
    {"attempt_claimed": False}, {"channel_id": "wrong"}, {"ollama_version": None},
])
def test_rejected_handshake(setup, monkeypatch, change):
    _, _, directory, classify, peer = setup
    peer.change = lambda request, reply: {**reply, **change}
    with pytest.raises(SystemExit, match="2"):
        runner.main(activate(setup, monkeypatch))
    classify.assert_not_called()
    assert not directory.exists()


def test_offline_synthetic_complete_run_and_reused_attempt(setup, monkeypatch):
    _, _, directory, deadline, peer = setup
    # Keep the real deadline boundary and replace only the standalone classifier.
    monkeypatch.setattr(runner, "classify_with_deadline", REAL_DEADLINE)
    classify = AsyncMock(return_value="order")
    monkeypatch.setattr(runner, "classify_intent", classify)
    args = activate(setup, monkeypatch)
    assert runner.main(args) == 0
    cases, _ = runner.load_approved_dataset()
    assert [call.args for call in classify.await_args_list] == [(case["message"],) for case in cases]
    deadline.assert_not_called()
    assert all(not call.kwargs for call in classify.await_args_list)
    raw, eligibility = result(directory)
    assert raw["run"]["status"] == "complete"
    assert raw["run"]["termination"] is None
    assert eligibility == "full_dataset_eligible"
    assert [row["case_id"] for row in raw["cases"]] == [case["id"] for case in cases]
    outcomes = [item for item in peer.requests if item["kind"] == "outcome"]
    assert len(outcomes) == 200
    assert set(outcomes[0]["outcome"]) == {
        "status", "error_category", "classification_latency_ms", "predicted_intent",
    }
    with pytest.raises(SystemExit, match="2"):
        runner.main(args)
    assert classify.await_count == 200
    assert len(list(directory.rglob("intent-*.json"))) == 1


@pytest.mark.parametrize("kind,sequence,change,count", [
    ("permit", 1, {"status": "stop", "reason": "external_stop"}, 0),
    ("permit", 2, {"status": "stop", "reason": "monitoring_failure"}, 1),
    ("permit", 2, {"permit_id": "permit-1"}, 1),
    ("permit", 1, {"sequence": 2}, 0),
    ("permit", 1, {"case_id": "intent-003"}, 0),
    ("permit", 1, {"attempt_id": "wrong"}, 0),
    ("dispatch", 1, {"status": "stop", "reason": "resource_safety_stop"}, 0),
    ("dispatch", 1, {"permit_id": "wrong"}, 0),
    ("outcome", 1, {"status": "stop", "reason": "external_stop"}, 1),
    ("outcome", 1, {"status": "invalid"}, 1),
    ("outcome", 1, {"permit_id": "wrong"}, 1),
    ("outcome", 200, {"status": "stop", "reason": "monitoring_failure"}, 200),
    ("finish", None, {"status": "stop", "reason": "monitoring_failure"}, 200),
    ("finish", None, {"attempted": 199}, 200),
])
def test_boundary_stops(setup, monkeypatch, kind, sequence, change, count):
    _, _, directory, classify, peer = setup
    def amend(request, reply):
        if request["kind"] == kind and request.get("sequence") == sequence:
            return {**reply, **change}
        return reply
    peer.change = amend
    assert runner.main(activate(setup, monkeypatch)) == 1
    assert classify.await_count == count
    raw, eligibility = result(directory)
    assert raw["run"]["attempted_case_count"] == count
    assert raw["run"]["status"] == "partial"
    assert raw["run"]["termination"] is None
    assert eligibility == "diagnostic_only"


@pytest.mark.parametrize("error", [ConnectionError, TimeoutError])
@pytest.mark.parametrize("stage", ["hello", "permit", "outcome"])
def test_disconnected_or_timed_out_control(setup, monkeypatch, stage, error):
    _, _, directory, classify, peer = setup
    def disconnect(request, reply):
        if request["kind"] == stage and (stage != "outcome" or request["sequence"] == 200):
            raise error()
        return reply
    peer.change = disconnect
    args = activate(setup, monkeypatch)
    if stage == "hello":
        with pytest.raises(SystemExit, match="2"):
            runner.main(args)
        classify.assert_not_called()
        assert not directory.exists()
    else:
        assert runner.main(args) == 1
        assert classify.await_count == (200 if stage == "outcome" else 0)
        raw, eligibility = result(directory)
        assert raw["run"]["status"] == "partial"
        assert raw["run"]["termination"] is None
        assert eligibility == "diagnostic_only"


@pytest.mark.parametrize("stage,resume", [("permit", True), ("permit", False), ("dispatch", True)])
def test_monitoring_pause(setup, monkeypatch, stage, resume):
    _, _, directory, classify, peer = setup
    def pause(request, reply):
        if request["kind"] == stage and request["sequence"] == 1:
            return {**reply, "status": "pause"}
        if request["kind"] in ("resume", "resume_dispatch") and not resume:
            return {**reply, "status": "stop", "reason": "monitoring_failure"}
        return reply
    peer.change = pause
    assert runner.main(activate(setup, monkeypatch)) == int(not resume)
    assert classify.await_count == (200 if resume else 0)
    assert result(directory)[1] == ("full_dataset_eligible" if resume else "diagnostic_only")


@pytest.mark.parametrize("verified", [False, None, True, "late", "wrong_request"])
def test_timeout_requires_verified_drain(setup, monkeypatch, verified):
    _, _, directory, classify, peer = setup
    classify.side_effect = [runner.LLMTimeoutError(), *["order"] * 199]
    clock = [0.0]
    monkeypatch.setattr(formal, "monotonic", lambda: clock[0])
    def drain(request, reply):
        if request["kind"] == "drain":
            if verified == "late":
                clock[0] += 30
                return {**reply, "completion_verified": True}
            if verified == "wrong_request":
                return {**reply, "completion_verified": True, "permit_id": "unrelated"}
            return {**reply, "completion_verified": verified}
        return reply
    peer.change = drain
    assert runner.main(activate(setup, monkeypatch)) == int(verified is not True)
    assert classify.await_count == (200 if verified is True else 1)
    if verified is not True:
        assert [r["sequence"] for r in peer.requests if r["kind"] == "permit"] == [1]
    raw, eligibility = result(directory)
    assert raw["cases"][0]["error_category"] == "llm_timeout"
    assert eligibility == ("full_dataset_eligible" if verified is True else "diagnostic_only")


@pytest.mark.parametrize("stop_at", [3, 200])
def test_mixed_failure_threshold_preserves_third_row(setup, monkeypatch, stop_at, capsys):
    _, _, directory, classify, peer = setup
    classify.side_effect = [
        *["order"] * (stop_at - 3),
        runner.LLMUnavailableError(), runner.LLMTimeoutError(), runner.ClassificationDeadlineExpired(),
    ]
    assert runner.main(activate(setup, monkeypatch)) == 1
    assert classify.await_count == stop_at
    assert "consecutive_failures" in capsys.readouterr().err
    assert peer.requests[-1]["boundary_stop"] == "consecutive_failures"
    raw, eligibility = result(directory)
    assert raw["run"]["status"] == "partial"
    assert raw["run"]["termination"] is None
    assert raw["run"]["attempted_case_count"] == stop_at
    assert [row["error_category"] for row in raw["cases"][-3:]] == [
        "llm_unavailable", "llm_timeout", "classification_deadline",
    ]
    assert raw["cases"][-1]["classification_latency_ms"] >= 0
    assert eligibility == "diagnostic_only"


@pytest.mark.parametrize("reset", ["order", runner.LLMResponseError()])
def test_nonqualifying_outcome_resets_failure_count(setup, monkeypatch, reset):
    _, _, directory, classify, _ = setup
    classify.side_effect = [
        runner.LLMUnavailableError(), runner.LLMTimeoutError(), reset,
        runner.LLMUnavailableError(), runner.ClassificationDeadlineExpired(), *["order"] * 195,
    ]
    assert runner.main(activate(setup, monkeypatch)) == 0
    assert classify.await_count == 200
    assert result(directory)[1] == "full_dataset_eligible"


@pytest.mark.parametrize("error,category", [
    (asyncio.CancelledError, "interrupted"), (RuntimeError, "unexpected_runner_error"),
])
def test_case_200_terminal_failure_preserves_original(setup, monkeypatch, error, category):
    _, _, directory, classify, peer = setup
    classify.side_effect = [*["order"] * 199, error("original")]
    with pytest.raises(error, match="original"):
        runner.main(activate(setup, monkeypatch))
    raw, eligibility = result(directory)
    assert raw["run"]["attempted_case_count"] == 200
    assert raw["run"]["termination"] == category
    assert raw["cases"][-1]["error_category"] == category
    assert eligibility == "diagnostic_only"
    assert peer.requests[-1]["kind"] == "dispatch"
    assert runner.os.environ["LLM_ENABLED"] == "false"
    assert runner.os.environ["LLM_MODEL"] == "previous-model"


def test_publication_failure_restores_environment_without_overwriting(setup, monkeypatch):
    context, _, directory, classify, _ = setup
    existing = runner.raw_path(directory, context)
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"preserve")
    assert runner.main(activate(setup, monkeypatch)) == 1
    assert classify.await_count == 200
    assert existing.read_bytes() == b"preserve"
    assert list(directory.rglob("intent-*.json")) == [existing]
    evidence = json.loads(existing.with_name("runner-exit.json").read_bytes())
    assert evidence["publication_error"] == "FileExistsError"
    assert evidence["raw_sha256"] is None
    assert runner.os.environ["LLM_ENABLED"] == "false"
    assert runner.os.environ["LLM_MODEL"] == "previous-model"


def test_stop_arriving_during_classification_keeps_outcome(setup, monkeypatch):
    _, _, directory, classify, peer = setup

    async def classify_once(message, timeout):
        await asyncio.sleep(0)
        peer.change = lambda request, reply: {**reply, "status": "stop", "reason": "external_stop"}
        return "refund"

    classify.side_effect = classify_once
    assert runner.main(activate(setup, monkeypatch)) == 1
    classify.assert_awaited_once()
    raw, eligibility = result(directory)
    assert raw["cases"][0]["predicted_intent"] == "refund"
    assert peer.requests[-1]["kind"] == "outcome"
    assert eligibility == "diagnostic_only"


@pytest.mark.parametrize("boundary", ["valid", "during", "exact", "before"])
def test_context_expiration_at_handshake_boundary(setup, monkeypatch, boundary):
    context, _, directory, classify, peer = setup
    start = datetime(2026, 1, 1, tzinfo=UTC)
    expiry = start + timedelta(seconds=1)
    context["expires_at_utc"] = expiry.isoformat()

    class Clock(datetime):
        current = expiry if boundary == "before" else start

        @classmethod
        def now(cls, tz=None):
            return cls.current

    def advance(request, reply):
        if request["kind"] == "hello":
            if boundary == "during":
                Clock.current = expiry + timedelta(microseconds=1)
            elif boundary == "exact":
                Clock.current = expiry
        if request["kind"] == "permit":
            return {**reply, "status": "stop", "reason": "external_stop"}
        return reply

    peer.change = advance
    monkeypatch.setattr(formal, "datetime", Clock)
    publish = Mock(wraps=runner.write_result)
    monkeypatch.setattr(runner, "write_result", publish)
    args = activate(setup, monkeypatch)
    if boundary == "valid":
        assert runner.main(args) == 1
        publish.assert_called_once()
        raw, eligibility = result(directory)
        assert raw["cases"] == []
        assert raw["run"]["status"] == "partial"
        assert eligibility == "diagnostic_only"
        expected_messages = ["hello", "permit"]
    else:
        with pytest.raises(SystemExit) as exc:
            runner.main(args)
        assert exc.value.code == 2
        publish.assert_not_called()
        assert not directory.exists()
        expected_messages = [] if boundary == "before" else ["hello"]
    classify.assert_not_called()
    assert [request["kind"] for request in peer.requests] == expected_messages


@pytest.mark.parametrize("stop_at,peer_reason,primary,additional", [
    (3, "server_drain_unconfirmed", "consecutive_failures", ["server_drain_unconfirmed"]),
    (3, "monitoring_failure", "monitoring_failure", ["consecutive_failures"]),
    (3, "resource_safety_stop", "resource_safety_stop", ["consecutive_failures"]),
    (3, None, "consecutive_failures", []),
    (200, "server_drain_unconfirmed", "consecutive_failures", ["server_drain_unconfirmed"]),
])
def test_simultaneous_case_boundary_stops(setup, monkeypatch, stop_at, peer_reason, primary, additional):
    _, _, directory, classify, peer = setup
    classify.side_effect = [
        *["order"] * (stop_at - 3),
        runner.LLMUnavailableError(), runner.LLMUnavailableError(), runner.ClassificationDeadlineExpired(),
    ]
    controls = []
    original_control = formal.FormalControl

    def capture(context, exchange):
        control = original_control(context, exchange)
        controls.append(control)
        return control

    def respond(request, reply):
        if peer_reason and request["kind"] == "outcome" and request["sequence"] == stop_at:
            return {**reply, "status": "stop", "reason": peer_reason}
        return reply

    monkeypatch.setattr(formal, "FormalControl", capture)
    peer.change = respond
    assert runner.main(activate(setup, monkeypatch)) == 1
    (control,) = controls
    assert control.stop_reason == primary
    assert control.additional_stop_reasons == additional
    assert classify.await_count == stop_at
    assert [request["kind"] for request in peer.requests] == ["hello"] + [
        "permit", "dispatch", "outcome",
    ] * stop_at
    assert not control.before_case(stop_at + 1, f"intent-{stop_at + 1:03d}")
    assert peer.requests[-1]["kind"] == "outcome"
    raw, eligibility = result(directory)
    assert raw["run"]["attempted_case_count"] == len(raw["cases"]) == stop_at
    assert raw["run"]["status"] == "partial"
    assert raw["run"]["termination"] is None
    row = raw["cases"][-1]
    assert row["error_category"] == "classification_deadline"
    assert row["classification_latency_ms"] == peer.requests[-1]["outcome"]["classification_latency_ms"]
    assert eligibility == "diagnostic_only"


@pytest.mark.parametrize("latched,reported,additional", [
    ("monitoring_failure", "monitoring_failure", ["consecutive_failures"]),
    ("server_drain_unconfirmed", "monitoring_failure", ["monitoring_failure", "consecutive_failures"]),
])
def test_existing_stop_latch_is_preserved_and_deduplicated(setup, latched, reported, additional):
    context, _, _, _, peer = setup
    control = formal.FormalControl(context, peer.exchange)
    control.consecutive = 2
    assert control.before_case(1, "intent-001")
    control.stop(latched)

    def report_stop(request, reply):
        return {**reply, "status": "stop", "reason": reported}

    peer.change = report_stop
    record = {"case_id": "intent-001", "status": "failure", "predicted_intent": None,
              "error_category": "classification_deadline", "classification_latency_ms": 15_000.0}
    assert not control.after_case(record)
    assert control.stop_reason == latched
    assert control.additional_stop_reasons == additional
    assert not control.before_case(2, "intent-002")
    assert [request["kind"] for request in peer.requests] == ["hello", "permit", "dispatch", "outcome"]
    assert peer.requests[-1]["outcome"]["error_category"] == record["error_category"]
    assert peer.requests[-1]["outcome"]["classification_latency_ms"] == record["classification_latency_ms"]


def test_case_200_finish_ack_then_restoration_failure(setup, monkeypatch):
    _, _, directory, classify, peer = setup
    classify.side_effect = [*["order"] * 199, "refund"]
    original_restore = runner.restore_environment
    failure = OSError("synthetic restoration failure")

    def fail_after_restore(previous):
        assert peer.requests[-1]["kind"] == "finish"
        original_restore(previous)
        raise failure

    monkeypatch.setattr(runner, "restore_environment", fail_after_restore)
    with pytest.raises(OSError) as exc:
        runner.main(activate(setup, monkeypatch))
    assert exc.value is failure
    assert classify.await_count == 200
    assert [request["kind"] for request in peer.requests] == ["hello"] + [
        "permit", "dispatch", "outcome",
    ] * 200 + ["finish"]
    raw, eligibility = result(directory)
    assert raw["run"]["attempted_case_count"] == len(raw["cases"]) == 200
    assert raw["cases"][-1]["predicted_intent"] == "refund"
    assert raw["run"]["status"] == "partial"
    assert raw["run"]["termination"] is None
    assert eligibility == "diagnostic_only"
