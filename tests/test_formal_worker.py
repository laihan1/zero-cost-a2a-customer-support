import json
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks import formal_worker as worker
from test_formal_intent_run import setup


@pytest.fixture
def deployment(tmp_path, monkeypatch, setup):
    context, _, _, classify, peer = setup
    runtime = tmp_path / "trusted" / "candidate"
    app = runtime / "app"
    (app / ".git").mkdir(parents=True)
    (app / "benchmarks").mkdir()
    protocol = worker.runner.REPO_ROOT / "benchmarks/FORMAL_COMPARISON_PROTOCOL.md"
    (app / "benchmarks" / protocol.name).write_bytes(protocol.read_bytes())
    git = runtime / "git/cmd/git.exe"
    git.parent.mkdir(parents=True)
    git.touch()
    executable = runtime / "python.exe"
    executable.touch()
    (runtime / "authority.sid").write_text("S-1-5-21-1000", encoding="ascii")
    results = tmp_path / "raw" / "result"
    results.mkdir(parents=True)
    path = results / "context.json"
    path.write_text(json.dumps(context), encoding="utf-8")

    monkeypatch.setattr(worker, "Path", lambda value: tmp_path if value == "C:/A2A-Benchmark" else Path(value))
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt", fspath=os.fspath, environ={}))
    monkeypatch.setattr(worker, "sys", SimpleNamespace(executable=str(executable), argv=["worker", str(path), str(results), str(git)]))
    monkeypatch.setattr(worker.runner, "REPO_ROOT", app)
    authenticated = []
    monkeypatch.setattr(worker, "verify_authority_socket", lambda sock, sid: authenticated.append((sock, sid)))

    @contextmanager
    def connection(verified, *, verify_peer):
        assert verified == context
        verify_peer("synthetic-socket")
        yield peer

    monkeypatch.setattr(worker, "connect_runner", connection)
    return runtime, app, git, context, classify, peer, authenticated


@pytest.mark.parametrize("failure", ["wrong_checkout", "wrong_git", "redirected_metadata", "redirected_checkout"])
def test_rejects_unapproved_or_redirected_paths_before_git(deployment, monkeypatch, failure):
    runtime, app, _, _, classify, _, authenticated = deployment
    if failure == "wrong_checkout":
        monkeypatch.setattr(worker.runner, "REPO_ROOT", runtime)
    elif failure == "wrong_git":
        worker.sys.argv[3] = str(runtime / "git.exe")
    else:
        target = app / ".git" if failure == "redirected_metadata" else app
        resolve = Path.resolve

        def redirected(path, *args, **kwargs):
            return runtime.parent / "other" if path == target else resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", redirected)
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *a, **k: pytest.fail("Unexpected Git call"))
    with pytest.raises(ValueError, match="unredirected protected Git checkout"):
        worker.main()
    assert not authenticated
    classify.assert_not_called()


@pytest.mark.parametrize("failure", ["wrong_commit", "dirty", None])
def test_scoped_git_exception_preserves_formal_preflight(deployment, monkeypatch, failure):
    _, app, git, context, classify, peer, authenticated = deployment
    commands = []

    def git_output(argv, *, cwd, encoding, timeout):
        assert authenticated == [("synthetic-socket", "S-1-5-21-1000")]
        assert cwd == app and encoding == "utf-8" and timeout == 5
        assert argv[:4] == [str(git), "--no-optional-locks", "-c", f"safe.directory={app.as_posix()}"]
        commands.append(argv[4:])
        if argv[4] == "rev-parse":
            return "b" * 40 if failure == "wrong_commit" else context["execution_commit"]
        return "?? dirty.txt" if failure == "dirty" else ""

    monkeypatch.setattr(worker.subprocess, "check_output", git_output)
    if failure:
        with pytest.raises(SystemExit) as error:
            worker.main()
        assert error.value.code == 2
        assert not peer.requests
    else:
        peer.change = lambda request, reply: (
            reply if request["kind"] == "hello" else {**reply, "status": "stop", "reason": "control_channel_failure"}
        )
        assert worker.main() == 1
        assert [request["kind"] for request in peer.requests] == ["hello", "permit"]
    assert commands == [["rev-parse", "HEAD"], ["status", "--porcelain", "--untracked-files=normal"]]
    classify.assert_not_called()


