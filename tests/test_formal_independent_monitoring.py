from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
import sys
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest

from benchmarks import formal_independent_monitoring as monitoring
from benchmarks import formal_sampler_admission as admission
from benchmarks.compare_intent_runs import EvidenceError, TrustRequest
from benchmarks.formal_attempt_store import AttemptStore, ClaimError, json_bytes, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_coordinator import OfflineCoordinator
from benchmarks.formal_monitor import GIB, Phase, SamplerProcess
from test_formal_attempt_store import CHILD, SERVER, context_for, grant_for


class SimulatedSampler:
    pid = 251
    returncode = None
    identity = {"pid": 251}
    cleanup = None

    def close_owned(self, owner, snapshot, digest):
        assert sha256(snapshot.read_bytes()) == digest
        self.returncode = 1
        self.cleanup = {"exit_code": 1, "outcome": "forced_exit"}


@pytest.fixture
def collection(tmp_path, monkeypatch):
    protected = tmp_path / "protected"
    protected.mkdir()
    ledger = AuthorityLedger(protected)
    context, preflight = context_for()
    grant = grant_for(context)
    binding = {"supplement_sha256": "d" * 64, "proposal_sha256": "e" * 64}
    request = TrustRequest("attempt_execution_authorization", context["session_id"], context["execution_commit"],
                           grant.authorization_id, context["attempt_id"], grant.context_sha256,
                           (("calibration/v1.json", context["calibration_sha256"]),), context["slot_id"],
                           *binding.values())
    expires = datetime.now(UTC) + timedelta(minutes=2)
    ledger.issue(request, expires)
    assert ledger.consume(request)
    clock = [0.25]
    monitor = monitoring.AuthorityMonitoring(
        anchor=0, monitoring_id=context["monitoring_id"], adapter_id="RX7600XT-DXGI-current",
        server=SERVER, phase=Phase("formal", "resident", CHILD), clock=lambda: clock[0],
    )
    peer = OfflineCoordinator(AttemptStore(tmp_path / "raw"), context, grant, preflight, monitor)
    sampler = SimulatedSampler()
    drift = Event()

    def review(*_, current, **__):
        if current["luid"] != "current":
            raise ClaimError("Simulated adapter drift")
        return {"current_luid": "current", "paths": {}, "expires_at_utc": expires.isoformat()}

    monkeypatch.setattr(monitoring, "review_supplement", review)
    monkeypatch.setattr(admission, "review_supplement", review)
    monkeypatch.setattr(admission, "_start_sampler", lambda *_a, **_kw: sampler)
    monkeypatch.setattr(monitoring, "_RECHECK_SECONDS", 0.02)
    options = dict(ledger=ledger, context=context, request=request, config_path=protected / "config.json",
                   sampler_path=protected / "sampler.ps1", sampler_sha256="f" * 64,
                   calibration=type("Calibration", (), {"sha256": context["calibration_sha256"]})(),
                   observe_current=lambda: {"luid": "drifted" if drift.is_set() else "current"},
                   approval_root=protected / "approval", proposal_root=protected / "proposal",
                   approval_sha256="a" * 64)
    return monitor, peer, sampler, options, clock, drift, binding


def frame(peer, slot, **overrides):
    return {**dict(monitoring_id=peer.context["monitoring_id"], slot=slot, monotonic=slot + .125,
                   utc=datetime.now(UTC).isoformat(), adapter_id=peer.monitor.adapter_id,
                   server=asdict(SERVER), child=asdict(CHILD), server_status="ok", child_status="ok",
                   values=dict(cpu_percent=12, available_ram=12 * GIB, dedicated_vram=GIB,
                               working_set=GIB, private_bytes=GIB)), **overrides}


def send(peer, kind, **fields):
    return peer.handle(dict(kind=kind, request_id=uuid4().hex, attempt_id=peer.context["attempt_id"],
                            channel_id=peer.context["channel_id"], **fields))


