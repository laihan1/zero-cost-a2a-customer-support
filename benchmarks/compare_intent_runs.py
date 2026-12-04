"""Read and compare versioned benchmark evidence without executing inference."""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from statistics import median

from benchmarks import score_intents as scorer
from benchmarks.formal_attempt_store import json_bytes, publish
from benchmarks.formal_calibration import CALIBRATION_SHA256, THRESHOLDS as CALIBRATION_THRESHOLDS, CalibrationError, parse_calibration
from benchmarks.formal_intent_run import CONTEXT_FIELDS, DRAIN_REQUIRED, FIXED_SETTINGS, MODELS, PROTOCOL_SHA256, SLOTS
from benchmarks.formal_monitor import ProcessIdentity
from benchmarks.validate_dataset import CASE_COUNT


THRESHOLDS = dict(CALIBRATION_THRESHOLDS)
KEYWORD = "keyword"
COLD_MODELS = ("qwen3:4b", "qwen3:8b-q4_K_M", "qwen3:8b-q4_K_M",
               "qwen3:4b", "qwen3:4b", "qwen3:8b-q4_K_M")
COLD_IDS = tuple(f"cold-{i}" for i in range(1, 7))
SCHEDULE = (KEYWORD, *COLD_IDS, *SLOTS)
COLD_PROBE = ("Could you tell me when the parcel I already bought will reach my building?", "order")
WARM_PROBES = (
    ("Please refund the payment for the lamp I sent back this morning.", "refund"),
    ("Is the copper-colored travel mug available in a larger size?", "product"),
    ("Can I reach your support team on a public holiday?", "support"),
)
MAX_DOCUMENT = 32 * 1024 * 1024
_PROTOCOL = Path(__file__).with_name("FORMAL_COMPARISON_PROTOCOL.md")
_GIB = 2**30
_MANDATORY = ("dedicated_vram", "available_ram", "cpu_percent")
_CHILD_MEMORY = ("working_set", "private_bytes")
_OPTIONAL = ("shared_gpu", "shared_capacity", "gpu_engine", "gpu_temperature", "model_load_ms")
_INDEX_FIELDS = ("schema_version", "origin", "session_id", "protocol_sha256", "dataset_sha256",
                 "execution_commit", "authorization_id", "calibration", "events")
_MANIFEST_FIELDS = (
    "manifest_schema_version", "status", "context", "authorization", "created_at_utc", "model_evidence",
    "monitoring_id", "intended_raw_path", "started_at_utc", "ended_at_utc", "reconciled_at_utc",
    "attempted_case_count", "observed_outcome_count", "dispatch_count", "finish_acknowledged", "stop_case",
    "stop_reason", "additional_stop_reasons", "runner_exit_status", "runner_evidence", "artifacts",
    "structural_eligibility", "protocol_compliance", "missing_evidence", "deviations",
)
_RECEIPT_FIELDS = (
    "attempt_id", "ended_at_utc", "raw_name", "raw_sha256", "attempted_case_count",
    "execution_error", "restoration_error", "publication_error", "stop_reason", "additional_stop_reasons",
)


class EvidenceError(ValueError):
    """Malformed or contradictory evidence."""


class MissingEvidence(EvidenceError):
    """A required evidence item has not been supplied."""


class NoncompliantEvidence(EvidenceError):
    """Evidence shows a frozen protocol requirement was missed."""


@dataclass(frozen=True)
class TrustRequest:
    """Independent verification input. Document bytes are never used as authority."""

    kind: str
    session_id: str
    execution_commit: str
    authorization_id: str
    item_id: str
    index_sha256: str
    artifacts: tuple[tuple[str, str], ...]
    slot_id: str | None = None
    mapping_supplement_sha256: str | None = None
    mapping_proposal_sha256: str | None = None


@dataclass(frozen=True)
class ItemValidation:
    item_id: str
    slot_id: str
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class SessionValidation:
    status: str
    items: tuple[ItemValidation, ...] = ()
    selected_attempts: tuple[tuple[str, str], ...] = ()
    issues: tuple[str, ...] = ()


def _require(condition, message):
    if not condition:
        raise EvidenceError(message)


def _index_document(data):
    value = _strict_json(data, "session index")
    fields = (*_INDEX_FIELDS, "mapping_binding") if isinstance(value, dict) and "mapping_binding" in value else _INDEX_FIELDS
    index = _fields(value, fields, "session index")
    if "mapping_binding" in index:
        binding = _fields(index["mapping_binding"], ("supplement_sha256", "proposal_sha256"), "mapping binding")
        _require(all(_hex(digest, 64) for digest in binding.values()), "Invalid mapping binding fingerprint.")
    return index


def _fields(value, names, label):
    _require(type(value) is dict and value.keys() == set(names), f"Invalid {label} fields.")
    return value


def _version(value, label):
    _require(type(value) is int and value == 1, f"Unsupported {label} version.")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value) is not None


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(f"[a-f0-9]{{{length}}}", value) is not None


def _time(value):
    _require(isinstance(value, str) and "T" in value, "Invalid evidence UTC timestamp.")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise EvidenceError("Invalid evidence UTC timestamp.") from exc
    _require(stamp.utcoffset() == timedelta(0), "Evidence timestamps must use UTC.")
    return stamp


def _numeric(value):
    return type(value) in (int, Decimal) and 0 <= value <= 2**63 - 1


def _strict_json(data, label):
    try:
        return scorer.decode_result(data)
    except scorer.ScoringInputError as exc:
        raise EvidenceError(f"Invalid {label}: {exc}") from exc


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _same_json(left, right):
    """Compare JSON types as well as values, allowing equivalent numeric spellings."""
    if type(left) is dict:
        return type(right) is dict and left.keys() == right.keys() and all(
            _same_json(value, right[key]) for key, value in left.items()
        )
    if type(left) is list:
        return type(right) is list and len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right)
        )
    if type(left) in (int, float, Decimal) and type(right) in (int, float, Decimal):
        return Decimal(str(left)) == Decimal(str(right))
    return type(left) is type(right) and left == right


class _Reader:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        _require(self.root.is_dir(), "Evidence root must be a directory.")

    def read(self, path, size=None, digest=None):
        segments = path.split("/") if type(path) is str else ()
        _require(bool(segments) and all(
            re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", part)
            and not part.endswith(".")
            and not re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", part.split(".")[0])
            for part in segments
        ), "Unsafe evidence path.")
        candidate = self.root
        try:
            for part in segments:
                candidate /= part
                attrs = getattr(candidate.lstat(), "st_file_attributes", 0)
                _require(not candidate.is_symlink() and not (attrs & 0x400), "Evidence path redirects.")
            _require(candidate.is_file() and candidate.resolve(strict=True).is_relative_to(self.root),
                     "Evidence path must resolve to a regular file within the root.")
            _require(candidate.stat().st_size <= MAX_DOCUMENT, "Evidence is too large.")
            with candidate.open("rb") as stream:
                data = stream.read(MAX_DOCUMENT + 1)
        except FileNotFoundError as exc:
            raise MissingEvidence(f"Missing evidence file: {path}") from exc
        except OSError as exc:
            raise EvidenceError(f"Cannot read evidence file: {path}") from exc
        _require(len(data) <= MAX_DOCUMENT and (size is None or len(data) == size), "Evidence size mismatch.")
        _require(digest is None or _sha(data) == digest, "Evidence SHA-256 mismatch.")
        return data

    def artifact(self, ref, label):
        if ref is None:
            raise MissingEvidence(f"Missing {label} reference.")
        _fields(ref, ("path", "size_bytes", "sha256"), f"{label} reference")
        size = ref["size_bytes"]
        _require(type(size) is int and 0 < size <= MAX_DOCUMENT and _hex(ref["sha256"], 64),
                 f"Invalid {label} size or digest.")
        return self.read(ref["path"], size, ref["sha256"])


