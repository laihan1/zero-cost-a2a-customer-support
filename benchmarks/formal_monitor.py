"""C.2 resource evidence and safety gate. No inference or calibration entry point."""

import json
import math
import os
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean, median
from threading import Event, RLock, Thread
from time import monotonic

from benchmarks.formal_attempt_store import ClaimError, publish, sha256
from benchmarks.formal_windows_runner import WindowsRunner


GIB = 2**30
MANDATORY = ("dedicated_vram", "available_ram", "cpu_percent")
CHILD_MEMORY = ("working_set", "private_bytes")
OPTIONAL = ("shared_gpu", "shared_capacity", "gpu_engine", "gpu_temperature", "model_load_ms")
MAX_LINE = 16 * 1024
_TIMING_FIELDS = (
    "counter_started_monotonic", "process_started_monotonic", "process_finished_monotonic",
    "serialization_started_monotonic", "serialization_finished_monotonic",
)


class _RejectedSample(ValueError):
    """A frame failed a specific ingestion check."""


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("Expected a UTC timestamp.")
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() != UTC.utcoffset(None):
        raise ValueError("Expected a UTC timestamp.")
    return timestamp


def _number(value):
    return type(value) in (float, int) and 0 <= value <= 2**63 - 1


def _measurement(name, value):
    if name == "cpu_percent":
        return _number(value) and value <= 100
    if name == "gpu_temperature":
        return type(value) in (int, float) and -273.15 <= value <= 500
    if name in ("gpu_engine", "model_load_ms"):
        return _number(value)
    return type(value) is int and _number(value)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    started_utc: str
    parent_pid: int

    def __post_init__(self):
        if type(self.pid) is not int or self.pid <= 0:
            raise ValueError("Invalid process PID.")
        if type(self.parent_pid) is not int or self.parent_pid < 0:
            raise ValueError("Invalid parent PID.")
        object.__setattr__(self, "started_utc", _utc(self.started_utc).isoformat())


def _process(value):
    if not isinstance(value, dict) or value.keys() != {"pid", "started_utc", "parent_pid"}:
        raise ValueError("Invalid process identity.")
    return ProcessIdentity(**value)


@dataclass(frozen=True)
class Phase:
    """Coordinator attestation. A resident phase requires a verified child."""

    name: str
    residency: str
    child: ProcessIdentity | None = None

    def __post_init__(self):
        if self.residency not in ("nonresident", "transition", "resident"):
            raise ValueError("Invalid residency state.")
        if ((self.residency == "resident" and not isinstance(self.child, ProcessIdentity))
                or (self.residency != "resident" and self.child is not None)):
            raise ValueError("Resident phase requires an independently identified child.")


@dataclass(frozen=True)
class Sample:
    slot: int
    utc: datetime
    acquired: float
    received: float
    phase: Phase
    values: dict
    reasons: dict
    optional: dict
    server: ProcessIdentity | None
    child: ProcessIdentity | None
    adapter_id: str | None
    not_applicable: tuple
    received_utc: str
    timing: dict


@dataclass(frozen=True)
class MonitorState:
    ready: bool
    paused: bool
    stop_reason: str | None
    details: tuple
    consecutive_missing: int
    last_heartbeat: float | None
    last_valid_sample: float | None

    @property
    def permits_allowed(self):
        return self.ready and not self.paused and self.stop_reason is None


