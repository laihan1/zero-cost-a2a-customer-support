import asyncio
import getpass
import json
import os
import platform
import sys
from time import sleep
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from benchmarks import compare_intent_runs as comparison
from benchmarks import formal_monitor as monitoring
from benchmarks import formal_session
from benchmarks import formal_transport as transport
from benchmarks.formal_attempt_store import ClaimError, OfflineGrant, json_bytes, sha256, utc_now
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_launcher import OfflineAuthorityLauncher
from benchmarks.formal_calibration import CalibrationError, load_calibration
from benchmarks.formal_session import OfflineSession
from benchmarks.score_intents import APPROVED_SHA256
from shared import llm_client
from shared.intent_classifier import classify_intent
from test_formal_coordinator import CHILD, CHILD_CODE, GIB, ROOT, SERVER


CALIBRATION = ROOT / "benchmarks/results/calibration/calibration-v1.json"
COMMIT = "a6c5aed5711a2dd489368aa51ec87460390cf1f9"


@pytest.fixture
def calibrated():
    if not CALIBRATION.is_file():
        pytest.skip("The accepted hardware record is local and ignored.")
    return load_calibration(CALIBRATION)


def create_session(tmp_path, calibrated, authorize, *, calibration_path=CALIBRATION, host=None):
    return OfflineSession(
        tmp_path / "results", calibration_path, session_id="session-one", execution_commit=COMMIT,
        authorization_id="session-grant", authorize=authorize,
        environment={"host": calibrated.host if host is None else host, "python": platform.python_version(),
                     "dependencies": {"httpx": "mock transport"}, "service_settings": {"mocked": True}},
    )


def context_for(slot, calibrated):
    model = comparison.SLOTS.get(slot)
    return {
        "protocol_version": "1.0", "protocol_sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": APPROVED_SHA256,
        "execution_commit": COMMIT, "session_id": "session-one", "slot_id": slot, "attempt_id": f"attempt-{slot}",
        "candidate": comparison._model(model), "effective_config": {**comparison.FIXED_SETTINGS, "model": model} if model else None,
        "calibration_sha256": calibrated.sha256, "monitoring_id": f"monitor-{slot}", "channel_id": f"channel-{slot}",
        "expires_at_utc": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
    }


def grant_for(context):
    return OfflineGrant(f"grant-{context['slot_id']}", sha256(json_bytes(context)))


def snapshot(context, when=None):
    return {
        "checked_at_utc": when or utc_now(), "git_commit": COMMIT, "git_dirty": False,
        "candidate": context["candidate"], "effective_config": context["effective_config"],
        "dataset_sha256": APPROVED_SHA256, "protocol_sha256": comparison.PROTOCOL_SHA256,
        "ollama_version": "0.40.17" if context["candidate"] else None,
        "server": asdict(SERVER) if context["candidate"] else None,
    }


def observe(calls, started, ended, *, unloaded, unconfirmed=False, monkeypatch=None):
    def mock(model, message):
        intent = dict((msg, label) for msg, label in (comparison.COLD_PROBE, *comparison.WARM_PROBES))[message]
        if monkeypatch is not None:
            client = httpx.AsyncClient

            def respond(request):
                body = json.loads(request.content)
                assert body["model"] == model and body["messages"][1]["content"] == message
                calls.append((model, message))
                return httpx.Response(200, json={
                    "message": {"content": json.dumps({"intent": intent})}, "done": True, "done_reason": "stop",
                })

            with monkeypatch.context() as patch:
                patch.setenv("LLM_ENABLED", "true")
                patch.setenv("LLM_MODEL", model)
                patch.setattr(llm_client, "httpx", SimpleNamespace(
                    AsyncClient=lambda **options: client(transport=httpx.MockTransport(respond), **options),
                    TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
                    HTTPStatusError=httpx.HTTPStatusError,
                ))
                intent = asyncio.run(classify_intent(message))
        else:
            calls.append((model, message))
        digest = comparison.MODELS[model][1]
        return {
            "predicted_intent": None if unconfirmed else intent, "error_category": "llm_timeout" if unconfirmed else None,
            "latency_ms": 100, "started_at_utc": started, "ended_at_utc": ended,
            "server": asdict(SERVER), "child": asdict(CHILD), "resident_before": [] if unloaded else [digest],
            "resident_after": [digest], "prior_request_ended": True,
            "completion": "unconfirmed" if unconfirmed else "confirmed", "drain": None,
            "stabilization": {"wait_seconds": 60, "idle_cpu_median": 22, "vram_fluctuation_bytes": 256*2**20,
                              "temperature_delta_c": None} if unloaded else None,
        }, b"isolated mocked probe invocation"
    return mock


