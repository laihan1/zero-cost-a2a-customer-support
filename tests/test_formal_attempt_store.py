import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from benchmarks import formal_attempt_store as storage
from benchmarks import formal_intent_run as formal
from benchmarks import formal_transport as transport
from benchmarks import run_intent_benchmark as runner
from benchmarks.formal_coordinator import OfflineCoordinator, OfflinePreflight, reconcile_attempt
from benchmarks.formal_monitor import GIB, Phase, ProcessIdentity, ResourceMonitor
from shared.config import load_llm_config
from shared.exceptions import LLMTimeoutError, LLMUnavailableError


ROOT = Path(__file__).resolve().parents[1]
SERVER = ProcessIdentity(17, "2026-01-01T00:00:00Z", 1)
CHILD = ProcessIdentity(18, "2026-01-01T00:01:00Z", 17)


def context_for(attempt="attempt-1", slot="round-1-4b"):
    model = formal.SLOTS[slot]
    config = load_llm_config({"LLM_ENABLED": "true", "LLM_MODEL": model})
    size, digest = formal.MODELS[model]
    identity = {"tag": model, "size_bytes": size, "digest": digest, "format": "GGUF", "quantization": "Q4_K_M"}
    context = {
        "protocol_version": "1.0", "protocol_sha256": formal.PROTOCOL_SHA256,
        "dataset_sha256": runner.APPROVED_SHA256, "execution_commit": "a" * 40,
        "session_id": "offline-session", "slot_id": slot, "attempt_id": attempt,
        "candidate": identity, "effective_config": asdict(config),
        "calibration_sha256": "b" * 64, "monitoring_id": "synthetic-monitor",
        "channel_id": f"channel-{attempt}",
        "expires_at_utc": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    return context, OfflinePreflight(
        config, identity, context["execution_commit"], "", runner.APPROVED_SHA256,
        formal.PROTOCOL_SHA256, context["calibration_sha256"], context["monitoring_id"], "0.40.19",
    )


def grant_for(context, **fields):
    return storage.OfflineGrant(uuid4().hex, storage.sha256(storage.json_bytes(context)), **fields)


def monitor_for(context, *, ready=True):
    monitor = ResourceMonitor(
        anchor=0, monitoring_id=context["monitoring_id"], adapter_id="synthetic-gpu",
        server=SERVER, phase=Phase("formal", "resident", CHILD), clock=lambda: 0.25,
    )
    if ready:
        monitor.ingest({
            "monitoring_id": context["monitoring_id"], "slot": 0, "monotonic": 0.125,
            "utc": "2026-01-01T00:02:00Z", "adapter_id": "synthetic-gpu",
            "server": asdict(SERVER), "child": asdict(CHILD), "server_status": "ok", "child_status": "ok",
            "values": {"dedicated_vram": GIB, "available_ram": 12 * GIB, "cpu_percent": 12,
                       "working_set": GIB, "private_bytes": GIB},
        })
    return monitor


def read(path):
    return json.loads(path.read_bytes())


def coordinator(results, *, ready=True):
    context, preflight = context_for()
    store = storage.AttemptStore(results)
    peer = OfflineCoordinator(store, context, grant_for(context), preflight, monitor_for(context, ready=ready))
    return peer, preflight


def request(peer, kind, **fields):
    return peer.handle({
        "kind": kind, "request_id": uuid4().hex, "attempt_id": peer.context["attempt_id"],
        "channel_id": peer.context["channel_id"], **fields,
    })


def bind_runner(peer, monkeypatch, tmp_path, answer=None):
    mock = AsyncMock(side_effect=answer) if answer else AsyncMock(return_value="order")
    path = tmp_path / "context.json"
    path.write_bytes(storage.json_bytes(peer.context))
    monkeypatch.setattr(runner, "RESULTS_DIR", peer.store.results)
    monkeypatch.setattr(runner, "classify_with_deadline", mock)
    monkeypatch.setattr(runner, "git_output", lambda *args: "a" * 40 if args[0] == "rev-parse" else "")
    monkeypatch.setattr(formal, "open_coordinator", lambda _: lambda body, timeout: peer.handle(body))
    for key in tuple(os.environ):
        if key.startswith("LLM_"):
            monkeypatch.delenv(key)
    return mock, ["--mode", "llm", "--model", "qwen3:4b", "--full-dataset", "--limit", "200",
                  "--formal-context", str(path)]


def reconcile(peer, preflight, code):
    return read(reconcile_attempt(peer.store, peer.claim, exit_code=code, monitor=peer.monitor,
                                  monitor_window=(0, 1), postflight=preflight))


CLAIM_CHILD = """
import json, os, sys
from benchmarks.formal_attempt_store import AttemptStore, ClaimError, OfflineGrant, json_bytes, sha256
root, encoded = sys.argv[1:3]
context = json.loads(encoded)
try:
    AttemptStore(root).claim_attempt(context, OfflineGrant(sys.argv[3], sha256(json_bytes(context))), {})
except ClaimError:
    raise SystemExit(11)
os._exit(0)
"""


def test_cross_process_claim_race_and_crash_recovery(tmp_path):
    context, _ = context_for()
    store = storage.AttemptStore(tmp_path)

    def run_claim():
        return subprocess.run(
            [sys.executable, "-B", "-c", CLAIM_CHILD, str(tmp_path), json.dumps(context), uuid4().hex],
            cwd=ROOT, timeout=15, check=False,
        ).returncode

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: run_claim(), range(2))) == [0, 11]
    with pytest.raises(storage.ClaimError):
        store.recover(context["attempt_id"], confirm_owner_stopped=lambda *_: False)
    claim = store.recover(context["attempt_id"], confirm_owner_stopped=lambda *_: True)
    final = read(reconcile_attempt(store, claim))
    assert final["status"] == "interrupted"
    assert final["stop_reason"] == "external_stop"
    assert final["runner_exit_status"] is None
    assert "raw" in final["missing_evidence"]
    assert (storage.attempt_dir(tmp_path, context) / "pending.json").exists()
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(context, grant_for(context), {})


