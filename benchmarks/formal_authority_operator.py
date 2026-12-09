"""Native observations for the protected formal benchmark Authority."""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from math import ceil, floor
from pathlib import Path, PureWindowsPath
import json
import re
from statistics import median
from time import monotonic, sleep
from uuid import uuid4

from benchmarks import compare_intent_runs as comparison
from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_completion_observation import (
    _FormalModelStore, _matches_model, _native_observation, _ollama_model_metadata, _StartupLog,
)
from benchmarks.formal_independent_monitoring import AuthorityMonitoring
from benchmarks.formal_coordinator import _sample_record
from benchmarks.formal_intent_run import FIXED_SETTINGS, MODELS, PROTOCOL_SHA256, SLOTS
from benchmarks.formal_monitor import Phase
from benchmarks.formal_sampler_admission import _start_sampler
from benchmarks.formal_windows_runner import WindowsRunner, loopback_listener_pid
from benchmarks.score_intents import APPROVED_SHA256


def verify_listener_model_store(log_path, model_store, listener):
    """Bind protected startup configuration to the observed native listener."""
    started = datetime.fromisoformat(listener.started_utc)
    stores = []
    try:
        with log_path.open("rb") as stream:
            startup = stream.read(64 * 1024).decode("utf-8", errors="ignore")
        for line in startup.splitlines():
            if 'msg="server config" env=' not in line:
                continue
            timestamp = datetime.fromisoformat(line.split(" ", 1)[0].removeprefix("time="))
            if not 0 <= (timestamp - started).total_seconds() <= 1:
                continue
            environment, _ = json.JSONDecoder().raw_decode(line.split('msg="server config" env=', 1)[1])
            stores.extend(re.findall(r"(?:\[| )OLLAMA_MODELS:(.*?)(?= [A-Z][A-Z0-9_]*:|\]$)",
                                     environment))
    except (OSError, TypeError, ValueError) as exc:
        raise ClaimError("Formal listener model store configuration is unavailable.") from exc
    if len(stores) != 1 or PureWindowsPath(stores[0]) != PureWindowsPath(model_store):
        raise ClaimError("Formal listener model store differs from the approved service model store.")