def run_keyword(session, calibrated):
    ctx = context_for("keyword", calibrated)
    session.begin(ctx, grant_for(ctx), snapshot(ctx))
    exit_code = session.run_keyword()
    manifest = session.finish(snapshot(ctx), exit_code=exit_code, producer_log=b"offline keyword runner")
    assert manifest["status"] == "complete", manifest
    return manifest["attempted_case_count"]


def run_llm(session, calibrated, slot, tmp_path, monkeypatch, probes, *, fault=None, launcher=None, password=None, deferred=False):
    ctx = context_for(slot, calibrated)
    anchor = session.last_end - timedelta(seconds=20)
    clock = [0.0]

    # ResourceMonitor stamps receipt itself. Feed it the matching virtual UTC clock.
    class VirtualUTC:
        @staticmethod
        def now(_tz):
            return anchor + timedelta(seconds=clock[0])

        fromisoformat = datetime.fromisoformat

    monkeypatch.setattr(monitoring, "datetime", VirtualUTC)

    def utc(second):
        return (anchor + timedelta(seconds=second)).isoformat()

    monitor = monitoring.ResourceMonitor(
        anchor=0, monitoring_id=ctx["monitoring_id"], adapter_id=f"RX7600XT-DXGI-{calibrated.adapter_luid}",
        server=SERVER, phase=monitoring.Phase("unloaded", "nonresident"), clock=lambda: clock[0],
    )
    monitor.schedule_phase(10, monitoring.Phase("loading", "transition"))
    monitor.schedule_phase(13, monitoring.Phase("resident", "resident", CHILD))
    monitor.schedule_phase(23, monitoring.Phase("formal", "resident", CHILD))

    def sample(slot_number):
        clock[0] = slot_number + .25
        resident = slot_number >= 13
        frame = {
            "monitoring_id": ctx["monitoring_id"], "slot": slot_number, "monotonic": slot_number + .125,
            "utc": utc(slot_number + .125), "adapter_id": monitor.adapter_id,
            "server": asdict(SERVER), "child": asdict(CHILD) if resident else None, "server_status": "ok",
            "child_status": "ok" if resident else "absent",
            "values": {"dedicated_vram": GIB, "available_ram": 12*GIB, "cpu_percent": 22,
                       **({"working_set": GIB, "private_bytes": 2*GIB} if resident else {})},
        }
        assert monitor.ingest(frame) is not None, monitor.rejections()

    for i in range(10):
        sample(i)
    session.begin(ctx, grant_for(ctx), snapshot(ctx, utc(9)), monitor=monitor, unloaded=(0, 10),
                  resident=(20, 23), formal_window=(23, 83), anchor_utc=utc(0), child=CHILD,
                  defer_runner=deferred)
    if fault == "missing":
        session.last_end = None
        with pytest.raises(ClaimError, match="completion"):
            session.warmup(lambda *_: pytest.fail("Warm-up issued without completion evidence."))
        return
    if fault == "overlap":
        with pytest.raises(ClaimError, match="overlaps"):
            session.warmup(observe(probes, utc(19.999999), utc(20), unloaded=True))
        return
    for rank in range(3):
        session.warmup(observe(probes, utc(20), utc(20), unloaded=rank == 0,
                               monkeypatch=monkeypatch))
    for i in range(10, 24):
        sample(i)
    if deferred:
        session._bind_resident_runner(
            child=CHILD, resident=(20, 23), formal_window=(23, 83),
            mapping={"current_luid": calibrated.adapter_luid, "paths": dict(calibrated.counter_paths)},
        )
    sleep(max(0, (anchor + timedelta(seconds=23) - datetime.now(UTC)).total_seconds()))
    context_path, count_path = tmp_path / f"{slot}.json", tmp_path / f"{slot}.txt"
    context_path.write_bytes(json_bytes(ctx))
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
    env.update(LLM_ENABLED="false", LLM_MODEL="environment-marker")
    argv = [sys.executable, "-B", "-c", CHILD_CODE, str(context_path), str(session.store.results), str(count_path), ""]
    if launcher:
        count_path = session.active["directory"] / "fixture-calls.log"
        response, exit_code = (launcher.run_fixture() if password is None else
                               launcher.run_cross_account_fixture(
                                   password=password, full=True, runtime=os.environ["A2A_SYNTHETIC_RUNTIME"],
                               ))
    else:
        with transport.launch_runner(argv, ctx, env=env, cwd=ROOT) as (channel, child):
            response = session.serve_runner(channel)
            exit_code = child.wait(timeout=10)
    assert response["kind"] == "finish" and response["status"] == "complete", response
    for i in range(24, 83):
        sample(i)
    final = session.finish(snapshot(ctx), exit_code=exit_code, producer_log=count_path.read_bytes(),
                           backend="mocked ROCm", context_length=2048, offloaded_layers=[28, 28], size_vram=GIB)
    assert final["status"] == "complete", final
    return final["attempted_case_count"], len(count_path.read_text().splitlines())