def test_duplicate_attempt_id_cannot_be_reused_in_another_slot(tmp_path):
    store = storage.AttemptStore(tmp_path)
    original, _ = context_for()
    alternate, _ = context_for("ATTEMPT-1", "round-1-8b")
    store.claim_attempt(original, grant_for(original), {})
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(alternate, grant_for(alternate), {})


def test_separately_authorized_single_replacement(tmp_path):
    store = storage.AttemptStore(tmp_path)
    original, _ = context_for()
    replacement, _ = context_for("attempt-2")
    claim = store.claim_attempt(original, grant_for(original), {})
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(replacement, grant_for(replacement, replaces="attempt-1"), {})
    reconcile_attempt(store, claim, exit_code=1)
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(replacement, grant_for(replacement, replaces="attempt-1"), {})
    approval = grant_for(replacement, replaces="attempt-1", cause="process crash", correction="fixed fixture")
    store.claim_attempt(replacement, approval, {})
    third, _ = context_for("attempt-3")
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(third, grant_for(third, replaces="attempt-1", cause="x", correction="y"), {})


def test_replacement_forbidden_after_slot_sequence_advances(tmp_path):
    store = storage.AttemptStore(tmp_path)
    original, _ = context_for()
    later, _ = context_for("later", "round-1-8b")
    replacement, _ = context_for("replacement")
    claim = store.claim_attempt(original, grant_for(original), {})
    reconcile_attempt(store, claim, exit_code=1)
    store.claim_attempt(later, grant_for(later), {})
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(replacement, grant_for(
            replacement, replaces="attempt-1", cause="exit failure", correction="fixed fixture",
        ), {})


