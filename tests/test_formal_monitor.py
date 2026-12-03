import json
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from time import monotonic, sleep

import pytest

from benchmarks.formal_monitor import (
    CHILD_MEMORY,
    GIB,
    Phase,
    ProcessIdentity,
    ResourceMonitor,
    SamplerProcess,
)


SERVER = ProcessIdentity(123, "2026-01-02T03:04:05Z", 15)
CHILD = ProcessIdentity(234, "2026-01-02T03:04:08Z", SERVER.pid)
UNLOADED = Phase("unloaded", "nonresident")
RESIDENT = Phase("formal", "resident", CHILD)
SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks" / "sample_formal_resources.ps1"


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def monitor(clock, phase=UNLOADED, anchor=0):
    return ResourceMonitor(anchor=anchor, monitoring_id="monitor-1", adapter_id="gpu-1",
                           server=SERVER, phase=phase, clock=clock)


def frame(slot, *, anchor=0, phase=UNLOADED, **values):
    return {
        "monitoring_id": "monitor-1", "slot": slot, "utc": "2026-01-02T03:04:10.1234567Z",
        "monotonic": anchor + slot + 0.125,
        "adapter_id": "gpu-1",
        "server": asdict(SERVER), "server_status": "ok",
        "child": asdict(phase.child) if phase.child else None,
        "child_status": "ok" if phase.child else "absent",
        "values": {
            "dedicated_vram": 10 * GIB, "available_ram": 12 * GIB, "cpu_percent": 8,
            "working_set": GIB, "private_bytes": 2 * GIB, **values,
        },
    }


def ingest(state, clock, slot, *, phase=UNLOADED, **values):
    clock.now = slot + 0.25
    return state.ingest(frame(slot, phase=phase, **values))


def test_readiness_optional_and_sample_evidence():
    clock = Clock()
    state = monitor(clock)
    assert not state.state().permits_allowed
    sample = ingest(state, clock, 0)
    assert state.state().permits_allowed
    assert state.state().last_heartbeat == 0.25
    assert state.state().last_valid_sample == 0.125
    assert sample.utc.utcoffset().total_seconds() == 0
    assert sample.acquired == 0.125
    assert sample.not_applicable == CHILD_MEMORY
    assert all(sample.optional[key]["value"] is None and sample.optional[key]["reason"]
               for key in sample.optional)
    sample.values.clear()
    assert state.summarize(0, 1)["coverage_met"]
    (snapshot,) = state.samples()
    assert snapshot.values["dedicated_vram"] == 10 * GIB
    snapshot.values.clear()
    assert state.samples()[0].values["dedicated_vram"] == 10 * GIB


@pytest.mark.parametrize("change", [
    {"monitoring_id": "other"}, {"slot": True}, {"slot": -1},
    {"monotonic": 0.9}, {"monotonic": float("nan")}, {"utc": "2026-01-02T03:04:05"},
    {"utc": "2026-01-02T03:04:05+01:00"}, {"values": []},
    {"server_status": "ok", "server": None},
])
def test_invalid_frames_do_not_advance_heartbeat(change):
    clock = Clock()
    clock.now = 0.25
    state = monitor(clock)
    assert state.ingest({**frame(0), **change}) is None
    assert state.state().last_heartbeat is None


@pytest.mark.parametrize("metric,value", [
    ("cpu_percent", True), ("cpu_percent", 101), ("cpu_percent", float("inf")),
    ("available_ram", -1), ("available_ram", 4.0), ("dedicated_vram", None),
])
def test_invalid_readings_advance_only_heartbeat(metric, value):
    clock = Clock()
    state = monitor(clock)
    sample = ingest(state, clock, 0, **{metric: value})
    assert metric in sample.reasons
    assert state.state().last_heartbeat == 0.25
    assert state.state().last_valid_sample is None
    assert not state.state().permits_allowed


def test_duplicate_and_late_frames_never_backfill_slots():
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0)
    assert state.ingest(frame(0)) is None
    clock.now = 2.125
    assert state.ingest(frame(1)) is None
    assert state.summarize(0, 2)["missing_slots"] == (1,)


def test_pause_after_two_missing_slots_then_resume_with_new_valid_sample():
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0)
    clock.now = 2.99
    assert state.state().consecutive_missing == 1
    clock.now = 3
    assert state.state().paused
    assert not state.state().permits_allowed
    assert state.ingest(frame(2)) is None
    assert state.state().paused
    ingest(state, clock, 3)
    assert state.state().permits_allowed
    assert state.state().consecutive_missing == 0


