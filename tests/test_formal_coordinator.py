"""C.4 integration through an authenticated runner subprocess and mock HTTP."""

import json
import os
import subprocess
import sys
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import asdict
from pathlib import Path

import pytest

from benchmarks import formal_attempt_store as storage
from benchmarks import formal_transport as transport
from benchmarks.formal_coordinator import OfflineCoordinator, reconcile_attempt
from benchmarks.formal_monitor import GIB, Phase, ResourceMonitor
from test_formal_attempt_store import CHILD, SERVER, context_for, grant_for


ROOT = Path(__file__).resolve().parents[1]
CHILD_CODE = """
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from benchmarks import formal_intent_run as formal
from benchmarks import formal_transport as transport
from benchmarks import run_intent_benchmark as runner
from shared import llm_client

context_path, results, calls = map(Path, sys.argv[1:4])
fault = sys.argv[4]
context = json.loads(context_path.read_bytes())
runner.RESULTS_DIR = results
runner.git_output = lambda *args: context['execution_commit'] if args[0] == 'rev-parse' else ''
original_environment = {key: os.environ.get(key) for key in ('LLM_ENABLED', 'LLM_MODEL')}
client_class = httpx.AsyncClient
sequence = 0

async def respond(request):
    global sequence
    sequence += 1
    with calls.open('a', encoding='ascii') as file:
        file.write(f'{sequence}\\n')
    assert request.url.path == '/api/chat'
    body = json.loads(request.content)
    assert body['model'] == context['candidate']['tag']
    assert len(body['messages']) == 2 and body['messages'][1]['role'] == 'user'
    if fault == 'runner_crash':
        os._exit(73)
    if fault == 'timeout' or (fault == 'final_timeout' and sequence == 200):
        raise httpx.ReadTimeout('synthetic timeout', request=request)
    if fault == 'terminal':
        raise RuntimeError('synthetic terminal exception')
    return httpx.Response(200, json={
        'message': {'content': '{"intent":"order"}'}, 'done': True, 'done_reason': 'stop',
    })

llm_client.httpx = SimpleNamespace(
    AsyncClient=lambda **options: client_class(transport=httpx.MockTransport(respond), **options),
    TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
    HTTPStatusError=httpx.HTTPStatusError,
)
if fault == 'restore':
    restore = runner.restore_environment
    def fail_after_restore(previous):
        restore(previous)
        raise OSError('synthetic restoration failure')
    runner.restore_environment = fail_after_restore

with transport.connect_runner(context) as channel:
    formal.open_coordinator = lambda _: channel.exchange
    try:
        status = runner.main(['--mode', 'llm', '--model', context['candidate']['tag'],
                              '--full-dataset', '--limit', '200', '--formal-context', str(context_path)])
    except (OSError, RuntimeError):
        if fault not in ('restore', 'terminal'):
            raise
        status = 1
    finally:
        if any(os.environ.get(key) != value for key, value in original_environment.items()):
            raise SystemExit(92)
raise SystemExit(status)
"""


def read(path):
    return json.loads(path.read_bytes())