@pytest.mark.parametrize("fault", ["missing", "identity", "interrupted", "mapping", "mapping_stale", "expired"])
def test_continuity_failure_denies_dispatch_and_later_permits(collection, monkeypatch, fault):
    monitor, peer, sampler, options, clock, drift, binding = collection
    assert not monitor.state().permits_allowed
    target = {"sequence": 1, "case_id": "intent-001"}
    with monitor.collect(**options):
        assert monitor.ingest(frame(peer, 0))
        assert send(peer, "hello", context=peer.context)["status"] == "ready"
        permit = send(peer, "permit", **target)
        assert permit["status"] == "permit"
        if fault == "missing":
            clock[0] = 2.25
        elif fault == "identity":
            clock[0] = 1.25
            monitor.ingest(frame(peer, 1, child={**asdict(CHILD), "pid": CHILD.pid + 1}))
        elif fault == "interrupted":
            sampler.returncode = 3
        elif fault == "mapping_stale":
            monkeypatch.setattr(monitoring, "monotonic", lambda: monitor._last_mapping_review + 4)
        elif fault == "expired":
            monitor._mapping_expiry = datetime.now(UTC) - timedelta(seconds=1)
        else:
            drift.set()
            deadline = monotonic() + 2
            while monitor.state().stop_reason is None and monotonic() < deadline:
                sleep(.005)
        assert monitor.state().stop_reason == "monitoring_failure"
        assert send(peer, "dispatch", **target, permit_id=permit["permit_id"])["status"] == "stop"
        assert send(peer, "permit", **target)["status"] == "stop"
        assert not peer.in_flight
    document = monitoring.verify_simulated_monitoring(
        options["ledger"].path.parent, monitor.evidence, context=peer.context,
        mapping_binding=binding, approval_sha256=options["approval_sha256"],
    )
    assert document["final_health"]["stop_reason"] == "monitoring_failure"
    assert document["samples"][0]["values"]["cpu_percent"] == 12
    assert document["sampler_pid"] == sampler.pid
    assert not monitor.state().permits_allowed


def test_healthy_collection_seals_and_rejects_tampering(collection):
    monitor, peer, sampler, options, clock, _, binding = collection
    with monitor.collect(**options):
        assert monitor.ingest(frame(peer, 0))
        clock[0] = 1.25
        assert monitor.ingest(frame(peer, 1))
        assert monitor.state().permits_allowed
    protected = options["ledger"].path.parent
    document = monitoring.verify_simulated_monitoring(
        protected, monitor.evidence, context=peer.context, mapping_binding=binding,
        approval_sha256=options["approval_sha256"])
    assert document["final_health"]["stop_reason"] is None
    assert [sample["slot"] for sample in document["samples"]] == [0, 1]
    assert sampler.returncode == 1 and not monitor.state().permits_allowed
    with pytest.raises(ClaimError, match="restarted"):
        with monitor.collect(**options):
            pytest.fail("Started a second sampler.")
    path = protected / monitor.evidence["path"]
    path.write_bytes(path.read_bytes().replace(b'"slot": 1', b'"slot": 2'))
    with pytest.raises(EvidenceError, match="SHA-256"):
        monitoring.verify_simulated_monitoring(
            protected, monitor.evidence, context=peer.context, mapping_binding=binding,
            approval_sha256=options["approval_sha256"])


def test_simulated_seal_cannot_satisfy_formal_continuity_review(collection):
    monitor, _, _, options, _, _, _ = collection
    with monitor.collect(**options):
        pass
    root = options["ledger"].path.parent
    import json
    final = json.loads((root / monitor.evidence["path"]).read_bytes())
    snapshot = final["pre_cleanup"]
    saved = (root / snapshot["path"]).read_bytes()
    assert sha256(saved) == snapshot["sha256"]
    assert json.loads(saved)["sampler_identity"]["pid"] == final["sampler_pid"]
    assert final["sampler_cleanup"]["exit_code"] == final["sampler_exit_code"]
    ledger = options["ledger"]
    review = replace(options["request"], kind="monitoring_continuity",
                     artifacts=(("formal/monitoring.json", "a" * 64),))
    with pytest.raises(ClaimError, match="independent review workflow"):
        ledger.record_review(review, monitor.evidence["path"], monitor.evidence["sha256"])
    assert not ledger.verify_review(review)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native sampler ownership")
def test_sampler_pipe_interruption_latches_using_owned_process(collection, monkeypatch, tmp_path):
    monitor, peer, _, options, _, _, _ = collection
    release = tmp_path / "release"
    code = (
        "import sys,time\nfrom pathlib import Path\n"
        "print(sys.argv[1],flush=True)\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(.01)\n"
    )
    argv = [sys.executable, "-I", "-B", "-c", code, json_bytes(frame(peer, 0)).decode().strip(), str(release)]
    spawned = []

    def launch(*args, **kwargs):
        sampler = SamplerProcess(argv, monitor, ownership={
            **kwargs["owner"], "stop_path": str(options["config_path"].with_suffix(".stop")),
        })
        spawned.append(sampler)
        return sampler

    monkeypatch.setattr(admission, "_start_sampler", launch)
    with pytest.raises(ClaimError, match="exited before"), monitor.collect(**options):
        deadline = monotonic() + 5
        while not monitor.state().permits_allowed and monotonic() < deadline:
            sleep(.01)
        assert monitor.state().permits_allowed
        assert send(peer, "hello", context=peer.context)["status"] == "ready"
        release.touch()
        while not monitor.state().stop_reason and monotonic() < deadline:
            sleep(.01)
        assert monitor.state().stop_reason == "monitoring_failure"
        assert send(peer, "permit", sequence=1, case_id="intent-001")["status"] == "stop"
    assert spawned[0].returncode is not None