@pytest.mark.parametrize("failure", [None, "binding", "path", "existing"])
def test_startup_diagnostic_scope_and_limits(tmp_path, failure):
    results = tmp_path / "raw" / "s2b2-a7"
    context = {"session_id": "s2b2-a7", "attempt_id": "attempt-fixture", "slot_id": "round-1-4b"}
    context_path = results / "formal" / context["session_id"] / context["slot_id"] / context["attempt_id"] / "runner-context.json"
    if failure == "path":
        context_path = results / "runner-context.json"
    context_path.parent.mkdir(parents=True)
    data = json.dumps(context).encode()
    context_path.write_bytes(data)
    binding = f"{context['session_id']}:{context['attempt_id']}:{hashlib.sha256(data).hexdigest()}"
    diagnostic = worker._StartupDiagnostic("wrong-binding" if failure == "binding" else binding)
    if failure in ("binding", "path"):
        with pytest.raises(ValueError, match="scope mismatch"):
            diagnostic.bind(context_path, results, data, context)
        diagnostic.finish()
        assert list(results.rglob("isolated-worker-startup.json")) == []
        return
    diagnostic.bind(context_path, results, data, context)
    destination = context_path.with_name("isolated-worker-startup.json")
    if failure == "existing":
        destination.write_bytes(b"preserve original")
        diagnostic.finish()
        assert destination.read_bytes() == b"preserve original"
        return
    for _ in range(32):
        diagnostic.record("peer", "ok")
        diagnostic.record("hidden-secret", "hidden-value")
    diagnostic.finish()
    payload = destination.read_bytes()
    record = json.loads(payload)
    assert record["origin"] == "untrusted_isolated_worker_startup"
    assert record["binding"] == binding
    assert len(record["events"]) == 16 and len(payload) <= 4096
    assert b"hidden" not in payload


def test_opted_in_worker_reports_hello_without_classifying(deployment, monkeypatch):
    _, app, git, context, classify, peer, authenticated = deployment
    raw = Path(worker.sys.argv[2]).parent
    context["session_id"] = "s2b2-a7"
    results = raw / context["session_id"]
    path = results / "formal" / context["session_id"] / context["slot_id"] / context["attempt_id"] / "runner-context.json"
    path.parent.mkdir(parents=True)
    data = json.dumps(context).encode()
    path.write_bytes(data)
    worker.sys.argv = ["worker", str(path), str(results), str(git)]
    worker.os.environ[worker._DIAGNOSTIC_ENV] = (
        f"{context['session_id']}:{context['attempt_id']}:{hashlib.sha256(data).hexdigest()}"
    )

    @contextmanager
    def connection(verified, *, verify_peer, observer):
        assert verified == context
        verify_peer("synthetic-socket")
        observer("peer", "ok")
        yield peer

    monkeypatch.setattr(worker, "connect_runner", connection)
    monkeypatch.setattr(worker.subprocess, "check_output", lambda argv, **_: (
        context["execution_commit"] if "rev-parse" in argv else ""
    ))
    peer.change = lambda request, reply: (
        reply if request["kind"] == "hello" else {**reply, "status": "stop", "reason": "control_channel_failure"}
    )
    assert worker.main() == 1
    assert authenticated
    assert worker._DIAGNOSTIC_ENV not in worker.os.environ
    events = json.loads(path.with_name("isolated-worker-startup.json").read_bytes())["events"]
    assert events[-1] == {"stage": "first_hello", "status": "ok"}
    classify.assert_not_called()