class AuthorityOperator:
    """Observe the actual listener and independently bound inference child.

    Preparation supplies the already-authorized operator's model-control step.
    Attempt grants are supplied by the Authority. This class issues no grants
    and sends only read-only metadata requests.
    """

    def __init__(self, session, *, attempt_grant, prepare, observe_current,
                 approval_root, proposal_root, approval_sha256,
                 sampler_path, sampler_sha256):
        self.session = session
        self.attempt_grant = attempt_grant
        self.prepare = prepare
        self.observe_current = observe_current
        self.protected = session.ledger.path.parent
        self.settings = session.environment["service_settings"]
        frozen = json.loads(session.calibration.payload)["hardware_environment"]
        self.version = frozen["ollama_version"]["version"]
        if self.settings["ollama_cli"] != frozen["ollama_cli"]:
            raise ClaimError("Ollama CLI identity differs from the frozen environment.")
        self.listener_path = self._approved_path("ollama_executable", "ollama.exe")
        self.child_path = self._approved_path("inference_executable", "llama-server.exe")
        self.log_path = self._approved_path("ollama_log")
        self.model_store = _FormalModelStore(
            self.settings.get("ollama_model_store"), self.settings.get("ollama_model_store_identity"),
        )
        sampler_path = Path(sampler_path)
        if sampler_path != self._approved_path("sampler_path") or sampler_sha256 != self.settings["sampler_sha256"]:
            raise ClaimError("Formal sampler differs from the authorized service settings.")
        self.sampler = dict(
            sampler_path=sampler_path, sampler_sha256=sampler_sha256,
            approval_root=Path(approval_root), proposal_root=Path(proposal_root), approval_sha256=approval_sha256,
        )
        self.listener = self.child = None
        self.collector = None
        self.startup = None
        self.attribution = None
        self.preflight = None

    def _approved_path(self, key, name=None):
        path = Path(self.settings[key])
        if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file()
                or (name is not None and path.name.casefold() != name)):
            raise ClaimError(f"Invalid approved service path: {key}")
        if name is not None and sha256(path.read_bytes()) != self.settings[f"{key}_sha256"]:
            raise ClaimError(f"Approved service executable fingerprint changed: {key}")
        return path

    def _observe_process(self, pid):
        with WindowsRunner.existing(pid) as handle:
            return _native_observation(handle)

    def _listener(self):
        pid = loopback_listener_pid(11434)
        observed = self._observe_process(pid)
        if (PureWindowsPath(observed.executable) != PureWindowsPath(self.listener_path)
                or loopback_listener_pid(11434) != pid):
            raise ClaimError("Native listener does not match the approved Ollama image.")
        if self.listener is not None and observed != self.listener:
            raise ClaimError("Ollama listener identity changed within the formal session.")
        self.listener = observed
        return observed

    def _metadata(self, resource, field="models"):
        listener = self._listener()
        with WindowsRunner.existing(listener.identity.pid) as handle:
            return _ollama_model_metadata(handle, listener, resource, field=field)

    def _verify_child(self, startup):
        pid = loopback_listener_pid(startup["port"])
        observed = self._observe_process(pid)
        identity = observed.identity
        started = datetime.fromisoformat(identity.started_utc)
        if (loopback_listener_pid(startup["port"]) != pid
                or identity.pid == self.listener.identity.pid
                or identity.parent_pid != self.listener.identity.pid
                or started < datetime.fromisoformat(self.listener.identity.started_utc)
                or abs((started - datetime.fromisoformat(startup["started_utc"])).total_seconds()) > 1
                or PureWindowsPath(observed.executable) != PureWindowsPath(self.child_path)
                or PureWindowsPath(startup["executable"]) != PureWindowsPath(self.child_path)
                or (self.child is not None and self.child != observed)):
            raise ClaimError("Inference PID, parent, creation time or executable identity changed.")
        self.child = observed
        return observed.identity

    def _live_checks(self):
        self._listener()
        if self.attribution is not None:
            self._verify_child(self.attribution)
            self._log_health()

    def _log_health(self):
        text = self.startup.read().decode("utf-8")
        if (text.count('msg="starting llama-server"') != 1 or re.search(
            r"out of memory|gpu driver reset|device lost|runner process has terminated|\boom\b", text, re.I,
        )):
            raise ClaimError("Ollama log reports a restart or a runtime fault.")
        return text

    def _residency(self, model, *, expected):
        rows = self._metadata("/api/ps")
        if not expected:
            if rows:
                raise ClaimError("The unloaded probe boundary still has a resident model.")
            return None
        if (len(rows) != 1 or (rows[0].get("name"), rows[0].get("digest")) != (model, MODELS[model][1])
                or rows[0].get("context_length") != FIXED_SETTINGS["num_ctx"]
                or type(rows[0].get("size_vram")) is not int or rows[0]["size_vram"] <= 0):
            raise ClaimError("Resident model, actual context or GPU allocation is unavailable or differs.")
        return rows[0]

    def _prepare_unloaded(self, slot, model):
        self.collector = self.child = self.attribution = self.startup = None
        self._listener()
        self._version()
        self._verify_listener_model_store()
        if self.prepare(slot, model) is not True:
            raise ClaimError("Operator did not confirm the exclusive unloaded boundary.")
        self._residency(model, expected=False)
        if len([item for item in self._metadata("/api/tags") if _matches_model(item, model)]) != 1:
            raise ClaimError("Installed model identity differs from the frozen candidate.")

    def _verify_listener_model_store(self):
        """Bind the service configuration record to the pinned listener startup."""
        verify_listener_model_store(self._approved_path("ollama_log"), self.model_store.root,
                                    self.listener.identity)

    def _snapshot(self, model):
        self.session._check_checkout(self.session.grant.execution_commit)
        _, dataset = self.session.dataset_snapshot()
        version = None if model is None else self._version()
        return {
            "checked_at_utc": datetime.now(UTC).isoformat(), "git_commit": self.session.grant.execution_commit,
            "git_dirty": False, "dataset_sha256": dataset, "protocol_sha256": PROTOCOL_SHA256,
            "candidate": comparison._model(model),
            "effective_config": None if model is None else {**FIXED_SETTINGS, "model": model},
            "ollama_version": version,
            "server": None if model is None else asdict(self.listener.identity),
        }

    def _version(self):
        version = self._metadata("/api/version", field="version")
        if version != self.version:
            raise ClaimError("Ollama listener version differs from the frozen environment.")
        return version

    def attempt(self, slot):
        model = SLOTS.get(slot)
        if model is not None:
            self._prepare_unloaded(slot, model)
        self.preflight = self._snapshot(model)
        context, grant = self.attempt_grant(slot, self.preflight)
        return context, grant, self.preflight

    def _mapping(self):
        return self.session.mapping_verifier(self.session.index["mapping_binding"], self.session.calibration)

    def _monitor(self, identifier):
        mapping = self._mapping()
        anchor = monotonic() + 5
        anchor_utc = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
        monitor = AuthorityMonitoring(
            anchor=anchor, monitoring_id=identifier, adapter_id=f"RX7600XT-DXGI-{mapping['current_luid']}",
            server=self.listener.identity, phase=Phase("unloaded", "nonresident"),
        )
        monitor.schedule_phase(60, Phase("loading", "transition"))
        self.collector = monitor
        return monitor, anchor_utc, (50, 60)

    def monitor(self, context, before):
        monitor, anchor_utc, unloaded = self._monitor(context["monitoring_id"])
        return monitor, anchor_utc, unloaded, dict(
            **self.sampler, config_path=self.protected / f"formal-monitor-{uuid4().hex}.json",
            observe_current=self._observe_current, formal_child_executable=self.child_path,
        )

    def _observe_current(self):
        self._live_checks()
        return self.observe_current()

    def _wait(self, monitor, slot):
        deadline = monitor.anchor + slot
        while True:
            state = monitor.state()
            if state.stop_reason:
                raise ClaimError(f"Authority monitoring stopped: {state.stop_reason}")
            remaining = deadline - monitor.clock()
            if remaining <= 0:
                return
            sleep(min(remaining, .1))

    def await_unloaded(self, context, monitor, unloaded):
        self._wait(monitor, unloaded[1])
        values = [sample for sample in monitor.samples() if unloaded[0] <= sample.slot < unloaded[1]]
        if self.session.calibration.unloaded_baseline(monitor, unloaded[1]) is None:
            raise ClaimError("A stable ten-second unloaded baseline is unavailable.")
        self.stabilization = {
            "wait_seconds": unloaded[1], "idle_cpu_median": median(s.values["cpu_percent"] for s in values),
            "vram_fluctuation_bytes": max(s.values["dedicated_vram"] for s in values)
            - min(s.values["dedicated_vram"] for s in values), "temperature_delta_c": None,
        }

    @contextmanager
    def cold_observation(self, slot, model):
        self._prepare_unloaded(slot, model)
        monitor, _, unloaded = self._monitor(slot)
        mapping = self._mapping()
        config = self.protected / f"formal-cold-{uuid4().hex}.json"
        with _start_sampler(
            monitor, config, self.sampler["sampler_path"], self.sampler["sampler_sha256"],
            f"luid_{mapping['current_luid']}_phys_0", mapping["paths"],
            mapping_binding=self.session.index["mapping_binding"], formal_child_executable=self.child_path,
        ):
            try:
                self.await_unloaded(None, monitor, unloaded)
                self._mapping()
                yield
                self._mapping()
            finally:
                publish(config.with_suffix(".evidence.json"), json_bytes({
                    "session_id": self.session.index["session_id"], "slot_id": slot,
                    "mapping_binding": self.session.index["mapping_binding"],
                    "listener": asdict(self.listener), "child": asdict(self.child) if self.child else None,
                    "samples": [_sample_record(sample) for sample in monitor.samples()],
                    "health": asdict(monitor.state()),
                }))

    def before_probe(self, model):
        first = self.startup is None
        resident = self._residency(model, expected=not first)
        if first:
            self._verify_listener_model_store()
            blob = self.model_store.blob(model)
            self.startup = _StartupLog(
                self.log_path, blob.name.replace("-", ":", 1), blob_path=blob,
            )
        else:
            self._live_checks()
        monitor = self.collector
        state = monitor.state()
        if (state.stop_reason or state.paused or state.last_valid_sample is None
                or monitor.clock() - state.last_valid_sample > 2):
            raise ClaimError("Probe monitoring is unavailable or stale.")
        return {
            "server": asdict(self.listener.identity), "resident_before": [] if first else [resident["digest"]],
            "prior_request_ended": True, "stabilization": self.stabilization if first else None,
        }

    def after_probe(self, model, before, started, ended):
        if self.attribution is None:
            self.model_store.blob(model)
            startup = self.startup(started.isoformat(), ended.isoformat())
            child = self._verify_child(startup)
            self.attribution = startup
            monitor = self.collector
            first_resident = floor(monitor.clock() - monitor.anchor) + 1
            monitor.schedule_phase(first_resident, Phase("resident", "resident", child))
            self._wait(monitor, first_resident + 1)
        else:
            self._live_checks()
            child = self.child.identity
        resident = self._residency(model, expected=True)
        return {"child": asdict(child), "resident_after": [resident["digest"]]}

    def resident(self, context, monitor):
        model = context["candidate"]["tag"]
        resident = self._residency(model, expected=True)
        self._live_checks()
        text = self._log_health()
        offloaded = re.findall(r"offloaded (\d+)/(\d+) layers to GPU", text)
        if offloaded != [("37", "37")] or not re.search(r"loaded ROCm backend.*ggml-hip", text, re.I):
            raise ClaimError("The native child has no verified ROCm HIP and 37/37 offload evidence.")
        start = floor(monitor.clock() - monitor.anchor) + 1
        end = start + 3
        self._wait(monitor, end)
        if monitor.baseline(end, resident=True) is None:
            raise ClaimError("Three valid resident baseline samples are unavailable.")
        mapping = self._mapping()
        runtime = {
            "host": self.session.environment["host"], "ollama_cli": self.settings["ollama_cli"],
            "ollama_version": self.preflight["ollama_version"],
            "candidate": {**comparison._model(model), "format": "GGUF", "quantization": "Q4_K_M"},
            "server": asdict(self.listener.identity), "child": asdict(self.child.identity),
            "adapter_luid": mapping["current_luid"],
            "adapter_instance": f"luid_{mapping['current_luid']}_phys_0", "counter_paths": mapping["paths"],
            "backend": "ROCm HIP", "offloaded_layers": [37, 37], "context_length": resident["context_length"],
        }
        # The exact end is supplied after native Runner exit.
        return self.child.identity, (start, end), (end, end + 1), runtime

    def finish(self, slot):
        model = SLOTS.get(slot)
        if model is None:
            return self._snapshot(model), {"producer_log": b"Authority keyword slot completed."}
        self._live_checks()
        resident = self._residency(model, expected=True)
        current = self._snapshot(model)
        return current, {
            "backend": "ROCm HIP", "offloaded_layers": [37, 37], "context_length": resident["context_length"],
            "size_vram": resident["size_vram"],
            "producer_log": json_bytes({"startup": self.attribution, "child": asdict(self.child)}),
        }

    def formal_end(self, context, monitor):
        if not monitor.state().permits_allowed:
            raise ClaimError("Final monitoring boundary is not healthy.")
        return self.last_slot(monitor)

    @staticmethod
    def last_slot(monitor):
        return ceil(monitor.clock() - monitor.anchor)
