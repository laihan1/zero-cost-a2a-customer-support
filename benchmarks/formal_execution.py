"""Formal session orchestration for the protected Authority runtime.

The Authority supplies native environment observations and model preparation.
Execution grants are consumed here; issuance and independent review are separate.
"""

import asyncio
import os
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import monotonic

from benchmarks import compare_intent_runs as comparison
from benchmarks import run_intent_benchmark as runner
from benchmarks import formal_intent_run as formal
from benchmarks.formal_attempt_store import AttemptStore, ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority_operator import AuthorityOperator
from benchmarks.formal_calibration import load_calibration
from benchmarks.formal_coordinator import reconcile_attempt
from benchmarks.formal_independent_monitoring import AuthorityMonitoring
from benchmarks.formal_launcher import FormalIndexProducer, seal_formal_evidence
from benchmarks.formal_scope import formal_attempt_scope_bytes
from benchmarks.formal_session import OfflineSession
from benchmarks.formal_transport import launch_runner
from benchmarks.formal_windows_runner import WindowsRunner


class ProtectedSession(OfflineSession):
    """One frozen schedule under a pre-approved, ACL-verified runtime."""

    def __init__(self, ledger, results, calibration_path, grant, *, environment, runtime,
                 runtime_hashes, mapping_verifier):
        if os.name != "nt":
            raise ClaimError("Protected execution requires Windows.")
        runtime = Path(runtime)
        protected = ledger.path.parent
        root = Path("C:/A2A-Benchmark")
        results = Path(results)
        if (runtime.resolve(strict=True) != runtime or runtime.parent != root / "trusted"
                or results.resolve(strict=True) != results or not results.is_relative_to(root / "raw")
                or not protected.is_relative_to(root / "protected")):
            raise ClaimError("Protected execution requires the approved Windows directory boundaries.")
        self.runtime = runtime
        self.runtime_hashes = dict(runtime_hashes)
        self.ledger = ledger
        self.grant = grant
        self.mapping_verifier = mapping_verifier
        self.calibration = load_calibration(calibration_path)
        self.environment = comparison._strict_json(json_bytes(environment), "Authority environment")
        self.calibration.verify_host(environment["host"])
        if runner.REPO_ROOT != runtime / "app":
            raise ClaimError("The Authority must run from the approved staged checkout.")
        self._check_checkout(grant.execution_commit)
        runner.load_approved_dataset()
        self.producer = FormalIndexProducer(ledger, results, grant, self.calibration,
                                            mapping_verifier=mapping_verifier, environment=environment,
                                            runtime_hashes=self.runtime_hashes)
        self.index = comparison._index_document(self.producer._draft_bytes)
        self.calibration_path = self.index["calibration"]["path"]
        self.store = AttemptStore(results, protected_state=protected)
        self.active = None
        self.blocked = False
        self.last_end = None
        self._schedule_lock = Lock()

    def _trusted_file(self, relative):
        path = self.runtime / relative
        if (path.resolve(strict=True) != path or not path.is_file()
                or sha256(path.read_bytes()) != self.runtime_hashes.get(relative)):
            raise ClaimError("Staged runtime executable or worker fingerprint mismatch.")
        return path

    def _check_checkout(self, expected):
        git = self._trusted_file("git/cmd/git.exe")
        for args, value in ((("rev-parse", "HEAD"), expected),
                            (("status", "--porcelain", "--untracked-files=normal"), "")):
            actual = subprocess.check_output([str(git), *args], cwd=self.runtime / "app",
                                             encoding="utf-8", timeout=5).strip()
            if actual != value:
                raise ClaimError("Approved checkout changed.")

    def _verify(self, kind, item, authorization, scope, *, slot_id=None):
        request = comparison.TrustRequest(
            kind, self.grant.session_id, self.grant.execution_commit, authorization, item,
            sha256(formal_attempt_scope_bytes(self.index, **scope)),
            ((self.calibration_path, self.calibration.sha256),), slot_id,
            self.grant.mapping_supplement_sha256, self.grant.mapping_proposal_sha256,
        )
        until = formal.expires_at(scope["context"])
        if (not self.ledger.formal_grant_covers(self.grant, until)
                or not self.ledger.consume_formal_attempt(request, until)):
            raise ClaimError("Formal attempt authorization is missing, expired or replayed.")
        return request

    def _run_worker(self, password):
        peer = self.coordinator()
        active = self.active
        self._check_checkout(peer.context["execution_commit"])
        executable = self._trusted_file("python.exe")
        self._trusted_file("app/benchmarks/formal_worker.py")
        self._trusted_file("authority.sid")
        git = self._trusted_file("git/cmd/git.exe")
        if not self.ledger.admit_launch(active["authorization"]):
            raise ClaimError("The attempt has no unused launch admission.")
        path = active["directory"] / "runner-context.json"
        publish(path, json_bytes(peer.context))
        system = Path(os.environ["SystemRoot"]).resolve(strict=True)
        env = {"SystemRoot": str(system), "WINDIR": str(system), "PATH": str(system / "System32"),
               "PATHEXT": ".EXE"}
        argv = [str(executable), "-I", "-B", "-m", "benchmarks.formal_worker",
                str(path), str(self.store.results), str(git)]
        observed = {}

        def verify(child, connection):
            identity = child.identify(connection)
            observed.update(identity)
            self._native_record("process", peer.context, identity)

        active["launch_requested"] = True
        with launch_runner(argv, peer.context, env=env, cwd=self.runtime, timeout=15,
                           spawn=lambda args, **options: WindowsRunner.spawn(args, password=password, **options),
                           verify_peer=verify) as (channel, child):
            try:
                self.serve_runner(channel)
            except Exception:
                self.blocked = True
                channel.close()
            code = child.wait(timeout=10)
            self._native_record("exit", peer.context, {"process": observed, "exit_code": code})
            active["exit_code"] = code
        return code

    def _native_record(self, kind, context, data):
        name = f"formal-{kind}-{sha256(json_bytes(context))}.json"
        publish(self.ledger.path.parent / name, json_bytes({
            "origin": "authority_native_runner", "context": context, "observation": data,
        }))

    def _prepare_attempt(self, context, grant, before, monitor, anchor_utc, unloaded):
        self.begin(context, grant, before, monitor=monitor, anchor_utc=anchor_utc,
                   unloaded=unloaded, defer_runner=monitor is not None)

    def dataset_snapshot(self):
        return runner.load_approved_dataset()

    def _observe_probe(self, operator, model, message):
        # Environment and residency are acquired by the Authority before the
        # harness sends the only classifier call for this probe.
        before = operator.before_probe(model)
        digest = formal.MODELS[model][1]
        rank = len(self.active["warmups"]) + 1 if self.active else 1
        expected = [] if rank == 1 else [digest]
        if before["resident_before"] != expected or before["prior_request_ended"] is not True:
            raise ClaimError("Probe residency or previous request completion is unverified.")
        if rank == 1:
            comparison._stabilization(comparison._strict_json(
                json_bytes(before["stabilization"]), "stabilization",
            ))
        now = datetime.now(UTC)
        if not self.ledger.formal_grant_covers(self.grant, now):
            raise ClaimError("The formal session grant expired before probe dispatch.")
        if self.last_end is None or now < self.last_end:
            raise ClaimError("The preceding operation has no verified completion boundary.")
        if self.active:
            active = self.active
            health = active["monitor"].state()
            if (now >= formal.expires_at(active["context"]) or health.stop_reason or health.paused
                    or health.last_valid_sample is None
                    or active["monitor"].clock() - health.last_valid_sample > 2):
                raise ClaimError("Warm-up authorization or monitoring became invalid before dispatch.")
        probe = self.active["context"] if self.active else {"session_id": self.grant.session_id}
        dispatch = {"context": probe, "model": model, "rank": rank, "sequence": len(self.index["events"])}
        self._native_record("probe-dispatch", dispatch, before)
        if self.active:
            self.active["prelaunch_stop"] = "server_drain_unconfirmed"
        values = {**formal.FIXED_SETTINGS, "model": model}
        settings = {
            "LLM_ENABLED": "true" if values["enabled"] else "false",
            **{f"LLM_{key.upper()}": str(value).lower() if isinstance(value, bool) else str(value)
               for key, value in values.items() if key != "enabled"},
        }
        previous = {key: os.environ.get(key) for key in settings}
        started, start = datetime.now(UTC), monotonic()
        intent = category = None
        try:
            os.environ.update(settings)
            try:
                intent = asyncio.run(runner.classify_with_deadline(message, values["timeout"]))
            except runner.ClassificationDeadlineExpired:
                category = "classification_deadline"
            except tuple(runner.ERROR_CATEGORIES) as error:
                category = runner.ERROR_CATEGORIES[type(error)]
        finally:
            runner.restore_environment(previous)
        elapsed = 1000 * (monotonic() - start)
        ended = datetime.now(UTC)
        if category is not None:
            # No live per-request drain verifier is approved. Do not poll or
            # switch the model. Preserve the failed call within the ceiling.
            after = {"child": None, "resident_after": []}
            completion = "unconfirmed"
        else:
            after = operator.after_probe(model, before, started, ended)
            ended = datetime.now(UTC)
            completion = "confirmed"
        outcome = {
            **before, **after, "predicted_intent": intent, "error_category": category,
            "started_at_utc": started.isoformat(), "ended_at_utc": ended.isoformat(),
            "latency_ms": elapsed, "completion": completion, "drain": None,
        }
        self._native_record("probe-outcome", dispatch, {
            "outcome": outcome, "stop_reason": "server_drain_unconfirmed" if category else None,
        })
        if category is None and self.active:
            self.active.pop("prelaunch_stop", None)
        return outcome, json_bytes(dispatch)

    def run_schedule(self, *, password, **authority_options):
        """Drive the frozen schedule using independently acquired Authority observations.

        The operator implements local model management and observation in the
        Authority process. No execution grant is created by this entry point.
        """
        operator = AuthorityOperator(self, **authority_options)
        if not self._schedule_lock.acquire(blocking=False):
            raise ClaimError("The session already has an execution owner.")
        try:
            if self.blocked or self.index["events"] or self.active is not None:
                raise ClaimError("Formal sessions cannot be resumed or replayed.")
            for slot in comparison.SCHEDULE:
                if self.blocked:
                    break
                self._check_checkout(self.index["execution_commit"])
                if slot in comparison.COLD_IDS:
                    if not self.ledger.admit_cold_probe(self.grant, slot):
                        raise ClaimError("Cold probe admission was rejected.")
                    model = comparison.COLD_MODELS[comparison.COLD_IDS.index(slot)]
                    with operator.cold_observation(slot, model):
                        self.cold(slot, lambda model, message: self._observe_probe(operator, model, message))
                    continue
                context, grant, before = operator.attempt(slot)
                if context["slot_id"] != slot or grant.replaces is not None:
                    raise ClaimError("Unexpected slot or unplanned replacement.")
                if slot == comparison.KEYWORD:
                    self.begin(context, grant, before)
                    code = self.run_keyword()
                    self._check_checkout(self.index["execution_commit"])
                    after, evidence = operator.finish(slot)
                    final = self.finish(after, exit_code=code, **evidence)
                else:
                    final = self._run_llm_slot(operator, context, grant, before, password)
                if final["status"] != "complete":
                    self.blocked = True
            return self.publish_index()
        except BaseException as error:
            self.blocked = True
            try:
                self._preserve_failure(error)
            except Exception as reconcile_error:
                error.add_note(f"Evidence reconciliation failed: {type(reconcile_error).__name__}")
            raise
        finally:
            self._schedule_lock.release()

    def _run_llm_slot(self, operator, context, grant, before, password):
        monitor, anchor_utc, unloaded, sampler = operator.monitor(context, before)
        if type(monitor) is not AuthorityMonitoring or self.producer.mapping is None:
            raise ClaimError("An independently admitted mapped sampler is required.")
        self._prepare_attempt(context, grant, before, monitor, anchor_utc, unloaded)
        request = self.active["authorization"]
        with monitor.collect(ledger=self.ledger, request=request, context=context,
                             calibration=self.calibration, formal_collection=True, **sampler):
            try:
                operator.await_unloaded(context, monitor, unloaded)
                for _ in comparison.WARM_PROBES:
                    self.warmup(lambda model, message: self._observe_probe(operator, model, message))
                child, resident, window, runtime = operator.resident(context, monitor)
                mapping = self.mapping_verifier(self.index["mapping_binding"], self.calibration)
                if any(mapping.get(k) != v for k, v in self.index["mapping_binding"].items()):
                    raise ClaimError("GPU mapping changed during preparation.")
                luid = mapping["current_luid"]
                self.calibration.verify_runtime(
                    runtime, model=context["candidate"]["tag"], server=monitor.server, child=child,
                    verified_mapping={"instance": f"luid_{luid}_phys_0", "paths": mapping["paths"],
                                      "dxgi": [{"luid": luid}]},
                )
                if runtime.get("context_length") != context["effective_config"]["num_ctx"]:
                    raise ClaimError("Actual inference context differs from the frozen configuration.")
                self._bind_resident_runner(child=child, resident=resident, formal_window=window, mapping=mapping)
                code = self._run_worker(password)
                if self.blocked or self.active["coordinator"].stop_reason:
                    # The listener may still be executing an uncertain dispatch.
                    # Preserve evidence without postflight residency polling.
                    self.active["binding"]["formal"] = (
                        window[0], max(window[0] + 1, operator.last_slot(monitor)),
                    )
                    return self.finish(None, exit_code=code, producer_log=b"Authority stopped the attempt.")
                after, evidence = operator.finish(context["slot_id"])
                self._check_checkout(context["execution_commit"])
                end = operator.formal_end(context, monitor)
                self.active["binding"]["formal"] = (window[0], end)
                return self.finish(after, exit_code=code, **evidence)
            except BaseException:
                self.blocked = True
                raise

    def _preserve_failure(self, error):
        active = self.active
        if active is not None:
            context = active["context"]
            self._native_record("session-stop", context, {"error": type(error).__name__})
            if not active.get("launch_requested") or "exit_code" in active:
                path = reconcile_attempt(
                    self.store, active["claim"], exit_code=active.get("exit_code"),
                    verified_unlaunched=not active.get("launch_requested"),
                    prelaunch_stop=active.get("prelaunch_stop"),
                )
                self._seal_attempt(path, None, producer_log=type(error).__name__.encode("ascii"))
        # Preserve the known prefix even if the last native writer could not
        # be reconciled. The pending attempt and protected journal stay intact.
        self.producer.publish_index(self.index["events"])

    def publish_index(self):
        if self.active is not None:
            raise ClaimError("Reconcile the active attempt before indexing it.")
        return self.producer.publish_index(self.index["events"])

    def archive(self, index_name, expected_index_sha256):
        """A separate operator must first record the independent exact-index reviews."""
        return seal_formal_evidence(self.ledger, self.store.results, index_name,
                                    expected_index_sha256=expected_index_sha256,
                                    mapping_verifier=self.mapping_verifier)
