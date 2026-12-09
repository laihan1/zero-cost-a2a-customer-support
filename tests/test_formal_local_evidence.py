from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from benchmarks import compare_intent_runs as comparison
from benchmarks import formal_authority_entrypoint as entry
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256
from benchmarks.formal_local_evidence import ArtifactIntegrityError, ArtifactInventory


@pytest.fixture
def evidence_tree(tmp_path, monkeypatch):
    raw, protected, package = (tmp_path / name for name in ("raw", "protected", "package"))
    for path in (raw, protected, package):
        path.mkdir()
    request = comparison.TrustRequest("execution_authorization", "local-test", "a" * 40,
                                      "session-grant", "local-test", "d" * 64, (("calibration", "e" * 64),))
    plan = SimpleNamespace(results=raw, protected=protected, request=request)
    cases, _ = entry.runner.load_approved_dataset()
    plan.test_ledger = {
        "excluded_from_formal_review": True,
        "registered_grant": ("session-grant",),
        "grants": [{"id": "session-grant", "consumed": True,
                    "binding": json.loads(entry.authority_binding_bytes(request))}],
        "cold_admissions": [(slot,) for slot in comparison.COLD_IDS],
        "attempts": [],
        "dispatch_journal": [],
    }
    monkeypatch.setattr(entry, "_ledger_evidence", lambda _: plan.test_ledger)

    def write(path, data, *, root=raw):
        payload = data if isinstance(data, bytes) else json_bytes(data)
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(payload)
        return {"path": path, "size_bytes": len(payload), "sha256": sha256(payload)}

    mapping = {"supplement_sha256": "b" * 64, "proposal_sha256": "c" * 64}
    index = {
        "schema_version": 1, "origin": "formal_execution", "session_id": "local-test",
        "execution_commit": "a" * 40, "authorization_id": "session-grant",
        "protocol_sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": comparison.scorer.APPROVED_SHA256,
        "calibration": write("calibration/local-test-v1.json", b"calibration fixture"),
        "mapping_binding": mapping, "events": [],
    }

    def probe(name, context, model, sequence, rank, probe_id, attempt_id=None):
        dispatch = {"context": context, "model": model, "sequence": sequence, "rank": rank}
        digest = sha256(json_bytes(dispatch))
        outcome = {"completion": "confirmed", "latency_ms": 1.25}
        observation = {"origin": "authority_native_runner", "context": dispatch}
        write(f"formal-probe-dispatch-{digest}.json", {**observation, "observation": {}}, root=protected)
        write(f"formal-probe-outcome-{digest}.json",
              {**observation, "observation": {"stop_reason": None, "outcome": outcome}}, root=protected)
        log = write(f"{name}.log", dispatch)
        return write(f"{name}.json", {**outcome, "producer_log": log, "session_id": "local-test",
                                     "probe_id": probe_id, "attempt_id": attempt_id,
                                     "kind": "warmup" if attempt_id else "cold",
                                     "candidate": comparison._model(model)})

    for sequence, slot in enumerate(comparison.SCHEDULE):
        if slot in comparison.COLD_IDS:
            model = comparison.COLD_MODELS[comparison.COLD_IDS.index(slot)]
            index["events"].append({"kind": "cold", "slot_id": slot, "evidence": probe(
                slot, {"session_id": "local-test"}, model, sequence, 1, slot,
            )})
            continue
        attempt, grant = f"attempt-{slot}", f"grant-{slot}"
        model = comparison.SLOTS.get(slot)
        context = {"session_id": "local-test", "slot_id": slot, "attempt_id": attempt,
                   "candidate": comparison._model(model) if model else None,
                   "effective_config": {**comparison.FIXED_SETTINGS, "model": model} if model else None}
        plan.test_ledger["attempts"].append(dict(attempt=attempt, slot=slot, authorization_id=grant, state="final"))
        plan.test_ledger["grants"].append({"id": grant, "consumed": True, "binding": {
            "kind": "attempt_execution_authorization", "session_id": "local-test", "execution_commit": "a" * 40,
            "item_id": attempt, "slot_id": slot, "authorization_id": grant,
        }})
        journal = plan.test_ledger["dispatch_journal"]
        for case_number, case in enumerate(cases, 1):
            target = {"case_id": case["id"], "sequence": case_number, "permit_id": f"{slot}-{case_number}"}
            dispatch = target
            if model:
                journal.extend([
                    dict(attempt=attempt, kind="permit_issued", data={**target, "authorized_monotonic": 1}),
                    dict(attempt=attempt, kind="dispatch_intent", data=target),
                ])
                dispatch = {**target, "authorized_monotonic": 2}
            journal.extend([dict(attempt=attempt, kind="dispatch", data=dispatch),
                            dict(attempt=attempt, kind="outcome", data=target)])
        journal.append(dict(attempt=attempt, kind="finish_ack", data={"attempted": 200}))
        artifacts = {
            "raw": write(f"{slot}/result.json", b'{"result":"fixture"}'),
            "score": write(f"{slot}/score.json", b'{"score":"fixture"}'),
            "runner_evidence": write(f"{slot}/runner-exit.json", b'{"exit":"fixture"}'),
            "monitoring": None,
        }
        if slot != comparison.KEYWORD:
            artifacts["monitoring"] = write(f"{slot}/monitor.json", {"samples": [{"slot": 1}]})
            identity = {"pid": 42, "creation_filetime": 123}
            digest = sha256(json_bytes(context))
            observation = {"origin": "authority_native_runner", "context": context}
            write(f"formal-process-{digest}.json", {**observation, "observation": identity}, root=protected)
            write(f"formal-exit-{digest}.json",
                  {**observation, "observation": {"process": identity, "exit_code": 0}}, root=protected)
            previous = write(f"formal-monitor-{digest}-before-cleanup.json", {"context": context}, root=protected)
            write(f"formal-monitor-{digest}.json", {
                "context": context, "origin": "authority_formal_monitoring", "sampler_exit_code": 0,
                "mapping_binding": mapping, "samples": [{"slot": 1}], "pre_cleanup": previous,
            }, root=protected)
        log = write(f"{slot}/producer.log", b"attempt log")
        index["events"].append({
            "kind": "attempt", "slot_id": slot, "attempt_id": f"attempt-{slot}",
            "authorization_id": f"grant-{slot}", "replacement": None,
            "pending": write(f"{slot}/pending.json", {"context": context}),
            "manifest": write(f"{slot}/final.json", {"status": "complete", "context": context, "artifacts": artifacts}),
            "provenance": write(f"{slot}/provenance.json", {"producer_log": log}),
            "warmups": [] if not model else [
                probe(f"{slot}/warm-{i}", context, model, sequence, i + 1, f"{attempt}-warmup-{i + 1}", attempt)
                for i in range(3)
            ],
        })
    filename = Path("local-test-index.json")
    write(filename, index)
    return plan, package, filename, index