class _Session:
    def __init__(self, reader, index, index_sha256, authority, diagnostics=False, mapping_verifier=None):
        self.reader = reader
        self.index = index
        self.index_sha256 = index_sha256
        self.authority = authority
        self.mapping_verifier = mapping_verifier
        self.offline = index["origin"] == "isolated_offline_verification"
        self.diagnostics = diagnostics
        self.cases = scorer.load_approved_cases()
        self.messages = {case["message"] for case in self.cases}
        self.mapping = None
        self.calibrated_host = None
        self.calibration_snapshot = None
        self.issues = []
        self.items = []
        self.selected = {}
        self.artifact_owners = {}

    def trust(self, kind, item_id, authorization_id, references, *, slot_id=None):
        if self.offline:
            return
        binding = self.index.get("mapping_binding", {})
        request = TrustRequest(
            kind, self.index["session_id"], self.index["execution_commit"], authorization_id, item_id,
            self.index_sha256, tuple(sorted((ref["path"], ref["sha256"]) for ref in references)), slot_id,
            binding.get("supplement_sha256"), binding.get("proposal_sha256"),
        )
        if self.authority is None:
            raise MissingEvidence(f"Independent {kind} verification is unavailable.")
        try:
            verified = self.authority(request)
        except (OSError, ValueError) as exc:
            raise MissingEvidence(f"Independent {kind} verification failed.") from exc
        if verified is None:
            raise MissingEvidence(f"Independent {kind} verification is unavailable.")
        _require(verified is True, f"Independent {kind} verification rejected the evidence.")

    def artifact(self, ref, label, owner):
        data = self.reader.artifact(ref, label)
        path = ref["path"].casefold()
        _require(path not in self.artifact_owners, f"Artifact reused across evidence roles: {label}.")
        self.artifact_owners[path] = owner
        return data

    def calibration(self):
        ref = self.index["calibration"]
        data = self.reader.artifact(ref, "calibration")
        _require(ref["sha256"] == CALIBRATION_SHA256, "Calibration fingerprint is not approved.")
        calibration = parse_calibration(data, expected_sha256=CALIBRATION_SHA256)
        self.calibration_snapshot = calibration
        self.mapping = {"instance": calibration.adapter_instance, "paths": dict(calibration.counter_paths),
                        "dxgi": [{"luid": calibration.adapter_luid}]}
        self.calibrated_host = calibration.host
        if "mapping_binding" in self.index:
            if self.offline or self.mapping_verifier is None:
                raise MissingEvidence("Independent supplemental mapping verification is unavailable.")
            try:
                approved = self.mapping_verifier(self.index["mapping_binding"], calibration)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise NoncompliantEvidence("Independent supplemental mapping verification failed.") from exc
            _require(isinstance(approved, dict) and approved.get("scope") == "counter_mapping_only"
                     and approved.get("execution_authorized") is False
                     and approved.get("calibration_sha256") == calibration.sha256
                     and all(approved.get(key) == digest for key, digest in self.index["mapping_binding"].items()),
                     "Supplemental mapping review does not match the session.")
            luid = approved["current_luid"]
            self.mapping = {"instance": f"luid_{luid}_phys_0", "paths": approved["paths"], "dxgi": [{"luid": luid}]}

    def schedule(self):
        events = self.index["events"]
        _require(type(events) is list and len(events) <= len(COLD_IDS) + len(SLOTS)*2 + 2,
                 "Invalid event collection.")
        previous = -1
        seen_attempts = {}
        grants = {self.index["authorization_id"].casefold()}
        for event in events:
            _require(type(event) is dict and type(event.get("kind")) is str, "Invalid scheduled event.")
            if event["kind"] == "cold":
                _fields(event, ("kind", "slot_id", "evidence"), "cold index event")
                _require(event["slot_id"] in COLD_IDS, "Unknown cold probe slot.")
                order = SCHEDULE.index(event["slot_id"])
                _require(order > previous, "Cold probe is duplicated or out of order.")
                previous = order
                continue
            _require(event["kind"] == "attempt", "Unknown scheduled event kind.")
            _fields(event, ("kind", "slot_id", "attempt_id", "authorization_id", "replacement",
                            "pending", "manifest", "provenance", "warmups"), "attempt index event")
            slot, attempt, authorization = (event[key] for key in ("slot_id", "attempt_id", "authorization_id"))
            _require(slot in (KEYWORD, *SLOTS) and _id(attempt) and _id(authorization), "Invalid attempt identity.")
            key = attempt.casefold()
            _require(key not in seen_attempts and authorization.casefold() not in grants,
                     "Duplicate attempt or authorization identity.")
            grants.add(authorization.casefold())
            order = SCHEDULE.index(slot)
            replacement = event["replacement"]
            if replacement is None:
                _require(order > previous, "Original attempt is duplicated or out of order.")
            else:
                _fields(replacement, ("replaces", "cause", "correction"), "replacement")
                original = seen_attempts.get(replacement["replaces"].casefold()) if _id(replacement["replaces"]) else None
                _require(order == previous and original is not None and original["slot_id"] == slot
                         and original["replacement"] is None and original["attempt_id"] == replacement["replaces"]
                         and not any(item["slot_id"] == slot and item["replacement"] is not None
                                     for item in seen_attempts.values())
                         and replacement["cause"] in ("interrupted", "operational_failure", "protocol_violation", "publication_failure")
                         and _text(replacement["correction"]), "Replacement conflicts with slot or approval rules.")
            previous = order
            seen_attempts[key] = event
            _require(type(event["warmups"]) is list and len(event["warmups"]) <= (0 if slot == KEYWORD else 3),
                     "Invalid number of warm-up references.")
        return events

    def context(self, context, event):
        _fields(context, CONTEXT_FIELDS, "attempt context")
        for key in ("session_id", "protocol_sha256", "dataset_sha256", "execution_commit"):
            _require(context[key] == self.index[key], f"Context {key} mismatch.")
        _require(context["protocol_version"] == "1.0" and context["calibration_sha256"] == CALIBRATION_SHA256
                 and context["slot_id"] == event["slot_id"] and context["attempt_id"] == event["attempt_id"]
                 and _id(context["monitoring_id"]) and _id(context["channel_id"]), "Context identity mismatch.")
        _time(context["expires_at_utc"])
        model = SLOTS.get(event["slot_id"])
        expected = None if model is None else {**FIXED_SETTINGS, "model": model}
        _require(_same_json(context["candidate"], _model(model))
                 and _same_json(context["effective_config"], expected), "Model identity or effective configuration mismatch.")
        if model is not None:
            _require(all(type(context["effective_config"][k]) is int for k in ("num_ctx", "num_predict")),
                     "Invalid model token-limit type.")
            _require(type(context["candidate"]["size_bytes"]) is int, "Invalid candidate size type.")
        return model

    def manifest(self, event):
        owner = event["attempt_id"]
        data = self.artifact(event["manifest"], "manifest", owner)
        manifest = _fields(_strict_json(data, "manifest"), _MANIFEST_FIELDS, "manifest")
        _version(manifest["manifest_schema_version"], "manifest")
        model = self.context(manifest["context"], event)
        expected_dir = f"formal/{self.index['session_id']}/{event['slot_id']}/{owner}"
        _require(event["manifest"]["path"] == expected_dir + "/final.json", "Final manifest path does not bind the attempt.")
        context = manifest["context"]
        _require(manifest["monitoring_id"] == context["monitoring_id"], "Manifest monitoring identity mismatch.")
        grant = _fields(manifest["authorization"], ("authorization_id", "scope", "context_sha256",
                                                    "replaces", "cause", "correction"), "authorization")
        replacement = event["replacement"] or {"replaces": None, "cause": None, "correction": None}
        compliance = _fields(manifest["protocol_compliance"], ("status", "reasons"), "protocol compliance")
        _require(compliance["status"] in ("compliant", "ineligible")
                 and type(compliance["reasons"]) is list and all(_text(r) for r in compliance["reasons"]),
                 "Invalid protocol compliance declaration.")
        if "isolated_offline_verification" in compliance["reasons"] and not self.offline:
            raise NoncompliantEvidence("isolated_offline_verification")
        scope = "isolated_offline" if self.offline else "formal_execution"
        _require(grant["authorization_id"] == event["authorization_id"] and grant["scope"] == scope
                 and grant["context_sha256"] == _sha(json_bytes(json.loads(data)["context"]))
                 and all(grant[k] == v for k, v in replacement.items()), "Manifest authorization mismatch.")
        _require(manifest["status"] in ("complete", "partial", "failed", "interrupted"),
                 "Manifest is not final.")
        if self.offline and not self.diagnostics:
            raise NoncompliantEvidence("isolated_offline_verification")
        for key in ("missing_evidence", "deviations", "additional_stop_reasons"):
            _require(type(manifest[key]) is list and all(_text(r) for r in manifest[key]),
                     f"Invalid manifest {key}.")
        counts = ("attempted_case_count", "observed_outcome_count", "dispatch_count")
        _require(all(manifest[k] is None or type(manifest[k]) is int and 0 <= manifest[k] <= CASE_COUNT for k in counts)
                 and type(manifest["finish_acknowledged"]) is bool
                 and (manifest["runner_exit_status"] is None or type(manifest["runner_exit_status"]) is int),
                 "Invalid manifest finalization counters.")
        created, reconciled = (_time(manifest[k]) for k in ("created_at_utc", "reconciled_at_utc"))
        _require(created <= reconciled, "Manifest timestamps are reversed.")
        pending_ref = event["pending"]
        if pending_ref is not None:
            pending = _strict_json(self.artifact(pending_ref, "pending manifest", owner), "pending manifest")
            fields = ("manifest_schema_version", "context", "authorization", "created_at_utc",
                      "model_evidence", "monitoring_id", "intended_raw_path")
            _require(pending_ref["path"] == expected_dir + "/pending.json"
                     and _same_json(pending, {**{k: manifest[k] for k in fields}, "status": "pending"}),
                     "Pending and final manifests contradict each other.")
        artifacts = _fields(manifest["artifacts"], ("raw", "score", "monitoring", "runner_evidence"), "artifact map")
        intended = manifest["intended_raw_path"]
        basename = f"intent-{'keyword' if model is None else 'llm'}-{owner}.json"
        _require(intended == expected_dir + "/" + basename, "Intended raw path does not bind the attempt.")
        # Validate every supplied artifact, including evidence of failed attempts.
        documents = {}
        for label, ref in artifacts.items():
            if ref is not None:
                documents[label] = self.artifact(ref, label, owner)
                _require(ref["path"].rsplit("/", 1)[0] == expected_dir, "Artifact is outside the attempt directory.")
        raw = score = None
        if "raw" in documents:
            _require(artifacts["raw"]["path"] == intended, "Raw artifact is not the intended path.")
            try:
                raw = scorer.decode_result(documents["raw"])
                score = scorer.score_result(documents["raw"], basename, self.cases)
            except scorer.ScoringInputError as exc:
                raise EvidenceError(f"Raw evidence failed scorer validation: {exc}") from exc
            run = raw["run"]
            _require(run["model"] == model and run["git_commit"] == context["execution_commit"]
                     and _same_json(run["llm_config"], context["effective_config"])
                     and manifest["attempted_case_count"] == len(raw["cases"])
                     and _same_json(manifest["structural_eligibility"], score["evaluation_eligibility"])
                     and manifest["started_at_utc"] == run["started_at_utc"]
                     and created <= _time(run["started_at_utc"]) <= reconciled,
                     "Manifest and raw result contradict each other.")
        if "score" in documents:
            expected_score = _strict_json(json_bytes(score), "recomputed score") if score is not None else None
            _require(expected_score is not None and _same_json(_strict_json(documents["score"], "score"), expected_score),
                     "Score differs from the scorer's recomputation.")
        if "runner_evidence" in documents:
            receipt = _fields(_strict_json(documents["runner_evidence"], "runner receipt"),
                              _RECEIPT_FIELDS, "runner receipt")
            _require(receipt["attempt_id"] == owner and receipt["raw_name"] == basename
                     and _same_json(receipt, manifest["runner_evidence"])
                     and receipt["ended_at_utc"] == manifest["ended_at_utc"]
                     and created <= _time(receipt["ended_at_utc"]) <= reconciled
                     and type(receipt["attempted_case_count"]) is int
                     and 0 <= receipt["attempted_case_count"] <= CASE_COUNT, "Runner receipt contradicts manifest.")
            if receipt["publication_error"] is None:
                _require("raw" in documents and receipt["raw_sha256"] == artifacts["raw"]["sha256"]
                         and receipt["attempted_case_count"] == len(raw["cases"])
                         and _time(raw["run"]["started_at_utc"]) <= _time(receipt["ended_at_utc"]),
                         "Runner receipt does not attest the bound raw bytes and counts.")
            else:
                _require(receipt["raw_sha256"] is None, "Failed publication claims a raw digest.")
        if manifest["status"] != "complete":
            stops = [manifest["stop_reason"], *manifest["additional_stop_reasons"]]
            if model and (
                "server_drain_unconfirmed" in stops or any(row["error_category"] in DRAIN_REQUIRED
                                                         for row in (raw["cases"] if raw else ()))
            ):
                raise NoncompliantEvidence("server_drain_unconfirmed")
            if (model and "runner_evidence" in documents and manifest["runner_exit_status"] is not None
                    and manifest["dispatch_count"] is not None
                    and manifest["dispatch_count"] == manifest["observed_outcome_count"]):
                self.trust("attempt_completion", owner, event["authorization_id"],
                           [event["manifest"], artifacts["runner_evidence"]], slot_id=event["slot_id"])
                self.partial_end = _time(receipt["ended_at_utc"])
            raise NoncompliantEvidence(f"{manifest['status']}_attempt")
        required = {"raw", "score", "runner_evidence"} | ({"monitoring"} if model else set())
        if pending_ref is None or not required <= documents.keys() or manifest["missing_evidence"]:
            raise MissingEvidence("Complete attempt is missing required artifacts or evidence.")
        _require(raw["run"]["status"] == "complete" and score["evaluation_eligibility"]["status"] == "full_dataset_eligible"
                 and raw["run"]["git_dirty"] is False
                 and all(manifest[k] == CASE_COUNT for k in counts)
                 and manifest["finish_acknowledged"] is True and manifest["runner_exit_status"] == 0
                 and all(receipt[k] is None for k in ("execution_error", "restoration_error", "publication_error", "stop_reason"))
                 and not receipt["additional_stop_reasons"], "Complete manifest contradicts run or exit evidence.")
        expected_compliance = (("ineligible", ["isolated_offline_verification"]) if self.offline
                               else ("compliant", []))
        if (compliance["status"], compliance["reasons"]) != expected_compliance or manifest["stop_reason"] or (
            manifest["deviations"] or manifest["additional_stop_reasons"] or manifest["stop_case"] is not None
        ):
            raise NoncompliantEvidence("attempt_is_protocol_ineligible")
        return manifest, raw, documents, model, score


