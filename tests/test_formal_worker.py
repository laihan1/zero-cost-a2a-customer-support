import json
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
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt", fspath=os.fspath))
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
