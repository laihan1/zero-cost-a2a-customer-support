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
    plan = SimpleNamespace(results=raw, protected=protected, request=SimpleNamespace(
        session_id="local-test", execution_commit="a" * 40, authorization_id="session-grant",
    ))
    monkeypatch.setattr(entry, "_ledger_evidence", lambda _: {
        "excluded_from_formal_review": True, "grants": [{"consumed": True}] * 6,
        "cold_admissions": list(comparison.COLD_IDS), "dispatch_journal": [{"kind": "dispatch"}] * 800,
    })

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

    def probe(name):
        log = write(f"{name}.log", b"probe producer log")
        return write(f"{name}.json", {"producer_log": log})

    for slot in comparison.SCHEDULE:
        if slot in comparison.COLD_IDS:
            index["events"].append({"kind": "cold", "slot_id": slot, "evidence": probe(slot)})
            continue
        context = {"session_id": "local-test", "slot_id": slot}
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
            "warmups": [] if slot == comparison.KEYWORD else [probe(f"{slot}/warm-{i}") for i in range(3)],
        })
    filename = Path("local-test-index.json")
    write(filename, index)
    return plan, package, filename, index


def validate(plan, filename, index, inventory):
    entry._validate_completed_run(plan, filename, expected_index=json_bytes(index), inventory=inventory)


def test_exact_required_bytes_are_packaged(evidence_tree):
    plan, package, filename, index = evidence_tree
    inventory = ArtifactInventory(plan.results, plan.protected)
    validate(plan, filename, index, inventory)
    entry._capture_evidence(plan, package, filename, None, ledger_opened=False, inventory=inventory)
    report = json.loads((package / "package.json").read_bytes())
    assert report["schedule_state"] == "completed_local_run"
    assert report["formal_recommendation"] is None
    assert len(report["required_artifacts"]) == len(inventory.references)
    for ref in report["required_artifacts"]:
        actual = (package / ref["path"]).read_bytes()
        assert len(actual) == ref["size_bytes"] and sha256(actual) == ref["sha256"]
    assert (package / "raw/cold-1.json").read_bytes() == (plan.results / "cold-1.json").read_bytes()
    assert (package / "raw/round-1-4b/result.json").read_bytes() == b'{"result":"fixture"}'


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
