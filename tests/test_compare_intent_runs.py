"""Synthetic evidence fixtures exercise the reader without invoking producers."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from benchmarks import compare_intent_runs as comparison
from benchmarks import score_intents as scorer
from benchmarks.formal_attempt_store import json_bytes


CALIBRATION = Path(__file__).resolve().parents[1] / "benchmarks/results/calibration/calibration-v1.json"
# The accepted calibration is local and ignored. Tests verify its actual hash
# when available, and use a separately pinned synthetic record on clean clones.
EPOCH = datetime(2026, 12, 1, tzinfo=UTC)
SERVER = {"pid": 2, "parent_pid": 1, "started_utc": EPOCH.isoformat()}
CHILD = {"pid": 3, "parent_pid": 2, "started_utc": EPOCH.isoformat()}


def utc(seconds):
    return (EPOCH + timedelta(seconds=seconds)).isoformat()


def trust_fixture(_request):
    """Model the missing independent authority only inside tests."""
    return True


class Evidence:
    def __init__(self, root, monkeypatch, origin):
        self.root = root
        self.cases = scorer.load_approved_cases()
        self.mapping = {"instance": "example",
                        "paths": {"cpu_percent": "test-cpu", "available_ram": "test-ram", "dedicated_vram": "test-vram"},
                        "dxgi": [{"name": "AMD Radeon RX 7600 XT", "luid": "example"}]}
        self.host = {"os": {"Caption": "Windows test fixture"}, "cpu": {"Name": "fixture CPU"},
                     "gpu": {"DriverVersion": "synthetic"}, "power": "Balanced"}
        data = {
            "schema_version": 1, "status": "frozen",
            "benchmark_protocol": {"sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": scorer.APPROVED_SHA256},
            "approval": comparison.THRESHOLDS, "counter_mapping": self.mapping,
            "hardware_environment": {**self.host, "ollama_cli": "ollama version is 0.40.19",
                                     "ollama_version": {"version": "0.40.19"}},
        }
        calibration = self.write("calibration/v1.json", data)
        monkeypatch.setattr(comparison, "CALIBRATION_SHA256", calibration["sha256"])
        self.index = {
            "schema_version": 1, "origin": origin, "session_id": "test-session",
            "protocol_sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": scorer.APPROVED_SHA256,
            "execution_commit": "a"*40, "authorization_id": "session-grant",
            "calibration": calibration, "events": [],
        }

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = value if type(value) is bytes else json_bytes(value)
        path.write_bytes(payload)
        return {"path": name, "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}

    def edit(self, ref, update):
        doc = json.loads((self.root / ref["path"]).read_bytes())
        update(doc)
        ref.update(self.write(ref["path"], doc))

    def validate(self, authority=trust_fixture):
        self.write("index.json", self.index)
        return comparison.validate_session(self.root, "index.json", authority=authority)

    def snapshot(self, model, when):
        return {
            "checked_at_utc": utc(when), "git_commit": self.index["execution_commit"], "git_dirty": False,
            "candidate": comparison._model(model), "dataset_sha256": scorer.APPROVED_SHA256,
            "protocol_sha256": comparison.PROTOCOL_SHA256,
            "effective_config": {**comparison.FIXED_SETTINGS, "model": model} if model else None,
            "ollama_version": "0.40.19" if model else None, "server": SERVER if model else None,
        }

    def probe(self, prefix, model, rank, start, owner=None, fail=False):
        cold = owner is None
        message, expected = comparison.COLD_PROBE if cold else comparison.WARM_PROBES[rank-1]
        probe_id = f"cold-{rank}" if cold else f"{owner}-warmup-{rank}"
        log = self.write(prefix + f"/{probe_id}.log", b"synthetic probe logging fixture")
        return self.write(prefix + f"/{probe_id}.json", {
            "schema_version": 1, "session_id": self.index["session_id"], "probe_id": probe_id,
            "attempt_id": owner, "kind": "cold" if cold else "warmup", "candidate": comparison._model(model),
            "message": message, "expected_intent": expected, "predicted_intent": None if fail else expected,
            "error_category": "llm_timeout" if fail else None, "latency_ms": 100,
            "started_at_utc": utc(start), "ended_at_utc": utc(start+1),
            "resident_before": [] if cold or rank == 1 else [comparison.MODELS[model][1]],
            "resident_after": [comparison.MODELS[model][1]], "server": SERVER, "child": CHILD,
            "prior_request_ended": True, "completion": "confirmed",
            "producer_log": log,
            "drain": {"request_id": f"request-{probe_id}", "elapsed_seconds": 1,
                      "server": SERVER, "child": CHILD, "event": "generation_ended"} if fail else None,
            "stabilization": {"wait_seconds": 60, "idle_cpu_median": 22,
                              "vram_fluctuation_bytes": 256*2**20, "temperature_delta_c": None}
            if cold or rank == 1 else None,
        })

    def cold(self, rank, start, fail=False):
        slot = f"cold-{rank}"
        ref = self.probe("formal/test-session/probes", comparison.COLD_MODELS[rank-1], rank, start, fail=fail)
        event = {"kind": "cold", "slot_id": slot, "evidence": ref}
        self.index["events"].append(event)
        return event

    def monitor(self, prefix, owner, base):
        binding = {
            "anchor": 100, "anchor_utc": utc(base), "unloaded": [0, 10], "resident_baseline": [20, 23],
            "formal": [23, 31], "adapter_instance": self.mapping["instance"],
            "counter_paths": self.mapping["paths"], "server": SERVER, "child": CHILD,
        }
        values = {"dedicated_vram": 5*2**30, "available_ram": 12*2**30, "cpu_percent": 12}
        model_memory = {"working_set": 2**30, "private_bytes": 2*2**30}
        rows = []
        for s in range(31):
            residency = "nonresident" if s < 10 else "transition" if s < 13 else "resident"
            child = CHILD if residency == "resident" else None
            rows.append({
                "slot": s, "utc": utc(base+s+.1), "acquired": 100+s+.1, "received": 100+s+.2,
                "received_utc": utc(base+s+.2), "phase": {
                    "name": residency, "residency": residency, "child": child,
                }, "values": {**values, **(model_memory if child else {})}, "reasons": {},
                "optional": {key: {"value": None, "reason": "unavailable"} for key in comparison._OPTIONAL},
                "server": SERVER, "child": child, "adapter_id": "RX7600XT-DXGI-example",
                "not_applicable": list(comparison._CHILD_MEMORY) if residency == "nonresident" else [], "timing": {},
            })
        record = {
            "monitoring_id": f"monitor-{owner}", "window": [23, 31],
            "summary": {
                "coverage": {name: {"valid": 8, "expected": 8, "fraction": 1.0}
                             for name in (*comparison._MANDATORY, *comparison._CHILD_MEMORY)},
                "coverage_met": True, "rejected_records": [], "missing_slots": [],
                "interval_seconds": {}, "resources": {
                    name: {"minimum": value, "peak": value, "mean": value}
                    for name, value in {**values, **model_memory}.items()
                }, "baseline_changes": {},
                "selection_resource_thresholds_met": True,
            }, "final_health": {"ready": True, "paused": False, "stop_reason": None, "details": [],
                                "consecutive_missing": 0, "last_heartbeat": 130.2, "last_valid_sample": 130.1},
            "samples": rows, "authorization_events": [
                {"kind": kind, "sequence": sequence, "case_id": f"intent-{sequence:03d}",
                 "permit_id": f"permit-{sequence}", "authorized_monotonic": 124 + sequence/100}
                for sequence in range(1, 201) for kind in ("permit_issued", "dispatch")
            ],
        }
        return self.write(prefix + "/monitoring.json", record), binding

    def attempt(self, slot="keyword", owner="original", base=10, *, partial=False, replacement=None):
        model = comparison.SLOTS.get(slot)
        mode = "llm" if model else "keyword"
        prefix = f"formal/test-session/{slot}/{owner}"
        start = base+24 if model else base+1
        end = base+30 if model else base+5
        before, after = self.snapshot(model, base), self.snapshot(model, end+1)
        config = before["effective_config"]
        context = {
            "protocol_version": "1.0", "protocol_sha256": comparison.PROTOCOL_SHA256,
            "dataset_sha256": scorer.APPROVED_SHA256, "execution_commit": self.index["execution_commit"],
            "session_id": self.index["session_id"], "slot_id": slot, "attempt_id": owner,
            "candidate": comparison._model(model), "effective_config": config,
            "calibration_sha256": self.index["calibration"]["sha256"], "monitoring_id": f"monitor-{owner}",
            "channel_id": f"channel-{owner}", "expires_at_utc": utc(end+2),
        }
        raw = {"schema_version": 1, "run": {
            "dataset_version": 1, "dataset_sha256": scorer.APPROVED_SHA256, "git_commit": context["execution_commit"],
            "git_dirty": False, "python_version": "3.13.15", "mode": mode, "model": model,
            "ollama_version": before["ollama_version"], "llm_config": config,
            "classification_deadline_seconds": 15.0 if model else None, "started_at_utc": utc(start),
            "dataset_case_count": 200, "selected_case_count": 200, "attempted_case_count": 200,
            "dataset_coverage": "full", "status": "partial" if partial else "complete", "termination": None,
        }, "cases": [{
            "case_id": case["id"], "expected_intent": case["expected_intent"],
            "predicted_intent": case["expected_intent"], "scenario": case["scenario"], "subtype": case.get("subtype"),
            "language": case["language"], "mode": mode, "model": model, "classification_latency_ms": 100.0,
            "status": "success", "error_category": None,
        } for case in self.cases]}
        name = f"intent-{mode}-{owner}.json"
        raw_ref = self.write(prefix + "/" + name, raw)
        score = scorer.score_result((self.root / raw_ref["path"]).read_bytes(), name, self.cases)
        receipt = {"attempt_id": owner, "ended_at_utc": utc(end), "raw_name": name,
                   "raw_sha256": raw_ref["sha256"], "attempted_case_count": 200,
                   "execution_error": None, "restoration_error": None, "publication_error": None,
                   "stop_reason": "resource_safety_stop" if partial else None, "additional_stop_reasons": []}
        score_ref = self.write(prefix + "/score.json", score)
        receipt_ref = self.write(prefix + "/runner-exit.json", receipt)
        monitor, binding = self.monitor(prefix, owner, base) if model else (None, None)
        offline = self.index["origin"] == "isolated_offline_verification"
        authorization = f"grant-{owner}"
        manifest = {
            "manifest_schema_version": 1, "status": raw["run"]["status"], "context": context,
            "authorization": {"authorization_id": authorization, "scope": "isolated_offline" if offline else "formal_execution",
                              "context_sha256": hashlib.sha256(json_bytes(context)).hexdigest(),
                              **(replacement or {"replaces": None, "cause": None, "correction": None})},
            "created_at_utc": utc(base), "model_evidence": {
                "candidate": context["candidate"], "config": config, "execution_commit": context["execution_commit"],
                "git_status": "", "dataset_sha256": scorer.APPROVED_SHA256, "protocol_sha256": comparison.PROTOCOL_SHA256,
                "calibration_sha256": context["calibration_sha256"], "monitoring_id": context["monitoring_id"],
                "ollama_version": before["ollama_version"],
            }, "monitoring_id": context["monitoring_id"], "intended_raw_path": raw_ref["path"],
            "started_at_utc": utc(start), "ended_at_utc": utc(end), "reconciled_at_utc": utc(end+2),
            "attempted_case_count": 200, "observed_outcome_count": 200, "dispatch_count": 200,
            "finish_acknowledged": not partial, "stop_case": 200 if partial else None,
            "stop_reason": receipt["stop_reason"], "additional_stop_reasons": [],
            "runner_exit_status": 1 if partial else 0, "runner_evidence": receipt,
            "artifacts": {"raw": raw_ref, "score": score_ref, "monitoring": monitor, "runner_evidence": receipt_ref},
            "structural_eligibility": score["evaluation_eligibility"],
            "protocol_compliance": {"status": "ineligible" if partial or offline else "compliant",
                                    "reasons": ["isolated_offline_verification"] if offline else []},
            "missing_evidence": [], "deviations": [],
        }
        log = self.write(prefix + "/producer.log", b"synthetic producer transcript for the test authority")
        provenance = self.write(prefix + "/provenance.json", {
            "schema_version": 1, "session_id": self.index["session_id"], "slot_id": slot,
            "attempt_id": owner, "authorization_id": authorization, "calibration_thresholds": comparison.THRESHOLDS,
            "before": before, "after": after, "environment": {
                "host": self.host, "python": "3.13.15", "dependencies": {"httpx": "fixture"},
                "service_settings": {"ollama_cli": "ollama version is 0.40.19", "adapter_luid": "example"},
            }, "monitoring": binding, "backend": "ROCm HIP" if model else None,
            "context_length": 2048 if model else None, "offloaded_layers": [37,37] if model else None,
            "size_vram": 2*2**30 if model else None, "runtime_faults": [], "drains": [], "producer_log": log,
        })
        pending = self.write(prefix + "/pending.json", {
            **{key: manifest[key] for key in ("manifest_schema_version", "context", "authorization", "created_at_utc",
                                              "model_evidence", "monitoring_id", "intended_raw_path")},
            "status": "pending",
        })
        event = {"kind": "attempt", "slot_id": slot, "attempt_id": owner, "authorization_id": authorization,
                 "pending": pending,
                 "replacement": replacement, "manifest": self.write(prefix+"/final.json", manifest),
                 "provenance": provenance, "warmups": [
                     self.probe(prefix, model, i, base+10+2*i, owner) for i in range(1,4)
                 ] if model else []}
        self.index["events"].append(event)
        return event

    def edit_artifact(self, event, label, update):
        self.edit(event["manifest"], lambda m: self.edit(m["artifacts"][label], update))


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    return Evidence(tmp_path, monkeypatch, "formal_execution")


def test_full_fixture_uses_actual_scorer_and_requires_independent_authority(evidence):
    evidence.attempt()
    for rank in range(1, 7):
        evidence.cold(rank, rank*20, fail=rank == 1)
    for rank, slot in enumerate(comparison.SLOTS, 1):
        evidence.attempt(slot, f"attempt-{rank}", 120+rank*50)
    assert evidence.validate(authority=None).status == "incomplete"
    verified = []
    def authority(request):
        verified.append(request)
        return True
    report = evidence.validate(authority=authority)
    assert report.status == "compliant", report
    assert len(report.selected_attempts) == 5
    assert [r.kind for r in verified].count("cold_probe") == 6
    assert [r.kind for r in verified].count("run_provenance") == 5
    assert {r.slot_id for r in verified if r.kind == "run_provenance"} == {comparison.KEYWORD, *comparison.SLOTS}


def test_independent_postflight_rejection_withholds_selection(evidence):
    evidence.attempt()
    report = evidence.validate(authority=lambda request: request.kind != "run_provenance")
    assert report.status == "invalid"
    assert not report.selected_attempts


@pytest.mark.parametrize("payload", [b'{"k":1,"k":2}', b'{"k":NaN}', b'{"k":Infinity}', b'\xff', b'[]'])
def test_malformed_index(evidence, payload):
    evidence.write("index.json", payload)
    assert comparison.validate_session(evidence.root, "index.json").status == "invalid"


@pytest.mark.parametrize("path", ["../outside.json", "x/../../outside.json", "C:/outside", "x\\outside",
                                 "x/file.json:stream", "/root/index.json", "CON.json"])
def test_rejects_unsafe_artifact_paths(evidence, path):
    event = evidence.attempt()
    event["manifest"]["path"] = path
    report = evidence.validate()
    assert report.status == "invalid"
    assert "Unsafe evidence path" in report.items[0].reason


@pytest.mark.parametrize("change", ["digest", "size", "missing", "score", "calibration", "duplicate_attempt", "order"])
def test_contradictory_or_missing_evidence(evidence, change):
    event = evidence.attempt()
    target = event["manifest"]
    if change == "digest":
        target["sha256"] = "0"*64
    elif change == "size":
        target["size_bytes"] += 1
    elif change == "missing":
        (evidence.root / target["path"]).unlink()
    elif change == "score":
        evidence.edit_artifact(event, "score", lambda score: score["counts"].update(correct=199))
    elif change == "calibration":
        evidence.index["calibration"] = evidence.write("calibration/other.json", {"alternate": True})
    elif change == "duplicate_attempt":
        evidence.index["events"].append(dict(event))
    else:
        evidence.cold(2, 30)
        evidence.cold(1, 40)
    report = evidence.validate()
    assert report.status == ("incomplete" if change == "missing" else "invalid"), report


def test_partial_200_cases_does_not_qualify(evidence):
    evidence.attempt(partial=True)
    report = evidence.validate()
    assert report.status == "incomplete"
    assert report.items[0].status == "noncompliant"
    assert not report.selected_attempts


@pytest.mark.parametrize(("cold_end", "state", "expected"), [
    (52, "confirmed", "compliant"),
    (52.000001, "confirmed", "invalid"),
    (52, "missing", "incomplete"),
    (52, "unconfirmed", "noncompliant"),
])
def test_llm_warmup_requires_verified_preceding_completion(evidence, cold_end, state, expected):
    evidence.attempt()
    cold = evidence.cold(6, 51, fail=state == "unconfirmed")
    evidence.edit(cold["evidence"], lambda doc: doc.update(
        ended_at_utc=utc(cold_end), completion="unconfirmed" if state == "unconfirmed" else "confirmed",
        drain=None,
    ))
    if state == "missing":
        (evidence.root / cold["evidence"]["path"]).unlink()
    evidence.attempt("round-1-4b", owner="llm", base=40)
    report = evidence.validate()
    assert report.items[-1].status == expected, report


def test_invalid_pending_and_unconfirmed_cold_drain_are_distinguished(evidence):
    event = evidence.attempt()
    evidence.edit(event["pending"], lambda document: document.update(status="complete"))
    assert evidence.validate().items[0].status == "invalid"
    evidence.index["events"].clear()
    cold = evidence.cold(1, 20, fail=True)
    evidence.edit(cold["evidence"], lambda document: document.update(drain=None))
    report = evidence.validate()
    assert report.status == "incomplete"
    assert "request-specific probe drain" in report.items[0].reason


def test_selects_first_compliant_replacement_only_when_separately_approved(evidence):
    evidence.attempt(partial=True)
    replacement = {"replaces": "original", "cause": "protocol_violation", "correction": "restored monitoring"}
    evidence.attempt(owner="replacement", base=40, replacement=replacement)
    assert evidence.validate().selected_attempts == (("keyword", "replacement"),)
    denied = evidence.validate(authority=lambda request: request.kind != "replacement_authorization")
    assert denied.status == "invalid" and not denied.selected_attempts
    evidence.attempt(owner="other", base=60, replacement=replacement)
    assert evidence.validate().status == "invalid"


def test_compliant_original_cannot_be_replaced(evidence):
    evidence.attempt()
    evidence.attempt(owner="replacement", base=40, replacement={
        "replaces": "original", "cause": "operational_failure", "correction": "test correction",
    })
    report = evidence.validate()
    assert report.status == "invalid"
    assert not report.selected_attempts


def test_offline_origin_cannot_be_promoted(tmp_path, monkeypatch):
    bundle = Evidence(tmp_path, monkeypatch, "isolated_offline_verification")
    bundle.attempt()
    report = bundle.validate(authority=lambda _: pytest.fail("Synthetic evidence must not reach authority."))
    assert report.status == "isolated_offline"
    assert report.items[0].status == "isolated_offline" and not report.selected_attempts


@pytest.mark.parametrize("change", ["late", "monitor_missing", "warmup_missing", "raw_receipt", "digest", "calibration_binding"])
def test_runtime_evidence_reconciliation(evidence, change):
    event = evidence.attempt("round-1-4b")
    if change == "late":
        evidence.edit_artifact(event, "monitoring", lambda d: d["samples"][23].update(received=124))
    elif change == "monitor_missing":
        evidence.edit(event["manifest"], lambda d: d["artifacts"].update(monitoring=None))
    elif change == "warmup_missing":
        event["warmups"].pop()
    elif change == "raw_receipt":
        evidence.edit_artifact(event, "runner_evidence", lambda d: d.update(raw_sha256="0"*64))
    elif change == "digest":
        evidence.edit(event["provenance"], lambda d: d["after"]["candidate"].update(digest="0"*64))
    else:
        evidence.edit(event["provenance"], lambda d: d["calibration_thresholds"].update(cpu_median_max_percent=10))
    report = evidence.validate()
    assert report.status == ("incomplete" if change.endswith("_missing") else "invalid"), report
    assert not report.selected_attempts


@pytest.mark.parametrize("key,value", [("ollama_cli", "wrong version"), ("adapter_luid", "another GPU")])
def test_formal_runtime_evidence_must_match_calibration(evidence, key, value):
    event = evidence.attempt("round-1-4b")
    evidence.edit(event["provenance"], lambda d: d["environment"]["service_settings"].update({key: value}))
    report = evidence.validate()
    assert report.items[0].status == "noncompliant", report
    assert not report.selected_attempts


def test_reads_real_frozen_calibration_if_present(tmp_path):
    if not CALIBRATION.is_file():
        pytest.skip("The hardware-specific calibration is local and ignored.")
    reader = comparison._Reader(CALIBRATION.parent)
    data = CALIBRATION.read_bytes()
    assert reader.artifact({"path": CALIBRATION.name, "size_bytes": len(data),
                            "sha256": comparison.CALIBRATION_SHA256}, "accepted calibration") == data



def decision_run(correct=180, f1="0.90", **changes):
    from decimal import Decimal
    from fractions import Fraction
    return {"correct": correct, "macro_f1": Fraction(f1),
            "intent_correct": {"order": 47, "refund": 47, "product": 45, "support": 45},
            "operational_failures": 0, "p95_ms": Decimal(1000), "vram_peak": 6*2**30,
            "ram_minimum": 10*2**30, "backend": "ROCm HIP", "offloaded_layers": [37, 37],
            "runtime_faults": [], **changes}


def decision_views(keyword, small, large):
    views = {comparison.KEYWORD: {"rounds": [keyword]}}
    for model, rows in zip(comparison._MODELS, (small, large)):
        views[model] = {"rounds": rows, "repeatability": {"exact_state_count": 195} if all(rows) else None,
                        "cold": {"outcomes": [{"probe_id": f"test-{i}", "predicted_intent": "order",
                                               "latency_ms": 100} for i in range(3)]}}
    return views


def same_rounds(row):
    return [row, dict(row)]


@pytest.mark.parametrize("scenario,expected", [
    (1, "keyword"), (2, "qwen3:8b-q4_K_M"), (3, "qwen3:4b"), (4, "qwen3:8b-q4_K_M"),
    (5, "qwen3:4b"), (6, "qwen3:8b-q4_K_M"), (7, "incomplete"),
    (8, "no_qualified_candidate"), (9, "qwen3:4b"), (10, "incomplete"),
])
def test_synthetic_frozen_decision_scenarios(scenario, expected):
    from decimal import Decimal
    bad = decision_run(169)
    keyword = decision_run(174, "0.86")
    small = same_rounds(decision_run(180, "0.88"))
    large = same_rounds(decision_run(186, "0.90", p95_ms=Decimal(1250), vram_peak=10*2**30))
    if scenario == 1:
        small, large = same_rounds(keyword), same_rounds(keyword)
    elif scenario == 2:
        small, large = same_rounds(decision_run(179, "0.88")), same_rounds(decision_run(180, "0.88"))
    elif scenario == 3:
        keyword, large = bad, same_rounds(decision_run(186, operational_failures=3))
    elif scenario == 4:
        keyword, small = bad, same_rounds(bad)
    elif scenario == 5:
        large[1]["p95_ms"] = Decimal(1260)
    elif scenario == 7:
        large[1] = None
    elif scenario == 8:
        keyword, small, large = bad, same_rounds(bad), same_rounds(bad)
    elif scenario == 9:
        large[0]["correct"], large[1]["correct"] = 185, 188
    elif scenario == 10:
        small[1] = large[1] = None
    views = decision_views(keyword, small, large)
    result = comparison._decision(views)
    assert result == comparison._decision(views)
    assert (result["selected_candidate"] or result["status"]) == expected
    assert "formal_recommendation" not in result


@pytest.mark.parametrize("field,value", [
    ("correct", 169), ("macro_f1", "0.849999"), ("order", 44), ("refund", 44),
    ("support", 39), ("product", 39), ("operational_failures", 3), ("p95_ms", "2000.000001"),
    ("vram_peak", 12*2**30+1), ("ram_minimum", 8*2**30-1), ("backend", "CPU"),
    ("offloaded_layers", [36, 37]), ("runtime_faults", ["oom"]), ("states", 189),
    ("round_difference", 7), ("cold_ms", "15000.000001"), ("cold_label", None),
    ("missing_probe", None), ("undefined_f1", None),
])
def test_qualification_inclusive_boundaries_and_first_failing_values(field, value):
    from decimal import Decimal
    from fractions import Fraction
    model = comparison._MODELS[0]
    one = decision_run(170, "0.85", intent_correct={"order": 45, "refund": 45, "product": 40, "support": 40},
                       operational_failures=2, p95_ms=Decimal(2000), vram_peak=12*2**30, ram_minimum=8*2**30)
    two = {**one, "correct": 176}
    view = decision_views(one, [one, two], [one, two])[model]
    view["repeatability"]["exact_state_count"] = 190
    view["cold"]["outcomes"][0]["latency_ms"] = Decimal(15000)
    assert comparison._qualify(model, view)["status"] == "qualified"
    if field in one["intent_correct"]:
        one["intent_correct"][field] = value
    elif field == "states":
        view["repeatability"]["exact_state_count"] = value
    elif field == "round_difference":
        two["correct"] = one["correct"] + value
    elif field == "cold_ms":
        view["cold"]["outcomes"][0]["latency_ms"] = Decimal(value)
    elif field == "cold_label":
        view["cold"]["outcomes"][0]["predicted_intent"] = value
    elif field == "missing_probe":
        view["cold"]["outcomes"].pop()
    elif field == "undefined_f1":
        one["macro_f1"] = None
    else:
        one[field] = Fraction(value) if field == "macro_f1" else Decimal(value) if field == "p95_ms" else value
    result = comparison._qualify(model, view)
    assert result["status"] == ("incomplete" if field == "missing_probe" else "failed")
    assert result["missing"] or any(not check["passed"] for check in result["checks"])


@pytest.mark.parametrize("field", ["correct", "f1", "order", "refund", "latency", "vram"])
def test_upgrade_requires_every_inclusive_limit_in_both_rounds(field):
    from decimal import Decimal
    from fractions import Fraction
    small = same_rounds(decision_run(180, "0.88"))
    large = same_rounds(decision_run(186, "0.90", p95_ms=Decimal("1250"), vram_peak=10*2**30))
    assert comparison._upgrade(large, small, premium=True)["passed"]
    row = large[1]
    if field == "correct":
        row["correct"] -= 1
    elif field == "f1":
        row["macro_f1"] -= Fraction(1, 1_000_000)
    elif field in ("order", "refund"):
        row["intent_correct"] = {**row["intent_correct"], field: small[1]["intent_correct"][field]-1}
    elif field == "latency":
        row["p95_ms"] += Decimal("0.000001")
    else:
        row["vram_peak"] += 1
    outcome = comparison._upgrade(large, small, premium=True)
    assert not outcome["passed"]
    assert [item["passed"] for item in outcome["rounds"]] == [True, False]


def test_paired_agreement_failure_categories_and_undefined_values(evidence):
    event = evidence.attempt()
    manifest = json.loads((evidence.root / event["manifest"]["path"]).read_bytes())
    rows = json.loads((evidence.root / manifest["artifacts"]["raw"]["path"]).read_bytes())["cases"]
    first = [dict(row, status="failure", predicted_intent=None, error_category="llm_timeout") for row in rows]
    second = [dict(row, error_category="llm_http_error") for row in first]
    both_failed = comparison._pair(first, second)
    assert both_failed["exact_state_count"] == 200 and both_failed["dual_valid_label_agreement"] is None
    assert both_failed["common_failure_share"] == 1 and not both_failed["matching_failure_categories"]
    assert len(both_failed["changed_failure_categories"]) == 200
    second[0] = rows[0]
    assert comparison._pair(first, second)["uniquely_correct"] == [[], [rows[0]["case_id"]]]
    assert comparison._pair(rows, rows)["common_failure_share"] is None
    assert comparison._latency([])["p95"] is None
    with pytest.raises(comparison.EvidenceError, match="order or metadata"):
        comparison._pair(rows, list(reversed(rows)))


def test_partial_verified_comparison_reuses_scorer_but_never_recommends(evidence):
    from decimal import Decimal
    from fractions import Fraction
    evidence.attempt()
    evidence.cold(6, 30)
    evidence.attempt("round-1-4b", "small1", base=50)
    evidence.attempt("round-1-8b", "large1", base=90)
    evidence.attempt("round-2-8b", "large2", base=130)
    evidence.attempt("round-2-4b", "small2", base=170)
    evidence.validate()
    report = comparison.compare_session(evidence.root, "index.json", authority=trust_fixture)
    assert report["status"] == "incomplete" and report["formal_recommendation"] is None
    assert report["candidates"]["keyword"]["rounds"][0]["macro_f1"] == Fraction(1)
    small = report["candidates"]["qwen3:4b"]
    assert small["repeatability"]["exact_state_count"] == 200
    assert small["round_summary"]["p95_ms"]["equal_weight_mean"] == Decimal("100")
    assert small["rounds"][0]["warmup_latency"]["all_attempts"]["sample_count"] == 3
    assert small["rounds"][0]["resources"]["total_slot"]["dedicated_vram"]["peak"] == 5*2**30
    assert [pair["round"] for pair in report["paired_by_round"]
            if pair["candidates"] == ["keyword", "qwen3:4b"]] == [1, 2]
    assert report["paired_by_round"][0]["second_minus_first"]["correct"] == 0
    assert report["paired_by_round"][0]["second_minus_first"]["vram_peak"] is None
    assert comparison.compare_session(evidence.root, "index.json")["formal_recommendation"] is None
    assert comparison.compare_session(evidence.root, "index.json", authority=lambda _: False)["formal_recommendation"] is None


def test_isolated_fixture_comparison_rejects_formal_recommendation(tmp_path, monkeypatch):
    bundle = Evidence(tmp_path, monkeypatch, "isolated_offline_verification")
    bundle.attempt()
    bundle.validate()
    outcome = comparison.compare_session(tmp_path, "index.json", authority=lambda _: pytest.fail("offline authority"))
    assert outcome["status"] == "isolated_offline" and outcome["formal_recommendation"] is None



def cli_args(bundle, out="comparison.json"):
    bundle.write("index.json", bundle.index)
    return ["--session-index", str(bundle.root / "index.json"), "--output", str(bundle.root / out)]


def fill_schedule(bundle):
    bundle.attempt()
    for rank in range(1, 7):
        bundle.cold(rank, rank*20)
    for rank, slot in enumerate(comparison.SLOTS, 1):
        bundle.attempt(slot, f"attempt-{rank}", 120+rank*50)


def test_cli_publishes_complete_synthetic_diagnostics_with_actual_scorer(tmp_path, monkeypatch):
    bundle = Evidence(tmp_path, monkeypatch, "isolated_offline_verification")
    fill_schedule(bundle)
    args = cli_args(bundle)
    assert comparison.main(args) == 1
    written = (tmp_path / "comparison.json").read_bytes()
    document = json.loads(written)
    assert document["comparison_schema_version"] == 1
    assert document["status"] == "isolated_offline" and document["comparison_scope"] == "diagnostic"
    assert document["formal_recommendation"] is None
    assert document["validation"]["selected_attempts"] == []
    assert document["provenance"]["session_index"]["sha256"] == hashlib.sha256(
        (tmp_path / "index.json").read_bytes(),
    ).hexdigest()
    assert document["candidates"]["keyword"]["rounds"][0]["accuracy"] == {"numerator": 1, "denominator": 1}
    small = document["candidates"]["qwen3:4b"]
    assert small["repeatability"]["exact_state_count"] == 200
    assert small["rounds"][0]["latency"]["all_attempts"]["p95"] == "100.0"
    assert small["cold"]["all_attempts"]["sample_count"] == 3
    assert len(document["paired_by_round"]) == 6
    assert document["qualification"]["qwen3:4b"]["status"] == "qualified"
    assert document["reason"] == "isolated_offline_diagnostics_only"
    assert document["diagnostic_decision"] == {
        "status": "selected", "reason": "keyword_qualified_no_llm_upgrade",
    }
    assert comparison.main(cli_args(bundle, "another.json")) == 1
    assert (tmp_path / "another.json").read_bytes() == written


@pytest.mark.parametrize("problem", ["unverified", "missing", "partial", "hash", "score", "provenance"])
def test_cli_distinguishes_incomplete_from_invalid_evidence(evidence, problem):
    event = evidence.attempt(partial=problem == "partial")
    if problem == "missing":
        (evidence.root / event["manifest"]["path"]).unlink()
    elif problem == "hash":
        (evidence.root / event["manifest"]["path"]).write_bytes(b"changed")
    elif problem == "score":
        evidence.edit_artifact(event, "score", lambda s: s["counts"].update(correct=0))
    elif problem == "provenance":
        evidence.edit(event["provenance"], lambda p: p["after"].update(git_dirty=True))
    exit_code = comparison.main(cli_args(evidence))
    output = evidence.root / "comparison.json"
    if problem in ("hash", "score", "provenance"):
        assert exit_code == 2 and not output.exists()
    else:
        assert exit_code == 1
        report = json.loads(output.read_bytes())
        assert report["status"] == "incomplete" and report["formal_recommendation"] is None
        detail = report["validation"]["items"][0]
        assert detail["status"] == ("noncompliant" if problem == "partial" else "incomplete")
        if problem == "unverified":
            assert "Independent" in detail["reason"]
            assert report["candidates"]["keyword"]["rounds"] == [None]


@pytest.mark.parametrize("arguments", [
    [], ["--session-index", "index.json"], ["--output", "out.json"],
    ["--session", "index.json", "--output", "out.json"],
    ["--session-index", "a.json", "--session-index", "b.json", "--output", "out.json"],
    ["--session-index", "a.json", "--output", "out.json", "--output", "again.json"],
    ["--session-index", "a.json", "--output", "out.json", "--trust-synthetic"],
])
def test_cli_rejects_missing_duplicate_abbreviated_or_unknown_arguments(arguments):
    with pytest.raises(SystemExit) as exc:
        comparison.main(arguments)
    assert exc.value.code == 2


def test_cli_missing_index_is_invalid_input(tmp_path, capsys):
    args = ["--session-index", str(tmp_path / "missing.json"), "--output", str(tmp_path / "result.json")]
    assert comparison.main(args) == 2
    assert "Invalid input" in capsys.readouterr().err
    assert not (tmp_path / "result.json").exists()


def test_cli_publication_collision_preserves_existing_result(evidence, capsys):
    evidence.attempt()
    output = evidence.root / "comparison.json"
    output.write_bytes(b"keep existing result")
    args = cli_args(evidence)
    snapshot = {p: p.read_bytes() for p in evidence.root.rglob("*") if p.is_file()}
    assert comparison.main(args) == 3
    assert "publication failure" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in evidence.root.rglob("*") if p.is_file()} == snapshot


def test_cli_io_failure_cleans_its_temporary_file(evidence, monkeypatch, capsys):
    from benchmarks import formal_attempt_store
    evidence.attempt()
    args = cli_args(evidence)
    before = set(evidence.root.iterdir())

    def fail(_descriptor):
        raise OSError("synthetic fsync failure")

    monkeypatch.setattr(formal_attempt_store.os, "fsync", fail)
    assert comparison.main(args) == 3
    assert "synthetic fsync failure" in capsys.readouterr().err
    assert set(evidence.root.iterdir()) == before


def test_module_entry_point_help_and_exit_codes(tmp_path):
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-B", "-m", "benchmarks.compare_intent_runs"]
    help_result = subprocess.run([*command, "--help"], cwd=root, capture_output=True, text=True, timeout=10)
    assert help_result.returncode == 0
    assert "--session-index" in help_result.stdout and "Exit codes:" in help_result.stdout
    if not CALIBRATION.is_file():
        return
    data = CALIBRATION.read_bytes()
    (tmp_path / "calibration.json").write_bytes(data)
    index = {
        "schema_version": 1, "origin": "formal_execution", "session_id": "cli-session",
        "protocol_sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": scorer.APPROVED_SHA256,
        "execution_commit": "a"*40, "authorization_id": "test-session-grant",
        "calibration": {"path": "calibration.json", "size_bytes": len(data),
                        "sha256": comparison.CALIBRATION_SHA256}, "events": [],
    }
    (tmp_path / "index.json").write_bytes(json_bytes(index))
    output = tmp_path / "comparison.json"
    result = subprocess.run([*command, "--session-index", str(tmp_path / "index.json"), "--output", str(output)],
                            cwd=root, capture_output=True, text=True, timeout=10)
    assert result.returncode == 1, result.stderr
    assert json.loads(output.read_bytes())["formal_recommendation"] is None



@pytest.mark.parametrize("first,last", [(10, 20), (11, 17)])
def test_rejects_monitoring_gap_before_formal_and_across_lifecycle(evidence, first, last):
    run = evidence.attempt("round-1-4b")
    evidence.edit_artifact(run, "monitoring", lambda document: document.update(
        samples=[sample for sample in document["samples"] if not first <= sample["slot"] < last],
    ))
    result = evidence.validate()
    assert result.items[0].status == "noncompliant"
    assert result.items[0].reason == "three_consecutive_missing_samples"
    assert not result.selected_attempts


def test_first_warmup_residency_requires_attributed_child_samples(evidence):
    run = evidence.attempt("round-1-4b")

    def hide_child(document):
        sample = document["samples"][15]
        sample["phase"].update(residency="transition", child=None)
        sample["child"] = None
        for name in comparison._CHILD_MEMORY:
            del sample["values"][name]

    evidence.edit_artifact(run, "monitoring", hide_child)
    result = evidence.validate()
    assert result.status == "invalid"
    assert "Resident phase" in result.items[0].reason


@pytest.mark.parametrize("dispatch_at,rejected", [(126.1, True), (126.2, False)])
def test_formal_pause_and_exact_recovery_boundary(evidence, dispatch_at, rejected):
    from copy import deepcopy
    ref, binding = evidence.monitor("formal/test-session/round-1-4b/a", "a", 60)
    document = json.loads((evidence.root / ref["path"]).read_bytes())
    binding["formal"] = document["window"] = [23, 63]
    template = document["samples"][-1]
    for slot in range(31, 63):
        sample = deepcopy(template)
        sample.update(slot=slot, acquired=100+slot+.1, received=100+slot+.2,
                      utc=utc(60+slot+.1), received_utc=utc(60+slot+.2))
        document["samples"].append(sample)
    document["samples"] = [s for s in document["samples"] if s["slot"] not in (24, 25)]
    summary = document["summary"]
    summary["coverage"] = {name: {"valid": 38, "expected": 40, "fraction": .95} for name in summary["coverage"]}
    summary["missing_slots"] = [24, 25]
    document["final_health"].update(last_heartbeat=162.2, last_valid_sample=162.1)
    for event in document["authorization_events"]:
        event["authorized_monotonic"] += 4
    document["authorization_events"][0]["authorized_monotonic"] = 123.5
    document["authorization_events"][1]["authorized_monotonic"] = dispatch_at
    provenance = {"monitoring": binding, "before": {"server": SERVER}, "after": {"server": SERVER}}
    manifest = {"monitoring_id": "monitor-a", "started_at_utc": utc(83), "ended_at_utc": utc(122)}
    if rejected:
        with pytest.raises(comparison.NoncompliantEvidence, match="authorization_during_monitoring_pause"):
            comparison._monitoring(evidence, json_bytes(document), provenance, manifest, comparison._time(utc(73)))
    else:
        comparison._monitoring(evidence, json_bytes(document), provenance, manifest, comparison._time(utc(73)))






def test_formal_seal_requires_independent_ledger_and_rechecks_all_references(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from benchmarks.formal_attempt_store import ClaimError
    from benchmarks.formal_authority import AuthorityLedger
    from benchmarks.formal_launcher import seal_formal_evidence

    bundle = Evidence(tmp_path / "raw", monkeypatch, "formal_execution")
    bundle.attempt()
    for rank in range(1, 7):
        bundle.cold(rank, rank * 20, fail=rank == 1)
    for rank, slot in enumerate(comparison.SLOTS, 1):
        bundle.attempt(slot, f"attempt-{rank}", 120 + rank * 50)

    requests = []
    assert bundle.validate(lambda item: requests.append(item) or True).status == "compliant"
    protected = tmp_path / "protected"
    protected.mkdir()
    ledger = AuthorityLedger(protected)
    digest = hashlib.sha256((bundle.root / "index.json").read_bytes()).hexdigest()
    with pytest.raises(ClaimError, match="session review is missing"):
        seal_formal_evidence(ledger, bundle.root, "index.json", expected_index_sha256=digest)

    observed = b'{"origin":"authority_independent_observation","source":"simulated"}'
    (protected / "observation.json").write_bytes(observed)
    issued = set()
    for item in requests:
        if item.authorization_id not in issued:
            kind = ("execution_authorization" if item.kind == "session_authorization"
                    else "attempt_execution_authorization")
            grant = replace(item, kind=kind)
            ledger.issue(grant, datetime.now(UTC) + timedelta(minutes=5))
            assert ledger.consume(grant)
            issued.add(item.authorization_id)
        ledger.record_review(item, "observation.json", hashlib.sha256(observed).hexdigest())

    result = seal_formal_evidence(ledger, bundle.root, "index.json", expected_index_sha256=digest)
    assert result["validation"].status == "compliant"
    seal = json.loads((protected / f"formal-index-{digest}.json").read_bytes())
    assert (protected / seal["snapshot"] / "index.json").is_file()

    path = bundle.root / bundle.index["calibration"]["path"]
    path.write_bytes(b"!" + path.read_bytes()[1:])
    with pytest.raises(comparison.EvidenceError, match="SHA-256"):
        seal_formal_evidence(ledger, bundle.root, "index.json", expected_index_sha256=digest)


def test_formal_index_mapping_binding_requires_independent_mapping_verification(evidence):
    evidence.attempt()
    for rank in range(1, 7):
        evidence.cold(rank, rank * 20)
    evidence.mapping["instance"] = "luid_example_phys_0"
    evidence.attempt("round-1-4b", "mapped-attempt", base=170)
    binding = {"supplement_sha256": "d" * 64, "proposal_sha256": "e" * 64}
    evidence.index["mapping_binding"] = binding
    assert evidence.validate().status == "incomplete"
    received = []

    def verify_mapping(actual, calibration):
        assert actual == binding
        return {**binding, "calibration_sha256": calibration.sha256,
                "scope": "counter_mapping_only", "execution_authorized": False,
                "current_luid": "example", "paths": evidence.mapping["paths"]}

    def verify_authority(request):
        received.append(request)
        return True

    result = comparison.validate_session(evidence.root, "index.json", authority=verify_authority,
                                         mapping_verifier=verify_mapping)
    assert result.selected_attempts
    assert received and all(r.mapping_proposal_sha256 == binding["proposal_sha256"]
                            and r.mapping_supplement_sha256 == binding["supplement_sha256"] for r in received)
    reviews = [request for request in received if request.kind == "monitoring_continuity"]
    assert reviews and all(len(request.artifacts) == 1 and request.artifacts[0][0].endswith("/monitoring.json")
                           for request in reviews)
    declined = comparison.validate_session(
        evidence.root, "index.json", authority=lambda request: request.kind != "monitoring_continuity",
        mapping_verifier=verify_mapping,
    )
    assert len(declined.selected_attempts) < len(result.selected_attempts)