def test_complete_isolated_session(tmp_path, calibrated, monkeypatch):
    grants, probes = [], []
    def authorize(request):
        grants.append(request)
        return True
    launcher = password = None
    if os.name == "nt":
        protected = tmp_path / "protected"
        if os.environ.get("A2A_VERIFY_CROSS_ACCOUNT") == "1":
            name = f"phase-4-2-{uuid4().hex}"
            root = Path("C:/A2A-Benchmark")
            tmp_path = root / "raw" / name
            protected = root / "protected" / name
            tmp_path.mkdir()
            print(f"Synthetic evidence: {tmp_path} and {protected}")
            password = getpass.getpass("Local a2a_runner password: ")
            assert password
        protected.mkdir()
        ledger = AuthorityLedger(protected)
        consume = ledger.consume

        def fixture_authority(request):
            authorize(request)
            ledger.issue(request, datetime.now(UTC) + timedelta(minutes=2))
            return consume(request)

        # This test is the independent issuer of grants for synthetic requests.
        monkeypatch.setattr(ledger, "consume", fixture_authority)
        session = create_session(tmp_path, calibrated, ledger.consume)
        launcher = OfflineAuthorityLauncher(ledger, session)
    else:
        session = create_session(tmp_path, calibrated, authorize)
    classifications = run_keyword(session, calibrated)
    for slot in comparison.COLD_IDS:
        now = utc_now()
        session.cold(slot, observe(probes, now, now, unloaded=True, monkeypatch=monkeypatch))
    requests = 0
    for slot in comparison.SLOTS:
        count, sent = run_llm(session, calibrated, slot, tmp_path, monkeypatch, probes, launcher=launcher, password=password,
                              deferred=True)
        classifications += count
        requests += sent
    assert classifications == 1000
    assert len(probes) == 18 and requests + len(probes) == 818
    assert [request.kind for request in grants] == ["execution_authorization"] + ["attempt_execution_authorization"]*5
    path = session.publish_index()
    report = launcher.seal_index(path) if launcher else comparison.compare_session(session.store.results, path.name)
    if launcher:
        assert len(list(protected.glob("offline-*-process.json"))) == 4
        assert len(list(protected.glob("offline-*-exit.json"))) == 4
        assert len(list(protected.glob("offline-index-*.json"))) == 1
        altered = json.loads(path.read_bytes())
        altered["origin"] = "formal_execution"
        path.write_bytes(json_bytes(altered))
        from benchmarks.formal_launcher import seal_formal_evidence

        with pytest.raises(ClaimError, match="Authority recorded this session as isolated"):
            seal_formal_evidence(ledger, session.store.results, path.name,
                                 expected_index_sha256=sha256(path.read_bytes()))
        with pytest.raises(ClaimError, match="does not match"):
            launcher.seal_index(path)
        path.write_bytes(json_bytes(session.index))
    assert report["formal_recommendation"] is None
    assert report["status"] == "isolated_offline", report
    assert report["diagnostic_decision"] is not None, report
    assert comparison._comparison_json(report) == comparison._comparison_json(
        comparison.compare_session(session.store.results, path.name))
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        session.publish_index()
    assert path.read_bytes() == original