def test_partial_samples_pause_and_stop_despite_heartbeat():
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0)
    ingest(state, clock, 1, cpu_percent=None)
    ingest(state, clock, 2, cpu_percent=None)
    assert state.state().paused
    assert state.state().last_heartbeat == 2.25
    assert state.state().last_valid_sample == 0.125
    ingest(state, clock, 3, cpu_percent=None)
    assert state.state().stop_reason == "monitoring_failure"
    ingest(state, clock, 4)
    assert not state.state().permits_allowed


def test_gap_strictly_greater_than_five_seconds():
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0)
    clock.now = 5.125
    # The missing-slots rule has already stopped the attempt.
    assert state.state().details == ("three_missing_slots",)
    clock.now += 0.0001
    assert state.state().details == ("three_missing_slots", "monitoring_gap")


@pytest.mark.parametrize("key,value,detail", [
    ("dedicated_vram", 15 * GIB, "dedicated_vram_limit"),
    ("dedicated_vram", 15 * GIB + 1, "dedicated_vram_limit"),
    ("available_ram", 4 * GIB, "available_ram_limit"),
    ("available_ram", 4 * GIB - 1, "available_ram_limit"),
])
def test_exact_runtime_limits_also_apply_to_partial_samples(key, value, detail):
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0, cpu_percent=None, **{key: value})
    assert state.state().stop_reason == "resource_safety_stop"
    assert detail in state.state().details


@pytest.mark.parametrize("vram,ram,selection", [
    (12 * GIB, 8 * GIB, True),
    (12 * GIB + 1, 8 * GIB, False),
    (12 * GIB, 8 * GIB - 1, False),
    (15 * GIB - 1, 4 * GIB + 1, False),
])
def test_selection_limits_do_not_stop_runtime(vram, ram, selection):
    clock = Clock()
    state = monitor(clock)
    ingest(state, clock, 0, dedicated_vram=vram, available_ram=ram)
    assert state.state().permits_allowed
    assert state.summarize(0, 1)["selection_resource_thresholds_met"] is selection


@pytest.mark.parametrize("target,change,detail", [
    ("server", {"started_utc": "2026-01-02T03:04:06Z"}, "server_identity_changed"),
    ("server", {"pid": 124}, "server_identity_changed"),
    ("child", {"started_utc": "2026-01-02T03:04:09Z"}, "child_identity_changed"),
    ("child", {"parent_pid": 111}, "invalid_child_parentage"),
])
def test_pid_reuse_and_process_drift(target, change, detail):
    clock = Clock()
    clock.now = 0.25
    state = monitor(clock, RESIDENT)
    body = frame(0, phase=RESIDENT)
    body[target].update(change)
    sample = state.ingest(body)
    assert "working_set" not in sample.values
    assert state.state().stop_reason == "monitoring_failure"
    assert detail in state.state().details


@pytest.mark.parametrize("process", ["child", "server"])
def test_exit_of_required_process_stops_immediately(process):
    clock = Clock()
    clock.now = 0.25
    state = monitor(clock, RESIDENT)
    body = frame(0, phase=RESIDENT)
    body[process] = None
    body[f"{process}_status"] = "absent"
    state.ingest(body)
    assert f"{process}_identity_changed" in state.state().details


def test_ambiguous_adapter_does_not_use_unattributed_vram():
    clock = Clock()
    state = monitor(clock)
    for slot in range(3):
        clock.now = slot + 0.25
        sample = state.ingest({
            **frame(slot, dedicated_vram=16 * GIB), "adapter_id": None,
            "optional": {"shared_gpu": {"value": GIB, "reason": None}},
        })
        assert sample.reasons["dedicated_vram"] == "adapter_attribution_unverified"
        assert sample.optional["shared_gpu"] == {"value": None, "reason": "attribution_unverified"}
    assert state.state().stop_reason == "monitoring_failure"
    assert state.summarize(0, 3)["resources"]["dedicated_vram"] is None


def test_changed_adapter_latches_stop():
    clock = Clock()
    clock.now = 0.25
    state = monitor(clock)
    state.ingest({**frame(0), "adapter_id": "gpu-2"})
    assert state.state().details == ("adapter_identity_changed",)


