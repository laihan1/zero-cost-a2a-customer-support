import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from benchmarks.formal_attempt_store import ClaimError, sha256
from benchmarks.formal_gpu_mapping import CALIBRATION_SHA256, review_mapping


@pytest.fixture
def proposal(tmp_path):
    now = datetime(2026, 12, 3, tzinfo=UTC)
    observed = (now - timedelta(seconds=10)).isoformat()
    boot = (now - timedelta(hours=1)).isoformat()
    old, new = "0x00000000_0x02C562E6", "0x00000000_0x00010E17"
    gpu = {"name": "AMD Radeon RX 7600 XT", "luid": new}
    current = dict(host="DESKTOP", boot_utc=boot, pci="PCI fixture", driver="driver", current_luid=new, gpu=gpu)
    original = rf"\GPU Adapter Memory(luid_{old}_phys_0)\Dedicated Usage"
    path = original.replace(old, new)
    calibration = SimpleNamespace(
        sha256=CALIBRATION_SHA256, adapter_luid=old, adapter_instance=f"luid_{old}_phys_0",
        counter_paths=(("dedicated_vram", original),),
        host={"gpu": {"PNPDeviceID": current["pci"], "DriverVersion": current["driver"], "Name": gpu["name"]}},
    )
    documents = {
        "dxgi.json": {"adapters": [gpu]},
        "host.json": {key: current[key] for key in ("host", "boot_utc", "pci", "driver")},
        "pdh.json": {"samples": [{"path": r"\\desktop" + path, "status": 0, "value": 42.5, "at_utc": observed}]},
    }
    references = []
    for filename, data in documents.items():
        payload = json.dumps({"observed_at_utc": observed, **data}).encode()
        (tmp_path / filename).write_bytes(payload)
        references.append({"file": filename, "sha256": sha256(payload)})
    record = json.dumps({
        "version": 1, "status": "proposal_only", "calibration_sha256": CALIBRATION_SHA256,
        "original_luid": old, "observed_at_utc": observed,
        "expires_at_utc": (now + timedelta(hours=1)).isoformat(),
        "paths": {"dedicated_vram": path}, "evidence": references, **current,
    }).encode()
    (tmp_path / "applicability.json").write_bytes(record)
    return dict(expected_sha256=sha256(record), calibration=calibration, current=current, now=now)


def test_exact_proposal_is_reviewable_but_is_not_approval(tmp_path, proposal):
    assert review_mapping(tmp_path, **proposal)["status"] == "proposal_only"


@pytest.mark.parametrize("fault", ["missing", "stale", "boot", "luid", "record_changed", "evidence_changed"])
def test_mapping_review_fails_closed(tmp_path, proposal, fault):
    if fault == "missing":
        (tmp_path / "applicability.json").unlink()
    elif fault == "stale":
        proposal["now"] += timedelta(hours=2)
    elif fault == "boot":
        proposal["current"]["boot_utc"] = proposal["now"].isoformat()
    elif fault == "luid":
        proposal["current"]["current_luid"] = "0x00000000_0x00000010"
    else:
        name = "applicability.json" if fault == "record_changed" else "pdh.json"
        path = tmp_path / name
        path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ClaimError):
        review_mapping(tmp_path, **proposal)


def test_supplement_requires_separately_pinned_approval_and_never_authorizes_execution(tmp_path, proposal):
    from benchmarks.formal_gpu_mapping import review_supplement

    record = review_mapping(tmp_path, **proposal)
    approved = tmp_path / "approved"
    approved.mkdir()
    fields = ("host", "pci", "driver", "boot_utc", "gpu", "original_luid", "current_luid", "paths", "expires_at_utc")
    binding = {"proposal_sha256": proposal["expected_sha256"], "calibration_sha256": CALIBRATION_SHA256}
    supplement = json.dumps({
        "version": "1.0", "scope": "counter_mapping_only", "execution_authorized": False,
        **binding, **{name: record[name] for name in fields},
    }).encode()
    (approved / "supplement.json").write_bytes(supplement)
    approval = json.dumps({
        "version": "1.0", "decision": "approved_mapping_only", "execution_authorized": False,
        "supplement_sha256": sha256(supplement), "approved_at_utc": proposal["now"].isoformat(), **binding,
    }).encode()
    (approved / "approval.json").write_bytes(approval)
    options = {key: proposal[key] for key in ("calibration", "current", "now")}
    options.update(approval_sha256=sha256(approval), supplement_sha256=sha256(supplement),
                   proposal_sha256=proposal["expected_sha256"])
    assert review_supplement(approved, tmp_path, **options)["execution_authorized"] is False
    (approved / "approval.json").write_bytes(approval + b"\n")
    with pytest.raises(ClaimError):
        review_supplement(approved, tmp_path, **options)