def validate(plan, filename, index, inventory):
    entry._validate_completed_run(plan, filename, expected_index=json_bytes(index), inventory=inventory)


@pytest.mark.parametrize("change", [None, "missing", "substituted", "missing-score"])
def test_recover_authoritative_keyword_prefix(evidence_tree, change):
    plan, package, filename, index = evidence_tree
    index["events"] = index["events"][:1]
    payload = json_bytes(index)
    source = plan.results / filename
    source.write_bytes(payload)
    if change == "missing":
        source.unlink()
    elif change == "substituted":
        source.write_bytes(json_bytes({**index, "events": []}))
    elif change == "missing-score":
        (plan.results / "keyword/score.json").unlink()
    recovered, inventory = entry._recover_prefix(plan, (source, payload))
    if change:
        with pytest.raises(ClaimError, match="partial package"):
            entry._capture_evidence(plan, package, recovered, "SyntheticColdStop",
                                    ledger_opened=False, inventory=inventory)
    else:
        entry._capture_evidence(plan, package, recovered, "SyntheticColdStop", ledger_opened=False, inventory=inventory)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "incomplete"
    assert report["formal_recommendation"] is None
    assert (package / "raw/keyword/result.json").is_file()
    if change in ("missing", "substituted"):
        assert report["index"] is None and report["index_artifact"] is None
    else:
        assert report["index"] == filename.name
        assert report["index_artifact"]["sha256"] == sha256(payload)
        if change is None:
            for item in report["required_artifacts"]:
                actual = (package / item["path"]).read_bytes()
                assert sha256(actual) == item["sha256"] and len(actual) == item["size_bytes"]