def test_resident_phase_requires_its_own_fresh_sample():
    clock = Clock()
    state = monitor(clock)
    state.schedule_phase(1, RESIDENT)
    ingest(state, clock, 0)
    clock.now = 1
    assert not state.state().permits_allowed
    sample = ingest(state, clock, 1, phase=RESIDENT)
    assert state.state().permits_allowed
    assert not sample.not_applicable
    assert sample.values["working_set"] == GIB
    assert state.summarize(0, 2)["coverage"]["private_bytes"] == {
        "valid": 1, "expected": 1, "fraction": 1,
    }


def test_unloaded_requires_confirmed_child_absence_and_child_must_not_change():
    clock = Clock()
    state = monitor(clock)
    clock.now = 0.25
    sample = state.ingest({**frame(0), "child_status": "ambiguous"})
    assert "child_absence" in sample.reasons
    assert not sample.not_applicable
    state.schedule_phase(1, RESIDENT)
    with pytest.raises(ValueError, match="cannot change"):
        state.schedule_phase(2, UNLOADED)


def test_stop_latch_preserves_primary_and_accumulates_unique_evidence():
    clock = Clock()
    state = monitor(clock)
    state.resource_fault("gpu_driver_reset")
    state.sampler_failed()
    state.resource_fault("gpu_driver_reset")
    ingest(state, clock, 0)
    assert state.state().stop_reason == "resource_safety_stop"
    assert state.state().details == ("gpu_driver_reset", "sampler_exited")
    assert not state.state().permits_allowed


@pytest.mark.parametrize("invalid_slots,expected", [((5,), True), ((5, 10), False)])
def test_coverage_uses_each_scheduled_applicable_slot_once(invalid_slots, expected):
    clock = Clock()
    state = monitor(clock, RESIDENT)
    for slot in range(20):
        reading = None if slot in invalid_slots else GIB
        ingest(state, clock, slot, phase=RESIDENT, working_set=reading)
    summary = state.summarize(0, 20)
    assert summary["coverage_met"] is expected
    assert summary["coverage"]["working_set"]["fraction"] == (20 - len(invalid_slots)) / 20
    assert summary["coverage"]["private_bytes"]["fraction"] == 1
    assert summary["missing_slots"] == invalid_slots
    assert summary["interval_seconds"] == {"median": 1, "p95": 1, "max": 1}


def test_unloaded_and_resident_baselines_and_peak_deltas():
    clock = Clock()
    state = monitor(clock)
    state.schedule_phase(10, RESIDENT)
    for slot in range(10):
        ingest(state, clock, slot, dedicated_vram=GIB + slot)
    unloaded = state.baseline(10, resident=False, cpu_idle_limit=8, vram_fluctuation_limit=9)
    assert unloaded["dedicated_vram"] == GIB + 4.5
    assert state.baseline(10, resident=False, cpu_idle_limit=8, vram_fluctuation_limit=8) is None
    for slot in range(10, 13):
        ingest(state, clock, slot, phase=RESIDENT, working_set=GIB + slot)
    resident = state.baseline(13, resident=True)
    assert resident["working_set"] == GIB + 11
    assert state.baseline(12, resident=True) is None
    summary = state.summarize(0, 13, baseline=unloaded)
    assert summary["resources"]["working_set"]["peak"] == GIB + 12
    assert summary["baseline_changes"]["dedicated_vram"] == 9 * GIB - 4.5


def wait_until(predicate):
    deadline = monotonic() + 3
    while not predicate() and monotonic() < deadline:
        sleep(0.01)
    assert predicate()


@pytest.mark.parametrize("body", ["raise SystemExit(9)", "print('x' * 20000, flush=True)"])
def test_sampler_exit_or_invalid_frame_latches_failure(body):
    state = monitor(monotonic, anchor=monotonic() + 10)
    with SamplerProcess([sys.executable, "-B", "-c", body], state):
        wait_until(lambda: state._stop is not None)
    assert state.state().stop_reason == "monitoring_failure"


def test_independent_watchdog_stops_on_blocked_sampler_and_cleanup_reaps_it():
    clock = Clock()
    state = monitor(clock)
    with SamplerProcess([sys.executable, "-B", "-c", "import time; time.sleep(60)"],
                        state, cleanup_timeout=0.5) as sampler:
        assert sampler.returncode is None
        clock.now = 3.5
        # Read the latch directly so the test itself never drives the watchdog.
        wait_until(lambda: state._stop is not None)
        assert sampler.returncode is None
    assert sampler.returncode is not None
    assert state.state().details == ("three_missing_slots",)


