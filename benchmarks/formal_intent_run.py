"""Checkpoint B contracts for benchmark-only formal execution control."""

import json
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from benchmarks.validate_dataset import CASE_COUNT


PROTOCOL_SHA256 = "804c46d64fbe80c6375e167f683d409a5d28228cc53f80e57ca0e595295e53eb"
FIXED_SETTINGS = {
    "enabled": True, "base_url": "http://localhost:11434", "timeout": 15.0,
    "temperature": 0.0, "num_ctx": 2048, "num_predict": 64,
    "think": False, "keep_alive": "10m",
}
MODELS = {
    "qwen3:4b": (2497293931, "359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7"),
    "qwen3:8b-q4_K_M": (5225388164, "500a1f067a9f782620b40bee6f7b0c89e17ae61f686b92c24933e4ca4b2b8b41"),
}
SLOTS = {
    "round-1-4b": "qwen3:4b", "round-1-8b": "qwen3:8b-q4_K_M",
    "round-2-8b": "qwen3:8b-q4_K_M", "round-2-4b": "qwen3:4b",
}
QUALIFYING_FAILURES = {"llm_unavailable", "llm_timeout", "classification_deadline"}
DRAIN_REQUIRED = {"llm_timeout", "classification_deadline"}
STOP_REASONS = {
    "monitoring_failure", "resource_safety_stop", "server_drain_unconfirmed",
    "external_stop", "control_channel_failure", "identity_drift", "inference_interference",
}
CONTEXT_FIELDS = {
    "protocol_version", "protocol_sha256", "dataset_sha256", "execution_commit",
    "session_id", "slot_id", "attempt_id", "candidate", "effective_config",
    "calibration_sha256", "monitoring_id", "channel_id", "expires_at_utc",
}


class FormalControlError(ValueError):
    """Formal context or coordinator preflight was rejected."""


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise FormalControlError("Duplicate formal context field.")
        result[key] = value
    return result


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def expires_at(context):
    value = context["expires_at_utc"]
    try:
        expiry = datetime.fromisoformat(value)
        if expiry.utcoffset() == UTC.utcoffset(None):
            return expiry
    except (TypeError, ValueError):
        pass
    raise FormalControlError("Formal context needs a UTC expiration timestamp.")


def load_context(path, config, dataset_sha256, commit, status, protocol_sha256):
    """Check local consistency. Declarations still need coordinator attestation."""
    try:
        context = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise FormalControlError("Cannot read formal context.") from exc
    return validate_context(context, config, dataset_sha256, commit, status, protocol_sha256)


def validate_context(context, config, dataset_sha256, commit, status, protocol_sha256):
    """Validate declarations against the caller's independently obtained evidence."""
    if not isinstance(context, dict) or context.keys() != CONTEXT_FIELDS:
        raise FormalControlError("Invalid formal context fields.")
    if context["protocol_version"] != "1.0" or context["protocol_sha256"] != PROTOCOL_SHA256 or protocol_sha256 != PROTOCOL_SHA256:
        raise FormalControlError("Formal protocol fingerprint or version mismatch.")
    if context["dataset_sha256"] != dataset_sha256:
        raise FormalControlError("Formal dataset fingerprint mismatch.")
    if not matches(r"[0-9a-f]{40}", commit) or context["execution_commit"] != commit or status != "":
        raise FormalControlError("Formal execution requires the declared commit and a clean worktree.")
    for key in ("session_id", "attempt_id", "monitoring_id", "channel_id"):
        if not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", context[key]):
            raise FormalControlError(f"Invalid formal context {key}.")
    if not matches(r"[0-9a-f]{64}", context["calibration_sha256"]):
        raise FormalControlError("Invalid formal calibration fingerprint.")
    slot = context["slot_id"]
    if not isinstance(slot, str) or SLOTS.get(slot) != config.model or config.model not in MODELS:
        raise FormalControlError("Unexpected formal candidate or slot.")
    size, digest = MODELS[config.model]
    identity = {"tag": config.model, "size_bytes": size, "digest": digest,
                "format": "GGUF", "quantization": "Q4_K_M"}
    if context["candidate"] != identity or type(context["candidate"]["size_bytes"]) is not int:
        raise FormalControlError("Formal candidate identity mismatch.")
    declared = context["effective_config"]
    effective = asdict(config)
    if (effective != {**FIXED_SETTINGS, "model": config.model} or declared != effective
            or any(type(declared[key]) is not type(value) for key, value in effective.items())):
        raise FormalControlError("Formal effective settings mismatch.")
    if datetime.now(UTC) >= expires_at(context):
        raise FormalControlError("Formal context expired.")
    return context


def open_coordinator(context):
    """Standalone formal execution remains disabled."""
    raise FormalControlError("Formal coordinator unavailable for standalone execution.")


