import os
from pathlib import Path
import subprocess
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks.formal_attempt_store import ClaimError, sha256
from benchmarks.formal_monitor import SamplerProcess


@pytest.fixture
def cleanup(tmp_path):
    snapshot = tmp_path / "before.json"
    snapshot.write_bytes(b"retained observations")
    stop = tmp_path / "sampler.stop"
    sampler = SamplerProcess.__new__(SamplerProcess)
    sampler.ownership = {"session_id": "owner", "stop_path": str(stop)}
    sampler.identity = {"pid": 25, "creation_filetime": 100, "parent_pid": os.getpid(),
                        "executable": "powershell.exe"}
    sampler.cleanup = None
    sampler._closing = Event()
    sampler._monitor = Mock()
    sampler._join_workers = Mock()
    sampler._native = Mock()
    sampler._native.observe.return_value = sampler.identity.copy()
    sampler._native.poll.return_value = None
    sampler._native.wait.return_value = 0
    sampler._timeout = 0.1
    return SimpleNamespace(sampler=sampler, native=sampler._native, snapshot=snapshot, stop=stop)


def test_forced_cleanup_requires_saved_evidence_and_original_identity(cleanup):
    sampler, native = cleanup.sampler, cleanup.native
    digest = sha256(cleanup.snapshot.read_bytes())
    native.wait.side_effect = [subprocess.TimeoutExpired("sampler", .1), 1]

    def terminate():
        assert cleanup.stop.is_file()
        assert sha256(cleanup.snapshot.read_bytes()) == digest

    native.terminate.side_effect = terminate
    sampler.close_owned(sampler.ownership, cleanup.snapshot, digest)
    assert native.observe.call_count == 2
    native.terminate.assert_called_once()
    assert sampler.cleanup["outcome"] == "forced_exit"
    assert sampler.cleanup["exit_code"] == 1


@pytest.mark.parametrize("fault", ["reused_pid", "different_image", "different_owner", "bad_snapshot", "exit"])
def test_unverified_sampler_is_never_forced(cleanup, fault):
    sampler, native = cleanup.sampler, cleanup.native
    owner = sampler.ownership.copy()
    digest = sha256(cleanup.snapshot.read_bytes())
    native.wait.side_effect = subprocess.TimeoutExpired("sampler", .1)
    if fault == "reused_pid":
        native.observe.side_effect = [sampler.identity, {**sampler.identity, "creation_filetime": 101}]
    elif fault == "different_image":
        native.observe.return_value["executable"] = "unrelated.exe"
    elif fault == "different_owner":
        owner["session_id"] = "other"
    elif fault == "bad_snapshot":
        digest = "0" * 64
    else:
        native.poll.return_value = 17
    with pytest.raises(ClaimError):
        sampler.close_owned(owner, cleanup.snapshot, digest)
    native.terminate.assert_not_called()
    sampler._monitor.sampler_failed.assert_called_once_with("sampler_cleanup_failed")
    if fault == "exit":
        assert sampler.cleanup["exit_code"] == 17


def test_native_cleanup_error_stays_unverified(cleanup):
    sampler, native = cleanup.sampler, cleanup.native
    native.wait.side_effect = subprocess.TimeoutExpired("sampler", .1)
    native.terminate.side_effect = OSError("cannot terminate")
    with pytest.raises(OSError):
        sampler.close_owned(sampler.ownership, cleanup.snapshot, sha256(cleanup.snapshot.read_bytes()))
    assert sampler.cleanup["outcome"] == "unverified"
    assert sampler.cleanup["exit_code"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows native process handle")
@pytest.mark.parametrize("cooperative", [True, False])
def test_isolated_windows_powershell_cleanup(tmp_path, cooperative):
    stop = tmp_path / "stop"
    script = tmp_path / "fixture.ps1"
    wait = "if (Test-Path -LiteralPath $args[0]) { exit 0 }" if cooperative else ""
    script.write_text(f"while ($true) {{ {wait}\n Start-Sleep -Milliseconds 20 }}\n", encoding="ascii")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    owner = {"session_id": "isolated-test", "stop_path": str(stop)}
    monitor = Mock()
    sampler = SamplerProcess([str(powershell), "-NoProfile", "-NonInteractive", "-File", str(script), str(stop)],
                             monitor, ownership=owner, cleanup_timeout=2)
    snapshot = tmp_path / "before.json"
    snapshot.write_bytes(b"isolated cleanup fixture")
    sampler.close_owned(owner, snapshot, sha256(snapshot.read_bytes()))
    assert sampler.identity["pid"] == sampler.pid
    assert sampler.identity["parent_pid"] == os.getpid()
    assert sampler.cleanup["outcome"] == ("normal_exit" if cooperative else "forced_exit")
    assert sampler.cleanup["exit_code"] == (0 if cooperative else 1)
    monitor.sampler_failed.assert_not_called()