def test_exact_required_bytes_are_packaged(evidence_tree):
    plan, package, filename, index = evidence_tree
    inventory = ArtifactInventory(plan.results, plan.protected)
    validate(plan, filename, index, inventory)
    entry._capture_evidence(plan, package, filename, None, ledger_opened=False, inventory=inventory)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "completed_local_run"
    assert report["formal_recommendation"] is None
    accounting = report["dispatch_accounting"]
    assert (accounting["classification_dispatches"], accounting["inference_requests"],
            accounting["cold_probes"], accounting["warmups"]) == (1000, 818, 6, 12)
    assert accounting["slots"]["keyword"] == {"classification_dispatches": 200, "inference_requests": 0}
    assert all(accounting["slots"][slot] == {"classification_dispatches": 200, "inference_requests": 200}
               for slot in comparison.SLOTS)
    assert len(report["required_artifacts"]) == len(inventory.references)
    for ref in report["required_artifacts"]:
        actual = (package / ref["path"]).read_bytes()
        assert len(actual) == ref["size_bytes"] and sha256(actual) == ref["sha256"]
    assert (package / "raw/cold-1.json").read_bytes() == (plan.results / "cold-1.json").read_bytes()
    assert (package / "raw/round-1-4b/result.json").read_bytes() == b'{"result":"fixture"}'


@pytest.mark.parametrize("fault, detail", [
    ("wrong-slot", "protected journal"),
    ("duplicate", "protected journal"),
    ("missing", "protected journal"),
    ("out-of-order", "dispatch or outcome identity"),
    ("keyword-inference", "unexpected inference attribution"),
    ("missing-permit", "protected journal"),
    ("over-budget", "unexpected journal dispatch"),
    ("wrong-grant", "consumed grant binding mismatch"),
    ("missing-admission", "cold admissions"),
    ("latched-drain", "unexpected journal dispatch"),
])
def test_invalid_dispatch_accounting_preserves_prefix(evidence_tree, fault, detail):
    plan, package, filename, index = evidence_tree
    ledger = plan.test_ledger
    journal = ledger["dispatch_journal"]
    dispatches = [i for i, event in enumerate(journal) if event["kind"] == "dispatch"]
    first_llm = dispatches[200]
    if fault == "wrong-slot":
        journal[first_llm]["attempt"] = "attempt-round-1-8b"
    elif fault == "duplicate":
        journal.insert(first_llm, journal[first_llm].copy())
    elif fault == "missing":
        del journal[first_llm]
    elif fault == "out-of-order":
        journal[first_llm]["data"]["case_id"] = "incorrect-case"
        journal[first_llm + 1]["data"]["case_id"] = "incorrect-case"
    elif fault == "keyword-inference":
        journal[dispatches[0]]["data"]["authorized_monotonic"] = 1
    elif fault == "missing-permit":
        del journal[first_llm - 2]
    elif fault == "over-budget":
        journal.append(journal[dispatches[-1]].copy())
    elif fault == "wrong-grant":
        ledger["grants"][-1]["binding"]["slot_id"] = "keyword"
    elif fault == "missing-admission":
        ledger["cold_admissions"].pop()
    else:
        journal.append(dict(attempt="attempt-round-2-4b", kind="stop",
                            data={"reasons": ["server_drain_unconfirmed"]}))
    inventory = ArtifactInventory(plan.results, plan.protected)
    with pytest.raises(ArtifactIntegrityError, match=detail) as failed:
        validate(plan, filename, index, inventory)
    with pytest.raises(ClaimError, match="partial package"):
        entry._capture_evidence(plan, package, filename, "ArtifactIntegrityError", ledger_opened=False,
                                inventory=inventory, integrity_issue=failed.value.detail)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "incomplete"
    assert report["dispatch_accounting"] is None
    assert report["formal_recommendation"] is None
    assert (package / "raw" / filename).read_bytes() == json_bytes(index)