def _model(tag):
    if tag is None:
        return None
    size, digest = MODELS[tag]
    return {"tag": tag, "size_bytes": size, "digest": digest, "format": "GGUF", "quantization": "Q4_K_M"}


def _process(value, label):
    obj = _fields(value, ("pid", "started_utc", "parent_pid"), label)
    _require(type(obj["pid"]) is int and obj["pid"] > 0 and type(obj["parent_pid"]) is int and obj["parent_pid"] >= 0,
             f"Invalid {label} PID.")
    _time(obj["started_utc"])
    return obj


def _is_child(child, server):
    return child["parent_pid"] == server["pid"] and child["pid"] != server["pid"] and (
        _time(child["started_utc"]) >= _time(server["started_utc"])
    )


def _window(value, label):
    _require(type(value) is list and len(value) == 2 and all(type(v) is int for v in value)
             and 0 <= value[0] < value[1] <= 100_000, f"Invalid {label} window.")
    return range(*value)


def _boot_state(state, index, model, time_label):
    _fields(state, ("checked_at_utc", "git_commit", "git_dirty", "candidate", "effective_config",
                    "dataset_sha256", "protocol_sha256", "ollama_version", "server"), f"{time_label} snapshot")
    _require(state["git_commit"] == index["execution_commit"] and state["git_dirty"] is False
             and state["dataset_sha256"] == index["dataset_sha256"] and state["protocol_sha256"] == PROTOCOL_SHA256
             and _same_json(state["candidate"], _model(model))
             and _same_json(state["effective_config"], None if model is None else {**FIXED_SETTINGS, "model": model}),
             f"{time_label} environment snapshot mismatch.")
    if model is not None:
        _require(isinstance(state["ollama_version"], str) and
                 re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", state["ollama_version"]),
                 f"Invalid {time_label} Ollama version.")
        _process(state["server"], "Ollama server")
    else:
        _require(state["ollama_version"] is None and state["server"] is None, "Keyword snapshot carries inference evidence.")
    return _time(state["checked_at_utc"])



def _drain(event, server, child):
    _fields(event, ("request_id", "elapsed_seconds", "server", "child", "event"), "request drain")
    _require(child is not None and event["server"] == server and event["child"] == child
             and _id(event["request_id"]) and _numeric(event["elapsed_seconds"]) and event["elapsed_seconds"] <= 30
             and event["event"] in ("generation_ended", "generation_cancelled"),
             "Invalid request-specific drain evidence.")
    return event["request_id"]


def _probe(session, ref, *, probe_id, attempt_id, model, kind, rank, server=None, child=None):
    record = _fields(_strict_json(session.artifact(ref, kind, probe_id), kind), (
        "schema_version", "session_id", "probe_id", "attempt_id", "kind", "candidate",
        "message", "expected_intent", "predicted_intent", "error_category", "latency_ms",
        "started_at_utc", "ended_at_utc", "resident_before", "resident_after",
        "server", "child", "prior_request_ended", "completion", "stabilization", "drain", "producer_log",
    ), kind)
    _version(record["schema_version"], kind)
    if kind == "cold":
        _require(ref["path"].startswith(f"formal/{session.index['session_id']}/probes/"),
                 "Cold probe is outside its session directory.")
    message, expected = COLD_PROBE if kind == "cold" else WARM_PROBES[rank - 1]
    _require(record["session_id"] == session.index["session_id"] and record["probe_id"] == probe_id
             and record["attempt_id"] == attempt_id and record["kind"] == kind
             and _same_json(record["candidate"], _model(model)) and record["message"] == message
             and record["expected_intent"] == expected and message not in session.messages,
             f"{kind} identity or input mismatch.")
    start, end = (_time(record[k]) for k in ("started_at_utc", "ended_at_utc"))
    _require(start <= end and _numeric(record["latency_ms"]), f"Invalid {kind} timing.")
    process = _process(record["server"], "probe server")
    inference = _process(record["child"], "probe child") if record["child"] is not None else None
    _require(inference is None or _is_child(inference, process), "Probe child parentage mismatch.")
    if server is not None:
        _require(process == server and (inference is None or inference == child), "Probe process identity drift.")
    before, after = record["resident_before"], record["resident_after"]
    _require(type(before) is list and type(after) is list
             and before in ([], [MODELS[model][1]]) and after in ([], [MODELS[model][1]])
             and (not after or inference is not None) and type(record["prior_request_ended"]) is bool,
             "Invalid probe residency or prior-request state.")
    category = record["error_category"]
    _require((category is None and record["predicted_intent"] in scorer.INTENTS)
             or (category in scorer.OPERATIONAL_ERRORS and record["predicted_intent"] is None),
             "Invalid probe outcome.")
    _require(record["completion"] in ("confirmed", "unconfirmed")
             and (category is not None or record["completion"] == "confirmed"), "Invalid probe completion.")
    drain = record["drain"]
    if category in DRAIN_REQUIRED and record["completion"] == "confirmed":
        if drain is None:
            raise MissingEvidence("Missing request-specific probe drain evidence.")
        _drain(drain, process, inference)
    else:
        _require(drain is None, "Unconfirmed or non-timeout probe carries a drain record.")
    log = record["producer_log"]
    session.artifact(log, "probe producer log", probe_id)
    _require(log["path"].rsplit("/", 1)[0] == ref["path"].rsplit("/", 1)[0],
             "Probe log is outside its evidence directory.")
    if not record["prior_request_ended"] or before != ([] if kind == "cold" or rank == 1 else [MODELS[model][1]]):
        raise NoncompliantEvidence(f"{kind}_residency_or_prior_request")
    if kind == "cold" or rank == 1:
        _stabilization(record["stabilization"])
    else:
        _require(record["stabilization"] is None, "Unexpected stabilization evidence on resident warm-up.")
    if kind == "warmup" and (category is not None or not after or record["completion"] != "confirmed"):
        raise NoncompliantEvidence("operational_warmup_failure")
    return start, end, record["completion"], log, record