@pytest.mark.parametrize("verdict,error", [(None, comparison.MissingEvidence), (False, comparison.EvidenceError)])
def test_execution_authorization_is_required_before_publication(tmp_path, calibrated, verdict, error):
    with pytest.raises(error):
        create_session(tmp_path, calibrated, lambda _: verdict)
    assert not (tmp_path / "results").exists()


def test_attempt_authorization_binds_context_before_verification(tmp_path, calibrated):
    requests = []
    def authorize(request):
        requests.append(request)
        return True
    session = create_session(tmp_path, calibrated, authorize)
    ctx = context_for("keyword", calibrated)
    grant = grant_for(ctx)
    ctx["channel_id"] = "changed-channel"
    with pytest.raises(ClaimError, match="context-bound"):
        session.begin(ctx, grant, snapshot(ctx))
    assert [request.kind for request in requests] == ["execution_authorization"]


def test_attempt_authorization_expiring_during_verification_is_rejected(tmp_path, calibrated, monkeypatch):
    ctx = context_for("keyword", calibrated)
    before = snapshot(ctx)
    expiry = datetime.fromisoformat(ctx["expires_at_utc"])

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz):
            return expiry.astimezone(tz)

    def authorize(request):
        if request.kind == "attempt_execution_authorization":
            monkeypatch.setattr(formal_session, "datetime", ExpiredClock)
        return True

    session = create_session(tmp_path, calibrated, authorize)
    with pytest.raises(ClaimError, match="expired during verification"):
        session.begin(ctx, grant_for(ctx), before)
    assert session.active is None


@pytest.mark.parametrize("fault", ["missing", "overlap"])
def test_producer_enforces_preceding_completion(tmp_path, calibrated, monkeypatch, fault):
    session = create_session(tmp_path, calibrated, lambda _: True)
    run_keyword(session, calibrated)
    probes = []
    for slot in comparison.COLD_IDS:
        now = utc_now()
        session.cold(slot, observe(probes, now, now, unloaded=True))
    run_llm(session, calibrated, next(iter(comparison.SLOTS)), tmp_path, monkeypatch, probes, fault=fault)
    assert not session.active["warmups"]


def test_modified_calibration_wrong_host_and_context_are_rejected(tmp_path, calibrated):
    modified = tmp_path / "changed.json"
    modified.write_bytes(calibrated.payload + b"\n")
    with pytest.raises(CalibrationError):
        create_session(tmp_path, calibrated, lambda _: True, calibration_path=modified)
    with pytest.raises(CalibrationError):
        create_session(tmp_path, calibrated, lambda _: True, host={})
    session = create_session(tmp_path, calibrated, lambda _: True)
    ctx = context_for("keyword", calibrated)
    ctx["calibration_sha256"] = "0"*64
    with pytest.raises(CalibrationError):
        session.begin(ctx, grant_for(ctx), snapshot(ctx))