class FormalControl:
    """One attempt over a bounded request/reply transport.

    The transport owns timeout enforcement and peer authentication. The coordinator
    must claim each attempt once across processes before returning ready and check
    model, calibration, authorization and monitoring evidence independently.
    """

    def __init__(self, context, exchange):
        self.context = context
        self.exchange = exchange
        self.expiry = expires_at(context)
        self.stop_reason = None
        self.additional_stop_reasons = []
        self.sequence = 1
        self.consecutive = 0
        self.pending = None
        self.permits = set()
        reply = self.request("hello", context=context)
        if (reply is None or reply.get("status") != "ready" or reply.get("monitoring_ready") is not True
                or reply.get("attempt_claimed") is not True or reply.get("context_verified") is not True):
            raise FormalControlError("Formal coordinator handshake rejected.")
        self.ollama_version = reply.get("ollama_version")
        if not matches(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", self.ollama_version):
            raise FormalControlError("Formal coordinator did not verify the Ollama version.")
        if datetime.now(UTC) >= self.expiry:
            raise FormalControlError("Formal context expired during handshake.")

    def stop(self, reason):
        if self.stop_reason is None:
            self.stop_reason = reason
        elif reason != self.stop_reason and reason not in self.additional_stop_reasons:
            self.additional_stop_reasons.append(reason)

    def stop_from_reply(self, reply):
        reason = reply.get("reason")
        self.stop(reason if isinstance(reason, str) and reason in STOP_REASONS else "control_channel_failure")

    def request(self, kind, *, timeout=5, failure="control_channel_failure", **fields):
        if timeout <= 0:
            self.stop(failure)
            return None
        request = {"kind": kind, "request_id": uuid4().hex, **fields,
                   "attempt_id": self.context["attempt_id"], "channel_id": self.context["channel_id"]}
        start = monotonic()
        try:
            reply = self.exchange(request, timeout)
        except (OSError, ValueError):
            self.stop(failure)
            return None
        if (monotonic() - start >= timeout or not isinstance(reply, dict)
                or any(reply.get(key) != request[key] for key in ("request_id", "attempt_id", "channel_id"))
                or reply.get("kind") != kind):
            self.stop(failure)
            return None
        return reply

    def gate(self, kind, status, **fields):
        reply = self.request(kind, **fields)
        if kind == "dispatch" and reply is not None and reply.get("status") == "pause":
            reply = self.request("resume_dispatch", **fields)
        if reply is None:
            return None
        state = reply.get("status")
        if state == "stop":
            self.stop_from_reply(reply)
        elif state != status:
            self.stop(fields.get("failure", "control_channel_failure"))
        else:
            return reply
        return None

    def before_case(self, sequence, case_id):
        if self.stop_reason is not None:
            return False
        if sequence != self.sequence or case_id != f"intent-{sequence:03d}" or self.pending is not None:
            self.stop("control_channel_failure")
            return False
        if datetime.now(UTC) >= self.expiry:
            self.stop("context_expired")
            return False
        target = {"sequence": sequence, "case_id": case_id}
        reply = self.request("permit", **target)
        if reply is not None and reply.get("status") == "pause":
            # The coordinator may hold this reply until monitoring resumes or fails.
            reply = self.gate("resume", "permit", **target)
        if reply is None:
            return False
        if reply.get("status") == "stop":
            self.stop_from_reply(reply)
            return False
        permit = reply.get("permit_id")
        if (reply.get("status") != "permit" or type(reply.get("sequence")) is not int
                or reply["sequence"] != sequence or reply.get("case_id") != case_id
                or not matches(r"[A-Za-z0-9_-]{1,128}", permit) or permit in self.permits):
            self.stop("control_channel_failure")
            return False
        self.permits.add(permit)
        target["permit_id"] = permit
        reply = self.gate("dispatch", "ready", **target)
        if reply is None or self.stop_reason is not None:
            return False
        if datetime.now(UTC) >= self.expiry:
            self.stop("context_expired")
            return False
        if (type(reply.get("sequence")) is not int
                or any(reply.get(key) != value for key, value in target.items())):
            self.stop("control_channel_failure")
            return False
        self.pending = target
        return True

    def after_case(self, record):
        boundary_started = monotonic()
        target = self.pending
        self.pending = None
        category = record["error_category"]
        self.consecutive = self.consecutive + 1 if category in QUALIFYING_FAILURES else 0
        threshold = self.consecutive == 3
        outcome = {key: record[key] for key in (
            "status", "error_category", "classification_latency_ms", "predicted_intent",
        )}
        if target is None or record["case_id"] != target["case_id"]:
            self.stop("control_channel_failure")
            return False
        previous_stop = self.stop_reason
        reply = self.gate("outcome", "ack", **target, outcome=outcome,
                          boundary_stop="consecutive_failures" if threshold else None)
        # Rank simultaneous causes without changing a stop already established.
        if (threshold and previous_stop is None
                and self.stop_reason in {"control_channel_failure", "server_drain_unconfirmed"}):
            secondary_reason = self.stop_reason
            self.stop_reason = "consecutive_failures"
            self.stop(secondary_reason)
        elif threshold:
            self.stop("consecutive_failures")
        if reply is not None and (type(reply.get("sequence")) is not int
                                  or any(reply.get(key) != value for key, value in target.items())):
            self.stop("control_channel_failure")
        if self.stop_reason is None and category in DRAIN_REQUIRED:
            drain = self.gate("drain", "drained", timeout=30 - (monotonic() - boundary_started),
                              failure="server_drain_unconfirmed", **target)
            if drain is not None and (type(drain.get("sequence")) is not int
                                      or any(drain.get(key) != value for key, value in target.items())
                                      or drain.get("completion_verified") is not True):
                self.stop("server_drain_unconfirmed")
        if datetime.now(UTC) >= self.expiry:
            self.stop("context_expired")
        self.sequence += 1
        return self.stop_reason is None

    def finish(self):
        if self.stop_reason is not None:
            return False
        if self.sequence != CASE_COUNT + 1 or self.pending is not None:
            self.stop("control_channel_failure")
        if self.stop_reason is None:
            reply = self.gate("finish", "complete", attempted=CASE_COUNT)
            if reply is not None and reply.get("attempted") != CASE_COUNT:
                self.stop("control_channel_failure")
            if datetime.now(UTC) >= self.expiry:
                self.stop("context_expired")
        return self.stop_reason is None