class ResourceMonitor:
    """One attempt and a one-second grid in the caller's monotonic clock domain.

    Publish phase changes before their scheduled slot opens. The caller supplies
    independently checked adapter/process bindings and remains responsible for
    residency, prior-request drain and final coordinator permit decisions.
    """

    def __init__(self, *, anchor, monitoring_id, adapter_id, server, phase, clock=monotonic):
        if not _number(anchor) or not monitoring_id or not adapter_id:
            raise ValueError("A clock anchor and verified monitor/adapter bindings are required.")
        if not isinstance(server, ProcessIdentity):
            raise ValueError("A verified server identity is required.")
        self.anchor = anchor
        self.monitoring_id = monitoring_id
        self.adapter_id = adapter_id
        self.server = server
        self.clock = clock
        self._check_phase(phase)
        self._phases = [(0, phase)]
        self._lock = RLock()
        self._samples = {}
        self._rejections = []
        self._next_slot = 0
        self._last_heartbeat = None
        self._last_valid = None
        self._last_valid_phase = None
        self._missing = 0
        self._stop = None
        self._details = []
        self._ready = False
        self._paused = False

    def _check_phase(self, phase):
        if phase.child is not None and (
            phase.child.parent_pid != self.server.pid
            or _utc(phase.child.started_utc) < _utc(self.server.started_utc)
            or phase.child.pid == self.server.pid
        ):
            raise ValueError("Inference process is outside the verified server identity.")

    def schedule_phase(self, slot, phase):
        with self._lock:
            self._check_phase(phase)
            if (self._stop or type(slot) is not int or slot <= self._phases[-1][0]
                    or self.clock() >= self.anchor + slot):
                raise ValueError("Phase must start in a new future slot.")
            prior = self._phases[-1][1]
            if prior.child is not None and prior.child != phase.child:
                raise ValueError("Established inference identity cannot change within an attempt.")
            self._phases.append((slot, phase))

    def _phase(self, slot):
        return next(phase for start, phase in reversed(self._phases) if start <= slot)

    def _latch(self, reason, detail):
        if self._stop is None:
            self._stop = reason
        if detail not in self._details:
            self._details.append(detail)

    def sampler_failed(self, detail="sampler_exited"):
        with self._lock:
            self._latch("monitoring_failure", detail)

    def resource_fault(self, detail):
        """Latch separately verified OOM or GPU reset evidence."""
        if detail not in ("ollama_oom", "gpu_driver_reset"):
            raise ValueError("Unknown resource fault.")
        with self._lock:
            self._latch("resource_safety_stop", detail)

    def _finalize_slot(self, slot):
        sample = self._samples.get(slot)
        if sample is not None and not sample.reasons:
            self._missing = 0
        else:
            self._missing += 1
            if self._missing >= 2:
                self._paused = True
            if self._missing >= 3:
                self._latch("monitoring_failure", "three_missing_slots")

    def _tick(self, now):
        if self._stop is None:
            while now >= self.anchor + self._next_slot + 1 and self._stop is None:
                self._finalize_slot(self._next_slot)
                self._next_slot += 1
        reference = self.anchor if self._last_valid is None else self._last_valid
        if now - reference > 5:
            self._latch("monitoring_failure", "monitoring_gap")

    def state(self):
        with self._lock:
            now = self.clock()
            self._tick(now)
            phase = self._phase(max(0, math.floor(now - self.anchor)))
            ready = self._ready and self._last_valid_phase == phase
            return MonitorState(
                ready, self._paused, self._stop, tuple(self._details), self._missing,
                self._last_heartbeat, self._last_valid,
            )

    def ingest(self, frame):
        """Accept at most one current-slot frame. Return evidence or None."""
        with self._lock:
            now = self.clock()
            received_utc = datetime.now(UTC).isoformat()
            self._tick(now)
            try:
                return deepcopy(self._ingest(frame, now, received_utc))
            except _RejectedSample as exc:
                self._record_rejection(frame, now, received_utc, str(exc))
            except (ValueError, TypeError, KeyError, OverflowError):
                self._record_rejection(frame, now, received_utc, "invalid_sample_fields")
            return None

    def _record_rejection(self, frame, now, received_utc, reason):
        frame = frame if isinstance(frame, dict) else {}
        slot = frame.get("slot")
        acquired = frame.get("monotonic")
        self._rejections.append({
            "slot": slot if type(slot) is int else None,
            "acquired": acquired if _number(acquired) else None,
            "received": now,
            "received_utc": received_utc,
            "reason": reason,
            "timing": self._timing(frame, now),
        })

    def rejected_frame(self, reason):
        """Record decoding failures that occur before a sample can be ingested."""
        with self._lock:
            self._record_rejection(None, self.clock(), datetime.now(UTC).isoformat(), reason)

    def rejections(self):
        with self._lock:
            return tuple(deepcopy(self._rejections))

    @staticmethod
    def _timing(frame, now):
        timing = {key: frame[key] for key in _TIMING_FIELDS if _number(frame.get(key))}
        sent = timing.get("serialization_finished_monotonic")
        if sent is not None and sent <= now:
            timing["delivery_seconds"] = now - sent
        return timing

    def _ingest(self, frame, now, received_utc):
        if not isinstance(frame, dict):
            raise _RejectedSample("invalid_sample_object")
        if frame.get("monitoring_id") != self.monitoring_id:
            raise _RejectedSample("monitoring_id_mismatch")
        slot = frame["slot"]
        acquired = frame["monotonic"]
        try:
            timestamp = _utc(frame["utc"])
        except ValueError as exc:
            raise _RejectedSample("invalid_sample_utc") from exc
        if type(slot) is not int or slot < 0:
            raise _RejectedSample("invalid_sample_slot")
        start = self.anchor + slot
        if not _number(acquired) or not start <= acquired < start + 1:
            raise _RejectedSample("acquisition_outside_slot")
        if acquired > now:
            raise _RejectedSample("acquisition_after_receive")
        if now >= start + 1:
            raise _RejectedSample("receive_deadline_exceeded")
        if slot in self._samples:
            raise _RejectedSample("duplicate_slot")
        phase = self._phase(slot)
        adapter = frame["adapter_id"]
        server = _process(frame["server"]) if frame["server"] is not None else None
        child = _process(frame["child"]) if frame["child"] is not None else None
        server_status = frame["server_status"]
        child_status = frame["child_status"]
        if (server_status not in ("ok", "absent", "ambiguous", "unavailable")
                or child_status not in ("ok", "absent", "ambiguous", "unavailable")
                or (server_status == "ok") != (server is not None)
                or (child_status == "ok") != (child is not None)):
            raise _RejectedSample("invalid_process_status")
        readings = frame["values"]
        if not isinstance(readings, dict):
            raise _RejectedSample("invalid_measurement_object")
        self._last_heartbeat = now
        if server_status == "absent" or (server is not None and server != self.server):
            self._latch("monitoring_failure", "server_identity_changed")
        if adapter is not None and adapter != self.adapter_id:
            self._latch("monitoring_failure", "adapter_identity_changed")
        if child is not None and (
            server is None or child.parent_pid != server.pid or child.pid == server.pid
            or _utc(child.started_utc) < _utc(server.started_utc)
        ):
            self._latch("monitoring_failure", "invalid_child_parentage")
        if phase.child is not None and (
            child_status == "absent" or (child is not None and child != phase.child)
        ):
            self._latch("monitoring_failure", "child_identity_changed")
        if phase.residency == "nonresident" and child is not None:
            self._latch("monitoring_failure", "unexpected_resident_child")

        values = {}
        reasons = {}
        for name in (*MANDATORY, *CHILD_MEMORY):
            value = readings.get(name)
            if name == "dedicated_vram" and adapter != self.adapter_id:
                reasons[name] = "adapter_attribution_unverified"
            elif name in CHILD_MEMORY and phase.child is None:
                continue
            elif name in CHILD_MEMORY and (child != phase.child or server != self.server):
                reasons[name] = "child_attribution_unverified"
            elif _measurement(name, value):
                values[name] = value
            else:
                reasons[name] = "invalid_or_missing_measurement"
        if server != self.server:
            reasons["server_identity"] = "server_attribution_unverified"
        if phase.residency == "nonresident" and child_status != "absent":
            reasons["child_absence"] = "child_absence_unverified"

        optional = {}
        supplied = frame.get("optional")
        for name in OPTIONAL:
            entry = supplied.get(name) if isinstance(supplied, dict) else None
            value = entry.get("value") if isinstance(entry, dict) else None
            reason = entry.get("reason") if isinstance(entry, dict) else None
            if adapter != self.adapter_id and name != "model_load_ms":
                optional[name] = {"value": None, "reason": "attribution_unverified"}
            elif _measurement(name, value) and reason is None:
                optional[name] = {"value": value, "reason": None}
            else:
                optional[name] = {
                    "value": None,
                    "reason": reason if isinstance(reason, str) and reason else "counter_unavailable",
                }

        if values.get("dedicated_vram", 0) >= 15 * GIB:
            self._latch("resource_safety_stop", "dedicated_vram_limit")
        if values.get("available_ram", 5 * GIB) <= 4 * GIB:
            self._latch("resource_safety_stop", "available_ram_limit")
        not_applicable = CHILD_MEMORY if phase.residency == "nonresident" and child_status == "absent" else ()
        sample = Sample(
            slot, timestamp, acquired, now, phase, values, reasons, optional, server, child,
            adapter, not_applicable, received_utc, self._timing(frame, now),
        )
        self._samples[slot] = sample
        if self._stop is None and slot == self._next_slot:
            self._finalize_slot(slot)
            self._next_slot += 1
        if not reasons and self._stop is None:
            self._last_valid = acquired
            self._last_valid_phase = phase
            self._ready = phase.residency != "transition"
            self._paused = False
            self._missing = 0
        return sample

    def samples(self):
        """Return detached evidence in slot order for the owning coordinator."""
        with self._lock:
            return tuple(deepcopy(sample) for sample in self._samples.values())

    def summarize(self, start, end, *, baseline=None):
        """Summarize scheduled slots in [start, end), including absent slots."""
        with self._lock:
            if type(start) is not int or type(end) is not int or not 0 <= start < end:
                raise ValueError("Expected a nonempty slot range.")
            samples = [self._samples.get(slot) for slot in range(start, end)]
            coverage = {}
            for name in (*MANDATORY, *CHILD_MEMORY):
                applicable = [
                    slot for slot in range(start, end)
                    if name in MANDATORY or self._phase(slot).child is not None
                ]
                valid = sum(slot in self._samples and name in self._samples[slot].values for slot in applicable)
                expected = len(applicable)
                coverage[name] = {
                    "valid": valid,
                    "expected": expected,
                    "fraction": valid / expected if expected else None,
                }
            valid_coverage = all(
                item["valid"] * 100 >= item["expected"] * 95 for item in coverage.values()
            )
            observed = [sample for sample in samples if sample is not None]
            intervals = [b.acquired - a.acquired for a, b in zip(observed, observed[1:])]
            intervals.sort()
            resources = {}
            for name in (*MANDATORY, *CHILD_MEMORY):
                data = [sample.values[name] for sample in observed if name in sample.values]
                resources[name] = {"minimum": min(data), "peak": max(data), "mean": mean(data)} if data else None
            vram, ram = resources["dedicated_vram"], resources["available_ram"]
            return {
                "coverage": coverage,
                "coverage_met": valid_coverage,
                "rejected_records": tuple(deepcopy(item) for item in self._rejections
                                          if item["slot"] is None or start <= item["slot"] < end),
                "missing_slots": tuple(slot for slot, sample in zip(range(start, end), samples)
                                       if sample is None or sample.reasons),
                "interval_seconds": {
                    "median": median(intervals),
                    "p95": intervals[math.ceil(0.95 * len(intervals)) - 1],
                    "max": intervals[-1],
                } if intervals else None,
                "resources": resources,
                "baseline_changes": {
                    name: (baseline[name] - data["minimum"] if name == "available_ram"
                           else data["peak"] - baseline[name])
                    for name, data in resources.items() if baseline and name in baseline and data
                },
                "selection_resource_thresholds_met": (
                    vram["peak"] <= 12 * GIB and ram["minimum"] >= 8 * GIB
                ) if vram and ram else None,
            }

    def baseline(self, end, *, resident, cpu_idle_limit=None, vram_fluctuation_limit=None):
        """Median of the final stable ten unloaded slots or three verified resident slots.

        The caller establishes quiescence and supplies approved idle thresholds.
        """
        with self._lock:
            count = 3 if resident else 10
            if type(end) is not int or end < count:
                return None
            phase = "resident" if resident else "nonresident"
            samples = [self._samples.get(slot) for slot in range(end - count, end)]
            if any(sample is None or sample.reasons or sample.phase.residency != phase for sample in samples):
                return None
            metrics = (*MANDATORY, *CHILD_MEMORY) if resident else MANDATORY
            values = {name: [sample.values[name] for sample in samples] for name in metrics}
            if not resident:
                if not (_measurement("cpu_percent", cpu_idle_limit)
                        and _measurement("dedicated_vram", vram_fluctuation_limit)):
                    raise ValueError("Approved idle thresholds are required.")
                dedicated = values["dedicated_vram"]
                if (median(values["cpu_percent"]) > cpu_idle_limit
                        or max(dedicated) - min(dedicated) > vram_fluctuation_limit):
                    return None
            return {name: median(readings) for name, readings in values.items()}


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate sampler field.")
        result[key] = value
    return result


