"""Review an Authority GPU mapping proposal without enabling sampler admission."""

from datetime import UTC, datetime

from benchmarks.compare_intent_runs import _Reader, _numeric, _strict_json
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_calibration import CALIBRATION_SHA256
from benchmarks.formal_intent_run import matches


def _utc(text):
    value = datetime.fromisoformat(text)
    if value.utcoffset() != UTC.utcoffset(None):
        raise ClaimError("Mapping timestamp must be UTC.")
    return value


def review_mapping(root, *, expected_sha256, calibration, current, now=None):
    """Reconcile exact bytes against independent current identity. Review only."""
    if not matches(r"[0-9a-f]{64}", expected_sha256):
        raise ClaimError("Missing independent mapping fingerprint.")
    reader = _Reader(root)
    now = datetime.now(UTC) if now is None else now
    try:
        record = _strict_json(reader.read("applicability.json", digest=expected_sha256), "mapping proposal")
        if (type(record["version"]) is not int or record["version"] != 1
                or record["status"] != "proposal_only"
                or calibration.sha256 != CALIBRATION_SHA256
                or record["calibration_sha256"] != calibration.sha256
                or record["original_luid"] != calibration.adapter_luid):
            raise ClaimError("Mapping is not a proposal for the frozen calibration.")
        observed = _utc(record["observed_at_utc"])
        expires = _utc(record["expires_at_utc"])
        boot = _utc(record["boot_utc"])
        if not boot <= observed <= now < expires or (expires - observed).total_seconds() > 86400:
            raise ClaimError("Mapping observation is stale or has an invalid time window.")
        for key in ("host", "pci", "driver", "boot_utc", "current_luid"):
            if record[key] != current[key]:
                raise ClaimError(f"Current {key} does not match the mapping.")
        frozen_gpu = calibration.host["gpu"]
        if (record["pci"] != frozen_gpu["PNPDeviceID"] or record["driver"] != frozen_gpu["DriverVersion"]
                or not matches(r"0x[0-9A-Fa-f]{8}_0x[0-9A-Fa-f]{8}", record["current_luid"])):
            raise ClaimError("Mapping changes the calibrated PCI identity or driver.")
        instance = f"luid_{record['current_luid']}_phys_0"
        paths = {name: path.replace(calibration.adapter_instance, instance)
                 for name, path in calibration.counter_paths}
        if record["paths"] != paths:
            raise ClaimError("Proposed counter paths do not match the frozen counter definitions.")
        documents = {}
        for ref in record["evidence"]:
            name = ref["file"]
            if name not in {"dxgi.json", "host.json", "pdh.json"} or name in documents:
                raise ClaimError("Unexpected mapping evidence reference.")
            doc = _strict_json(reader.read(name, digest=ref["sha256"]), name)
            if not observed <= _utc(doc["observed_at_utc"]) <= now:
                raise ClaimError("Mapping evidence timestamp is inconsistent.")
            documents[name] = doc
        if set(documents) != {"dxgi.json", "host.json", "pdh.json"}:
            raise ClaimError("Mapping evidence is incomplete.")
        host = documents["host.json"]
        if any(host[key] != record[key] for key in ("host", "pci", "driver", "boot_utc")):
            raise ClaimError("Host evidence differs from the proposed mapping.")
        adapters = [row for row in documents["dxgi.json"]["adapters"] if row["luid"] == record["current_luid"]]
        if (len(adapters) != 1 or adapters[0] != record["gpu"] or record["gpu"] != current["gpu"]
                or adapters[0]["name"] != frozen_gpu["Name"]):
            raise ClaimError("DXGI identity does not corroborate the proposed adapter.")
        expected = {rf"\\{record['host']}{path}".casefold() for path in paths.values()}
        seen = set()
        for sample in documents["pdh.json"]["samples"]:
            name = sample["path"].casefold()
            if (name not in expected or name in seen or type(sample["status"]) is not int
                    or sample["status"] != 0 or not _numeric(sample["value"])
                    or not observed <= _utc(sample["at_utc"]) <= now):
                raise ClaimError("PDH evidence does not corroborate the exact counter paths.")
            seen.add(name)
        if seen != expected:
            raise ClaimError("PDH evidence is incomplete.")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, ClaimError):
            raise
        raise ClaimError("Mapping or evidence is missing or invalid.") from exc
    return record


def review_supplement(approval_root, proposal_root, *, approval_sha256, supplement_sha256,
                      proposal_sha256, calibration, current, now=None):
    """Verify user approval and the independent proposal; does not authorize execution."""
    now = datetime.now(UTC) if now is None else now
    if not all(matches(r"[0-9a-f]{64}", value)
               for value in (approval_sha256, supplement_sha256, proposal_sha256)):
        raise ClaimError("Independent supplement approval fingerprints are missing.")
    try:
        reader = _Reader(approval_root)
        supplement = _strict_json(reader.read("supplement.json", digest=supplement_sha256), "mapping supplement")
        approval = _strict_json(reader.read("approval.json", digest=approval_sha256), "mapping approval")
        proposal = review_mapping(
            proposal_root, expected_sha256=proposal_sha256, calibration=calibration, current=current, now=now,
        )
        binding = {"proposal_sha256": proposal_sha256, "calibration_sha256": calibration.sha256}
        if (supplement["version"] != "1.0" or supplement["scope"] != "counter_mapping_only"
                or supplement["execution_authorized"] is not False
                or approval["version"] != "1.0" or approval["decision"] != "approved_mapping_only"
                or approval["execution_authorized"] is not False
                or approval["supplement_sha256"] != supplement_sha256
                or any(doc[key] != value for key, value in binding.items() for doc in (approval, supplement))
                or not _utc(proposal["observed_at_utc"]) <= _utc(approval["approved_at_utc"]) <= now
                or any(_utc(supplement[key]) != _utc(proposal[key]) for key in ("boot_utc", "expires_at_utc"))
                or any(supplement[key] != proposal[key] for key in (
                    "host", "pci", "driver", "gpu", "original_luid", "current_luid",
                    "paths",
                ))):
            raise ClaimError("Protected supplement approval does not match the current mapping.")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ClaimError):
            raise
        raise ClaimError("Supplement approval is invalid.") from exc
    return {**supplement, "supplement_sha256": supplement_sha256}


def protected_mapping_verifier(approval_root, proposal_root, *, approval_sha256,
                               supplement_sha256, proposal_sha256, observe_current):
    """Create an Authority callback pinned to independently supplied fingerprints."""
    expected = {"supplement_sha256": supplement_sha256, "proposal_sha256": proposal_sha256}

    def verify(binding, calibration):
        if binding != expected:
            raise ClaimError("Session mapping differs from the independently approved binding.")
        return review_supplement(
            approval_root, proposal_root, approval_sha256=approval_sha256,
            calibration=calibration, current=observe_current(), **expected,
        )

    return verify
