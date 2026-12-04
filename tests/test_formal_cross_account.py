"""Targeted Windows process and isolated pre-dispatch verification."""

from ctypes import wintypes
import os
from pathlib import Path
import site
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from benchmarks import formal_launcher as launcher
from benchmarks import formal_transport as transport
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_windows_runner import WindowsRunner, _api, _socket_owner
from test_formal_authority import expiry, grant
from test_formal_coordinator import CHILD_CODE, OfflineRun, ROOT


def test_fixture_denies_dispatch_and_any_subsequent_permit(tmp_path):
    run = OfflineRun(tmp_path / "run")
    with run.launch() as (channel, child):
        response = launcher.OfflineAuthorityLauncher._exercise_cross_account_peer(run.peer, channel, child)
        assert response["kind"] == "dispatch"
        assert response["status"] == "stop"
        assert child.wait(10) == 1
    assert not run.calls.exists()
    assert not run.peer.in_flight
    response = run.peer.handle({
        "kind": "permit", "request_id": uuid4().hex, "attempt_id": run.context["attempt_id"],
        "channel_id": run.context["channel_id"], "sequence": 1, "case_id": "intent-001",
    })
    assert response["status"] == "stop"


def test_unexpected_first_request_latches_without_reply(tmp_path):
    run = OfflineRun(tmp_path / "run")
    channel = SimpleNamespace(receive=lambda _: {"kind": "dispatch"},
                              reply=lambda *_: pytest.fail("Unexpected positive reply"))
    with pytest.raises(ClaimError, match="Unexpected request"):
        launcher.OfflineAuthorityLauncher._exercise_cross_account_peer(run.peer, channel, None)
    assert run.peer.stop_reason == "external_stop"


@pytest.mark.skipif(os.name != "nt", reason="Windows fixture entry point")
@pytest.mark.parametrize("consumed", [False, True])
def test_launch_failure_blocks_session_and_admission_cannot_replay(tmp_path, monkeypatch, consumed):
    raw = tmp_path / "raw"
    protected = tmp_path / "protected"
    protected.mkdir()
    raw.mkdir()
    runtime = tmp_path / "trusted" / "runtime"
    worker = runtime / "app" / "benchmarks" / "formal_fixture_worker.py"
    worker.parent.mkdir(parents=True)
    worker.write_bytes(Path(launcher.__file__).with_name(worker.name).read_bytes())
    (runtime / "python.exe").touch()
    monkeypatch.setattr(launcher, "_WINDOWS_RUNTIME", runtime)
    ledger = AuthorityLedger(protected)
    request = grant()
    ledger.issue(request, expiry())
    if consumed:
        assert ledger.consume(request)
    run = OfflineRun(raw / "run")
    active = {"directory": run.directory, "authorization": request}
    instance = object.__new__(launcher.OfflineAuthorityLauncher)
    instance.ledger = ledger
    instance.session = SimpleNamespace(active=active, store=run.store, blocked=False, coordinator=lambda: run.peer)
    attempts = []

    def fail_spawn(argv, *, env, cwd, password):
        attempts.append(argv)
        assert cwd == runtime and env["PATHEXT"] == ".EXE"
        assert set(env) == {"SystemRoot", "WINDIR", "PATH", "PATHEXT", "PYTHONNOUSERSITE",
                            "FORMAL_TRANSPORT_PORT", "FORMAL_TRANSPORT_SECRET"}
        assert argv[1:5] == ["-I", "-B", "-m", "benchmarks.formal_fixture_worker"]
        raise OSError("synthetic logon failure")

    monkeypatch.setattr(WindowsRunner, "spawn", fail_spawn)
    if consumed:
        with pytest.raises(OSError, match="synthetic logon failure"):
            instance.run_cross_account_fixture(password="fixture")
    with pytest.raises(ClaimError, match="replayed launch admission"):
        instance.run_cross_account_fixture(password="fixture")
    assert len(attempts) == int(consumed)
    assert instance.session.blocked and run.peer.stop_reason == "external_stop"


@pytest.mark.skipif(os.name != "nt", reason="Uses the Windows process and TCP tables")
def test_native_peer_identity_creation_time_and_exit(tmp_path, monkeypatch):
    run = OfflineRun(tmp_path / "run")
    executable = str(Path(sys._base_executable).resolve(strict=True))
    env = {"SystemRoot": os.environ["SystemRoot"], "PATHEXT": ".EXE",
           "PYTHONPATH": os.pathsep.join(site.getsitepackages())}
    argv = [executable, "-B", "-c", CHILD_CODE, str(run.path), str(run.store.results), str(run.calls), ""]
    with transport.launch_runner(argv, run.context, env=env, cwd=ROOT) as (channel, child):
        open_process = _api("kernel32", "OpenProcess", wintypes.HANDLE,
                            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = open_process(0x1000 | 0x100000, False, child.pid)
        assert handle
        native = WindowsRunner(SimpleNamespace(pid=child.pid, process=handle), executable)
        try:
            connection = channel._socket
            assert _socket_owner(connection) == child.pid
            identity = native.identify(connection)
            assert identity["pid"] == child.pid
            assert identity["creation_filetime"] > 0
            assert native.identify(connection) == identity
            with monkeypatch.context() as patch:
                patch.setattr(native, "pid", child.pid + 1)
                with pytest.raises(ClaimError, match="differs"):
                    native.identify(connection)
            launcher.OfflineAuthorityLauncher._exercise_cross_account_peer(run.peer, channel, native)
            assert native.wait(10) == child.wait(10) == 1
            with pytest.raises(ClaimError):
                native.identify(connection)
        finally:
            native.close()
    assert not run.calls.exists()