def test_unconfirmed_cold_request_blocks_next_slot(tmp_path, calibrated):
    session = create_session(tmp_path, calibrated, lambda _: True)
    probes = []
    now = utc_now()
    with pytest.raises(ClaimError, match="order"):
        session.cold("cold-1", observe(probes, now, now, unloaded=True))
    run_keyword(session, calibrated)
    now = utc_now()
    session.cold("cold-1", observe(probes, now, now, unloaded=True, unconfirmed=True))
    with pytest.raises(ClaimError):
        session.cold("cold-2", observe(probes, now, now, unloaded=True))
    assert len(probes) == 1
    assert json.loads(session.publish_index().read_bytes())["events"][-1]["slot_id"] == "cold-1"


def test_conflicting_preflight_prevents_runner_and_recovery_indexes_interruption(tmp_path, calibrated):
    session = create_session(tmp_path, calibrated, lambda _: True)
    ctx = context_for("keyword", calibrated)
    session.begin(ctx, grant_for(ctx), snapshot(ctx))
    directory = session.active["directory"]
    path = directory / "preflight.json"
    path.write_bytes(b"conflicting evidence")
    with pytest.raises(ClaimError, match="changed"):
        session.run_keyword()
    with pytest.raises(ClaimError, match="confirmed"):
        session.recover_active(confirm_owner_stopped=lambda *_: False, producer_log=b"unconfirmed writer")
    recovered = session.recover_active(confirm_owner_stopped=lambda *_: True, producer_log=b"synthetic owner exit")
    assert recovered["status"] == "interrupted"
    assert recovered["attempted_case_count"] is None
    assert path.read_bytes() == b"conflicting evidence"
    index = session.publish_index()
    report = comparison.compare_session(session.store.results, index.name)
    assert report["formal_recommendation"] is None
    assert report["validation"].items[0].reason == "interrupted_attempt"


def test_provenance_collision_preserves_original_and_reports_incomplete(tmp_path, calibrated):
    session = create_session(tmp_path, calibrated, lambda _: True)
    ctx = context_for("keyword", calibrated)
    session.begin(ctx, grant_for(ctx), snapshot(ctx))
    path = session.active["directory"] / "provenance.json"
    path.write_bytes(b"existing evidence")
    code = session.run_keyword()
    with pytest.raises(FileExistsError):
        session.finish(snapshot(ctx), exit_code=code, producer_log=b"keyword runner")
    assert path.read_bytes() == b"existing evidence"
    report = comparison.compare_session(session.store.results, session.publish_index().name)
    assert report["formal_recommendation"] is None
    assert report["validation"].items[0].status == "incomplete"


def test_replacement_requires_separate_authorization_and_keeps_original(tmp_path, calibrated):
    requests = []

    def authorize(request):
        requests.append(request)
        return len([item for item in requests if item.kind == "replacement_execution_authorization"]) != 1

    session = create_session(tmp_path, calibrated, authorize)
    ctx = context_for("keyword", calibrated)
    session.begin(ctx, grant_for(ctx), snapshot(ctx))
    first = session.finish(snapshot(ctx), exit_code=2, producer_log=b"synthetic failed to start")
    assert first["status"] == "failed"
    original_ref = session.index["events"][0]["manifest"]
    original = session.store.results / original_ref["path"]
    replacement = {**ctx, "attempt_id": "replacement-keyword"}
    grant = OfflineGrant("new-keyword-grant", sha256(json_bytes(replacement)), ctx["attempt_id"],
                         "operational_failure", "Use the verified isolated keyword runner.")
    with pytest.raises(comparison.EvidenceError, match="rejected"):
        session.begin(replacement, grant, snapshot(replacement))
    session.begin(replacement, grant, snapshot(replacement))
    code = session.run_keyword()
    assert session.finish(snapshot(replacement), exit_code=code, producer_log=b"keyword retry")["status"] == "complete"
    assert sha256(original.read_bytes()) == original_ref["sha256"]
    report = comparison.compare_session(session.store.results, session.publish_index().name)
    assert report["validation"].items[1].reason == "isolated_offline_verification"
    assert report["formal_recommendation"] is None
