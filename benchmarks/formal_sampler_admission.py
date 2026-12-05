"""Authority-owned sampler admission against an exact frozen adapter mapping."""

import os
from pathlib import Path

from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_gpu_mapping import review_supplement
from benchmarks.formal_calibration import CALIBRATION_SHA256
from benchmarks.formal_monitor import SamplerProcess


def start_sampler(*, calibration, observed_luid, observed_paths, monitor, config_path, sampler_path,
                  sampler_sha256):
    """Start only after Authority independently reconciles the observed mapping."""
    if (calibration.sha256 != CALIBRATION_SHA256
            or not isinstance(observed_luid, str)
            or observed_luid.casefold() != calibration.adapter_luid.casefold()
            or observed_paths != dict(calibration.counter_paths)
            or monitor.adapter_id != f"RX7600XT-DXGI-{calibration.adapter_luid}"):
        monitor.sampler_failed("calibrated_counter_mapping_mismatch")
        raise ClaimError("Observed adapter and counters differ from the frozen calibration.")
    return _start_sampler(monitor, config_path, sampler_path, sampler_sha256,
                          calibration.adapter_instance, observed_paths)


def start_supplemented_sampler(*, ledger, request, monitor, config_path, sampler_path,
                               sampler_sha256, approval_root, proposal_root, approval_sha256,
                               calibration, current, formal_child_executable=None):
    """Recheck current Authority evidence and durably reserve one mapped sampler."""
    try:
        if not isinstance(ledger, AuthorityLedger):
            raise ClaimError("A protected Authority ledger is required.")
        protected = ledger.path.parent
        paths = [Path(path) for path in (approval_root, proposal_root, config_path)]
        if any(path.resolve() != path or not path.is_relative_to(protected) for path in paths):
            raise ClaimError("Supplement and monitoring evidence require protected paths.")
        binding = {
            "supplement_sha256": request.mapping_supplement_sha256,
            "proposal_sha256": request.mapping_proposal_sha256,
        }
        supplement = review_supplement(
            approval_root, proposal_root, approval_sha256=approval_sha256, calibration=calibration,
            current=current, **binding,
        )
        luid = supplement["current_luid"]
        if monitor.adapter_id != f"RX7600XT-DXGI-{luid}" or not ledger.admit_sampler(request):
            raise ClaimError("Mapped sampler identity or one-time admission was rejected.")
        return _start_sampler(
            monitor, config_path, sampler_path, sampler_sha256, f"luid_{luid}_phys_0",
            supplement["paths"], mapping_binding=binding,
            owner={"session_id": request.session_id, "attempt_id": request.item_id,
                   "authorization_id": request.authorization_id, "monitoring_id": monitor.monitoring_id},
            **({"diagnostic": True} if request.kind == "live_diagnostic_monitor_authorization" else {}),
            **({"formal_child_executable": formal_child_executable} if formal_child_executable else {}),
        )
    except (OSError, ValueError, AttributeError, KeyError):
        monitor.sampler_failed("supplemented_sampler_rejected")
        raise


def _start_sampler(monitor, config_path, sampler_path, sampler_sha256, instance, counters,
                   *, mapping_binding=None, diagnostic=False, owner=None, formal_child_executable=None):
    sampler_path = Path(sampler_path)
    config_path = Path(config_path)
    try:
        if os.name != "nt" or any(p.resolve() != p for p in (sampler_path, config_path)):
            raise ClaimError("Authority sampler and configuration require canonical Windows paths.")
        if sha256(sampler_path.read_bytes()) != sampler_sha256:
            raise ClaimError("Authority sampler fingerprint mismatch.")
        if formal_child_executable is not None:
            child = Path(formal_child_executable)
            if child.name.casefold() != "llama-server.exe" or child.resolve(strict=True) != child or not child.is_file():
                raise ClaimError("Formal sampler requires the exact trusted inference executable.")
        system = Path(os.environ["SystemRoot"]).resolve(strict=True)
        powershell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if powershell.resolve(strict=True) != powershell:
            raise ClaimError("Authority PowerShell path redirects.")
        stop_path = config_path.with_suffix(".stop")
        if owner is not None and stop_path.exists():
            raise ClaimError("Sampler stop path already exists.")
        publish(config_path, json_bytes({
            "monitoring_id": monitor.monitoring_id, "adapter_id": monitor.adapter_id,
            "adapter_instance": instance, "anchor": monitor.anchor,
            "port": 11434, "child_names": (
                ["llama-server.exe"] if formal_child_executable else
                ["ollama.exe", "ollama_llama_server.exe"] + (["llama-server.exe"] if diagnostic else [])
            ),
            "counters": counters,
            **({"formal_child_executable": str(formal_child_executable)} if formal_child_executable else {}),
            **({"supplemental": True} if diagnostic else {}),
            **({"mapping_binding": mapping_binding} if mapping_binding is not None else {}),
            **({"stop_path": str(stop_path)} if owner is not None else {}),
        }))
        env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
        if mapping_binding is not None:
            # Windows PowerShell compiles the PDH helper with Add-Type.
            env.update(TEMP=str(config_path.parent), TMP=str(config_path.parent))
        return SamplerProcess(
            [str(powershell), "-NoProfile", "-NonInteractive", "-File", str(sampler_path),
             "-ConfigPath", str(config_path)], monitor, env=env, cwd=system,
            **({"ownership": {**owner, "stop_path": str(stop_path)}} if owner is not None else {}),
        )
    except (OSError, ValueError, KeyError):
        monitor.sampler_failed("sampler_preflight_failed")
        raise
