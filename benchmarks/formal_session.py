"""Publish comparison evidence from an explicitly isolated offline session."""

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from benchmarks import compare_intent_runs as comparison
from benchmarks import formal_intent_run as formal
from benchmarks import run_intent_benchmark as runner
from benchmarks.formal_attempt_store import AttemptStore, ClaimError, OfflineGrant, attempt_dir, json_bytes, publish, raw_path, sha256, utc_now
from benchmarks.formal_calibration import load_calibration
from benchmarks.formal_coordinator import OfflineCoordinator, OfflinePreflight, _load, _reference, reconcile_attempt
from benchmarks.score_intents import APPROVED_SHA256
from benchmarks.validate_dataset import CASE_COUNT
from shared.config import LLMConfig


class OfflineSession:
    """Callers supply isolated observations and own the mocked child lifecycle."""

    def __init__(self, results, calibration_path, *, session_id, execution_commit, authorization_id,
                 environment, authorize):
        self.calibration = load_calibration(calibration_path)
        self.environment = json.loads(json_bytes(environment))
        self.calibration.verify_host(self.environment["host"])
        if sha256(comparison._PROTOCOL.read_bytes()) != formal.PROTOCOL_SHA256:
            raise ClaimError("Local frozen protocol fingerprint mismatch.")
        runner.load_approved_dataset()
        if not (comparison._id(session_id) and comparison._id(authorization_id)
                and comparison._hex(execution_commit, 40)):
            raise ClaimError("Invalid session identity.")
        self.index = {
            "schema_version": 1, "origin": "isolated_offline_verification", "session_id": session_id,
            "execution_commit": execution_commit, "authorization_id": authorization_id,
            "dataset_sha256": APPROVED_SHA256, "protocol_sha256": formal.PROTOCOL_SHA256,
            "calibration": None, "events": [],
        }
        self.authorize = authorize
        self.calibration_path = f"calibration/{session_id}-v1.json"
        self._verify("execution_authorization", session_id, authorization_id, {
            "calibration": self.calibration.sha256, "schedule": comparison.SCHEDULE,
            "environment": self.environment,
        })
        self.store = AttemptStore(results)
        path = self.store.results / self.calibration_path
        self.index["calibration"] = self._publish(path, self.calibration.payload)
        self.active = None
        self.blocked = False
        self.last_end = None

    def _verify(self, kind, item, authorization, scope, *, slot_id=None):
        index = self.index
        digest = sha256(json_bytes({**index, "scope": scope}))
        request = comparison.TrustRequest(
            kind, index["session_id"], index["execution_commit"], authorization, item, digest,
            ((self.calibration_path, self.calibration.sha256),), slot_id,
        )
        if self.authorize is None:
            raise comparison.MissingEvidence("Independent execution authorization is unavailable.")
        try:
            accepted = self.authorize(request)
        except (OSError, ValueError) as exc:
            raise comparison.MissingEvidence("Independent execution authorization is unavailable.") from exc
        if accepted is None:
            raise comparison.MissingEvidence("Independent execution authorization is unavailable.")
        if accepted is not True:
            raise comparison.EvidenceError("Independent execution authorization was rejected.")
        return request

    def _publish(self, path, payload):
        if path.resolve() != path:
            raise ClaimError("Evidence path redirects through a filesystem link.")
        path.parent.mkdir(parents=True, exist_ok=True)
        publish(path, payload)
        return _reference(path, payload, self.store.results)

    def _document(self, path, value):
        return self._publish(path, json_bytes(value))

    def _check_order(self, slot, replacement=None):
        prior = self.index["events"]
        position = len({event["slot_id"] for event in prior})
        if (self.blocked or self.active is not None
                or (replacement is None and comparison.SCHEDULE[position:position + 1] != (slot,))
                or (replacement is not None and (
                    not prior or prior[-1]["kind"] != "attempt" or prior[-1]["slot_id"] != slot
                    or prior[-1]["attempt_id"] != replacement
                    or prior[-1]["replacement"] is not None
                ))):
            raise ClaimError("Session is stopped or the requested slot is out of order.")

    def _probe(self, directory, probe_id, attempt, kind, rank, model, observe, *, binding=None, not_before=None):
        message, expected = comparison.COLD_PROBE if kind == "cold" else comparison.WARM_PROBES[rank - 1]
        self.blocked = True
        observed, log = observe(model, message)
        ref = self._publish(directory / f"{probe_id}.log", log)
        evidence = {
            **observed, "schema_version": 1, "session_id": self.index["session_id"], "probe_id": probe_id,
            "attempt_id": attempt, "kind": kind, "candidate": comparison._model(model), "message": message,
            "expected_intent": expected, "producer_log": ref,
        }
        doc = self._document(directory / f"{probe_id}.json", evidence)
        # Validate the published observation before the next request is allowed.
        reader = comparison._Reader(self.store.results)
        session = comparison._Session(reader, self.index, "", None, diagnostics=True)
        start, end, completion, _, _ = comparison._probe(
            session, doc, probe_id=probe_id, attempt_id=attempt, model=model, kind=kind, rank=rank,
            server=binding["server"] if binding else None, child=binding["child"] if binding else None,
        )
        if not_before is not None and start < not_before:
            raise ClaimError("Probe overlaps the previous operation or unloaded baseline.")
        self.blocked = completion != "confirmed"
        return doc, end

    def cold(self, slot, observe):
        self._check_order(slot)
        rank = comparison.COLD_IDS.index(slot) + 1
        directory = self.store.results / "formal" / self.index["session_id"] / "probes"
        evidence, self.last_end = self._probe(
            directory, slot, None, "cold", rank, comparison.COLD_MODELS[rank - 1], observe,
            not_before=self.last_end,
        )
        self.index["events"].append({"kind": "cold", "slot_id": slot, "evidence": evidence})

    def begin(self, context, grant, before, *, monitor=None, unloaded=None, resident=None, formal_window=None,
              anchor_utc=None, child=None, defer_runner=False):
        context, before = json.loads(json_bytes([context, before]))
        slot, attempt = context["slot_id"], context["attempt_id"]
        if not isinstance(grant, OfflineGrant) or grant.context_sha256 != sha256(json_bytes(context)):
            raise ClaimError("Missing context-bound offline authorization.")
        self._check_order(slot, grant.replaces)
        self.calibration.verify_context(context)
        if (grant.replaces is not None and (
                grant.cause not in ("interrupted", "operational_failure", "protocol_violation", "publication_failure")
                or not isinstance(grant.correction, str) or not grant.correction.strip()
        )):
            raise ClaimError("Replacement requires a frozen cause and an explicit correction.")
        for key in ("session_id", "execution_commit", "dataset_sha256", "protocol_sha256"):
            if context[key] != self.index[key]:
                raise ClaimError(f"Attempt {key} differs from session authorization.")
        if (grant.authorization_id.casefold() == self.index["authorization_id"].casefold()
                or datetime.now(UTC) >= formal.expires_at(context)):
            raise ClaimError("Attempt authorization is reused or expired.")
        model = formal.SLOTS.get(slot)
        before_at = comparison._boot_state(before, self.index, model, "preflight")
        if before_at > datetime.now(UTC):
            raise ClaimError("Preflight snapshot is in the future.")
        authorization = self._verify("replacement_execution_authorization" if grant.replaces else "attempt_execution_authorization",
                     attempt, grant.authorization_id, {"context": context, "grant": asdict(grant), "before": before},
                     slot_id=slot)
        if datetime.now(UTC) >= formal.expires_at(context):
            raise ClaimError("Attempt authorization expired during verification.")
        evidence = {
            "candidate": context["candidate"], "config": context["effective_config"],
            "execution_commit": context["execution_commit"], "git_status": "",
            "dataset_sha256": context["dataset_sha256"], "protocol_sha256": context["protocol_sha256"],
            "calibration_sha256": self.calibration.sha256, "monitoring_id": context["monitoring_id"],
            "ollama_version": before["ollama_version"],
        }
        coordinator = binding = None
        if model is not None and defer_runner:
            if (monitor is None or monitor.monitoring_id != context["monitoring_id"]
                    or before["server"] != asdict(monitor.server)):
                raise ClaimError("Preflight and monitoring identity differ.")
            claim = self.store.claim_attempt(context, grant, evidence)
        elif model is not None:
            for window in (unloaded, resident, formal_window):
                comparison._window(list(window), "monitor window")
            if (unloaded[1] - unloaded[0] != 10 or resident[1] - resident[0] < 3
                    or unloaded[1] > resident[0] or resident[1] != formal_window[0]):
                raise ClaimError("Monitoring windows are out of order.")
            if before["server"] != asdict(monitor.server):
                raise ClaimError("Preflight server does not match monitor.")
            binding = {
                "anchor": monitor.anchor, "anchor_utc": anchor_utc, "formal": formal_window,
                "unloaded": unloaded, "resident_baseline": resident,
                "adapter_instance": self.calibration.adapter_instance, "counter_paths": dict(self.calibration.counter_paths),
                "server": asdict(monitor.server), "child": asdict(child),
            }
            comparison._time(anchor_utc)
            if not comparison._is_child(binding["child"], binding["server"]):
                raise ClaimError("Inference child does not match preflight server.")
            preflight = OfflinePreflight(**{**evidence, "config": LLMConfig(**evidence["config"])})
            coordinator = OfflineCoordinator(
                self.store, context, grant, preflight, monitor, calibration=self.calibration, unloaded_end=unloaded[1],
            )
            claim = coordinator.claim
        else:
            claim = self.store.claim_attempt(context, grant, evidence)
        directory = attempt_dir(self.store.results, context)
        self.active = {
            "context": context, "grant": grant, "before": before, "evidence": evidence, "binding": binding,
            "authorization": authorization,
            "coordinator": coordinator, "claim": claim, "directory": directory, "warmups": [],
            "monitor": monitor, "deferred": defer_runner, "anchor_utc": anchor_utc, "unloaded": unloaded,
            "warmup_end": None,
        }
        try:
            self._document(directory / "preflight.json", before)
        except OSError:
            self.blocked = True
            raise

    def _bind_resident_runner(self, *, child, resident, formal_window, mapping):
        """Attach real resident evidence to the existing attempt after warm-up."""
        active = self.active
        if self.blocked or active is None or not active["deferred"] or len(active["warmups"]) != 3:
            raise ClaimError("Three completed warm-ups are required before binding the Runner.")
        monitor = active["monitor"]
        context = active["context"]
        unloaded = active["unloaded"]
        for window in (unloaded, resident, formal_window):
            comparison._window(list(window), "monitor window")
        anchor_utc = active["anchor_utc"]
        if (unloaded[1] - unloaded[0] != 10 or resident[1] - resident[0] < 3
                or resident[1] != formal_window[0] or unloaded[1] > resident[0]
                or active["warmup_end"] > comparison._time(anchor_utc) + timedelta(seconds=resident[0])
                or not comparison._is_child(asdict(child), asdict(monitor.server))
                or monitor.baseline(resident[1], resident=True) is None):
            raise ClaimError("Resident baseline or inference child is not verified.")
        luid = mapping["current_luid"]
        preflight = OfflinePreflight(**{**active["evidence"], "config": LLMConfig(**context["effective_config"])})
        active["coordinator"] = OfflineCoordinator(
            self.store, context, active["grant"], preflight, monitor, calibration=self.calibration,
            unloaded_end=unloaded[1], claim=active["claim"], adapter_luid=luid,
        )
        active["binding"] = {
            "anchor": monitor.anchor, "anchor_utc": anchor_utc, "formal": formal_window,
            "unloaded": unloaded, "resident_baseline": resident, "server": asdict(monitor.server),
            "child": asdict(child), "adapter_instance": f"luid_{luid}_phys_0", "counter_paths": mapping["paths"],
        }

    def _check_preflight(self, active):
        data, _ = _load(active["directory"] / "preflight.json", self.store.results)
        if data != json_bytes(active["before"]) or datetime.now(UTC) >= formal.expires_at(active["context"]):
            self.blocked = True
            raise ClaimError("Preflight evidence changed or authorization expired.")

    def warmup(self, observe):
        active = self.active
        if (self.blocked or active is None or active["monitor"] is None
                or len(active["warmups"]) >= 3):
            raise ClaimError("No warm-up is authorized.")
        self._check_preflight(active)
        monitor = active["monitor"]
        health = monitor.state()
        transition_healthy = (
            active["deferred"] and not health.stop_reason and not health.paused
            and health.last_valid_sample is not None and monitor.clock() - health.last_valid_sample <= 2
        )
        if not health.permits_allowed and not transition_healthy:
            self.blocked = True
            raise ClaimError("Warm-up authorization expired or monitoring stopped.")
        context = active["context"]
        rank = len(active["warmups"]) + 1
        attempt = context["attempt_id"]
        binding = active["binding"]
        if active["deferred"]:
            binding = {"anchor_utc": active["anchor_utc"], "unloaded": active["unloaded"]}
            if self.calibration.unloaded_baseline(active["monitor"], binding["unloaded"][1]) is None:
                self.blocked = True
                raise ClaimError("The unloaded baseline is not verified.")
        if self.last_end is None or datetime.now(UTC) < self.last_end:
            raise ClaimError("Preceding slot completion is missing or has not occurred.")
        not_before = active["warmup_end"] or max(
            self.last_end,
            comparison._time(active["before"]["checked_at_utc"]),
            comparison._time(binding["anchor_utc"]) + timedelta(seconds=binding["unloaded"][1]),
        )
        ref, ended = self._probe(active["directory"], f"{attempt}-warmup-{rank}", attempt, "warmup", rank,
                                 formal.SLOTS[context["slot_id"]], observe, binding=None if active["deferred"] else binding, not_before=not_before)
        if not active["deferred"] and ended > comparison._time(binding["anchor_utc"]) + timedelta(seconds=binding["resident_baseline"][0]):
            self.blocked = True
            raise ClaimError("Warm-up overlaps the resident baseline.")
        active["warmup_end"] = ended
        active["warmups"].append(ref)

    def coordinator(self):
        active = self.active
        if (self.blocked or active is None or len(active["warmups"]) != 3
                or active["coordinator"] is None):
            raise ClaimError("Runner launch requires completed warm-ups.")
        self._check_preflight(active)
        peer = active["coordinator"]
        resident_end = active["binding"]["resident_baseline"][1]
        if (datetime.now(UTC) >= formal.expires_at(peer.context) or not peer.monitor.state().permits_allowed
                or peer.monitor.clock() < peer.monitor.anchor + active["binding"]["formal"][0]
                or peer.monitor.baseline(resident_end, resident=True) is None):
            raise ClaimError("Runner launch requires valid monitoring and unexpired authorization.")
        return peer

    def run_keyword(self):
        active = self.active
        if self.blocked or active is None or active["context"]["slot_id"] != comparison.KEYWORD:
            raise ClaimError("No keyword slot is authorized.")
        self._check_preflight(active)
        return runner.run_offline_keyword(self.store, active["claim"], active["context"])

    def serve_runner(self, channel):
        """Drive one authenticated offline peer. The caller owns the child and channel."""
        peer = self.coordinator()
        try:
            while True:
                response = peer.serve_once(channel)
                if response["status"] == "stop" or response["kind"] == "finish":
                    return response
        finally:
            if not peer.finished:
                # Require reconciliation before any subsequent slot can start.
                self.blocked = True

    def recover_active(self, *, confirm_owner_stopped, producer_log):
        """Reconcile a reserved attempt after independently confirmed writer exit."""
        if self.active is None:
            raise ClaimError("No attempt to recover.")
        self.blocked = True
        recovered = self.store.recover(self.active["context"]["attempt_id"], confirm_owner_stopped=confirm_owner_stopped)
        if isinstance(recovered, Path):
            path = recovered
        else:
            path = reconcile_attempt(self.store, recovered, calibration=self.calibration)
        return self._seal_attempt(path, None, producer_log=producer_log)

    def finish(self, after, *, exit_code, producer_log, **observations):
        active = self.active
        if active is None:
            raise ClaimError("No attempt to reconcile.")
        context, directory = (active[k] for k in ("context", "directory"))
        coordinator, binding = active["coordinator"], active["binding"]
        model = formal.SLOTS.get(context["slot_id"])
        postflight = None
        try:
            after_at = comparison._boot_state(after, self.index, model, "postflight")
            preflight_bytes, _ = _load(directory / "preflight.json", self.store.results)
            if (preflight_bytes == json_bytes(active["before"]) and after_at <= datetime.now(UTC)
                    and after["server"] == active["before"]["server"]
                    and after["ollama_version"] == active["before"]["ollama_version"]):
                postflight = active["evidence"]
                if model is not None:
                    postflight = OfflinePreflight(**{**postflight, "config": LLMConfig(**postflight["config"])})
        except (comparison.EvidenceError, KeyError, TypeError, OSError):
            pass
        path = reconcile_attempt(
            self.store, active["claim"], exit_code=exit_code, monitor=coordinator.monitor if coordinator else None,
            monitor_window=binding["formal"] if binding else None, postflight=postflight, calibration=self.calibration,
        )
        return self._seal_attempt(path, after, producer_log=producer_log, **observations)

    def _seal_attempt(self, path, after, *, producer_log, backend=None, context_length=None, offloaded_layers=None,
                      size_vram=None, runtime_faults=(), drains=()):
        active = self.active
        context, grant, directory = (active[k] for k in ("context", "grant", "directory"))
        coordinator, binding = active["coordinator"], active["binding"]
        data, manifest = _load(path, self.store.results)
        final = json.loads(data)
        if coordinator is not None and (coordinator.in_flight or coordinator.drain_required
                                        or "server_drain_unconfirmed" in [final["stop_reason"], *final["additional_stop_reasons"]]):
            self.blocked = True
        self.last_end = comparison._time(final["ended_at_utc"]) if final["ended_at_utc"] else None
        if coordinator is not None and (final["runner_exit_status"] is None
                                        or final["dispatch_count"] != final["observed_outcome_count"]):
            self.blocked = True
        _, pending = _load(directory / "pending.json", self.store.results)
        replacement = {k: getattr(grant, k) for k in ("replaces", "cause", "correction")} if grant.replaces else None
        event = {
            "kind": "attempt", "slot_id": context["slot_id"], "attempt_id": context["attempt_id"],
            "authorization_id": grant.authorization_id, "replacement": replacement, "pending": pending,
            "manifest": manifest, "provenance": None, "warmups": active["warmups"],
        }
        try:
            log = self._publish(directory / "producer.log", producer_log)
            event["provenance"] = self._document(directory / "provenance.json", {
                "schema_version": 1, "session_id": context["session_id"], "slot_id": context["slot_id"],
                "attempt_id": context["attempt_id"], "authorization_id": grant.authorization_id,
                "calibration_thresholds": dict(self.calibration.thresholds), "before": active["before"], "after": after,
                "environment": self.environment, "monitoring": binding, "backend": backend, "context_length": context_length,
                "offloaded_layers": offloaded_layers, "size_vram": size_vram, "runtime_faults": list(runtime_faults),
                "drains": list(drains), "producer_log": log,
            })
        except BaseException:
            self.blocked = True
            raise
        finally:
            self.index["events"].append(event)
            self.active = None
        return final

    def publish_index(self):
        if self.active is not None:
            raise ClaimError("Reconcile the active attempt before publishing the session index.")
        path = self.store.results / f"{self.index['session_id']}-index.json"
        self._document(path, self.index)
        return path
