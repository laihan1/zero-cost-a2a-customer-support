"""Private Runner entry point, launched with an Authority-owned channel."""

import hashlib
import json
import re
import stat
import os
import subprocess
import sys
from pathlib import Path

from benchmarks import run_intent_benchmark as runner
from benchmarks.formal_transport import connect_runner
from benchmarks.formal_windows_runner import verify_authority_socket


def _protected_checkout(runtime, git, root):
    checkout = runtime / "app"
    metadata = checkout / ".git"
    if (runtime.parent != root / "trusted" or runner.REPO_ROOT != checkout
            or git != runtime / "git/cmd/git.exe"
            or checkout.resolve(strict=True) != checkout or not metadata.is_dir()
            or metadata.resolve(strict=True) != metadata
            or git.resolve(strict=True) != git or not git.is_file()):
        raise ValueError("Private Runner requires an unredirected protected Git checkout.")
    return checkout


_DIAGNOSTIC_ENV = "A2A_ISOLATED_WORKER_DIAGNOSTIC"
_DIAGNOSTIC_STAGES = frozenset({
    "worker_entry", "context", "connect", "hmac", "peer", "connection",
    "worker_preflight", "first_hello",
})
_DIAGNOSTIC_STATUSES = frozenset({"begin", "ok", "failed", "closed", "unconfirmed"})


class _StartupDiagnostic:
    """Untrusted Runner observations, written only after the transport scope ends."""

    def __init__(self, binding):
        self.binding = binding
        self.path = None
        self.events = []
        self.record("worker_entry", "ok")

    def bind(self, context_path, results, context_bytes, context):
        session, attempt = context["session_id"], context["attempt_id"]
        if (not re.fullmatch(r"s2b2-a[0-9]{1,12}", session)
                or not re.fullmatch(r"attempt-[a-z0-9]{1,64}", attempt)
                or not re.fullmatch(r"round-[12]-(?:4b|8b)", context["slot_id"])
                or results.name != session or results.parent.name != "raw"
                or context_path != results / "formal" / session / context["slot_id"] / attempt / "runner-context.json"
                or self.binding != f"{session}:{attempt}:{hashlib.sha256(context_bytes).hexdigest()}"):
            raise ValueError("Isolated startup diagnostic scope mismatch.")
        self._check_path(context_path)
        self.path = context_path.with_name("isolated-worker-startup.json")

    @staticmethod
    def _check_path(path):
        if path.resolve(strict=True) != path or any(
            item.is_symlink() or getattr(item.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            for item in (path, *path.parents)
        ):
            raise ValueError("Isolated diagnostic path redirects.")

    def record(self, stage, status):
        if stage in _DIAGNOSTIC_STAGES and status in _DIAGNOSTIC_STATUSES and len(self.events) < 16:
            self.events.append({"stage": stage, "status": status})

    def finish(self):
        if self.path is None:
            return
        payload = json.dumps({
            "origin": "untrusted_isolated_worker_startup", "binding": self.binding, "events": self.events,
        }, sort_keys=True).encode("ascii")
        if len(payload) > 4096:
            return
        try:
            self._check_path(self.path.parent)
            # Exclusive creation rejects pre-existing destinations, including links.
            with self.path.open("xb") as stream:
                stream.write(payload)
        except (OSError, ValueError):
            pass


def main():
    binding = os.environ.pop(_DIAGNOSTIC_ENV, None)
    diagnostic = _StartupDiagnostic(binding) if binding is not None else None
    try:
        return _run_worker(diagnostic)
    except BaseException:
        if diagnostic is not None and {"stage": "worker_preflight", "status": "begin"} in diagnostic.events:
            if {"stage": "worker_preflight", "status": "ok"} not in diagnostic.events:
                diagnostic.record("worker_preflight", "failed")
        raise
    finally:
        if diagnostic is not None:
            diagnostic.finish()


def _run_worker(diagnostic):
    context_path, results, git = map(Path, sys.argv[1:])
    runtime = Path(sys.executable).resolve(strict=True).parent
    root = Path("C:/A2A-Benchmark")
    identity = runtime / "authority.sid"
    if (os.name != "nt" or identity.resolve(strict=True) != identity
            or not results.is_relative_to(root / "raw") or not context_path.is_relative_to(results)):
        raise ValueError("Private Runner must use the staged runtime and approved results tree.")
    checkout = _protected_checkout(runtime, git, root)
    expected_sid = identity.read_text(encoding="ascii").strip()
    if diagnostic is None:
        context = json.loads(context_path.read_bytes())
    else:
        diagnostic._check_path(context_path)
        with context_path.open("rb") as stream:
            context_bytes = stream.read(16385)
        if len(context_bytes) > 16384:
            raise ValueError("Isolated context exceeds diagnostic input bound.")
        context = json.loads(context_bytes)
        diagnostic.bind(context_path, results, context_bytes, context)
        diagnostic.record("context", "ok")

    def git_state(*args):
        _protected_checkout(runtime, git, root)
        return subprocess.check_output(
            [str(git), "--no-optional-locks", "-c", f"safe.directory={checkout.as_posix()}", *args],
            cwd=checkout, encoding="utf-8", timeout=5,
        ).strip()

    options = {"verify_peer": lambda sock: verify_authority_socket(sock, expected_sid)}
    if diagnostic is not None:
        options["observer"] = diagnostic.record
    with connect_runner(context, **options) as channel:
        def coordinator(verified):
            if verified != context:
                raise ValueError("Verified context differs from the authenticated channel.")
            if diagnostic is None:
                return channel.exchange
            diagnostic.record("worker_preflight", "ok")

            def exchange(request, timeout):
                hello = request["kind"] == "hello"
                if hello:
                    diagnostic.record("first_hello", "begin")
                try:
                    reply = channel.exchange(request, timeout)
                except BaseException:
                    if hello:
                        diagnostic.record("first_hello", "failed")
                    raise
                if hello:
                    diagnostic.record("first_hello", "ok" if reply.get("status") == "ready" else "failed")
                return reply

            return exchange

        if diagnostic is not None:
            diagnostic.record("worker_preflight", "begin")
        return runner._run(
            ["--mode", "llm", "--model", context["candidate"]["tag"],
             "--full-dataset", "--limit", "200", "--formal-context", os.fspath(context_path)],
            coordinator=coordinator, results_dir=results, git_state=git_state,
        )


if __name__ == "__main__":
    raise SystemExit(main())