def _stabilization(evidence):
    if evidence is None:
        raise MissingEvidence("Missing stabilization evidence.")
    _fields(evidence, ("wait_seconds", "idle_cpu_median", "vram_fluctuation_bytes", "temperature_delta_c"),
            "stabilization")
    wait, cpu, vram, temperature = (evidence[k] for k in
                                    ("wait_seconds", "idle_cpu_median", "vram_fluctuation_bytes", "temperature_delta_c"))
    _require(_numeric(wait) and _numeric(cpu) and cpu <= 100 and type(vram) is int and vram >= 0
             and (temperature is None or type(temperature) in (int, Decimal) and -273 <= temperature <= 500),
             "Invalid stabilization measurements.")
    if wait < (60 if temperature is None else 30) or (temperature is not None and temperature > 5) or (
        cpu > THRESHOLDS["cpu_median_max_percent"] or vram > THRESHOLDS["dedicated_vram_fluctuation_max_mib"] * 2**20
    ):
        raise NoncompliantEvidence("unstable_nonresident_start")


def _monitor_boundaries(slots, window, anchor, fully_valid):
    missing = 0
    paused_at = None
    pauses = []
    last_valid = anchor + window.start
    for slot in window:
        sample = slots.get(slot)
        observed = sample["received"] if sample is not None else anchor + slot + 1
        if observed - last_valid > 5:
            raise NoncompliantEvidence("monitoring_gap_exceeded")
        if fully_valid(slot):
            last_valid = sample["acquired"]
            missing = 0
            if paused_at is not None:
                pauses.append((paused_at, observed))
                paused_at = None
        else:
            missing += 1
            if missing == 2:
                paused_at = observed
            if missing == 3:
                raise NoncompliantEvidence("three_consecutive_missing_samples")
    if anchor + window.stop - last_valid > 5:
        raise NoncompliantEvidence("monitoring_gap_exceeded")
    if paused_at is not None:
        raise NoncompliantEvidence("monitoring_paused_at_formal_end")
    return pauses


def _authorization_timeline(events, start, end, pauses):
    if events is None:
        raise MissingEvidence("Missing monitoring authorization timeline.")
    _require(type(events) is list, "Invalid authorization timeline.")
    if len(events) < 2 * CASE_COUNT:
        raise MissingEvidence("Incomplete monitoring authorization timeline.")
    _require(len(events) == 2 * CASE_COUNT, "Unexpected authorization events.")
    previous = start
    permits = set()
    for index, event in enumerate(events):
        _fields(event, ("kind", "sequence", "case_id", "permit_id", "authorized_monotonic"),
                "monitoring authorization")
        timestamp = event["authorized_monotonic"]
        sequence = index // 2 + 1
        _require(type(event["sequence"]) is int and event["sequence"] == sequence
                 and event["case_id"] == f"intent-{sequence:03d}" and _id(event["permit_id"])
                 and _numeric(timestamp) and previous <= timestamp < end, "Invalid authorization identity or timing.")
        if index % 2 == 0:
            _require(event["kind"] == "permit_issued" and event["permit_id"] not in permits,
                     "Missing or reused permit authorization.")
            permits.add(event["permit_id"])
        else:
            _require(event["kind"] == "dispatch" and event["permit_id"] == events[index - 1]["permit_id"],
                     "Dispatch authorization does not match its permit.")
        if any(paused <= timestamp < resumed for paused, resumed in pauses):
            raise NoncompliantEvidence("authorization_during_monitoring_pause")
        previous = timestamp


