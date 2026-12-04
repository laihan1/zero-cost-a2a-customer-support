"""Authority-owned continuous collection for isolated simulated execution."""

from contextlib import contextmanager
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
from benchmarks.formal_monitor import ResourceMonitor
from benchmarks.formal_sampler_admission import start_supplemented_sampler


_ORIGIN = "isolated_offline_verification"
_RECHECK_SECONDS = 1
_MAX_REVIEW_AGE = 3


class AuthorityMonitoring(ResourceMonitor):
    """One sampler and one mapping watchdog for a single isolated attempt."""

    def __init__(self, **options):
        super().__init__(**options)
        self._closing = Event()
        self._sampler = None
        self._used = False
        self._last_mapping_review = None
        self._mapping_checks = []
        self._mapping_expiry = None
        self._terminal = None
        self.evidence = None

    def _finalize_slot(self, slot):
        super()._finalize_slot(slot)
        if self._missing:
            self._latch("monitoring_failure", "required_sample_missing_or_invalid")

    def rejected_frame(self, reason):
        with self._lock:
            super().rejected_frame(reason)
            self._latch("monitoring_failure", "sampler_frame_rejected")

    def ingest(self, frame):
        with self._lock:
            if self._closing.is_set():
                return None
            result = super().ingest(frame)
            if result is None:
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
                sampler_path, sampler_sha256, approval_root, proposal_root, approval_sha256):
        """Start the admitted sampler and seal its terminal Authority observation."""
        if (not isinstance(ledger, AuthorityLedger) or request.kind != "attempt_execution_authorization"
                or request.session_id != context["session_id"] or request.item_id != context["attempt_id"]
                or request.slot_id != context["slot_id"] or request.execution_commit != context["execution_commit"]
                or context["monitoring_id"] != self.monitoring_id
                or context["calibration_sha256"] != calibration.sha256):
            raise ClaimError("Monitoring requires an exact isolated attempt and Authority grant.")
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
            try:
                if self._sampler is not None:
                    self._sampler.close()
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
                    "origin": _ORIGIN, "context": context, "mapping_binding": binding,
                    "approval_sha256": approval_sha256, "sampler_sha256": sampler_sha256,
                    "sampler_pid": None if self._sampler is None else self._sampler.pid,
                    "sampler_exit_code": None if self._sampler is None else self._sampler.returncode,
                    "server": asdict(self.server), "adapter_id": self.adapter_id, "anchor": self.anchor,
                    "mapping_checks": self._mapping_checks,
                    "final_health": asdict(current_status if current_status.stop_reason else terminal),
                    "samples": [_sample_record(sample) for sample in self.samples()],
                }
                payload = json_bytes(document)
                name = f"isolated-monitor-{sha256(json_bytes(context))}.json"
                publish(protected / name, payload)
                self.evidence = {"path": name, "size_bytes": len(payload), "sha256": sha256(payload)}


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
