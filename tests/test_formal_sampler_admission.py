from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks import formal_sampler_admission as admission
from benchmarks.formal_attempt_store import ClaimError, sha256


@pytest.fixture
def setup():
    calibration = SimpleNamespace(sha256=admission.CALIBRATION_SHA256, adapter_luid="frozen",
                                  counter_paths=(("cpu_percent", "cpu"),), adapter_instance="adapter")
    monitor = Mock(adapter_id="RX7600XT-DXGI-frozen", monitoring_id="test-monitor", anchor=1)
    return calibration, monitor


def test_sampler_admission_latches_drift_before_start(tmp_path, setup, monkeypatch):
    calibration, monitor = setup
    start = Mock()
    monkeypatch.setattr(admission, "SamplerProcess", start)
    kwargs = dict(calibration=calibration, observed_luid="current", observed_paths={"cpu_percent": "cpu"},
                  monitor=monitor, config_path=tmp_path / "config.json",
                  sampler_path=tmp_path / "sampler.ps1", sampler_sha256="0" * 64)
    with pytest.raises(ClaimError, match="differ"):
        admission.start_sampler(**kwargs)
    start.assert_not_called()
    monitor.sampler_failed.assert_called_once_with("calibrated_counter_mapping_mismatch")
    assert not kwargs["config_path"].exists()


@pytest.mark.skipif(admission.os.name != "nt", reason="Windows PowerShell sampler")
def test_sampler_admission_binds_configuration_and_command(tmp_path, setup, monkeypatch):
    import json

    calibration, monitor = setup
    start = Mock()
    monkeypatch.setattr(admission, "SamplerProcess", start)
    sampler = tmp_path / "sampler.ps1"
    sampler.write_bytes(b"offline fixture")
    config = tmp_path / "config.json"
    assert admission.start_sampler(
        calibration=calibration, observed_luid="frozen", observed_paths={"cpu_percent": "cpu"},
        monitor=monitor, config_path=config, sampler_path=sampler, sampler_sha256=sha256(sampler.read_bytes()),
    ) is start.return_value
    assert start.call_args.args[0][-4:] == ["-File", str(sampler), "-ConfigPath", str(config)]
    assert json.loads(config.read_bytes())["anchor"] == 1
    monitor.sampler_failed.assert_not_called()


def test_supplemented_sampler_publishes_exact_binding_once(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from benchmarks.compare_intent_runs import TrustRequest
    from benchmarks.formal_authority import AuthorityLedger

    protected = tmp_path / "protected"
    protected.mkdir()
    ledger = AuthorityLedger(protected)
    request = TrustRequest(
        "attempt_execution_authorization", "session", "a" * 40, "grant", "attempt",
        "b" * 64, (("calibration/v1.json", "c" * 64),), "round-1-4b", "d" * 64, "e" * 64,
    )
    ledger.issue(request, datetime.now(UTC) + timedelta(minutes=1))
    assert ledger.consume(request)
    monitor = Mock(adapter_id="RX7600XT-DXGI-current", monitoring_id="test-monitor", anchor=1)
    approve = Mock(return_value={"current_luid": "current", "paths": {"dedicated_vram": "current-path"}})
    monkeypatch.setattr(admission, "review_supplement", approve)
    spawn = Mock()
    monkeypatch.setattr(admission, "_start_sampler", spawn)
    options = dict(ledger=ledger, request=request, monitor=monitor, config_path=protected / "monitoring.json",
                   sampler_path=tmp_path / "sampler.ps1", sampler_sha256="f" * 64,
                   approval_root=protected / "approved", proposal_root=protected / "proposal",
                   approval_sha256="9" * 64, calibration=object(), current={})
    assert admission.start_supplemented_sampler(**options) is spawn.return_value
    binding = {"supplement_sha256": "d" * 64, "proposal_sha256": "e" * 64}
    assert spawn.call_args.kwargs["mapping_binding"] == binding
    assert approve.call_args.kwargs["proposal_sha256"] == binding["proposal_sha256"]
    with pytest.raises(ClaimError, match="one-time admission"):
        admission.start_supplemented_sampler(**options)
    spawn.assert_called_once()


@pytest.mark.skipif(admission.os.name != "nt", reason="Windows PowerShell sampler")
@pytest.mark.parametrize("fault", ["none", "cim_image", "native_image", "parent", "pid_reuse"])
def test_windows_sampler_checks_actual_child_image_and_lifetime(fault):
    import json
    import os
    from pathlib import Path
    import subprocess

    sampler = Path(admission.__file__).with_name("sample_formal_resources.ps1")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    code = r"""
. 'SAMPLER'
$fault = 'FAULT'
$config = [pscustomobject]@{
    port = 11434; child_names = @('llama-server.exe')
    formal_child_executable = 'C:\trusted\llama-server.exe'
}
$utc = [datetime]::new(2026, 1, 1, 0, 0, 0, [DateTimeKind]::Utc)
function Get-NetTCPConnection { param($State) [pscustomobject]@{ LocalPort=11434; OwningProcess=101 } }
function Get-CimInstance {
    param($ClassName, $Filter)
    if ($Filter -eq 'ProcessId = 101') {
        return [pscustomobject]@{ ProcessId=101; ParentProcessId=1; CreationDate=$utc }
    }
    [pscustomobject]@{
        ProcessId=202; ParentProcessId=$(if($fault -eq 'parent'){99}else{101})
        CreationDate=$utc.AddSeconds(1); Name='llama-server.exe'
        ExecutablePath=$(if($fault -eq 'cim_image'){'C:\wrong\llama-server.exe'}else{$config.formal_child_executable})
    }
}
function Get-Process {
    param($Id)
    $item = [pscustomobject]@{
        StartTime=$(if($fault -eq 'pid_reuse'){$utc.AddSeconds(2)}else{$utc.AddSeconds(1)})
        HasExited=$false; WorkingSet64=1024; PrivateMemorySize64=2048
        Path=$(if($fault -eq 'native_image'){'C:\wrong\llama-server.exe'}else{$config.formal_child_executable})
    }
    Add-Member -InputObject $item -MemberType ScriptMethod -Name Dispose -Value {}
    $item
}
Get-ProcessSample | ConvertTo-Json -Compress
"""
    code = code.replace("SAMPLER", str(sampler).replace("'", "''")).replace("FAULT", fault)
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", code],
                            text=True, capture_output=True, timeout=15, check=True)
    sample = json.loads(result.stdout)
    if fault == "none":
        assert sample["child_status"] == "ok"
        assert sample["child"]["pid"] == 202
        assert sample["working_set"] == 1024
    else:
        assert sample["child_status"] == "unavailable"
        assert sample["child"] is None
        assert sample["working_set"] is None