def _monitoring(session, data, provenance, manifest, resident_since):
    record = _strict_json(data, "monitoring")
    if type(record) is dict and "authorization_events" not in record:
        raise MissingEvidence("Missing monitoring authorization timeline.")
    _fields(record, ("monitoring_id", "window", "summary", "final_health", "samples", "authorization_events"),
            "monitoring artifact")
    _require(record["monitoring_id"] == manifest["monitoring_id"], "Monitoring ID mismatch.")
    binding = _fields(provenance["monitoring"], ("anchor", "anchor_utc", "formal", "unloaded", "resident_baseline",
                                                "adapter_instance", "counter_paths", "server", "child"),
                      "monitoring association")
    formal = _window(binding["formal"], "formal monitoring")
    unloaded = _window(binding["unloaded"], "unloaded baseline")
    resident = _window(binding["resident_baseline"], "resident baseline")
    _require(record["window"] == binding["formal"] and len(unloaded) == 10 and len(resident) >= 3
             and unloaded.stop <= resident.start and resident.stop == formal.start
             and _numeric(binding["anchor"]) and binding["adapter_instance"] == session.mapping["instance"]
             and binding["counter_paths"] == session.mapping["paths"], "Monitoring window or calibrated mapping mismatch.")
    anchor_utc = _time(binding["anchor_utc"])
    started, ended = (_time(manifest[k]) for k in ("started_at_utc", "ended_at_utc"))
    _require(anchor_utc + timedelta(seconds=formal.start) <= started <= ended
             <= anchor_utc + timedelta(seconds=formal.stop), "Formal monitoring window does not enclose the run.")
    server = _process(binding["server"], "monitoring server")
    child = _process(binding["child"], "monitoring child")
    _require(_is_child(child, server) and server == provenance["before"]["server"]
             and server == provenance["after"]["server"], "Monitoring process association mismatch.")
    adapter = f"RX7600XT-DXGI-{session.mapping['dxgi'][0]['luid']}"
    _require(type(record["samples"]) is list and len(record["samples"]) <= 100_000, "Invalid samples collection.")
    slots = {}
    previous = -1
    for sample in record["samples"]:
        _fields(sample, ("slot", "utc", "acquired", "received", "phase", "values", "reasons", "optional", "server",
                         "child", "adapter_id", "not_applicable", "received_utc", "timing"), "monitoring sample")
        slot = sample["slot"]
        _require(type(slot) is int and previous < slot < formal.stop and slot >= 0, "Monitoring slots duplicate or regress.")
        previous = slot
        instant = binding["anchor"] + slot
        received = sample["received"]
        acquired = sample["acquired"]
        captured_utc = _time(sample["utc"])
        _require(_numeric(acquired) and _numeric(received) and instant <= acquired <= received < instant + 1
                 and captured_utc <= _time(sample["received_utc"])
                 and abs((captured_utc - anchor_utc).total_seconds() - float(acquired-binding["anchor"])) < 1,
                 "Monitoring sample violates slot timing.")
        phase = _fields(sample["phase"], ("name", "residency", "child"), "monitoring phase")
        _require(_text(phase["name"]) and phase["residency"] in ("nonresident", "transition", "resident")
                 and type(sample["values"]) is dict and type(sample["reasons"]) is dict and type(sample["timing"]) is dict
                 and set(sample["values"]) <= set((*_MANDATORY, *_CHILD_MEMORY))
                 and all(_text(v) for v in sample["reasons"].values())
                 and not set(sample["values"]) & set(sample["reasons"]),
                 "Invalid monitoring phase or measurements.")
        applicable = phase["residency"] == "resident"
        if slot in unloaded:
            _require(phase["residency"] == "nonresident" and sample["child"] is None
                     and sample["not_applicable"] == list(_CHILD_MEMORY), "Unloaded sample has an inference child.")
        scheduled_utc = anchor_utc + timedelta(seconds=slot)
        if applicable or slot in formal or slot in resident or max(captured_utc, scheduled_utc) >= resident_since:
            _require(applicable and phase["child"] == child and sample["not_applicable"] == [],
                     "Resident phase did not bind the verified child.")
        if sample["server"] is not None:
            _require(_process(sample["server"], "sample server") == server, "Monitoring server identity drift.")
        if sample["child"] is not None:
            _require(_process(sample["child"], "sample child") == child, "Monitoring child identity drift.")
        _require(sample["adapter_id"] in (None, adapter), "Monitoring adapter identity drift.")
        values = sample["values"]
        _require("dedicated_vram" not in values or sample["adapter_id"] == adapter, "Dedicated VRAM is unattributed.")
        _require(not set(values) & set(_CHILD_MEMORY) or (applicable and sample["child"] == child
                                                         and sample["server"] == server),
                 "Inference memory is unattributed.")
        for key, value in values.items():
            _require(_numeric(value) and (value <= 100 if key == "cpu_percent" else type(value) is int),
                     f"Invalid monitoring measurement: {key}.")
        optional = _fields(sample["optional"], _OPTIONAL, "optional monitor measurements")
        for opt in optional.values():
            _fields(opt, ("value", "reason"), "optional monitor value")
            value = opt["value"]
            _require(_text(opt["reason"]) if value is None else (
                type(value) in (int, Decimal) and abs(value) <= 2**63 - 1 and opt["reason"] is None
            ), "Invalid optional monitoring value.")
        if (values.get("dedicated_vram", 0) >= 15 * _GIB or values.get("available_ram", 5 * _GIB) <= 4 * _GIB):
            raise NoncompliantEvidence("runtime_resource_safety_threshold")
        slots[slot] = sample

    def fully_valid(slot):
        sample = slots.get(slot)
        if sample is None or sample["reasons"] or sample["server"] != server:
            return False
        mandatory = _MANDATORY
        if sample["phase"]["residency"] == "resident":
            mandatory = (*mandatory, *_CHILD_MEMORY)
            if sample["child"] != child:
                return False
        return set(mandatory) <= sample["values"].keys()

    pauses = _monitor_boundaries(slots, range(unloaded.start, formal.stop), binding["anchor"], fully_valid)
    _authorization_timeline(record["authorization_events"], binding["anchor"] + formal.start,
                            binding["anchor"] + formal.stop, pauses)

    def baseline(window):
        if any(not fully_valid(slot) for slot in window):
            raise MissingEvidence("A baseline window lacks valid measurements.")
        return [slots[slot]["values"] for slot in window]

    base_rows = baseline(unloaded)
    baseline(resident)
    vram = [row["dedicated_vram"] for row in base_rows]
    if (median(row["cpu_percent"] for row in base_rows) > THRESHOLDS["cpu_median_max_percent"]
            or max(vram) - min(vram) > THRESHOLDS["dedicated_vram_fluctuation_max_mib"] * 2**20):
        raise NoncompliantEvidence("unloaded_baseline_did_not_stabilize")
    mandatory = (*_MANDATORY, *_CHILD_MEMORY)
    summary = _fields(record["summary"], ("coverage", "coverage_met", "rejected_records", "missing_slots",
                                          "interval_seconds", "resources", "baseline_changes",
                                          "selection_resource_thresholds_met"), "monitoring summary")
    coverage = _fields(summary["coverage"], mandatory, "monitoring coverage")
    eligible = True
    for name in mandatory:
        count = sum(slot in slots and name in slots[slot]["values"] for slot in formal)
        item = _fields(coverage[name], ("valid", "expected", "fraction"), "measurement coverage")
        _require(type(item["valid"]) is int and item["valid"] == count
                 and type(item["expected"]) is int and item["expected"] == len(formal)
                 and _numeric(item["fraction"]) and abs(Decimal(item["fraction"]) - Decimal(count)/len(formal)) <= Decimal("1e-15"),
                 "Monitoring summary coverage contradicts samples.")
        eligible &= count * 100 >= len(formal) * THRESHOLDS["mandatory_coverage_min_percent"]
    missing = [slot for slot in formal if not fully_valid(slot)]
    _require(summary["missing_slots"] == missing and summary["coverage_met"] is eligible,
             "Monitoring health or coverage contradicts samples.")
    resources = _fields(summary["resources"], mandatory, "monitoring resource summary")
    for name in mandatory:
        values = [slots[slot]["values"][name] for slot in formal
                  if slot in slots and name in slots[slot]["values"]]
        item = resources[name]
        if not values:
            _require(item is None, "Resource summary contains unsupported measurements.")
            continue
        _fields(item, ("minimum", "peak", "mean"), "resource extrema")
        expected_mean = sum(Decimal(value) for value in values)/len(values)
        _require(item["minimum"] == min(values) and item["peak"] == max(values)
                 and _numeric(item["mean"])
                 and abs(Decimal(item["mean"]) - expected_mean) <= max(Decimal("1e-12"), expected_mean*Decimal("1e-15")),
                 "Resource summary contradicts mandatory samples.")
    if not eligible:
        raise NoncompliantEvidence("mandatory_monitoring_coverage_below_threshold")
    times = [slots[slot]["acquired"] for slot in formal if fully_valid(slot)]
    health = _fields(record["final_health"], ("ready", "paused", "stop_reason", "details", "consecutive_missing",
                                              "last_heartbeat", "last_valid_sample"), "monitoring health")
    _require(type(health["ready"]) is bool and type(health["paused"]) is bool
             and type(health["details"]) is list and type(health["consecutive_missing"]) is int
             and _numeric(health["last_valid_sample"]) and _numeric(health["last_heartbeat"])
             and health["last_valid_sample"] == times[-1] and health["last_heartbeat"] >= times[-1],
             "Final monitoring health does not match the last valid sample.")
    if health["stop_reason"] is not None or health["paused"] or not health["ready"]:
        raise NoncompliantEvidence("monitoring_stop_latched")
    return server, child, _resource_evidence(slots, formal, unloaded, resident)


def _attempt(session, event):
    manifest, raw, documents, model, score = session.manifest(event)
    owner = event["attempt_id"]
    ref = event["provenance"]
    provenance = _fields(_strict_json(session.artifact(ref, "run provenance", owner), "run provenance"),
                         ("schema_version", "session_id", "slot_id", "attempt_id", "authorization_id",
                          "calibration_thresholds", "before", "after", "environment", "monitoring",
                          "backend", "context_length", "offloaded_layers", "size_vram", "runtime_faults",
                          "drains", "producer_log"), "run provenance")
    _version(provenance["schema_version"], "run provenance")
    _require(provenance["session_id"] == session.index["session_id"]
             and all(provenance[k] == event[k] for k in ("slot_id", "attempt_id", "authorization_id"))
             and _same_json(provenance["calibration_thresholds"], THRESHOLDS), "Run provenance binding mismatch.")
    _require(ref["path"].rsplit("/", 1)[0] == event["manifest"]["path"].rsplit("/", 1)[0],
             "Run provenance is outside the attempt directory.")
    before = _boot_state(provenance["before"], session.index, model, "preflight")
    after = _boot_state(provenance["after"], session.index, model, "postflight")
    started, ended, reconciled = (_time(manifest[k]) for k in
                                   ("started_at_utc", "ended_at_utc", "reconciled_at_utc"))
    _require(before <= started <= ended <= after <= reconciled
             and ended <= _time(manifest["context"]["expires_at_utc"]), "Execution timestamps contradict provenance.")
    model_evidence = _fields(manifest["model_evidence"], ("candidate", "config", "execution_commit", "git_status",
                                                          "dataset_sha256", "protocol_sha256", "calibration_sha256",
                                                          "monitoring_id", "ollama_version"), "model evidence")
    context = manifest["context"]
    _require(_same_json(model_evidence["candidate"], context["candidate"])
             and _same_json(model_evidence["config"], context["effective_config"])
             and all(model_evidence[k] == context[k] for k in
                     ("execution_commit", "dataset_sha256", "protocol_sha256", "calibration_sha256", "monitoring_id"))
             and model_evidence["git_status"] == "" and all(
                 snap["ollama_version"] == model_evidence["ollama_version"]
                 for snap in (raw["run"], provenance["before"], provenance["after"])),
             "Model evidence differs from raw or independent snapshots.")
    environment = _fields(provenance["environment"], ("host", "python", "dependencies", "service_settings"),
                          "execution environment")
    _require(_same_json(environment["host"], session.calibrated_host)
             and _text(environment["python"])
             and type(environment["dependencies"]) is dict and bool(environment["dependencies"])
             and all(_text(v) for v in environment["dependencies"].values())
             and type(environment["service_settings"]) is dict
             and environment["python"] == raw["run"]["python_version"], "Incomplete or contradictory environment.")
    log = provenance["producer_log"]
    session.artifact(log, "producer log", owner)
    prefix = event["manifest"]["path"].rsplit("/", 1)[0] + "/"
    _require(log["path"].startswith(prefix), "Producer log is outside the attempt directory.")
    references = [event["pending"], event["manifest"], ref, log,
                  *[r for r in manifest["artifacts"].values() if r is not None]]
    _require(type(provenance["runtime_faults"]) is list and type(provenance["drains"]) is list
             and all(x in ("oom", "gpu_driver_reset", "service_failure") for x in provenance["runtime_faults"]),
             "Invalid runtime fault or drain evidence.")
    if provenance["runtime_faults"]:
        raise NoncompliantEvidence("runtime_stop_evidenced")
    resources, warmups = None, []
    if model:
        if provenance["monitoring"] is None or provenance["backend"] is None or provenance["size_vram"] is None:
            raise MissingEvidence("Required model or monitoring evidence is missing.")
        _require(_text(provenance["backend"]) and type(provenance["offloaded_layers"]) is list
                 and len(provenance["offloaded_layers"]) == 2
                 and all(type(x) is int and x > 0 for x in provenance["offloaded_layers"])
                 and provenance["offloaded_layers"][0] <= provenance["offloaded_layers"][1]
                 and type(provenance["size_vram"]) is int and provenance["size_vram"] >= 0,
                 "Invalid backend, offload or model allocation evidence.")
        _require(type(provenance["context_length"]) is int and provenance["context_length"] == FIXED_SETTINGS["num_ctx"],
                 "Actual model context differs from the frozen configuration.")
        monitoring = provenance["monitoring"]
        server = _process(monitoring["server"], "monitoring server")
        child = _process(monitoring["child"], "monitoring child")
        if len(event["warmups"]) != 3:
            raise MissingEvidence("A complete LLM slot requires three warm-ups.")
        prior = before
        first_warmup = None
        for rank, warmup in enumerate(event["warmups"], 1):
            start, end, _, probe_log, probe = _probe(
                session, warmup, probe_id=f"{owner}-warmup-{rank}", attempt_id=owner,
                model=model, kind="warmup", rank=rank, server=server, child=child,
            )
            warmups.append(probe)
            _require(warmup["path"].startswith(prefix), "Warm-up evidence is outside the attempt directory.")
            _require(prior <= start <= end <= started, "Warm-ups are out of order or overlap the formal run.")
            first_warmup = first_warmup or start
            prior = end
            references.extend((warmup, probe_log))
        anchor = _time(monitoring["anchor_utc"])
        _require(anchor + timedelta(seconds=monitoring["unloaded"][1]) <= first_warmup
                 and prior <= anchor + timedelta(seconds=monitoring["resident_baseline"][0]),
                 "Unloaded or resident baseline overlaps warm-up.")
        _, _, resources = _monitoring(session, documents["monitoring"], provenance, manifest,
                                      _time(warmups[0]["ended_at_utc"]))
        if "mapping_binding" in session.index:
            session.trust("monitoring_continuity", owner, event["authorization_id"],
                          [manifest["artifacts"]["monitoring"]], slot_id=event["slot_id"])
        if not session.offline:
            settings = environment["service_settings"]
            if "ollama_cli" not in settings:
                raise MissingEvidence("Ollama CLI identity evidence is missing.")
            try:
                for snapshot in (provenance["before"], provenance["after"]):
                    session.calibration_snapshot.verify_runtime({
                        "host": environment["host"], "ollama_cli": settings["ollama_cli"],
                        "ollama_version": snapshot["ollama_version"], "candidate": snapshot["candidate"],
                        "server": snapshot["server"], "child": child,
                        "adapter_luid": settings.get("adapter_luid"),
                        "adapter_instance": monitoring["adapter_instance"], "counter_paths": monitoring["counter_paths"],
                        "backend": provenance["backend"], "offloaded_layers": provenance["offloaded_layers"],
                    }, model=model, server=ProcessIdentity(**server), child=ProcessIdentity(**child),
                       verified_mapping=session.mapping)
            except CalibrationError as exc:
                raise NoncompliantEvidence(str(exc)) from exc
        timed_out = [row["case_id"] for row in raw["cases"] if row["error_category"] in DRAIN_REQUIRED]
        drained = []
        requests = set()
        for drain in provenance["drains"]:
            _fields(drain, ("case_id", "request_id", "elapsed_seconds", "server", "child", "event"),
                    "request drain")
            request = _drain({k: v for k, v in drain.items() if k != "case_id"}, server, child)
            _require(request not in requests, "Duplicate drained request.")
            requests.add(request)
            drained.append(drain["case_id"])
        if len(drained) < len(timed_out):
            raise MissingEvidence("Required request-specific drain evidence is missing.")
        _require(drained == timed_out, "Drain evidence does not correspond to the timeout cases.")
    else:
        _require(not event["warmups"] and not provenance["drains"] and "monitoring" not in documents
                 and all(provenance[k] is None for k in ("monitoring", "backend", "context_length",
                                                        "offloaded_layers", "size_vram")),
                 "Keyword slot carries LLM-only evidence.")
    session.trust("run_provenance", owner, event["authorization_id"], references, slot_id=event["slot_id"])
    return first_warmup if model else started, ended, (raw, score, warmups, resources, provenance)