def test_subprocess_delivers_synthetic_valid_sample():
    clock = Clock()
    clock.now = 0.25
    state = monitor(clock)
    body = f"import time; print({json.dumps(frame(0))!r}, flush=True); time.sleep(60)"
    with SamplerProcess([sys.executable, "-B", "-c", body], state) as sampler:
        wait_until(lambda: state.state().permits_allowed)
    assert sampler.returncode is not None


@pytest.mark.parametrize("received,reason", [
    (1.0, "receive_deadline_exceeded"),
    (1.125, "receive_deadline_exceeded"),
    (0.1, "acquisition_after_receive"),
])
def test_rejection_records_actual_receive_time_and_reason(received, reason):
    clock = Clock()
    clock.now = received
    state = monitor(clock)
    body = {**frame(0), "serialization_finished_monotonic": 0.2}
    assert state.ingest(body) is None
    (rejection,) = state.rejections()
    assert rejection["slot"] == 0
    assert rejection["acquired"] == 0.125
    assert rejection["received"] == received
    assert rejection["received_utc"].endswith("+00:00")
    assert rejection["reason"] == reason
    assert state.state().last_heartbeat is None
    assert state.summarize(0, 1)["rejected_records"] == (rejection,)


def test_duplicate_rejection_and_successful_delivery_timing():
    clock = Clock()
    clock.now = 0.5
    state = monitor(clock)
    body = {
        **frame(0), "counter_started_monotonic": 0.1, "process_started_monotonic": 0.125,
        "process_finished_monotonic": 0.25, "serialization_started_monotonic": 0.3,
        "serialization_finished_monotonic": 0.375,
    }
    sample = state.ingest(body)
    assert sample.received == 0.5
    assert sample.received_utc.endswith("+00:00")
    assert sample.timing["delivery_seconds"] == 0.125
    assert sample.timing["counter_started_monotonic"] == 0.1
    clock.now = 0.75
    assert state.ingest(body) is None
    (rejection,) = state.rejections()
    assert rejection["reason"] == "duplicate_slot"
    assert rejection["received"] == 0.75


def run_powershell(tmp_path, code, *arguments):
    powershell = shutil.which("powershell")
    if powershell is None:
        pytest.skip("Windows PowerShell is required for sampler verification.")
    harness = tmp_path / "synthetic.ps1"
    harness.write_text(code, encoding="utf-8")
    return subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness), str(SCRIPT), *map(str, arguments)],
        capture_output=True, encoding="utf-8", timeout=15,
    )


def test_powershell_schedule_uses_absolute_deadlines_and_reports_elapsed_slots(tmp_path):
    result = run_powershell(tmp_path, r"""
param($Sampler)
. $Sampler
$script:now = 99.5
$script:events = [System.Collections.Generic.List[object]]::new()
try {
    Invoke-SamplingSchedule 100 { $script:now } {
        param($Seconds)
        $script:now += $Seconds
    } {
        param($Slot, $Deadline)
        if ($Slot -eq 5) { throw 'synthetic_done' }
        $script:events.Add(@('capture', $Slot, $script:now, $Deadline))
        $script:now += @{0=0.35; 1=0.75; 2=2.2; 4=0.15}[[int]$Slot]
    } {
        param($Slot, $Reason, $Observed)
        $script:events.Add(@($Reason, $Slot, $Observed))
    }
} catch {
    if ($_.Exception.Message -ne 'synthetic_done') { throw }
}
ConvertTo-Json -InputObject @($script:events.ToArray()) -Compress
""")
    assert result.returncode == 0, result.stderr
    events = json.loads(result.stdout)
    assert events[:3] == [
        ["capture", 0, 100, 101], ["capture", 1, 101, 102], ["capture", 2, 102, 103],
    ]
    assert events[3] == ["slot_elapsed_before_collection", 3, 104.2]
    assert events[4] == ["capture", 4, 104.2, 105]


