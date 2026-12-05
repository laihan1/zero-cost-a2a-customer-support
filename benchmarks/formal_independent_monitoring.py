"""Authority-owned continuous collection for isolated simulated execution."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime
import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from benchmarks.compare_intent_runs import _Reader, _same_json, _strict_json
from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_coordinator import _sample_record
from benchmarks.formal_gpu_mapping import review_supplement
from benchmarks.formal_monitor import GIB, MANDATORY, ResourceMonitor, _measurement, _number, _utc
from benchmarks.formal_sampler_admission import start_supplemented_sampler
from benchmarks.formal_windows_runner import WindowsRunner


_ORIGIN = "isolated_offline_verification"
_RECHECK_SECONDS = 1
_MAX_REVIEW_AGE = 3


class AuthorityMonitoring(ResourceMonitor):
    """One sampler and one mapping watchdog for a single isolated attempt."""

    _grant_kind = "attempt_execution_authorization"
    _origin = _ORIGIN
    _formal_collection = False

    def __init__(self, **options):
        super().__init__(**options)
        self._closing = Event()
        self._sampler = None
        self._used = False
        self._last_mapping_review = None
        self._mapping_checks = []
        self._mapping_expiry = None
        self._mapping_binding = None
        self._collection_context = None
        self._terminal = None
        self.evidence = None

    def _finalize_slot(self, slot):
        super()._finalize_slot(slot)
        if self._missing and not self._formal_collection:
            self._latch("monitoring_failure", "required_sample_missing_or_invalid")

    def rejected_frame(self, reason):
        with self._lock:
            super().rejected_frame(reason)
            if not self._formal_collection:
                self._latch("monitoring_failure", "sampler_frame_rejected")

    def ingest(self, frame):
        with self._lock:
            if self._closing.is_set():
                return None
            result = super().ingest(frame)
            if result is None and not self._formal_collection:
                self._latch("monitoring_failure", "sampler_frame_rejected")
            return result

    def state(self):
        with self._lock:
            if self._terminal is not None:
                return replace(self._terminal, ready=False, stop_reason=self._stop, details=tuple(self._details))
            if self._sampler is not None and not self._closing.is_set():
                if self._sampler.returncode is not None:
                    self._latch("monitoring_failure", "sampler_exited")
                if monotonic() - self._last_mapping_review >= _MAX_REVIEW_AGE:
                    self._latch("monitoring_failure", "mapping_review_stale")
                if datetime.now(UTC) >= self._mapping_expiry:
                    self._latch("monitoring_failure", "mapping_expired")
            status = super().state()
            if self._sampler is None or self._closing.is_set():
                return replace(status, ready=False)
            return status

    def _review(self, review, observe_current):
        started = monotonic()
        current = json.loads(json_bytes(observe_current()))
        approved = review(current)
        expiry = datetime.fromisoformat(approved["expires_at_utc"])
        checked = monotonic()
        if (f"RX7600XT-DXGI-{approved['current_luid']}" != self.adapter_id
                or expiry.utcoffset() != UTC.utcoffset(None) or expiry <= datetime.now(UTC)
                or checked - started >= _MAX_REVIEW_AGE):
            raise ClaimError("Authority mapping identity or freshness failed.")
        with self._lock:
            if not self._closing.is_set():
                if self._last_mapping_review is not None and checked - self._last_mapping_review >= _MAX_REVIEW_AGE:
                    raise ClaimError("Authority mapping review continuity was lost.")
                self._last_mapping_review = started
                self._mapping_expiry = expiry
                self._mapping_checks.append({"started_monotonic": started, "checked_monotonic": checked,
                                             "utc": datetime.now(UTC).isoformat(), "current": current})
        return current

    def _watch_mapping(self, review, observe_current):
        while not self._closing.wait(_RECHECK_SECONDS):
            if self.state().stop_reason:
                return
            try:
                self._review(review, observe_current)
            except Exception:
                self.sampler_failed("mapping_revalidation_failed")
                return

    @contextmanager
    def collect(self, *, ledger, request, context, calibration, observe_current, config_path,
                sampler_path, sampler_sha256, approval_root, proposal_root, approval_sha256,
                formal_collection=False, formal_child_executable=None):
        """Start the admitted sampler and seal its terminal Authority observation."""
        if (not isinstance(ledger, AuthorityLedger) or request.kind != self._grant_kind
                or request.session_id != context["session_id"] or request.item_id != context["attempt_id"]
                or request.slot_id != context["slot_id"] or request.execution_commit != context["execution_commit"]
                or context["monitoring_id"] != self.monitoring_id
                or context["calibration_sha256"] != calibration.sha256):
            raise ClaimError("Monitoring requires an exact isolated attempt and Authority grant.")
        if formal_collection:
            if (type(self) is not AuthorityMonitoring or not formal_child_executable
                    or ledger.is_isolated(request.session_id)):
                raise ClaimError("Formal collection requires an exact child image and a non-isolated Authority session.")
            self._formal_collection = True
            self._origin = "authority_formal_monitoring"
        protected = ledger.path.parent
        paths = [Path(path) for path in (config_path, sampler_path, approval_root, proposal_root)]
        if any(path.resolve() != path or not path.is_relative_to(protected) for path in paths):
            raise ClaimError("Monitoring inputs must reside under the protected Authority root.")
        context = json.loads(json_bytes(context))
        binding = {"supplement_sha256": request.mapping_supplement_sha256,
                   "proposal_sha256": request.mapping_proposal_sha256}
        with self._lock:
            if self._used:
                raise ClaimError("The monitoring lifecycle cannot be restarted.")
            self._used = True
            self._mapping_binding = binding
            self._collection_context = context

        def review(current):
            return review_supplement(approval_root, proposal_root, approval_sha256=approval_sha256,
                                     calibration=calibration, current=current, **binding)

        worker = Thread(target=self._watch_mapping, args=(review, observe_current),
                        name="authority-mapping-watchdog", daemon=True)
        try:
            current = self._review(review, observe_current)
            sampler = start_supplemented_sampler(
                ledger=ledger, request=request, monitor=self, config_path=config_path, sampler_path=sampler_path,
                sampler_sha256=sampler_sha256, approval_root=approval_root, proposal_root=proposal_root,
                approval_sha256=approval_sha256, calibration=calibration, current=current,
                **({"formal_child_executable": formal_child_executable} if formal_collection else {}),
            )
            with self._lock:
                self._sampler = sampler
            worker.start()
            yield self
        except BaseException:
            self.sampler_failed("authority_collection_interrupted")
            raise
        finally:
            with self._lock:
                terminal = self.state()
                self._terminal = terminal
                self._closing.set()
            prefix = ("formal" if self._formal_collection else
                      "isolated" if self._origin == _ORIGIN else "diagnostic")
            name = f"{prefix}-monitor-{sha256(json_bytes(context))}.json"
            snapshot = None
            try:
                if self._sampler is not None:
                    ownership = {"session_id": request.session_id, "attempt_id": request.item_id,
                                 "authorization_id": request.authorization_id,
                                 "monitoring_id": self.monitoring_id,
                                 "stop_path": str(Path(config_path).with_suffix(".stop"))}
                    before = {
                        "origin": self._origin, "context": context, "owner": ownership,
                        "sampler_identity": self._sampler.identity,
                        "captured_utc": datetime.now(UTC).isoformat(), "health": asdict(terminal),
                        "samples": [_sample_record(sample) for sample in self.samples()],
                        "mapping_checks": deepcopy(self._mapping_checks),
                    }
                    if self._origin == "live_diagnostic_observation":
                        before["observed_children"] = self.child_observations()
                        before["supplemental_observations"] = self.supplemental_observations()
                    path = protected / name.replace(".json", "-before-cleanup.json")
                    data = json_bytes(before)
                    try:
                        publish(path, data)
                    except Exception:
                        self.sampler_failed("sampler_pre_cleanup_evidence_failed")
                        self._sampler.close_owned(ownership, None, None)
                        raise
                    snapshot = {"path": path.name, "size_bytes": len(data), "sha256": sha256(data)}
                    self._sampler.close_owned(ownership, path, snapshot["sha256"])
            except Exception:
                self.sampler_failed("sampler_cleanup_failed")
                raise
            finally:
                if worker.ident is not None:
                    worker.join(_MAX_REVIEW_AGE)
                    if worker.is_alive():
                        self.sampler_failed("mapping_watchdog_cleanup_incomplete")
                current_status = self.state()
                document = {
                    "origin": self._origin, "context": context, "mapping_binding": binding,
                    "approval_sha256": approval_sha256, "sampler_sha256": sampler_sha256,
                    "sampler_pid": None if self._sampler is None else self._sampler.pid,
                    "sampler_exit_code": None if self._sampler is None or self._sampler.cleanup is None
                    else self._sampler.cleanup["exit_code"],
                    "pre_cleanup": snapshot,
                    "sampler_cleanup": None if self._sampler is None else self._sampler.cleanup,
                    "server": asdict(self.server), "adapter_id": self.adapter_id, "anchor": self.anchor,
                    "mapping_checks": self._mapping_checks,
                    "final_health": asdict(current_status if current_status.stop_reason else terminal),
                    "samples": [_sample_record(sample) for sample in self.samples()],
                }
                if self._origin == "live_diagnostic_observation":
                    document["context_sha256"] = sha256(json_bytes(context))
                    document["observed_children"] = self.child_observations()
                    document["supplemental_observations"] = self.supplemental_observations()
                payload = json_bytes(document)
                publish(protected / name, payload)
                self.evidence = {"path": name, "size_bytes": len(payload), "sha256": sha256(payload)}


class DiagnosticMonitoring(AuthorityMonitoring):
    """Monitor a single cold diagnostic transition without issuing formal permits."""

    _grant_kind = "live_diagnostic_monitor_authorization"
    _origin = "live_diagnostic_observation"

    def __init__(self, **options):
        super().__init__(**options)
        self._children = {}
        self._supplemental = {}
        self._formal_identity_checked_at = {}
        self._handles = None
        self._retained = {}
        self._dispatch_blocked = False

    def block_diagnostic_dispatch(self):
        with self._lock:
            self._dispatch_blocked = True

    @contextmanager
    def collect(self, **options):
        try:
            with ExitStack() as self._handles:
                with super().collect(**options):
                    yield self
        finally:
            self._retained.clear()
            self._handles = None

    def ingest(self, frame):
        if isinstance(frame, dict) and frame.get("kind") == "diagnostic_supplement":
            return self._ingest_supplement(frame)
        if not isinstance(frame, dict) or frame.get("child_status") not in ("absent", "ok"):
            self.sampler_failed("diagnostic_child_identity_unavailable")
        with self._lock:
            sample = super().ingest(frame)
            if sample is not None and sample.child is not None:
                child = sample.child
                if child not in self._children:
                    if any(seen.pid == child.pid for seen in self._children):
                        self.sampler_failed("diagnostic_child_pid_reused")
                    self._children[child] = None
                if self._children[child] is None:
                    try:
                        with WindowsRunner.existing(child.pid) as handle:
                            native = handle.observe()
                    except (ClaimError, OSError):
                        return sample
                    if any(native[key] != value for key, value in asdict(child).items()):
                        self.sampler_failed("diagnostic_child_native_identity_changed")
                    else:
                        self._children[child] = native
                if self._children[child] is not None:
                    self._formal_identity_checked_at[sample.slot] = self.clock()
            return sample

    def child_observations(self):
        with self._lock:
            return [{"sampler_identity": asdict(child), "native_identity": None if native is None else dict(native),
                     "role": "unclassified"} for child, native in self._children.items()]

    def supplemental_observations(self):
        with self._lock:
            return deepcopy(list(self._supplemental.values()))

    def _check_retained(self, identity, *, required=True):
        process = self._retained.get(identity)
        try:
            if process is None:
                with ExitStack() as new_handle:
                    process = new_handle.enter_context(WindowsRunner.existing(identity.pid))
                    native = process.observe()
                    if any(native[key] != value for key, value in asdict(identity).items()):
                        self.sampler_failed("diagnostic_supplement_identity_changed")
                        return False
                    self._handles.enter_context(new_handle.pop_all())
                self._retained[identity] = process
        except (OSError, ClaimError):
            if required:
                self.sampler_failed("diagnostic_supplement_identity_unavailable")
            return False
        if process.poll() is not None:
            # Keep the original handle. Do not reopen a PID after exit.
            if required:
                self.sampler_failed("diagnostic_supplement_original_process_exited")
            return False
        return True

    def _ingest_supplement(self, frame):
        received = self.clock()
        received_utc = datetime.now(UTC).isoformat()
        with self._lock:
            if self._closing.is_set() or self._handles is None:
                return None
            slot = frame.get("slot")
            acquired = frame.get("monotonic")
            sent = frame.get("serialization_finished_monotonic")
            started = frame.get("counter_started_monotonic")
            values = frame.get("values")
            if (type(slot) is not int or slot < 0 or slot in self._supplemental
                    or frame.get("monitoring_id") != self.monitoring_id or frame.get("adapter_id") != self.adapter_id
                    or not all(_number(number) for number in (started, acquired, sent, received))
                    or not self.anchor + slot + .5 <= started <= acquired <= sent <= received
                    or not isinstance(values, dict) or not set(values) <= set(MANDATORY)):
                self.sampler_failed("invalid_diagnostic_supplement")
                return None
            try:
                timestamp = _utc(frame.get("utc")).isoformat()
            except ValueError:
                self.sampler_failed("invalid_diagnostic_supplement_time")
                return None
            formal = self._samples.get(slot)
            self._tick(self.clock())
            record = {"slot": slot, "source": "supplemental", "acquired": acquired, "received": received,
                      "counter_started": started, "sent": sent, "utc": timestamp, "received_utc": received_utc,
                      "values": {key: values[key] for key in MANDATORY if _measurement(key, values.get(key))},
                      "server": asdict(self.server), "child": None, "identity_started_at": None,
                      "identity_checked_at": None, "eligible_at": None}
            self._supplemental[slot] = record
            if (self._stop or formal is None or formal.reasons or len(record["values"]) != len(MANDATORY)
                    or received >= self.anchor + slot + 1):
                return None
            if record["values"]["available_ram"] <= 4 * GIB or record["values"]["dedicated_vram"] >= 15 * GIB:
                detail = ("available_ram_limit" if record["values"]["available_ram"] <= 4 * GIB
                          else "dedicated_vram_limit")
                self._latch("resource_safety_stop", detail)
                return None
            child = formal.child
            record["child"] = None if child is None else asdict(child)
            record["identity_started_at"] = self.clock()
            try:
                if not self._check_retained(self.server):
                    return None
                if child is not None:
                    # Do not justify a supplemental sample with an unobserved native child.
                    if self._children.get(child) is None or not self._check_retained(
                            child, required=formal.phase.residency == "resident"):
                        return None
            except (OSError, ClaimError):
                self.sampler_failed("diagnostic_supplement_identity_unavailable")
                return None
            finally:
                record["identity_checked_at"] = self.clock()
            if record["identity_checked_at"] < self.anchor + slot + 1:
                record["eligible_at"] = record["identity_checked_at"]
            return deepcopy(record)

    def completion_boundary(self, boundary):
        """Freeze only observations already received and verified at body completion."""
        with self._lock:
            self._tick(self.clock())
            candidates = [
                {"source": "formal", "slot": row.slot, "acquired": row.acquired, "received": row.received,
                 "eligible_at": (row.received if row.child is None
                                 else self._formal_identity_checked_at.get(row.slot)), "server": asdict(row.server),
                 "child": None if row.child is None else asdict(row.child)}
                for row in self._samples.values() if not row.reasons and row.server is not None
            ]
            candidates.extend(self._supplemental.values())
            eligible = [row for row in candidates if row["eligible_at"] is not None
                        and row["acquired"] <= row["received"] <= row["eligible_at"] <= boundary]
            selected = max(eligible, key=lambda row: row["acquired"], default=None)
            age = None if selected is None else boundary - selected["acquired"]
            return {"at": boundary, "observation": deepcopy(selected), "age_seconds": age,
                    "fresh": age is not None and age < 1 and self.completion_health()}

    def completion_health(self):
        with self._lock:
            state = self.state()
            return (self._sampler is not None and not self._closing.is_set()
                    and not state.paused and state.stop_reason is None)

    def exchange_allowed(self):
        with self._lock:
            state = self.state()
            return (not self._dispatch_blocked and self._sampler is not None and not self._closing.is_set() and not state.paused
                    and state.stop_reason is None and state.last_valid_sample is not None
                    and self.clock() - state.last_valid_sample < 1)

    def early_observation_running(self):
        """Allow observation through a temporary freshness gap, without allowing dispatch."""
        with self._lock:
            return (not self._dispatch_blocked and self._sampler is not None and not self._closing.is_set()
                    and self.state().stop_reason is None)


def verify_simulated_monitoring(protected, reference, *, context, mapping_binding, approval_sha256):
    """Verify exact protected bytes for the isolated attempt, with no formal promotion."""
    reader = _Reader(protected)
    document = _strict_json(reader.artifact(reference, "Authority monitoring seal"), "Authority monitoring")
    expected_name = f"isolated-monitor-{sha256(json_bytes(context))}.json"
    if (reference["path"] != expected_name or not isinstance(document, dict)
            or document.get("origin") != _ORIGIN or not _same_json(document.get("context"), context)
            or document.get("mapping_binding") != mapping_binding or document.get("approval_sha256") != approval_sha256):
        raise ClaimError("Protected monitoring evidence binds a different attempt or mapping.")
    return document