def _evaluate(session, events, captured=None):
    seen_slots = set()
    last_end = None
    last_slot = None
    last_unconfirmed = False
    originals = {}
    invalid = False
    complete = set()
    for event in events:
        slot = event["slot_id"]
        owner = event.get("attempt_id", slot)
        seen_slots.add(slot)
        status, reason = "compliant", None
        protocol_status = None
        verified = False
        session.partial_end = None
        try:
            if last_unconfirmed:
                raise NoncompliantEvidence("earlier_request_has_unconfirmed_drain")
            if event["kind"] == "cold":
                rank = COLD_IDS.index(slot) + 1
                start, end, completion, probe_log, evidence = _probe(
                    session, event["evidence"], probe_id=slot, attempt_id=None,
                    model=COLD_MODELS[rank - 1], kind="cold", rank=rank,
                )
                session.trust("cold_probe", slot, session.index["authorization_id"], [event["evidence"], probe_log],
                              slot_id=slot)
            else:
                replacement = event["replacement"]
                if replacement is not None:
                    prior, original_event = originals[replacement["replaces"]]
                    _require(prior != "compliant", "Cannot replace a compliant complete attempt.")
                    if prior != "noncompliant":
                        raise MissingEvidence("Replacement's original failure has not been independently established.")
                    original_ref = original_event["manifest"]
                    original_final = _strict_json(session.reader.artifact(original_ref, "original manifest"),
                                                  "original manifest")
                    current_final = _strict_json(session.reader.artifact(event["manifest"], "replacement manifest"),
                                                 "replacement manifest")
                    _require(_time(original_final["reconciled_at_utc"]) <= _time(current_final["created_at_utc"]),
                             "Replacement was claimed before the original was reconciled.")
                    session.trust("replacement_authorization", owner, event["authorization_id"],
                                  [original_ref, event["manifest"]], slot_id=slot)
                start, end, evidence = _attempt(session, event)
                completion = "confirmed"
            if slot in SLOTS:
                preceding = slot if event["replacement"] is not None else SCHEDULE[SCHEDULE.index(slot) - 1]
                if last_end is None or last_slot != preceding:
                    raise MissingEvidence("Preceding slot completion is unverified.")
            _require(last_end is None or start >= last_end, "Execution timestamps disagree with the scheduled order.")
            last_end, last_unconfirmed = end, completion == "unconfirmed"
            verified = True
            if session.offline:
                status, reason = "isolated_offline", "isolated_offline_verification"
            else:
                complete.add(slot)
                if event["kind"] == "attempt":
                    session.selected.setdefault(slot, owner)
            if captured is not None:
                captured.setdefault(slot, evidence)
        except MissingEvidence as exc:
            status, reason = "incomplete", str(exc)
        except NoncompliantEvidence as exc:
            status = "isolated_offline" if session.offline or str(exc) == "isolated_offline_verification" else "noncompliant"
            if session.offline and session.diagnostics:
                protocol_status = "noncompliant"
            reason = str(exc)
        except EvidenceError as exc:
            status, reason = "invalid", str(exc)
            invalid = True
        if reason == "server_drain_unconfirmed":
            last_unconfirmed = True
        # Never carry an earlier slot's verified end across an unverified event.
        if verified:
            last_slot = slot
        elif session.partial_end is not None:
            last_slot, last_end = slot, session.partial_end
        if event["kind"] == "attempt" and event["replacement"] is None:
            originals[owner] = protocol_status or ("compliant" if session.offline and status == "isolated_offline"
                                                    and session.diagnostics else status), event
        session.items.append(ItemValidation(owner, slot, status, reason))
    session.issues.extend(f"Missing scheduled slot: {slot}" for slot in SCHEDULE if slot not in seen_slots)
    status = ("invalid" if invalid else "isolated_offline" if session.offline
              else "compliant" if complete == set(SCHEDULE) else "incomplete")
    selected = () if invalid else tuple(session.selected.items())
    return SessionValidation(status, tuple(session.items), selected, tuple(session.issues))


def validate_session(root, index_path, *, authority=None, mapping_verifier=None):
    """Validate one evidence tree without writing files or invoking any producer.

    index_path is relative to root. An independent authority must corroborate
    the named authorization, authenticated producer and runtime evidence for
    each TrustRequest, including the original failure for replacements. None
    means corroboration is unavailable, False means it was rejected. An
    offline origin is never promotable, regardless of the authority result.
    """
    return _validate_session(root, index_path, authority, mapping_verifier=mapping_verifier)