@pytest.mark.parametrize("fault", ["", "optional_unavailable", "wrong_adapter", "counter_overrun", "prime_failure"])
def test_powershell_sampler_with_synthetic_providers(tmp_path, fault):
    configuration = {
        "monitoring_id": "monitor-1", "adapter_id": "gpu-1", "adapter_instance": "example",
        "anchor": 100, "port": 11434, "child_names": ["synthetic.exe"],
        "counters": {
            "cpu_percent": r"\CPU(_Total)\Usage", "available_ram": r"\RAM\Available",
            "dedicated_vram": r"\GPU(example)\Dedicated", "shared_gpu": r"\GPU(example)\Shared",
        },
    }
    if fault == "wrong_adapter":
        configuration["counters"]["dedicated_vram"] = r"\GPU(other)\Dedicated"
    config = tmp_path / "config.json"
    config.write_text(json.dumps(configuration), encoding="utf-8")
    result = run_powershell(tmp_path, r"""
param($Sampler, $InputConfig, $Fault)
. $Sampler
$script:now = 99.5
$script:collections = 0
$script:disposed = 0
function New-ResourceQuery {
    $query = [pscustomobject] @{}
    $query | Add-Member -MemberType ScriptMethod -Name Add -Value {
        param($Path)
        if ($Fault -eq 'optional_unavailable' -and $Path -like '*Shared') { throw 'unavailable' }
        $Path
    }
    $query | Add-Member -MemberType ScriptMethod -Name Collect -Value {
        $script:collections++
        if ($script:collections -eq 4) { throw 'synthetic_done' }
        if ($Fault -eq 'prime_failure' -and $script:collections -eq 1) { return 1 }
        if ($Fault -eq 'counter_overrun' -and $script:collections -eq 2) { $script:now += 1.1 }
        else { $script:now += 0.02 }
        return 0
    }
    $query | Add-Member -MemberType ScriptMethod -Name Read -Value {
        param($Path)
        switch -Wildcard ($Path) {
            '*Usage' { return 8.0 }
            '*Available' { return 12884901888.0 }
            '*Dedicated' { return 10737418240.0 }
            '*Shared' { return 1024.0 }
        }
    }
    $query | Add-Member -MemberType ScriptMethod -Name Dispose -Value { $script:disposed++ }
    $query
}
function Get-NetTCPConnection {
    param($State)
    $script:now += 0.2
    [pscustomobject] @{ LocalPort=11434; OwningProcess=123 }
}
function Get-CimInstance {
    param($Class, $Filter)
    if ($Filter -eq 'ProcessId = 123') {
        [pscustomobject] @{ ProcessId=123; ParentProcessId=15; CreationDate=[datetime]'2026-01-02T03:04:05Z' }
    } else {
        [pscustomobject] @{ ProcessId=234; ParentProcessId=123; CreationDate=[datetime]'2026-01-02T03:04:08Z'; Name='synthetic.exe' }
    }
}
function Get-Process {
    param($Id)
    $process = [pscustomobject] @{
        StartTime=[datetime]'2026-01-02T03:04:08Z'; HasExited=$false;
        WorkingSet64=[long]1073741824; PrivateMemorySize64=[long]2147483648
    }
    $process | Add-Member -MemberType ScriptMethod -Name Dispose -Value {}
    $process
}
try {
    Invoke-ResourceSampler (Get-Content -LiteralPath $InputConfig -Raw | ConvertFrom-Json) {
        $script:now
    } {
        param($Seconds)
        $script:now += $Seconds
    }
} catch {
    if ($_.Exception.Message -notlike '*synthetic_done*') { throw }
}
if ($script:disposed -ne 1) { throw 'Persistent query was not closed.' }
""", config, fault or "normal")
    if fault == "wrong_adapter":
        assert result.returncode != 0
        assert "verified adapter instance" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    records = list(map(json.loads, result.stdout.splitlines()))
    if fault == "counter_overrun":
        assert [row["slot"] for row in records] == [1]
        assert json.loads(result.stderr)["reason"] == "counter_collection_overran_slot"
    else:
        assert [row["slot"] for row in records] == [0, 1]
        assert [row["counter_started_monotonic"] for row in records] == [100, 101]
    for row in records:
        expected_cpu = None if fault == "prime_failure" and row["slot"] == 0 else 8
        assert row["values"]["cpu_percent"] == expected_cpu
        assert row["values"]["available_ram"] == 12 * GIB
        assert row["values"]["working_set"] == GIB
        assert row["values"]["private_bytes"] == 2 * GIB
        assert row["child"]["parent_pid"] == SERVER.pid
        assert row["adapter_id"] == "gpu-1"
        assert row["values"]["dedicated_vram"] == 10 * GIB
        assert row["process_finished_monotonic"] - row["process_started_monotonic"] == pytest.approx(0.2)
        assert row["serialization_finished_monotonic"] >= row["serialization_started_monotonic"]
        assert row["optional"]["shared_gpu"]["value"] == (None if fault == "optional_unavailable" else 1024)


def test_windows_pdh_query_can_be_opened_and_closed_without_sampling(tmp_path):
    result = run_powershell(tmp_path, r"""
param($Sampler)
. $Sampler
$query = New-ResourceQuery
$query.Dispose()
""")
    assert result.returncode == 0, result.stderr