@pytest.mark.parametrize("kind", ["cold", "warmup"])
@pytest.mark.parametrize("fault", ["missing", "extra"])
def test_probe_accounting_requires_exact_protected_dispatches(evidence_tree, kind, fault):
    plan, _, filename, index = evidence_tree
    sequence = 1 if kind == "cold" else 7
    probe_ref = index["events"][sequence]["evidence" if kind == "cold" else "warmups"]
    if kind == "warmup":
        probe_ref = probe_ref[0]
    record = json.loads((plan.results / probe_ref["path"]).read_bytes())
    dispatch = (plan.results / record["producer_log"]["path"]).read_bytes()
    native = plan.protected / f"formal-probe-dispatch-{sha256(dispatch)}.json"
    if fault == "missing":
        native.unlink()
    else:
        extra = json.loads(native.read_bytes())
        extra["context"]["sequence"] = 99
        digest = sha256(json_bytes(extra["context"]))
        (plan.protected / f"formal-probe-dispatch-{digest}.json").write_bytes(json_bytes(extra))
    with pytest.raises(ArtifactIntegrityError, match="Missing evidence|unexpected protected probe"):
        validate(plan, filename, index, ArtifactInventory(plan.results, plan.protected))


def test_ledger_change_during_capture_keeps_package_incomplete(evidence_tree):
    plan, package, filename, index = evidence_tree
    inventory = ArtifactInventory(plan.results, plan.protected)
    validate(plan, filename, index, inventory)
    log = plan.protected / "ollama.log"
    log.write_bytes(b"synthetic service log")
    plan.settings = {"ollama_log": str(log)}
    plan.test_ledger["dispatch_journal"].pop()
    with pytest.raises(ClaimError, match="partial package"):
        entry._capture_evidence(plan, package, filename, None, ledger_opened=True, inventory=inventory)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "incomplete"
    assert report["capture_problems"] == [{
        "path": "ledger-evidence.json", "error": "Protected dispatch evidence changed during capture.",
    }]
    assert (package / "ledger-evidence.json").read_bytes() == json_bytes(plan.test_ledger)
    dataset = report["dataset_artifact"]
    assert sha256((package / dataset["path"]).read_bytes()) == dataset["sha256"] == comparison.scorer.APPROVED_SHA256


@pytest.mark.parametrize(("path", "replacement", "message"), [
    ("cold-1.json", None, "Missing evidence"),
    ("round-1-4b/warm-0.json", None, "Missing evidence"),
    ("round-1-4b/result.json", None, "Missing evidence"),
    ("round-1-4b/result.json", b'{"result":"changed"}', "SHA-256 mismatch"),
    ("round-1-4b/result.json", b"changed-size", "size mismatch"),
    ("round-1-4b/producer.log", None, "Missing evidence"),
    ("cold-1.log", None, "Missing evidence"),
])
def test_invalid_required_artifact_preserves_incomplete_prefix(evidence_tree, path, replacement, message):
    plan, package, filename, index = evidence_tree
    file = plan.results / path
    if replacement is None:
        file.unlink()
    else:
        file.write_bytes(replacement)
    inventory = ArtifactInventory(plan.results, plan.protected)
    with pytest.raises(ArtifactIntegrityError, match=message) as error:
        validate(plan, filename, index, inventory)
    detail = error.value.detail
    assert detail["expected"]["path"] == path
    assert detail["observed"]
    with pytest.raises(ClaimError, match="partial package"):
        entry._capture_evidence(plan, package, filename, "ArtifactIntegrityError", ledger_opened=False,
                                inventory=inventory, integrity_issue=detail)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "incomplete" and report["formal_recommendation"] is None
    assert detail in report["capture_problems"]
    assert (package / "raw/keyword/result.json").is_file()
    if replacement is not None:
        assert file.read_bytes() == replacement