def _validate_session(root, index_path, authority, captured=None, provenance=None, *, mapping_verifier=None):
    try:
        reader = _Reader(root)
        raw = reader.read(index_path)
        index = _index_document(raw)
        _version(index["schema_version"], "session index")
        _require(index["origin"] in ("formal_execution", "isolated_offline_verification")
                 and _id(index["session_id"]) and _id(index["authorization_id"])
                 and _hex(index["execution_commit"], 40) and index["protocol_sha256"] == PROTOCOL_SHA256
                 and index["dataset_sha256"] == scorer.APPROVED_SHA256, "Session identity or provenance mismatch.")
        _require(_sha(_PROTOCOL.read_bytes()) == PROTOCOL_SHA256, "Local frozen protocol fingerprint mismatch.")
        session = _Session(reader, index, _sha(raw), authority, diagnostics=captured is not None,
                           mapping_verifier=mapping_verifier)
        session.calibration()
        events = session.schedule()
        if provenance is not None:
            provenance.update({name: value for name, value in index.items() if name != "events"})
            provenance["session_index"] = {"path": index_path, "sha256": session.index_sha256,
                                           "size_bytes": len(raw)}
        try:
            session.trust("session_authorization", index["session_id"], index["authorization_id"],
                          [index["calibration"]])
        except MissingEvidence as exc:
            if captured is None:
                raise
            # Inspect artifact integrity without allowing any qualification
            # under an unverified session grant.
            session.issues.append(str(exc))
            session.authority = None
        return _evaluate(session, events, captured)
    except MissingEvidence as exc:
        return SessionValidation("incomplete", issues=(str(exc),))
    except (EvidenceError, OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        return SessionValidation("invalid", issues=(str(exc),))



_MODELS = tuple(MODELS)
_ROUNDS = {model: tuple(slot for slot, tag in SLOTS.items() if tag == model) for model in _MODELS}
_RECALL_MIN = dict(order=45, refund=45, product=40, support=40)


def _ratio(numerator, denominator):
    return Fraction(numerator, denominator) if denominator else None


def _mean(values):
    return sum(values) / len(values) if values and all(value is not None for value in values) else None


def _latency(values):
    ordered = sorted(Decimal(value) for value in values)
    result = scorer.latency_summary(ordered)
    if ordered:
        # Scorer's even-length median uses the same two central observations.
        result["mean"] = sum(ordered, Decimal(0)) / len(ordered)
        result["median"] = median(ordered)
    return result


def _resource_evidence(slots, formal, unloaded, resident):
    groups = (*_MANDATORY, *_CHILD_MEMORY)

    def values(window, name):
        return [slots[slot]["values"][name] for slot in window
                if slot in slots and name in slots[slot]["values"]]

    def baseline(window):
        return {name: median(data) for name in groups if (data := values(window, name))}

    def summarize(window):
        return {name: {"minimum": min(data), "peak": max(data), "mean": _mean([Fraction(x) for x in data])}
                for name in groups if (data := values(window, name))}

    total = summarize(range(unloaded.start, formal.stop))
    start, warm = baseline(unloaded), baseline(resident)

    def changes(resources, base):
        return {key: (base[key] - values["minimum"] if key == "available_ram" else values["peak"] - base[key])
                for key, values in resources.items() if key in base}

    formal_summary = summarize(formal)
    return {"formal": formal_summary, "total_slot": total, "unloaded_baseline": start, "resident_baseline": warm,
            "total_from_unloaded": changes(total, start), "formal_from_resident": changes(formal_summary, warm)}


def _round(evidence):
    raw, score, warmups, resources, provenance = evidence
    rows = raw["cases"]
    counts = score["counts"]
    by_intent = {row["label"]: row for row in score["per_intent"]}
    exact_f1 = [_ratio(2 * row["tp"], 2 * row["tp"] + row["fp"] + row["fn"])
                for row in by_intent.values()]
    valid = [row["classification_latency_ms"] for row in rows if row["status"] == "success"]
    all_attempts = _latency([row["classification_latency_ms"] for row in rows])
    operational = sum(score["failure_counts"]["operational"].values())
    return {
        "correct": counts["correct"], "accuracy": _ratio(counts["correct"], counts["attempted"]),
        "valid_only_accuracy": _ratio(counts["correct"], counts["valid"]),
        "valid_response_rate": _ratio(counts["valid"], counts["attempted"]),
        "failure_rate": _ratio(counts["failed"], counts["attempted"]),
        "macro_f1": _mean(exact_f1), "intent_correct": {key: row["tp"] for key, row in by_intent.items()},
        "recall": {key: _ratio(row["tp"], row["support"]) for key, row in by_intent.items()},
        "operational_failures": operational, "operational_failure_rate": _ratio(operational, counts["attempted"]),
        "counts": counts, "groups": score["groups"], "confusion_matrix": score["confusion_matrix"],
        "per_intent": score["per_intent"], "macro_f1_undefined_labels": score["macro_f1_undefined_labels"],
        "failure_counts": score["failure_counts"],
        "p95_ms": all_attempts["p95"],
        "latency": {"all_attempts": all_attempts,
                    "valid_predictions": _latency(valid)},
        "warmup_latency": _probes(warmups),
        "resources": resources,
        "vram_peak": resources["total_slot"]["dedicated_vram"]["peak"] if resources else None,
        "ram_minimum": resources["total_slot"]["available_ram"]["minimum"] if resources else None,
        "backend": provenance["backend"], "offloaded_layers": provenance["offloaded_layers"],
        "runtime_faults": provenance["runtime_faults"],
    }


def _probes(records):
    keys = ("probe_id", "predicted_intent", "error_category", "latency_ms")
    results = [{key: record[key] for key in keys} for record in records]
    return {"outcomes": results, "all_attempts": _latency([r["latency_ms"] for r in results]),
            "valid_predictions": _latency([r["latency_ms"] for r in results if r["error_category"] is None])}


def _pair(first, second):
    identity = ("case_id", "expected_intent", "scenario", "subtype", "language")
    _require(len(first) == len(second) == CASE_COUNT and all(
        tuple(a[k] for k in identity) == tuple(b[k] for k in identity) for a, b in zip(first, second)
    ), "Paired results disagree on Dataset v1 order or metadata.")
    pairs = list(zip(first, second))
    a_correct = {a["case_id"] for a in first if a["predicted_intent"] == a["expected_intent"]}
    b_correct = {b["case_id"] for b in second if b["predicted_intent"] == b["expected_intent"]}
    a_failed = {a["case_id"] for a in first if a["status"] == "failure"}
    b_failed = {b["case_id"] for b in second if b["status"] == "failure"}
    prediction_changes = [a["case_id"] for a, b in pairs if a["predicted_intent"] != b["predicted_intent"]]
    both_valid = CASE_COUNT - len(a_failed | b_failed)
    exact = CASE_COUNT - len(prediction_changes)
    common = a_failed & b_failed
    matching_categories = [a["case_id"] for a, b in pairs
                           if a["case_id"] in common and a["error_category"] == b["error_category"]]
    return {
        "exact_state_count": exact, "exact_state_agreement": _ratio(exact, CASE_COUNT),
        "dual_valid_count": both_valid, "dual_valid_label_agreement": _ratio(exact - len(common), both_valid),
        "correctness_agreement": _ratio(CASE_COUNT - len(a_correct ^ b_correct), CASE_COUNT),
        "failure_state_agreement": _ratio(CASE_COUNT - len(a_failed ^ b_failed), CASE_COUNT),
        "common_failures": sorted(common), "single_round_failures": [sorted(a_failed-b_failed), sorted(b_failed-a_failed)],
        "matching_failure_categories": matching_categories,
        "common_failure_share": _ratio(len(common), len(a_failed | b_failed)),
        "changed_predictions": prediction_changes, "changed_correctness": sorted(a_correct ^ b_correct),
        "changed_failure_categories": [a["case_id"] for a, b in pairs if a["error_category"] != b["error_category"]],
        "uniquely_correct": [sorted(a_correct-b_correct), sorted(b_correct-a_correct)],
    }


def _round_summary(first, second):
    comparisons = {}

    def add(name, a, b, worse):
        comparisons[name] = {"delta_round_2_minus_round_1": b - a if a is not None and b is not None else None,
                             "equal_weight_mean": _mean([a, b]),
                             "worst_round_value": worse(a, b) if a is not None and b is not None else None}
    for key in ("correct", "accuracy", "macro_f1", "valid_only_accuracy", "valid_response_rate", "ram_minimum"):
        add(key, first[key], second[key], min)
    for key in ("operational_failures", "operational_failure_rate", "failure_rate", "p95_ms", "vram_peak"):
        add(key, first[key], second[key], max)
    for label in _RECALL_MIN:
        add(f"recall_{label}", first["recall"][label], second["recall"][label], min)
    return comparisons


def _check(rule, actual, operator, limit, round_number=None):
    passed = False if actual is None else (actual >= limit if operator == ">=" else
                                          actual <= limit if operator == "<=" else actual == limit)
    return {"rule": rule, "round": round_number, "actual": actual, "operator": operator,
            "threshold": limit, "passed": passed}


def _quality(row, number):
    checks = [_check("correct", row["correct"], ">=", 170, number),
              _check("macro_f1", row["macro_f1"], ">=", Fraction(85, 100), number)]
    checks.extend(_check(f"{label}_correct", row["intent_correct"][label], ">=", minimum, number)
                  for label, minimum in _RECALL_MIN.items())
    return checks


def _qualify(model, view):
    runs, cold, pairing = view["rounds"], view.get("cold"), view.get("repeatability")
    missing = [f"round_{index}" for index, run in enumerate(runs, 1) if run is None]
    if model != KEYWORD:
        if cold is None or len(cold["outcomes"]) != 3:
            missing.append("three_verified_cold_outcomes")
        if pairing is None:
            missing.append("repeatability")
    checks = []
    for number, row in enumerate(runs, 1):
        if row is None:
            continue
        checks.extend(_quality(row, number))
        if model != KEYWORD:
            checks += [
                _check("operational_failures", row["operational_failures"], "<=", 2, number),
                _check("formal_p95_ms", row["p95_ms"], "<=", Decimal(2000), number),
                _check("dedicated_vram_peak_bytes", row["vram_peak"], "<=", 12*_GIB, number),
                _check("available_ram_minimum_bytes", row["ram_minimum"], ">=", 8*_GIB, number),
                _check("backend", row["backend"], "==", "ROCm HIP", number),
                _check("offloaded_layers", row["offloaded_layers"], "==", [37, 37], number),
                _check("oom_or_driver_reset", any(x in row["runtime_faults"] for x in ("oom", "gpu_driver_reset")),
                       "==", False, number),
            ]
    if pairing is not None:
        checks += [_check("repeatability_matching_states", pairing["exact_state_count"], ">=", 190),
                   _check("repeatability_correct_count_difference", abs(runs[1]["correct"] - runs[0]["correct"]), "<=", 6)]
    if cold is not None:
        for probe in cold["outcomes"]:
            checks += [_check(f"{probe['probe_id']}_valid_label", probe["predicted_intent"] in scorer.INTENTS, "==", True),
                       _check(f"{probe['probe_id']}_latency_ms", probe["latency_ms"], "<=", Decimal(15000))]
    return {"status": "incomplete" if missing else ("qualified" if all(c["passed"] for c in checks) else "failed"),
            "missing": missing, "checks": checks}


def _upgrade(candidate, baseline, *, premium=False):
    rounds = []
    for i, (row, prior) in enumerate(zip(candidate, baseline), 1):
        f1_delta = (row["macro_f1"] - prior["macro_f1"]
                    if row["macro_f1"] is not None and prior["macro_f1"] is not None else None)
        checks = [_check("additional_correct", row["correct"] - prior["correct"], ">=", 6, i),
                  _check("macro_f1_improvement", f1_delta, ">=", Fraction(2, 100), i)]
        checks.extend(_check(f"{label}_correct_difference", row["intent_correct"][label] - prior["intent_correct"][label],
                             ">=", 0, i) for label in ("order", "refund"))
        if premium:
            checks.extend((_check("relative_p95_ms", row["p95_ms"], "<=",
                                  Fraction(prior["p95_ms"]) * Fraction(5, 4), i),
                           _check("relative_dedicated_vram_peak_bytes", row["vram_peak"], "<=",
                                  prior["vram_peak"] + 4*_GIB, i)))
        rounds.append({"round": i, "passed": all(c["passed"] for c in checks), "checks": checks})
    return {"passed": all(row["passed"] for row in rounds), "rounds": rounds}


def _decision(views):
    """Pure decision rules. The selected candidate here is never a formal recommendation."""
    qualification = {name: _qualify(name, views[name]) for name in (KEYWORD, *_MODELS)}
    upgrades = {}
    selectable = {}
    result = {"qualification": qualification, "upgrades": upgrades, "selectability": selectable}

    def finish(status, reason, selected=None):
        return {**result, "status": status, "reason": reason, "selected_candidate": selected}

    if any(result["status"] == "incomplete" for result in qualification.values()):
        return finish("incomplete", "candidate_evidence_incomplete")
    passing = {name for name, result in qualification.items() if result["status"] == "qualified"}
    keyword_pass = KEYWORD in passing
    for model in _MODELS:
        if model not in passing:
            selectable[model] = "failed_qualification"
        elif not keyword_pass:
            selectable[model] = "qualified_keyword_failed"
        else:
            upgrades[f"{model}_over_keyword"] = _upgrade(views[model]["rounds"], views[KEYWORD]["rounds"] * 2)
            selectable[model] = ("upgrades_over_keyword_both_rounds" if upgrades[f"{model}_over_keyword"]["passed"]
                                 else "insufficient_upgrade_over_keyword")
    eligible = [model for model in _MODELS if selectable[model] in
                ("qualified_keyword_failed", "upgrades_over_keyword_both_rounds")]
    if not passing:
        return finish("no_qualified_candidate", "all_candidates_failed_qualification")
    if not eligible:
        return finish("selected", "keyword_qualified_no_llm_upgrade", KEYWORD)
    if len(eligible) == 1:
        return finish("selected", "sole_selectable_llm", eligible[0])
    small, large = _MODELS
    upgrades[f"{large}_over_{small}"] = _upgrade(views[large]["rounds"], views[small]["rounds"], premium=True)
    if upgrades[f"{large}_over_{small}"]["passed"]:
        return finish("selected", "larger_model_upgraded_both_rounds_within_premiums", large)
    return finish("selected", "larger_model_did_not_meet_both_round_upgrade_and_premiums", small)


def _views(captured):
    def run(slot):
        return _round(captured[slot]) if slot in captured else None

    views = {KEYWORD: {"rounds": [run(KEYWORD)]}}
    for model, slots in _ROUNDS.items():
        rounds = [run(slot) for slot in slots]
        complete_pair = all(rounds)
        views[model] = {"rounds": rounds, "cold": _probes([
            captured[key] for key, tag in zip(COLD_IDS, COLD_MODELS) if tag == model and key in captured
        ]), "repeatability": _pair(*(captured[slot][0]["cases"] for slot in slots)) if complete_pair else None,
            "round_summary": _round_summary(*rounds) if complete_pair else None}
    return views


def compare_session(root, index_path, *, authority=None, mapping_verifier=None):
    """Compare independently validated artifacts. This function performs no I/O writes."""
    captured = {}
    provenance = {}
    validation = _validate_session(root, index_path, authority, captured, provenance,
                                   mapping_verifier=mapping_verifier)
    if validation.status == "invalid":
        return {"status": validation.status, "formal_recommendation": None, "validation": validation,
                "provenance": provenance, "reason": "evidence_not_eligible_for_formal_comparison"}
    candidates = _views(captured)
    decision = _decision(candidates)
    selected = decision.pop("selected_candidate")
    paired = []
    for index in range(2):
        slots = [KEYWORD, *[rounds[index] for rounds in _ROUNDS.values()]]
        for first, second in combinations(slots, 2):
            if first in captured and second in captured:
                names = [SLOTS.get(slot, KEYWORD) for slot in (first, second)]
                left, right = (candidates[name]["rounds"][0 if name == KEYWORD else index] for name in names)
                paired.append({
                    "round": index + 1, "slots": [first, second], "candidates": names,
                    "case_pairing": _pair(captured[first][0]["cases"], captured[second][0]["cases"]),
                    "second_minus_first": {key: right[key] - left[key]
                                           if left[key] is not None and right[key] is not None
                                           else None for key in ("correct", "macro_f1", "p95_ms",
                                                                 "vram_peak", "ram_minimum")},
                })
    eligible = validation.status == "compliant"
    isolated = validation.status == "isolated_offline"
    if isolated:
        decision["diagnostic_decision"] = {"status": decision["status"], "reason": decision["reason"]}
        decision["reason"] = "isolated_offline_diagnostics_only"
    return {**decision, "status": decision["status"] if eligible else validation.status,
            "formal_recommendation": selected if eligible else None,
            "comparison_scope": "diagnostic" if isolated else "formal_evidence",
            "validation": validation, "provenance": provenance, "candidates": candidates, "paired_by_round": paired}


def _comparison_json(report):
    def encode(value):
        if isinstance(value, Fraction):
            return {"numerator": value.numerator, "denominator": value.denominator}
        if isinstance(value, Decimal) and value.is_finite():
            return str(value)
        if isinstance(value, SessionValidation):
            return asdict(value)
        raise TypeError(f"Unsupported comparison value: {type(value).__name__}")

    document = {"comparison_schema_version": 1, **report}
    return (json.dumps(document, default=encode, ensure_ascii=False, sort_keys=True,
                       indent=2, allow_nan=False) + "\n").encode("utf-8")


def main(argv=None):
    """Publish a versioned, offline comparison report."""
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        epilog=("Exit codes: 0 = selected or no qualified candidate; 1 = incomplete or isolated offline "
                "report written; 2 = invalid arguments or evidence; 3 = I/O or publication failure. "
                "Evidence paths are relative to the session index directory. "
                "The public command has no independent verifier configured."),
    )
    parser.add_argument("--session-index", type=Path, action="append", required=True, metavar="PATH")
    parser.add_argument("--output", type=Path, action="append", required=True, metavar="NEW_PATH")
    args = parser.parse_args(argv)
    if len(args.session_index) != 1 or len(args.output) != 1:
        parser.error("provide exactly one --session-index and one --output")
    index, = args.session_index
    output, = args.output
    try:
        if not index.is_file():
            print("Invalid input: session index must be an existing file.", file=sys.stderr)
            return 2
        report = compare_session(index.parent, index.name)
        if report["status"] == "invalid":
            validation = report["validation"]
            reasons = (*validation.issues, *(item.reason for item in validation.items if item.status == "invalid"))
            print("Invalid evidence: " + ("; ".join(reasons) or "session validation failed"), file=sys.stderr)
            return 2
        publish(output, _comparison_json(report))
    except (OSError, ValueError, TypeError) as exc:
        print(f"Comparison I/O or publication failure: {exc}", file=sys.stderr)
        return 3
    return 1 if report["status"] in ("incomplete", "isolated_offline") else 0


if __name__ == "__main__":
    raise SystemExit(main())



