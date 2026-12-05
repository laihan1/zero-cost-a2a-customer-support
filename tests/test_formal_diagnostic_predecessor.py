from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from benchmarks import formal_completion_observation as diagnostic
from benchmarks.compare_intent_runs import TrustRequest
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_intent_run import MODELS
from test_formal_attempt_store import CHILD, SERVER
from test_formal_completion_observation import observed


@pytest.fixture
def predecessor(tmp_path, monkeypatch):
    root = tmp_path / "first"
    root.mkdir()
    current = tmp_path / "next"
    current.mkdir()
    previous = AuthorityLedger(root)
    ledger = AuthorityLedger(current)
    mapping = {"supplement_sha256": "d" * 64, "proposal_sha256": "e" * 64}
    context = dict(session_id=root.name, execution_commit="a" * 40, monitoring_id="first-monitor",
                   calibration_sha256="c" * 64, attempt_id="first-attempt", slot_id="round-1-4b")
    context_hash = sha256(json_bytes(context))
    listener = observed(SERVER, r"C:\fixture\ollama.exe")
    child = observed(CHILD, r"C:\fixture\llama-server.exe")
    previous_chat = diagnostic.diagnostic_chat_grant(
        session_id=root.name, authorization_id="chat-first", execution_commit=context["execution_commit"],
        request_id="request-first", model="qwen3:4b", listener=listener,
        monitoring_id=context["monitoring_id"], mapping_binding=mapping,
    )
    monitor_grant = TrustRequest(
        "live_diagnostic_monitor_authorization", root.name, context["execution_commit"], "monitor-first",
        context["attempt_id"], context_hash, (("calibration", context["calibration_sha256"]),),
        context["slot_id"], *mapping.values(),
    )
    expires = datetime.now(UTC) + timedelta(minutes=2)
    for request in (monitor_grant, previous_chat):
        previous.issue(request, expires)
        assert previous.consume(request)
    environment = {"host": "fixture", "boot_utc": "fixture-boot"}
    monitor = SimpleNamespace(_mapping_binding=mapping, _collection_context={
        "calibration_sha256": context["calibration_sha256"]}, _mapping_checks=[{"current": environment.copy()}])
    sample = dict(child=asdict(CHILD), acquired=157219.0253131, received=157219.0258603,
                  identity_checked_at=157219.0264055)
    boundary = 157219.4206358
    sampler = dict(pid=252, creation_filetime=789, executable="powershell.exe")
    owner = dict(session_id=root.name, authorization_id=monitor_grant.authorization_id)
    origin = "live_diagnostic_observation"
    health = {"stop_reason": None}

    def seal(name, document):
        data = json_bytes(document)
        (root / name).write_bytes(data)
        return dict(path=name, size_bytes=len(data), sha256=sha256(data))

    before = dict(context=context, owner=owner, sampler_identity=sampler, health=health,
                  samples=[{"slot": 2}], supplemental_observations=[sample])
    monitoring = dict(origin=origin, context=context, context_sha256=context_hash, mapping_binding=mapping,
                      mapping_checks=[dict(current=environment)], final_health=health,
                      samples=before["samples"], supplemental_observations=[sample],
                      sampler_cleanup=dict(owner=owner, identity=sampler, outcome="normal_exit", exit_code=0),
                      pre_cleanup=seal("before.json", before))
    binding = dict(origin=origin, grant=asdict(previous_chat), model="qwen3:4b",
                   model_digest=MODELS["qwen3:4b"][1], monitoring_id=context["monitoring_id"],
                   monitoring_context_sha256=context_hash)
    completion = dict(binding, attribution=dict(listener=asdict(listener), child=asdict(child)),
                      http_status=200, status="completed", response_sha256="b" * 64,
                      dispatched_at=boundary-2, observed_at=boundary, dispatched_utc=datetime.now(UTC).isoformat(),
                      monitoring_completion_boundary=dict(observation=sample, fresh=True, at=boundary,
                                                          age_seconds=boundary-sample["acquired"]),
                      completion_metadata=dict(model="qwen3:4b", api_error_present=False, content_nonempty=True,
                                               done=True, done_reason="stop", intent="order"))
    backend = dict(origin=origin, child=asdict(CHILD), backend="ROCm HIP",
                   offloaded_layers=[37, 37], actual_context=2048)
    seal(f"{diagnostic._diagnostic_name(previous_chat, 'qwen3:4b')}-dispatch.json", binding)

    def bind():
        result = dict(origin=origin, verified_requests=1, diagnostic_authorizations_issued=1,
                      approved_payload_sha256=dict(previous_chat.artifacts)["chat-request"],
                      models=[dict(model="qwen3:4b", chat_grant=previous_chat.authorization_id,
                                   request_id=previous_chat.item_id, monitoring_grant=monitor_grant.authorization_id,
                                   completion=seal("completion.json", completion),
                                   monitoring=seal("monitoring.json", monitoring),
                                   backend=seal("backend.json", backend))])
        digest = seal("operator-result.json", result)["sha256"]
        monkeypatch.setattr(diagnostic, "_ACCEPTED_4B", (root.name, digest))
        return diagnostic.diagnostic_chat_grant(
            session_id=current.name, authorization_id="next-8b", execution_commit=context["execution_commit"],
            request_id="next-request", model="qwen3:8b-q4_K_M", listener=listener,
            monitoring_id="next-monitor", mapping_binding=mapping, predecessor_sha256=digest,
        )

    return SimpleNamespace(bind=bind, root=root, completion=completion, monitor=monitor, ledger=ledger,
                           expires=expires)


def test_bind_and_revoke_exact_grant_without_consumption(predecessor):
    f = predecessor
    grant = f.bind()
    diagnostic._verify_cross_session_predecessor(f.ledger, grant, f.monitor)
    f.ledger.issue(grant, f.expires)
    assert not f.ledger.revoke_unused_diagnostic_chat(replace(grant, item_id="different"))
    assert f.ledger.revoke_unused_diagnostic_chat(grant)
    assert not f.ledger.pending_diagnostic_chat(grant) and not f.ledger.consume(grant)
    with pytest.raises(ClaimError, match="already issued"):
        f.ledger.issue(grant, f.expires)
    fresh = replace(grant, authorization_id="new-test-authorization")
    f.ledger.issue(fresh, f.expires)
    assert f.ledger.consume(fresh) and not f.ledger.consume(fresh)
    assert not f.ledger.revoke_unused_diagnostic_chat(fresh)


@pytest.mark.parametrize("fault", ["missing", "altered", "rejected", "wrong_model", "settings", "environment", "mapping"])
def test_predecessor_rejection(fault, predecessor, monkeypatch):
    f = predecessor
    if fault == "rejected":
        f.completion["status"] = "rejected"
    elif fault == "wrong_model":
        f.completion["model_digest"] = MODELS["qwen3:8b-q4_K_M"][1]
    grant = f.bind()
    if fault == "missing":
        (f.root / "completion.json").unlink()
    elif fault == "altered":
        (f.root / "monitoring.json").write_bytes(b"{}")
    elif fault == "environment":
        f.monitor._mapping_checks[0]["current"]["host"] = "other"
    elif fault == "mapping":
        f.monitor._mapping_binding["supplement_sha256"] = "f" * 64
    elif fault == "settings":
        monkeypatch.setitem(diagnostic.FIXED_SETTINGS, "num_predict", 128)
    with pytest.raises(ClaimError, match="predecessor"):
        diagnostic._verify_cross_session_predecessor(f.ledger, grant, f.monitor)