@pytest.mark.parametrize(("change", "reason"), [
    ("no_reference", "Missing cold-1 cold probe reference"),
    ("digest", "SHA-256 mismatch"), ("traversal", "Unsafe evidence path"),
    ("conflict", "Conflicting or reused"),
])
def test_invalid_authoritative_references(evidence_tree, change, reason):
    plan, _, filename, index = evidence_tree
    first_cold = index["events"][1]
    if change == "no_reference":
        first_cold["evidence"] = None
    elif change == "conflict":
        index["events"][2]["evidence"] = first_cold["evidence"].copy()
    else:
        first_cold["evidence"]["path" if change == "traversal" else "sha256"] = (
            "../outside.json" if change == "traversal" else "f" * 64
        )
    (plan.results / filename).write_bytes(json_bytes(index))
    inventory = ArtifactInventory(plan.results, plan.protected)
    with pytest.raises(ArtifactIntegrityError, match=reason):
        validate(plan, filename, index, inventory)


def test_required_reparse_point_is_rejected(evidence_tree, monkeypatch):
    plan, _, filename, index = evidence_tree
    path = plan.results / "cold-1.json"
    original = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_file_attributes=0x400, st_mode=0)
                        if self == path else original(self))
    inventory = ArtifactInventory(plan.results, plan.protected)
    with pytest.raises(ArtifactIntegrityError, match="redirects"):
        validate(plan, filename, index, inventory)


@pytest.mark.parametrize("target", ["source", "package"])
def test_substitution_cannot_publish_completed_package(evidence_tree, monkeypatch, target):
    plan, package, filename, index = evidence_tree
    inventory = ArtifactInventory(plan.results, plan.protected)
    validate(plan, filename, index, inventory)
    path = Path("round-1-4b/result.json")
    if target == "source":
        (plan.results / path).write_bytes(b'{"result":"changed"}')
    else:
        original_publish = entry.publish
        monkeypatch.setattr(entry, "publish", lambda destination, payload: original_publish(
            destination, b'{"result":"changed"}' if destination == package / "raw" / path else payload,
        ))
    with pytest.raises(ClaimError, match="partial package"):
        entry._capture_evidence(plan, package, filename, None, ledger_opened=False, inventory=inventory)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "incomplete" and report["formal_recommendation"] is None
    assert any("SHA-256 mismatch" in row["reason"] for row in report["capture_problems"])
    assert next(ref for ref in report["required_artifacts"] if ref["source_path"] == path.as_posix()
                )["sha256"] == sha256(b'{"result":"fixture"}')


def test_recorded_producer_index_cannot_be_replaced(evidence_tree):
    plan, _, filename, index = evidence_tree
    (plan.results / filename).write_bytes(json_bytes({**index, "authorization_id": "replaced-grant"}))
    with pytest.raises(ArtifactIntegrityError, match="session index"):
        validate(plan, filename, index, ArtifactInventory(plan.results, plan.protected))


def test_completion_requires_original_producer_index(evidence_tree):
    plan, _, filename, _ = evidence_tree
    with pytest.raises(ArtifactIntegrityError, match="original producer index"):
        entry._validate_completed_run(plan, filename)


def test_partial_inventory_cannot_mark_completion_even_without_failure_argument(evidence_tree):
    plan, package, filename, index = evidence_tree
    inventory = ArtifactInventory(plan.results, plan.protected)
    inventory.add(index["calibration"], "calibration")
    entry._capture_evidence(plan, package, filename, None, ledger_opened=False, inventory=inventory)
    assert json.loads((package / "package.json").read_bytes())["schedule_state"] == "incomplete"


def test_protected_cleanup_uses_its_original_reference(evidence_tree):
    plan, _, filename, index = evidence_tree
    path = next(plan.protected.glob("formal-monitor-*-before-cleanup.json"))
    path.write_bytes(b"changed")
    with pytest.raises(ArtifactIntegrityError, match="pre-cleanup evidence") as error:
        validate(plan, filename, index, ArtifactInventory(plan.results, plan.protected))
    assert error.value.detail["expected"]["path"] == path.name