def test_pending_failure_retains_reservation(tmp_path, monkeypatch):
    store = storage.AttemptStore(tmp_path)
    context, _ = context_for()
    with monkeypatch.context() as patch:
        patch.setattr(storage, "publish", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            store.claim_attempt(context, grant_for(context), {})
    with pytest.raises(storage.ClaimError):
        store.claim_attempt(context, grant_for(context), {})
    recovery = store.recover(context["attempt_id"], confirm_owner_stopped=lambda *_: True)
    final = read(reconcile_attempt(store, recovery))
    assert "pending_manifest" in final["missing_evidence"]


def test_final_collision_preserves_existing_and_recovery_rejects_it(tmp_path):
    store = storage.AttemptStore(tmp_path)
    context, _ = context_for()
    claim = store.claim_attempt(context, grant_for(context), {})
    final = storage.attempt_dir(tmp_path, context) / "final.json"
    final.write_bytes(b"preserve")
    with pytest.raises(FileExistsError):
        reconcile_attempt(store, claim, exit_code=1)
    with pytest.raises(storage.ClaimError, match="conflicts"):
        store.recover(context["attempt_id"], confirm_owner_stopped=lambda *_: True)
    assert final.read_bytes() == b"preserve"


def test_final_publication_interruption_reconciles_sealed_bytes(tmp_path, monkeypatch):
    store = storage.AttemptStore(tmp_path)
    context, _ = context_for()
    claim = store.claim_attempt(context, grant_for(context), {})
    publish = storage.publish

    def crash_after_publish(path, data):
        publish(path, data)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(storage, "publish", crash_after_publish)
        with pytest.raises(KeyboardInterrupt):
            reconcile_attempt(store, claim, exit_code=1)
    final = storage.attempt_dir(tmp_path, context) / "final.json"
    before = final.read_bytes()
    assert store.recover(context["attempt_id"], confirm_owner_stopped=lambda *_: True) == final
    assert final.read_bytes() == before


def test_verified_context_pending_and_monitoring_required(tmp_path):
    context, preflight = context_for()
    store = storage.AttemptStore(tmp_path)
    with pytest.raises(storage.ClaimError):
        OfflineCoordinator(store, context, grant_for(context), replace(preflight, candidate={}), monitor_for(context))
    peer, _ = coordinator(tmp_path, ready=False)
    assert request(peer, "hello", context=peer.context)["status"] == "stop"
    assert request(peer, "permit", sequence=1, case_id="intent-001")["status"] == "stop"


def test_pending_raw_collision_prevents_readiness(tmp_path):
    peer, _ = coordinator(tmp_path)
    raw = storage.raw_path(tmp_path, peer.context)
    raw.write_bytes(b"old evidence")
    assert request(peer, "hello", context=peer.context)["status"] == "stop"
    assert raw.read_bytes() == b"old evidence"


def test_pre_readiness_finish_and_fabricated_receipt_cannot_complete(tmp_path):
    peer, preflight = coordinator(tmp_path)
    assert request(peer, "finish", attempted=200)["status"] == "stop"
    path = storage.attempt_dir(tmp_path, peer.context) / "runner-exit.json"
    path.write_bytes(b'{"attempt_id":"attempt-1","attempted_case_count":200}')
    result = reconcile(peer, preflight, 0)
    assert result["status"] == "failed"
    assert not result["finish_acknowledged"]
    assert "invalid_runner_exit_evidence" in result["deviations"]


def test_authenticated_transport_obeys_persistent_gate(tmp_path):
    peer, _ = coordinator(tmp_path)
    code = """
import json, sys
from benchmarks.formal_transport import connect_runner
from benchmarks.formal_intent_run import FormalControl
context = json.loads(sys.argv[1])
with connect_runner(context) as channel:
    control = FormalControl(context, channel.exchange)
    assert not control.before_case(1, 'intent-001')
    assert control.stop_reason == 'resource_safety_stop'
"""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    with transport.launch_runner([sys.executable, "-B", "-c", code, json.dumps(peer.context)],
                                 peer.context, env=env, cwd=ROOT) as (channel, child):
        assert peer.serve_once(channel)["status"] == "ready"
        peer.monitor.resource_fault("gpu_driver_reset")
        assert peer.serve_once(channel)["reason"] == "resource_safety_stop"
    assert child.returncode == 0


def test_complete_offline_evidence_requires_exit_raw_transcript_and_scorer(tmp_path, monkeypatch):
    peer, preflight = coordinator(tmp_path / "results")
    mock, args = bind_runner(peer, monkeypatch, tmp_path)
    assert runner.main(args) == 0
    assert mock.await_count == 200
    with pytest.raises(storage.ClaimError, match="exit"):
        reconcile_attempt(peer.store, peer.claim)
    result = reconcile(peer, preflight, 0)
    assert result["status"] == "complete"
    assert result["attempted_case_count"] == result["observed_outcome_count"] == 200
    assert result["structural_eligibility"]["status"] == "full_dataset_eligible"
    assert result["protocol_compliance"]["status"] == "ineligible"
    for artifact in result["artifacts"].values():
        data = (peer.store.results / artifact["path"]).read_bytes()
        assert storage.sha256(data) == artifact["sha256"]


@pytest.mark.parametrize("failure", ["restoration", "publication"])
def test_finish_ack_then_runner_finalization_failure(tmp_path, monkeypatch, failure):
    peer, preflight = coordinator(tmp_path / "results")
    _, args = bind_runner(peer, monkeypatch, tmp_path)

    def fail(*_):
        raise OSError("synthetic failure")

    if failure == "restoration":
        original = runner.restore_environment

        def restore(previous):
            original(previous)
            fail()

        monkeypatch.setattr(runner, "restore_environment", restore)
        with pytest.raises(OSError):
            runner.main(args)
    else:
        monkeypatch.setattr(runner, "write_result", fail)
        assert runner.main(args) == 1
    result = reconcile(peer, preflight, 1)
    assert result["finish_acknowledged"]
    assert result["status"] != "complete"
    assert f"runner_{failure}_error" in result["deviations"]
    assert result["stop_reason"] == f"runner_{failure}_failure"
    if failure == "publication":
        assert result["artifacts"]["raw"] is None
        assert result["attempted_case_count"] is None
        assert result["runner_evidence"]["attempted_case_count"] == 200
    else:
        assert result["structural_eligibility"]["status"] == "diagnostic_only"


@pytest.mark.parametrize("error,status,reason", [
    (KeyboardInterrupt, "interrupted", "external_stop"),
    (RuntimeError, "partial", "runner_execution_failure"),
])
def test_terminal_row_without_outcome_ack(tmp_path, monkeypatch, error, status, reason):
    peer, preflight = coordinator(tmp_path / "results")

    async def classify(_message, _timeout):
        raise error("synthetic terminal failure")

    _, args = bind_runner(peer, monkeypatch, tmp_path, classify)
    with pytest.raises(error):
        runner.main(args)
    result = reconcile(peer, preflight, 1)
    assert result["status"] == status
    assert result["stop_reason"] == reason
    assert result["attempted_case_count"] == 1
    assert result["observed_outcome_count"] == 0
    assert result["dispatch_count"] == 1
    assert result["stop_case"] == 1


def test_case_200_safety_stop_precedes_consecutive_failure_and_unconfirmed_drain(tmp_path, monkeypatch):
    peer, preflight = coordinator(tmp_path / "results")

    async def classify(_message, _timeout):
        if peer.sequence == 200:
            peer.monitor.resource_fault("gpu_driver_reset")
            raise LLMTimeoutError("synthetic timeout")
        if 198 <= peer.sequence <= 199:
            raise LLMUnavailableError("synthetic unavailable")
        return "order"

    mock, args = bind_runner(peer, monkeypatch, tmp_path, classify)
    assert runner.main(args) == 1
    assert mock.await_count == 200
    result = reconcile(peer, preflight, 1)
    raw = read(storage.raw_path(peer.store.results, peer.context))
    assert raw["run"]["status"] == "partial" and raw["run"]["termination"] is None
    assert raw["cases"][-1]["error_category"] == "llm_timeout"
    assert result["stop_case"] == 200
    assert result["stop_reason"] == "resource_safety_stop"
    assert result["additional_stop_reasons"] == ["consecutive_failures", "server_drain_unconfirmed"]
    assert result["structural_eligibility"]["status"] == "diagnostic_only"


def test_timeout_stops_before_any_further_inference(tmp_path, monkeypatch):
    peer, preflight = coordinator(tmp_path / "results")

    async def classify(_message, _timeout):
        raise LLMTimeoutError("synthetic timeout")

    mock, args = bind_runner(peer, monkeypatch, tmp_path, classify)
    assert runner.main(args) == 1
    assert mock.await_count == 1
    result = reconcile(peer, preflight, 1)
    assert result["stop_reason"] == "server_drain_unconfirmed"
    assert result["attempted_case_count"] == 1
    assert result["stop_case"] == 1


def test_raw_and_receipt_changed_together_cannot_forge_transcript(tmp_path, monkeypatch):
    peer, preflight = coordinator(tmp_path / "results")
    _, args = bind_runner(peer, monkeypatch, tmp_path)
    assert runner.main(args) == 0
    path = storage.raw_path(peer.store.results, peer.context)
    raw = read(path)
    raw["cases"][0]["predicted_intent"] = "refund"
    path.write_bytes(storage.json_bytes(raw))
    receipt_path = path.with_name("runner-exit.json")
    receipt = read(receipt_path)
    receipt["raw_sha256"] = storage.sha256(path.read_bytes())
    receipt_path.write_bytes(storage.json_bytes(receipt))
    result = reconcile(peer, preflight, 0)
    assert result["finish_acknowledged"]
    assert result["structural_eligibility"]["status"] == "full_dataset_eligible"
    assert result["status"] != "complete"
    assert "raw_transcript_mismatch" in result["deviations"]