class SamplerProcess:
    """Own one sampler. The pipe reader and watchdog run independently."""

    def __init__(self, argv, monitor, *, env=None, cwd=None, cleanup_timeout=1.0, ownership=None):
        if not _number(cleanup_timeout) or cleanup_timeout == 0:
            raise ValueError("Invalid sampler cleanup timeout.")
        self._monitor = monitor
        self._timeout = cleanup_timeout
        self._closing = Event()
        self.ownership = ownership
        self.identity = None
        self.cleanup = None
        self._process = subprocess.Popen(
            argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, close_fds=True,
        )
        if ownership is not None:
            try:
                self._native = WindowsRunner.from_spawned_process(self._process, argv[0])
                self.identity = self._native.observe()
                if self.identity["parent_pid"] != os.getpid():
                    raise ClaimError("Sampler does not belong to the Authority process.")
            except (OSError, ValueError, AttributeError):
                self.identity = None
                monitor.sampler_failed("sampler_start_identity_unverified")
        self._reader = Thread(target=self._read, name="formal-sample-reader", daemon=True)
        self._watchdog = Thread(target=self._watch, name="formal-sample-watchdog", daemon=True)
        try:
            self._reader.start()
            self._watchdog.start()
        except BaseException:
            if ownership is None:
                self.close()
                raise
            monitor.sampler_failed("sampler_worker_start_failed")

    @property
    def returncode(self):
        return self._process.poll()

    @property
    def pid(self):
        return self._process.pid

    def _read(self):
        try:
            with self._process.stdout as stream:
                while not self._closing.is_set():
                    line = stream.readline(MAX_LINE + 1)
                    if not line:
                        if not self._closing.is_set():
                            self._monitor.sampler_failed("sampler_eof")
                        return
                    if len(line) > MAX_LINE or not line.endswith(b"\n"):
                        self._monitor.rejected_frame("invalid_sampler_frame")
                        self._monitor.sampler_failed("invalid_sampler_frame")
                        return
                    try:
                        frame = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
                    except (ValueError, RecursionError):
                        self._monitor.rejected_frame("invalid_sampler_json")
                        continue
                    self._monitor.ingest(frame)
        except OSError:
            if not self._closing.is_set():
                self._monitor.sampler_failed("sampler_pipe_failure")

    def _watch(self):
        while not self._closing.wait(0.05):
            if self._process.poll() is not None:
                self._monitor.sampler_failed()
                return
            if self._monitor.state().stop_reason is not None:
                return

    def __enter__(self):
        return self

    def __exit__(self, _kind, error, _traceback):
        try:
            self.close()
        except (OSError, subprocess.TimeoutExpired) as cleanup_error:
            if error is None:
                raise
            error.add_note(f"Sampler cleanup failed: {type(cleanup_error).__name__}")

    def close(self):
        if self.ownership is not None:
            raise ClaimError("Authority sampler cleanup requires a protected snapshot.")
        self._closing.set()
        try:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=self._timeout)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=self._timeout)
        finally:
            self._join_workers()

    def _join_workers(self):
        for worker in (self._reader, self._watchdog):
            if worker.ident is not None:
                worker.join(self._timeout)
        if self._reader.ident is None:
            self._process.stdout.close()
        if self._reader.is_alive() or self._watchdog.is_alive():
            self._monitor.sampler_failed("sampler_cleanup_incomplete")
            raise TimeoutError("Sampler workers did not exit before cleanup deadline.")

    def close_owned(self, ownership, snapshot_path, snapshot_sha256):
        """Clean up only the original Authority child after sealed monitoring evidence."""
        if self.cleanup is not None:
            raise ClaimError("Sampler cleanup was already attempted.")
        self._closing.set()
        record = self.cleanup = {
            "started_utc": datetime.now(UTC).isoformat(), "identity": deepcopy(self.identity),
            "owner": deepcopy(self.ownership), "reason": "authority_collection_ended",
            "outcome": "unverified", "exit_code": None, "forced": False,
        }
        try:
            if self.ownership is None or self.ownership != ownership or self.identity is None:
                raise ClaimError("Sampler ownership is unverified.")
            snapshot_verified = snapshot_path is not None and sha256(Path(snapshot_path).read_bytes()) == snapshot_sha256
            code = self._native.poll()
            if code is not None:
                record.update(outcome="unexpected_exit", exit_code=code)
                raise ClaimError("Sampler exited before Authority cleanup.")
            self._verify_owned_identity()
            publish(Path(self.ownership["stop_path"]), b"stop\n")
            record["stop_requested_utc"] = datetime.now(UTC).isoformat()
            try:
                code = self._native.wait(self._timeout)
            except subprocess.TimeoutExpired:
                if not snapshot_verified:
                    raise ClaimError("Forced cleanup requires a protected monitoring snapshot.") from None
                self._verify_owned_identity()
                record.update(reason="cooperative_exit_timed_out", forced=True,
                              force_requested_utc=datetime.now(UTC).isoformat())
                self._native.terminate()
                code = self._native.wait(self._timeout)
            record["exit_code"] = code
            if code != (1 if record["forced"] else 0):
                record["outcome"] = "unexpected_exit"
                raise ClaimError("Sampler exit status does not match the cleanup operation.")
            record["outcome"] = "forced_exit" if record["forced"] else "normal_exit"
            if not snapshot_verified:
                raise ClaimError("Protected monitoring snapshot is unverified.")
        except Exception as error:
            record["error"] = type(error).__name__
            self._monitor.sampler_failed("sampler_cleanup_failed")
            raise
        finally:
            record["finished_utc"] = datetime.now(UTC).isoformat()
            self._join_workers()

    def _verify_owned_identity(self):
        if self._native.observe() != self.identity or self.identity["parent_pid"] != os.getpid():
            raise ClaimError("Sampler native identity changed before cleanup.")

