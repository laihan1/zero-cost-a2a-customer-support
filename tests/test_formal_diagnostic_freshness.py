from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import pytest

from benchmarks import formal_independent_monitoring as monitoring
from benchmarks.formal_monitor import GIB, Phase
from test_formal_attempt_store import CHILD, SERVER
from test_formal_independent_monitoring import frame


@pytest.fixture
def sampler(monkeypatch):
    clock = [0.1]
    monitor = monitoring.DiagnosticMonitoring(
        anchor=0, monitoring_id="freshness", adapter_id="fixture", server=SERVER,
        phase=Phase("diagnostic", "resident", CHILD), clock=lambda: clock[0],
    )
    monitor._sampler = SimpleNamespace(returncode=None)
    monitor._last_mapping_review = monotonic()
    monitor._mapping_expiry = datetime.now(UTC) + timedelta(minutes=1)
    peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})
    queries = []
    handles = []
    exited = set()
    native_delay = [0.0]
    native_mismatch = set()

    @contextmanager
    def existing(pid):
        handles.append(pid)
        identity = SERVER if pid == SERVER.pid else CHILD

        def observe():
            queries.append(pid)
            if pid == SERVER.pid:
                clock[0] += native_delay[0]
            result = asdict(identity)
            if pid in native_mismatch:
                result["started_utc"] = "2026-12-03T05:00:00+00:00"
            return result

        yield SimpleNamespace(observe=observe, poll=lambda: 0 if pid in exited else None)

    monkeypatch.setattr(monitoring.WindowsRunner, "existing", existing)
    with ExitStack() as monitor._handles:
        assert monitor.ingest(frame(peer, 0, monotonic=0))
        yield SimpleNamespace(monitor=monitor, clock=clock, peer=peer, handles=handles, queries=queries,
                              exited=exited, native_delay=native_delay, native_mismatch=native_mismatch)


def extra(slot, *, acquired, sent):
    return dict(kind="diagnostic_supplement", slot=slot, monitoring_id="freshness", adapter_id="fixture",
                monotonic=acquired, utc=datetime.now(UTC).isoformat(), counter_started_monotonic=acquired,
                serialization_finished_monotonic=sent,
                values={"cpu_percent": 12, "available_ram": 12 * GIB, "dedicated_vram": GIB})


@pytest.mark.parametrize(("boundary", "fresh"), [(1.113470, False), (0.999999, True), (1.0, False)])
def test_exact_boundary_age(sampler, boundary, fresh):
    sampler.clock[0] = boundary
    seal = sampler.monitor.completion_boundary(boundary)
    assert seal["age_seconds"] == boundary
    assert seal["fresh"] is fresh


def test_formal_sample_cannot_backdate_native_child_verification(sampler):
    monitor = sampler.monitor
    sampler.clock[0] = 0.2
    assert monitor.completion_boundary(0.05)["observation"] is None
    assert monitor.completion_boundary(0.2)["observation"]["eligible_at"] == 0.1


@pytest.mark.parametrize("acquired", [0.5, 0.8])
def test_late_delivery_or_post_completion_capture_never_qualifies(sampler, acquired):
    sampler.clock[0] = 0.9
    assert sampler.monitor.ingest(extra(0, acquired=acquired, sent=0.85))
    assert sampler.monitor.completion_boundary(0.75)["observation"]["source"] == "formal"


def test_identity_query_delay_is_not_backdated_and_existing_handles_are_reused(sampler):
    monitor = sampler.monitor
    sampler.native_delay[0] = 0.35
    sampler.clock[0] = 0.55
    first = monitor.ingest(extra(0, acquired=.52, sent=.54))
    assert first["eligible_at"] == pytest.approx(.9)
    assert monitor.completion_boundary(.85)["observation"]["source"] == "formal"
    assert monitor.completion_boundary(.95)["observation"]["source"] == "supplemental"
    sampler.clock[0] = 1.25
    assert monitor.ingest(frame(sampler.peer, 1))
    sampler.clock[0] = 1.78
    second = monitor.ingest(extra(1, acquired=1.73, sent=1.77))
    assert second["eligible_at"] == 1.78
    assert sampler.handles.count(SERVER.pid) == 1
    assert sampler.handles.count(CHILD.pid) == 2  # formal identity capture, then retained supplemental handle
    assert [sample.slot for sample in monitor.samples()] == [0, 1]


def test_jitter_and_unusable_supplement_do_not_hide_missing_formal_sample(sampler):
    monitor = sampler.monitor
    sampler.clock[0] = 1.8
    assert monitor.ingest(extra(1, acquired=1.72, sent=1.78)) is None
    assert monitor.supplemental_observations()[0]["eligible_at"] is None
    sampler.clock[0] = 2.01
    assert not monitor.completion_boundary(2.01)["fresh"]
    assert monitor.state().stop_reason == "monitoring_failure"
    assert [sample.slot for sample in monitor.samples()] == [0]


def test_pid_reuse_or_native_exit_never_reopens_retained_handle(sampler):
    monitor = sampler.monitor
    sampler.clock[0] = .6
    assert monitor.ingest(extra(0, acquired=.52, sent=.54))["eligible_at"] == .6
    sampler.exited.add(CHILD.pid)
    sampler.clock[0] = 1.25
    assert monitor.ingest(frame(sampler.peer, 1))
    sampler.clock[0] = 1.65
    assert monitor.ingest(extra(1, acquired=1.6, sent=1.62)) is None
    assert not monitor.completion_boundary(1.65)["fresh"]
    assert "diagnostic_supplement_original_process_exited" in monitor.state().details
    assert sampler.handles.count(CHILD.pid) == 2


def test_supplement_cannot_override_previous_stop(sampler):
    monitor = sampler.monitor
    sampler.clock[0] = .6
    monitor.sampler_failed("fixture_latched")
    assert monitor.ingest(extra(0, acquired=.55, sent=.56)) is None
    assert not monitor.completion_boundary(.6)["fresh"]
    assert not monitor.completion_health()