class OfflineRun:
    def __init__(self, directory):
        directory.mkdir()
        self.directory = directory
        self.context, self.preflight = context_for()
        self.store = storage.AttemptStore(directory / "results")
        self.clock = 0.25
        self.monitor = ResourceMonitor(
            anchor=0, monitoring_id=self.context["monitoring_id"], adapter_id="synthetic-gpu",
            server=SERVER, phase=Phase("formal", "resident", CHILD), clock=lambda: self.clock,
        )
        self.sample(0)
        self.peer = OfflineCoordinator(
            self.store, self.context, grant_for(self.context), self.preflight, self.monitor,
        )
        self.path = directory / "context.json"
        self.path.write_bytes(storage.json_bytes(self.context))
        self.calls = directory / "inference-calls.txt"
        self.raw = storage.raw_path(self.store.results, self.context)
        self.pending = self.raw.with_name("pending.json")
        self.final = self.raw.with_name("final.json")
        self.trace = []
        self.disconnected = False
        self.exit_code = None

    def sample(self, slot, **values):
        self.clock = slot + 0.25
        self.monitor.ingest({
            "monitoring_id": self.context["monitoring_id"], "slot": slot,
            "monotonic": slot + 0.125, "utc": storage.utc_now(), "adapter_id": "synthetic-gpu",
            "server": asdict(SERVER), "child": asdict(CHILD), "server_status": "ok", "child_status": "ok",
            "values": {
                "dedicated_vram": GIB, "available_ram": 12 * GIB, "cpu_percent": 8,
                "working_set": GIB, "private_bytes": 2 * GIB, **values,
            },
        })

    @contextmanager
    def launch(self, fault=""):
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        env.update(LLM_ENABLED="false", LLM_MODEL="environment-marker")
        argv = [sys.executable, "-B", "-c", CHILD_CODE, str(self.path), str(self.store.results),
                str(self.calls), fault]
        with transport.launch_runner(argv, self.context, env=env, cwd=ROOT) as (channel, child):
            yield channel, child
            self.exit_code = child.wait(timeout=10)

    def execute(self, *, fault="", before=None, after=None):
        with self.launch(fault) as (channel, _child):
            while True:
                try:
                    body = channel.receive(10)
                except ConnectionError:
                    self.disconnected = True
                    break
                if before is not None:
                    before(body)
                response = self.peer.handle(body, send=lambda reply: channel.reply(reply, 1))
                self.trace.append((body["kind"], response["status"]))
                if after is not None:
                    after(body, response)
                if response["status"] == "stop" or body["kind"] == "finish":
                    break
        return self.exit_code

    def reconcile(self, *, slots=1, claim=None, crashed=False):
        path = reconcile_attempt(
            self.store, self.peer.claim if claim is None else claim,
            exit_code=None if crashed else self.exit_code, monitor=self.monitor,
            monitor_window=(0, slots), postflight=self.preflight,
        )
        assert path == self.final
        result = read(path)
        assert result["protocol_compliance"] == {
            "status": "ineligible", "reasons": ["isolated_offline_verification"],
        }
        assert result["authorization"]["scope"] == "isolated_offline"
        return result

    def count_calls(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0


def test_real_transport_complete_200_case_run_with_scorer_and_duplicate_guard(tmp_path):
    run = OfflineRun(tmp_path / "complete")
    pending_before = run.pending.read_bytes()
    assert read(run.pending)["intended_raw_path"] == run.raw.relative_to(run.store.results).as_posix()
    with pytest.raises(storage.ClaimError, match="already exists"):
        OfflineCoordinator(run.store, run.context, grant_for(run.context), run.preflight, run.monitor)
    assert run.execute() == 0
    assert run.trace[0] == ("hello", "ready") and run.trace[-1] == ("finish", "complete")
    assert run.trace.count(("dispatch", "ready")) == run.count_calls() == 200
    assert not run.final.exists()
    result = run.reconcile()
    assert run.pending.read_bytes() == pending_before
    assert result["status"] == "complete"
    assert result["attempted_case_count"] == result["observed_outcome_count"] == 200
    for artifact in result["artifacts"].values():
        path = run.store.results / artifact["path"]
        assert path.parent == run.raw.parent
        assert storage.sha256(path.read_bytes()) == artifact["sha256"]
    score = read(run.store.results / result["artifacts"]["score"]["path"])
    assert score["evaluation_eligibility"]["status"] == "full_dataset_eligible"
    assert score["source"]["result_sha256"] == result["artifacts"]["raw"]["sha256"]


@pytest.mark.parametrize("boundary", ["permit", "dispatch"])
def test_monitor_pause_resumes_over_transport_then_stops_after_one_dispatch(tmp_path, boundary):
    run = OfflineRun(tmp_path / boundary)

    def before(body):
        if body["kind"] == boundary:
            run.clock = 3
        if body["kind"] in ("resume", "resume_dispatch"):
            assert run.monitor.state().paused and run.count_calls() == 0
            run.sample(3)

    def after(body, response):
        if body["kind"] in ("dispatch", "resume_dispatch") and response["status"] == "ready":
            run.sample(4, dedicated_vram=15 * GIB)

    assert run.execute(before=before, after=after) == 1
    assert (boundary, "pause") in run.trace
    resumed = ("resume", "permit") if boundary == "permit" else ("resume_dispatch", "ready")
    assert resumed in run.trace
    assert run.count_calls() == 1
    result = run.reconcile(slots=5)
    assert result["stop_reason"] == "resource_safety_stop"
    assert result["structural_eligibility"]["status"] == "diagnostic_only"
    assert "monitoring_coverage_below_threshold" in result["deviations"]


@pytest.mark.parametrize("boundary", ["after_permit", "before_dispatch_reply"])
def test_stop_before_dispatch_acknowledgement_blocks_inference(tmp_path, monkeypatch, boundary):
    run = OfflineRun(tmp_path / boundary)

    def after(body, response):
        if boundary == "after_permit" and body["kind"] == "permit":
            assert response["status"] == "permit"
            run.sample(1, available_ram=4 * GIB)

    if boundary == "before_dispatch_reply":
        original = run.store.record

        def record(claim, kind, data):
            original(claim, kind, data)
            if kind == "dispatch_intent":
                run.sample(1, available_ram=4 * GIB)

        monkeypatch.setattr(run.store, "record", record)

    assert run.execute(after=after) == 1
    assert ("dispatch", "stop") in run.trace
    assert run.count_calls() == 0
    result = run.reconcile(slots=2)
    assert result["stop_reason"] == "resource_safety_stop"
    assert result["attempted_case_count"] == 0


def test_case_200_stop_preserves_all_rows_and_actual_scorer_marks_partial(tmp_path):
    run = OfflineRun(tmp_path / "last-case")

    def before(body):
        if body["kind"] == "outcome" and body["sequence"] == 200:
            run.sample(1, dedicated_vram=15 * GIB)

    assert run.execute(before=before) == 1
    assert run.count_calls() == 200
    result = run.reconcile(slots=2)
    assert result["stop_case"] == 200 and result["attempted_case_count"] == 200
    assert not result["finish_acknowledged"]
    raw = read(run.raw)
    assert raw["run"]["status"] == "partial" and raw["run"]["termination"] is None
    assert raw["cases"][-1]["status"] == "success"
    assert result["structural_eligibility"] == {"status": "diagnostic_only", "reasons": ["partial_run"]}


def test_timeout_over_real_channel_fails_closed_before_second_request(tmp_path):
    run = OfflineRun(tmp_path / "timeout")
    assert run.execute(fault="timeout") == 1
    assert run.trace[-2:] == [("outcome", "ack"), ("drain", "stop")]
    assert run.count_calls() == 1
    result = run.reconcile()
    assert result["stop_reason"] == "server_drain_unconfirmed"
    assert read(run.raw)["cases"][0]["error_category"] == "llm_timeout"


def test_terminal_exception_over_real_transport_reconciles_without_outcome(tmp_path):
    run = OfflineRun(tmp_path / "terminal")
    assert run.execute(fault="terminal") == 1
    assert run.disconnected and run.trace[-1] == ("dispatch", "ready")
    result = run.reconcile()
    assert result["attempted_case_count"] == 1
    assert result["observed_outcome_count"] == 0
    assert result["stop_reason"] == "runner_execution_failure"
    assert read(run.raw)["run"]["termination"] == "unexpected_runner_error"


def test_runner_hard_crash_preserves_pending_and_durable_dispatch(tmp_path):
    run = OfflineRun(tmp_path / "runner-crash")
    pending = run.pending.read_bytes()
    assert run.execute(fault="runner_crash") == 73
    assert run.disconnected and run.count_calls() == 1
    assert run.pending.read_bytes() == pending
    result = run.reconcile()
    assert result["dispatch_count"] == 1
    assert result["observed_outcome_count"] == 0
    assert result["attempted_case_count"] is None
    assert result["runner_exit_status"] == 73
    assert set(result["missing_evidence"]) == {"raw", "runner_exit_evidence"}


def test_coordinator_disconnect_before_dispatch_preserves_runner_evidence(tmp_path):
    run = OfflineRun(tmp_path / "coordinator-disconnect")
    with run.launch() as (channel, _child):
        assert run.peer.serve_once(channel)["status"] == "ready"
        assert run.peer.serve_once(channel)["status"] == "permit"
        # Observe the runner's dispatch request and close without authorizing it.
        assert channel.receive(10)["kind"] == "dispatch"
        channel.close()
    assert run.exit_code == 1
    assert run.count_calls() == 0
    result = run.reconcile()
    assert result["stop_reason"] == "control_channel_failure"
    assert result["attempted_case_count"] == 0


COORDINATOR_CRASH = """
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tests'))
from test_formal_coordinator import OfflineRun

run = OfflineRun(Path(sys.argv[1]))
(run.directory / 'coordinator-pid.txt').write_text(str(os.getpid()))
with run.launch() as (channel, child):
    (run.directory / 'runner-pid.txt').write_text(str(child.pid))
    assert run.peer.serve_once(channel)['status'] == 'ready'
    assert run.peer.serve_once(channel)['status'] == 'permit'
    assert channel.receive(10)['kind'] == 'dispatch'
    os._exit(74)
"""


def wait_for_windows_pid_exit(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        assert ctypes.get_last_error() == 87  # Process ID no longer exists.
        return
    try:
        assert kernel.WaitForSingleObject(handle, 10_000) == 0
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows orphan process exit verification")
def test_coordinator_hard_crash_recovers_without_reopening_claim(tmp_path):
    directory = tmp_path / "coordinator-crash"
    process = subprocess.Popen([sys.executable, "-B", "-c", COORDINATOR_CRASH, str(directory)], cwd=ROOT)
    try:
        assert process.wait(timeout=20) == 74
        context = read(directory / "context.json")
        results = directory / "results"
        raw = storage.raw_path(results, context)
        pid = int((directory / "runner-pid.txt").read_text())
        owner_pid = int((directory / "coordinator-pid.txt").read_text())
        wait_for_windows_pid_exit(owner_pid)
        wait_for_windows_pid_exit(pid)
        store = storage.AttemptStore(results)
        claim = store.recover(context["attempt_id"], confirm_owner_stopped=lambda owner, *_: owner == owner_pid)
        final = read(reconcile_attempt(store, claim))
        assert final["status"] == "interrupted" and final["stop_reason"] == "external_stop"
        assert final["attempted_case_count"] == 0
        assert final["protocol_compliance"]["status"] == "ineligible"
        assert raw.with_name("pending.json").exists()
        assert not (directory / "inference-calls.txt").exists()
        with pytest.raises(storage.ClaimError, match="already exists"):
            store.claim_attempt(context, grant_for(context), {})
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("fault", ["restore", "publication"])
def test_finish_ack_does_not_prove_runner_restoration_or_publication(tmp_path, fault):
    run = OfflineRun(tmp_path / fault)
    sentinel = b"preexisting artifact"

    def before(body):
        if fault == "publication" and body["kind"] == "finish":
            run.raw.write_bytes(sentinel)

    assert run.execute(fault=fault, before=before) == 1
    assert run.count_calls() == 200
    result = run.reconcile()
    assert result["finish_acknowledged"] and result["status"] != "complete"
    receipt = result["runner_evidence"]
    if fault == "publication":
        assert run.raw.read_bytes() == sentinel
        assert receipt["raw_sha256"] is None
        assert receipt["publication_error"] == "FileExistsError"
        assert result["structural_eligibility"] is None
    else:
        assert receipt["restoration_error"] == "OSError"
        assert result["structural_eligibility"]["status"] == "diagnostic_only"



@pytest.mark.parametrize("boundary,fault,reason", [
    ("dispatch", "cancel", "external_stop"),
    ("dispatch", "permit_expiry", "control_channel_failure"),
    ("dispatch", "context_expiry", "identity_drift"),
    ("finish", "cancel", "external_stop"),
    ("finish", "safety", "resource_safety_stop"),
    ("finish", "context_expiry", "identity_drift"),
])
def test_persistence_cannot_authorize_after_stop_or_expiry(tmp_path, monkeypatch, boundary, fault, reason):
    run = OfflineRun(tmp_path / "race")
    write = run.store.record
    intent = f"{boundary}_intent"

    def record(claim, kind, data):
        write(claim, kind, data)
        if kind != intent:
            return
        if fault == "cancel":
            run.peer.cancel()
            if boundary == "finish":
                run.monitor.resource_fault("ollama_oom")
        elif fault == "safety":
            run.monitor.resource_fault("ollama_oom")
        elif fault == "permit_expiry":
            run.peer.permit_expires = 0
        else:
            run.peer.context["expires_at_utc"] = "2000-01-01T00:00:00Z"

    monkeypatch.setattr(run.store, "record", record)
    assert run.execute() == 1
    assert run.trace[-1] == (boundary, "stop")
    assert run.peer.handle({"kind": "permit", "request_id": "after-stop", "attempt_id": run.context["attempt_id"],
                            "channel_id": run.context["channel_id"], "sequence": 1, "case_id": "intent-001"}
                           )["status"] == "stop"
    attempted = 0 if boundary == "dispatch" else 200
    assert run.count_calls() == attempted
    events = run.store.evidence(run.peer.claim)[1]
    assert sum(e["kind"] == intent for e in events) == 1
    result = run.reconcile()
    assert result["dispatch_count"] == attempted and not result["finish_acknowledged"]
    assert result["stop_reason"] == reason
    if boundary == "finish" and fault == "cancel":
        assert "resource_safety_stop" in result["additional_stop_reasons"]
    monitor_artifact = run.store.results / result["artifacts"]["monitoring"]["path"]
    assert sum(e["kind"] == "dispatch" for e in read(monitor_artifact)["authorization_events"]) == attempted




def test_dispatch_ack_loss_commits_uncertain_dispatch_and_latches(tmp_path):
    run = OfflineRun(tmp_path / "ack-loss")
    with run.launch() as (channel, _child):
        assert run.peer.serve_once(channel)["status"] == "ready"
        assert run.peer.serve_once(channel)["status"] == "permit"

        class LostReply:
            receive = channel.receive

            def reply(self, response, timeout):
                assert response["status"] == "ready"
                assert run.store.evidence(run.peer.claim)[1][-1]["kind"] == "dispatch"
                channel.close()
                raise ConnectionError("injected reply loss")

        with pytest.raises(ConnectionError, match="injected reply loss"):
            run.peer.serve_once(LostReply())

    final = run.reconcile()
    assert final["dispatch_count"] == 1
    assert final["observed_outcome_count"] == run.count_calls() == 0
    assert final["stop_reason"] == "control_channel_failure"
    assert "server_drain_unconfirmed" in final["additional_stop_reasons"]


def test_final_timeout_stays_partial_and_preserves_original_failure(tmp_path):
    run = OfflineRun(tmp_path / "final-timeout")
    assert run.execute(fault="final_timeout") == 1
    assert run.trace[-2:] == [("outcome", "ack"), ("drain", "stop")]
    final = run.reconcile()
    assert final["status"] == "partial"
    assert final["dispatch_count"] == final["observed_outcome_count"] == run.count_calls() == 200
    assert final["stop_reason"] == "server_drain_unconfirmed"
    assert read(run.raw)["cases"][-1]["error_category"] == "llm_timeout"
    assert read(run.raw)["run"]["termination"] is None
