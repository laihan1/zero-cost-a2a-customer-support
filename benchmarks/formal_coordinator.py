"""Offline C.3 coordinator and post-exit reconciliation. No launch command."""

import json
import os
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from threading import RLock
from time import monotonic, sleep
from uuid import uuid4

from benchmarks import formal_intent_run as formal
from benchmarks import score_intents as scorer
from benchmarks.formal_attempt_store import (
    ClaimError, attempt_dir, json_bytes, publish, raw_path, sha256, utc_now,
)
from benchmarks.validate_dataset import CASE_COUNT
from shared.config import LLMConfig


_COMMON = ("kind", "request_id", "attempt_id", "channel_id")
_TARGET = ("sequence", "case_id", "permit_id")
_OUTCOME = ("status", "error_category", "classification_latency_ms", "predicted_intent")


@dataclass(frozen=True)
class OfflinePreflight:
    """Independent synthetic evidence injected by the offline test harness."""

    config: LLMConfig
    candidate: dict
    execution_commit: str
    git_status: str
    dataset_sha256: str
    protocol_sha256: str
    calibration_sha256: str
    monitoring_id: str
    ollama_version: str

    def verify_context(self, context):
        formal.validate_context(context, self.config, self.dataset_sha256, self.execution_commit,
                                self.git_status, self.protocol_sha256)
        if (self.dataset_sha256 != scorer.APPROVED_SHA256
                or self.candidate != context["candidate"]
                or self.calibration_sha256 != context["calibration_sha256"]
                or self.monitoring_id != context["monitoring_id"]
                or not formal.matches(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", self.ollama_version)):
            raise ClaimError("Independent offline preflight does not match context.")


class OfflineCoordinator:
    """Single attempt. Feed requests from an injected accepted CoordinatorChannel."""

    def __init__(self, store, context, grant, preflight, monitor, *, calibration=None, unloaded_end=None, claim=None, adapter_luid=None):
        if not isinstance(preflight, OfflinePreflight):
            raise ClaimError("Independent offline evidence is required.")
        self.context = json.loads(json_bytes(context))
        preflight.verify_context(self.context)
        if monitor.monitoring_id != preflight.monitoring_id:
            raise ClaimError("Monitor association mismatch.")
        if calibration is not None:
            calibration.verify_context(self.context)
            if (monitor.adapter_id != f"RX7600XT-DXGI-{adapter_luid or calibration.adapter_luid}"
                    or calibration.unloaded_baseline(monitor, unloaded_end) is None):
                raise ClaimError("Monitoring does not match the approved unloaded baseline.")
        self.store = store
        self.monitor = monitor
        self.version = preflight.ollama_version
        self.claim = claim if claim is not None else store.claim_attempt(self.context, grant, asdict(preflight))
        self.sequence = 1
        self.stop_reason = None
        self.started = False
        self.finished = False
        self.permit = None
        self.permit_expires = None
        self.in_flight = False
        self.drain_required = None
        self.consecutive = 0
        self.paused_kind = None
        self._reply_lock = RLock()

    def cancel(self):
        self._latch("external_stop")

    def _latch(self, *reasons, sequence=None):
        reasons = list(dict.fromkeys(reason for reason in reasons if reason))
        if reasons:
            with self._reply_lock:
                self.stop_reason = self.stop_reason or reasons[0]
            if self.started:
                self.store.record(self.claim, "stop", {
                    "reasons": reasons, "sequence": self.sequence if sequence is None else sequence,
                })

    def _reply(self, request, status, **fields):
        return {**{key: request[key] for key in _COMMON}, "status": status, **fields}

    def _reject(self, request, reason="control_channel_failure"):
        self._latch(reason)
        return self._reply(request, "stop", reason=self.stop_reason)

    def _monitor_gate(self, request):
        state = self.monitor.state()
        kind = request["kind"]
        if state.stop_reason:
            return self._reject(request, state.stop_reason)
        if state.permits_allowed:
            if kind in ("resume", "resume_dispatch"):
                self.paused_kind = None
            return None
        if kind in ("permit", "dispatch"):
            self.paused_kind = kind
            return self._reply(request, "pause")
        if kind in ("resume", "resume_dispatch"):
            deadline = monotonic() + 4
            if kind == "resume_dispatch":
                deadline = min(deadline, self.permit_expires)
            while monotonic() < deadline and datetime.now(UTC) < formal.expires_at(self.context):
                state = self.monitor.state()
                if state.stop_reason:
                    return self._reject(request, state.stop_reason)
                if self.stop_reason:
                    return self._reply(request, "stop", reason=self.stop_reason)
                if state.permits_allowed:
                    self.paused_kind = None
                    return None
                sleep(0.025)
        return self._reject(request, "monitoring_failure")

    def serve_once(self, channel, *, receive_timeout=20):
        """Use C.1 framing/authentication. The caller owns channel and process lifetime."""
        try:
            request = channel.receive(receive_timeout)
            return self.handle(request, send=lambda response: channel.reply(response, 0.5))
        except BaseException:
            try:
                self._latch("control_channel_failure",
                            "server_drain_unconfirmed" if self.in_flight or self.drain_required else None)
            except Exception:
                # Preserve the transport error even if the journal is unavailable.
                self.stop_reason = self.stop_reason or "control_channel_failure"
            raise

    def handle(self, request, *, send=None):
        """Gate the final reply and journal successful handoff separately from intent.

        Direct offline test calls treat returning a reply as its handoff. A
        successful socket write does not prove receipt or atomic cancellation.
        """
        response = self._prepare(request)
        kind = request["kind"]
        status = response["status"]
        event = None
        with self._reply_lock:
            if status in ("permit", "ready", "complete"):
                state = self.monitor.state()
                if self.stop_reason or state.stop_reason or not state.permits_allowed:
                    response = self._reject(request, state.stop_reason or self.stop_reason or "monitoring_failure")
                elif datetime.now(UTC) >= formal.expires_at(self.context):
                    response = self._reject(request, "identity_drift")
                elif kind in ("permit", "resume", "dispatch", "resume_dispatch") and monotonic() >= self.permit_expires:
                    response = self._reject(request)
                elif status == "permit":
                    event = "permit_issued", {**self.permit, "authorized_monotonic": self.monitor.clock()}
                elif kind in ("dispatch", "resume_dispatch"):
                    event = "dispatch", {**self.permit, "authorized_monotonic": self.monitor.clock()}
                elif kind == "finish":
                    event = "finish_ack", {"attempted": CASE_COUNT}
            if event is not None and event[0] == "dispatch":
                # Commit before handing off the ACK. A failed socket write may
                # still have reached the Runner; never issue another permit.
                self.store.record(self.claim, *event)
                self.in_flight = True
            if send is not None:
                send(response)
            if event is not None and event[0] != "dispatch":
                self.store.record(self.claim, *event)
                if event[0] == "finish_ack":
                    self.finished = True
        return response

    def _prepare(self, request):
        kind = request["kind"]
        if (request["attempt_id"] != self.context["attempt_id"]
                or request["channel_id"] != self.context["channel_id"]):
            return self._reject(request)
        expired = datetime.now(UTC) >= formal.expires_at(self.context)
        if kind == "hello":
            if (self.started or self.stop_reason or expired
                    or json_bytes(request["context"]) != json_bytes(self.context)):
                return self._reject(request)
            state = self.monitor.state()
            if not state.permits_allowed:
                return self._reject(request, state.stop_reason or "monitoring_failure")
            try:
                self.store.start(self.claim)
            except (ClaimError, OSError, sqlite3.Error):
                return self._reject(request)
            self.started = True
            state = self.monitor.state()
            if not state.permits_allowed:
                return self._reject(request, state.stop_reason or "monitoring_failure")
            return self._reply(request, "ready", monitoring_ready=True, context_verified=True,
                               attempt_claimed=True, ollama_version=self.version)

        if not self.started or self.finished:
            return self._reject(request)
        if kind == "outcome":
            if not self.in_flight or any(request.get(key) != value for key, value in self.permit.items()):
                return self._reject(request)
            outcome = request["outcome"]
            self.store.record(self.claim, "outcome", {**self.permit, "outcome": outcome})
            self.in_flight = False
            self.permit = None
            category = outcome["error_category"]
            self.consecutive = self.consecutive + 1 if category in formal.QUALIFYING_FAILURES else 0
            threshold = self.consecutive == 3
            self.drain_required = {key: request[key] for key in _TARGET} if category in formal.DRAIN_REQUIRED else None
            monitoring_stop = self.monitor.state().stop_reason
            self._latch(monitoring_stop, "consecutive_failures" if threshold else None,
                        "identity_drift" if expired else None,
                        "control_channel_failure" if (request.get("boundary_stop") == "consecutive_failures") != threshold else None)
            if self.store.formal and category == "llm_unavailable":
                # The client category also includes connection loss after the
                # request was sent. It cannot prove absence of server work.
                self.drain_required = {key: request[key] for key in _TARGET}
                self._latch("server_drain_unconfirmed")
            if self.stop_reason and self.drain_required:
                self._latch("server_drain_unconfirmed")
            self.sequence += 1
            if self.stop_reason:
                # B's runner derives the consecutive-failure latch on a valid ACK.
                if self.stop_reason != "consecutive_failures":
                    return self._reply(request, "stop", reason=self.stop_reason)
            return self._reply(request, "ack", **{key: request[key] for key in _TARGET})

        if self.stop_reason:
            return self._reply(request, "stop", reason=self.stop_reason)
        if self.drain_required:
            self._latch(self.monitor.state().stop_reason, "server_drain_unconfirmed",
                        "identity_drift" if expired else None,
                        sequence=self.drain_required["sequence"])
            return self._reply(request, "stop", reason=self.stop_reason)
        if expired:
            return self._reject(request, "identity_drift")
        if self.in_flight:
            return self._reject(request)

        if kind == "finish":
            if self.sequence != CASE_COUNT + 1 or request["attempted"] != CASE_COUNT or self.permit:
                return self._reject(request)
            stop = self._monitor_gate(request)
            if stop:
                return stop
            self.store.record(self.claim, "finish_intent", {"attempted": CASE_COUNT})
            return self._reply(request, "complete", attempted=CASE_COUNT)

        if (self.sequence > CASE_COUNT or request.get("sequence") != self.sequence
                or request.get("case_id") != f"intent-{self.sequence:03d}"):
            return self._reject(request)

        if kind in ("permit", "resume"):
            if self.permit is not None or self.paused_kind != ("permit" if kind == "resume" else None):
                return self._reject(request)
            stop = self._monitor_gate(request)
            if stop:
                return stop
            self.permit = {"sequence": self.sequence, "case_id": request["case_id"], "permit_id": uuid4().hex}
            self.permit_expires = monotonic() + 5
            return self._reply(request, "permit", **self.permit)

        if (kind not in ("dispatch", "resume_dispatch") or self.permit is None
                or any(request.get(key) != value for key, value in self.permit.items())
                or self.paused_kind != ("dispatch" if kind == "resume_dispatch" else None)
                or monotonic() >= self.permit_expires):
            return self._reject(request)
        stop = self._monitor_gate(request)
        if stop:
            return stop
        if monotonic() >= self.permit_expires:
            return self._reject(request)
        self.store.record(self.claim, "dispatch_intent", self.permit)
        return self._reply(request, "ready", **self.permit)


def _reference(path, data, results):
    return {"path": path.relative_to(results).as_posix(), "sha256": sha256(data), "size_bytes": len(data)}


def _load(path, results):
    if not os.path.lexists(path):
        return None, None
    if path.is_symlink() or not path.is_file():
        raise OSError("Unexpected evidence file type.")
    data = path.read_bytes()
    return data, _reference(path, data, results)


def _write_artifact(path, value, results):
    data = json_bytes(value)
    publish(path, data)
    return _reference(path, data, results)


def _sample_record(sample):
    record = asdict(sample)
    record["utc"] = sample.utc.isoformat()
    return record


def reconcile_attempt(store, claim, *, exit_code=None, monitor=None, monitor_window=None, postflight=None,
                      calibration=None, verified_unlaunched=False, prelaunch_stop=None):
    """Seal after verified exit, recovery, or cancellation before worker launch."""
    pending, events, state = store.evidence(claim)
    interrupted = state == "interrupted"
    if not interrupted and type(exit_code) is not int and not (verified_unlaunched and state == "pending"):
        raise ClaimError("Runner exit must be observed before finalization.")
    context = pending["context"]
    keyword = context["slot_id"] == "keyword"
    if calibration is not None:
        calibration.verify_context(context)
    directory = attempt_dir(store.results, context)
    directory.mkdir(parents=True, exist_ok=True)
    raw = raw_path(store.results, context)
    missing = []
    deviations = []
    receipt = score = run = None
    rows = []
    artifacts = dict(raw=None, score=None, monitoring=None, runner_evidence=None)
    outcomes = [event for event in events if event["kind"] == "outcome"]
    dispatches = [event for event in events if event["kind"] == "dispatch"]
    finish = [event for event in events if event["kind"] == "finish_ack"]
    stops = list(dict.fromkeys(reason for event in events if event["kind"] == "stop" for reason in event["reasons"]))
    if prelaunch_stop is not None:
        if not verified_unlaunched or prelaunch_stop not in formal.STOP_REASONS:
            raise ClaimError("Prelaunch stop requires a verified unlaunched attempt.")
        stops.append(prelaunch_stop)

    pending_file = directory / "pending.json"
    if (not pending_file.is_file() or pending_file.is_symlink()
            or pending_file.read_bytes() != json_bytes(pending)):
        missing.append("pending_manifest")

    try:
        data, artifacts["raw"] = _load(raw, store.results)
        if data is None:
            missing.append("raw")
        else:
            score = scorer.score_result(data, raw.name, scorer.load_approved_cases())
            decoded = json.loads(data)
            run, rows = decoded["run"], decoded["cases"]
            try:
                artifacts["score"] = _write_artifact(
                    directory / f"score-v1-{artifacts['raw']['sha256']}.json", score, store.results,
                )
            except OSError:
                deviations.append("score_publication_failure")
    except (OSError, scorer.ScoringInputError):
        deviations.append("raw_unreadable_or_invalid")

    try:
        data, artifacts["runner_evidence"] = _load(directory / "runner-exit.json", store.results)
        if data is None:
            missing.append("runner_exit_evidence")
        else:
            receipt = json.loads(data, object_pairs_hook=formal.unique_fields)
            expected = {
                "attempt_id", "ended_at_utc", "raw_name", "raw_sha256", "attempted_case_count",
                "execution_error", "restoration_error", "publication_error", "stop_reason",
                "additional_stop_reasons",
            }
            if (not isinstance(receipt, dict) or receipt.keys() != expected
                    or receipt["attempt_id"] != context["attempt_id"] or receipt["raw_name"] != raw.name
                    or type(receipt["attempted_case_count"]) is not int
                    or not 0 <= receipt["attempted_case_count"] <= CASE_COUNT
                    or any(receipt[key] is not None and not formal.matches(r"[A-Za-z_][A-Za-z_0-9]{0,127}", receipt[key])
                           for key in ("execution_error", "restoration_error", "publication_error", "stop_reason"))
                    or not isinstance(receipt["additional_stop_reasons"], list)
                    or any(not formal.matches(r"[A-Za-z_][A-Za-z_0-9]{0,127}", value)
                           for value in receipt["additional_stop_reasons"])):
                raise ValueError("Invalid runner receipt.")
            ended = datetime.fromisoformat(receipt["ended_at_utc"])
            if ended.utcoffset() != UTC.utcoffset(None) or not (
                datetime.fromisoformat(pending["created_at_utc"]) <= ended <= datetime.now(UTC)
            ):
                raise ValueError("Invalid runner receipt time.")
            if receipt["publication_error"] is None and (
                artifacts["raw"] is None or receipt["raw_sha256"] != artifacts["raw"]["sha256"]
            ):
                raise ValueError("Runner receipt does not identify the bound raw bytes.")
            if receipt["publication_error"] is not None and receipt["raw_sha256"] is not None:
                raise ValueError("Failed raw publication cannot attest raw bytes.")
    except (OSError, ValueError, TypeError, RecursionError):
        receipt = None
        deviations.append("invalid_runner_exit_evidence")

    monitoring = None
    if monitor is not None and monitor.monitoring_id == context["monitoring_id"] and monitor_window is not None:
        monitoring = monitor.summarize(*monitor_window)
        state_now = monitor.state()
        if state_now.stop_reason:
            stops.append(state_now.stop_reason)
        try:
            artifacts["monitoring"] = _write_artifact(directory / "monitoring.json", {
                "monitoring_id": monitor.monitoring_id,
                "window": monitor_window, "summary": monitoring,
                "final_health": asdict(state_now),
                "samples": [_sample_record(sample) for sample in monitor.samples() if sample.slot < monitor_window[1]],
                "authorization_events": [
                    {key: event[key] for key in ("kind", "sequence", "case_id", "permit_id", "authorized_monotonic")}
                    for event in events if event["kind"] in ("permit_issued", "dispatch")
                ],
            }, store.results)
        except (OSError, ValueError):
            deviations.append("monitoring_publication_failure")
    elif not keyword:
        missing.append("monitoring")

    postflight_ok = False
    if isinstance(postflight, OfflinePreflight):
        try:
            # Reconciliation can happen after the context expires. It must not issue permits.
            postflight.verify_context(context)
            postflight_ok = asdict(postflight) == pending["model_evidence"]
        except ValueError:
            pass
    elif keyword:
        postflight_ok = postflight == pending["model_evidence"]
    if not postflight_ok:
        missing.append("matching_postflight")

    if receipt:
        stops.extend(reason for reason in [receipt["stop_reason"], *receipt["additional_stop_reasons"]] if reason)
        for field in ("execution_error", "restoration_error", "publication_error"):
            if receipt[field] is not None:
                deviations.append(f"runner_{field}")
    terminal = run["termination"] if run else None
    if interrupted or terminal == "interrupted" or (receipt and receipt["execution_error"] in (
        "KeyboardInterrupt", "CancelledError", "SystemExit",
    )):
        stops.insert(0, "external_stop")
    elif terminal or (receipt and receipt["execution_error"]):
        stops.append("runner_execution_failure")
    if not stops and exit_code not in (None, 0):
        if receipt and receipt["restoration_error"]:
            stops.append("runner_restoration_failure")
        elif receipt and receipt["publication_error"]:
            stops.append("runner_publication_failure")
        else:
            stops.append("runner_exit_failure")
    stops = list(dict.fromkeys(stops))
    structural = score["evaluation_eligibility"] if score else None
    consistent_raw = bool(run and (
        run["mode"] == ("keyword" if keyword else "llm")
        and run["model"] == (None if keyword else context["candidate"]["tag"])
        and run["dataset_sha256"] == context["dataset_sha256"]
        and run["git_commit"] == context["execution_commit"] and run["git_dirty"] is False
        and run["llm_config"] == context["effective_config"]
        and run["ollama_version"] == pending["model_evidence"]["ollama_version"]
        and datetime.fromisoformat(run["started_at_utc"]) >= datetime.fromisoformat(pending["created_at_utc"])
    ))
    transcript_matches = (
        len(rows) == len(outcomes) == len(dispatches) == CASE_COUNT
        and all(
            row["case_id"] == outcome["case_id"] == dispatch["case_id"]
            and dispatch["sequence"] == outcome["sequence"] == index
            and dispatch["permit_id"] == outcome["permit_id"]
            and {key: row[key] for key in _OUTCOME} == outcome["outcome"]
            for index, (row, outcome, dispatch) in enumerate(zip(rows, outcomes, dispatches), 1)
        )
    )
    if run and not consistent_raw:
        deviations.append("raw_context_mismatch")
    if structural and structural["status"] == "full_dataset_eligible" and not transcript_matches:
        deviations.append("raw_transcript_mismatch")
    if receipt and run and receipt["attempted_case_count"] != len(rows):
        deviations.append("runner_count_mismatch")
    if monitoring and (not monitoring["coverage_met"]
                       or calibration is not None and not calibration.coverage_met(monitoring["coverage"])):
        deviations.append("monitoring_coverage_below_threshold")
    complete = (
        not interrupted and exit_code == 0 and len(finish) == 1 and consistent_raw and transcript_matches
        and structural["status"] == "full_dataset_eligible" and receipt is not None
        and not missing and not deviations and not stops
    )
    status = ("complete" if complete else "interrupted" if "external_stop" in stops
              else "partial" if run and rows else "failed")
    return store.finalize(claim, {
        **pending, "status": status, "started_at_utc": run["started_at_utc"] if run else next(
            (event["utc"] for event in events if event["kind"] == "start"), None,
        ),
        "ended_at_utc": receipt["ended_at_utc"] if receipt else None, "reconciled_at_utc": utc_now(),
        "attempted_case_count": len(rows) if run else None,
        "observed_outcome_count": len(outcomes),
        "dispatch_count": len(dispatches), "finish_acknowledged": bool(finish),
        "stop_case": next((event["sequence"] for event in events if event["kind"] == "stop"),
                          len(rows) if terminal else None),
        "stop_reason": stops[0] if stops else None, "additional_stop_reasons": stops[1:],
        "runner_exit_status": exit_code, "runner_evidence": receipt,
        "artifacts": artifacts, "structural_eligibility": structural,
        "protocol_compliance": (
            {"status": "compliant", "reasons": []} if store.formal and status == "complete" else
            {"status": "ineligible", "reasons": ["execution_incomplete" if store.formal else
                                                "isolated_offline_verification"]}
        ),
        "missing_evidence": missing, "deviations": deviations,
    })

