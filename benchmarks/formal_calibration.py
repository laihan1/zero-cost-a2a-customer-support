"""Load one approved, immutable calibration snapshot for benchmark use."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from benchmarks.formal_intent_run import MODELS, PROTOCOL_SHA256
from benchmarks.formal_monitor import ProcessIdentity
from benchmarks.score_intents import APPROVED_SHA256


CALIBRATION_SHA256 = "647e26c470d7d9153190d34043a4a30efc0255a1749571dbd5fd97def658bff9"
THRESHOLDS = MappingProxyType({
    "cpu_median_max_percent": 22,
    "dedicated_vram_fluctuation_max_mib": 256,
    "mandatory_coverage_min_percent": 95,
})
_MAX_SIZE = 32 * 1024 * 1024


class CalibrationError(ValueError):
    """Calibration does not match the approved execution conditions."""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise CalibrationError("Duplicate calibration field.")
    return result


def _constant(value):
    raise CalibrationError(f"Invalid calibration constant: {value}")


@dataclass(frozen=True)
class Calibration:
    payload: bytes
    sha256: str
    adapter_instance: str
    adapter_luid: str
    counter_paths: tuple
    _host_bytes: bytes

    @property
    def host(self):
        return json.loads(self._host_bytes)

    @property
    def thresholds(self):
        return THRESHOLDS

    def verify_host(self, host):
        if host != self.host:
            raise CalibrationError("Execution host differs from the approved calibration.")

    def verify_context(self, context):
        if context.get("calibration_sha256") != self.sha256:
            raise CalibrationError("Execution context has a different calibration fingerprint.")

    def verify_runtime(self, observation, *, model, server, child, verified_mapping=None):
        """Compare acquired runtime evidence with the frozen host and monitored processes."""
        try:
            self.verify_host(observation["host"])
            environment = json.loads(self.payload)["hardware_environment"]
            size, digest = MODELS[model]
            candidate = {"tag": model, "size_bytes": size, "digest": digest,
                         "format": "GGUF", "quantization": "Q4_K_M"}
            if (observation["ollama_cli"] != environment["ollama_cli"]
                    or observation["ollama_version"] != environment["ollama_version"]["version"]
                    or observation["candidate"] != candidate):
                raise CalibrationError("Ollama version or model identity differs from the frozen baseline.")
            if (not isinstance(server, ProcessIdentity) or not isinstance(child, ProcessIdentity)
                    or ProcessIdentity(**observation["server"]) != server
                    or ProcessIdentity(**observation["child"]) != child
                    or child.parent_pid != server.pid or child.pid == server.pid
                    or child.started_utc < server.started_utc):
                raise CalibrationError("Ollama server or inference child identity could not be reconciled.")
            mapping = verified_mapping if verified_mapping is not None else {
                "instance": self.adapter_instance, "paths": dict(self.counter_paths),
                "dxgi": [{"luid": self.adapter_luid}],
            }
            if (observation["adapter_luid"] != mapping["dxgi"][0]["luid"]
                    or observation["adapter_instance"] != mapping["instance"]
                    or observation["counter_paths"] != mapping["paths"]
                    or observation["backend"] != "ROCm HIP"
                    or observation["offloaded_layers"] != [37, 37]):
                raise CalibrationError("GPU attribution, backend or offload evidence does not match.")
        except (KeyError, TypeError) as exc:
            raise CalibrationError("Required runtime evidence is missing or malformed.") from exc
        except ValueError as exc:
            if isinstance(exc, CalibrationError):
                raise
            raise CalibrationError("Runtime process evidence is malformed.") from exc

    def unloaded_baseline(self, monitor, end):
        return monitor.baseline(end, resident=False, cpu_idle_limit=THRESHOLDS["cpu_median_max_percent"],
                                vram_fluctuation_limit=THRESHOLDS["dedicated_vram_fluctuation_max_mib"] * 2**20)

    def coverage_met(self, coverage):
        return all(item["valid"] * 100 >= item["expected"] * THRESHOLDS["mandatory_coverage_min_percent"]
                   for item in coverage.values())


def parse_calibration(data, *, expected_sha256=None):
    """Validate already acquired bytes. The override is for isolated reader fixtures."""
    approved = CALIBRATION_SHA256 if expected_sha256 is None else expected_sha256
    if not isinstance(data, bytes) or not 0 < len(data) <= _MAX_SIZE:
        raise CalibrationError("Invalid calibration snapshot size.")
    digest = hashlib.sha256(data).hexdigest()
    if digest != approved:
        raise CalibrationError("Calibration fingerprint is not approved.")
    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant)
        protocol = record["benchmark_protocol"]
        grant = record["approval"]
        mapping = record["counter_mapping"]
        environment = record["hardware_environment"]
        host = {key: environment[key] for key in ("os", "cpu", "gpu", "power")}
        paths = mapping["paths"]
        instance = mapping["instance"]
        adapter = next((entry for entry in mapping["dxgi"] if entry.get("name") == "AMD Radeon RX 7600 XT"), None)
        luid = adapter["luid"]
        if (type(record["schema_version"]) is not int or record["schema_version"] != 1
                or record["status"] != "frozen" or protocol["sha256"] != PROTOCOL_SHA256
                or protocol["dataset_sha256"] != APPROVED_SHA256
                or any(type(grant.get(k)) is not int or grant[k] != value for k, value in THRESHOLDS.items())
                or not isinstance(instance, str) or not instance or not isinstance(luid, str) or not luid
                or type(paths) is not dict or not paths
                or any(not isinstance(key, str) or not isinstance(value, str) or not value for key, value in paths.items())
                or not {"cpu_percent", "available_ram", "dedicated_vram"} <= paths.keys()):
            raise CalibrationError("Calibration provenance, thresholds or mapping do not match.")
        host_bytes = json.dumps(host, sort_keys=True, allow_nan=False).encode("utf-8")
    except CalibrationError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, RecursionError) as exc:
        raise CalibrationError("Invalid calibration provenance or schema.") from exc
    return Calibration(data, digest, instance, luid, tuple(sorted(paths.items())), host_bytes)


def load_calibration(path):
    """Load the pinned desktop record before any benchmark attempt is launched."""
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            raise CalibrationError("Missing or redirected calibration record.")
        with path.open("rb") as stream:
            data = stream.read(_MAX_SIZE + 1)
    except OSError as exc:
        raise CalibrationError("Cannot read the frozen calibration record.") from exc
    return parse_calibration(data)

