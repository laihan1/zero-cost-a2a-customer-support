"""Private Runner entry point, launched with an Authority-owned channel."""

import json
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


def main():
    context_path, results, git = map(Path, sys.argv[1:])
    runtime = Path(sys.executable).resolve(strict=True).parent
    root = Path("C:/A2A-Benchmark")
    identity = runtime / "authority.sid"
    if (os.name != "nt" or identity.resolve(strict=True) != identity
            or not results.is_relative_to(root / "raw") or not context_path.is_relative_to(results)):
        raise ValueError("Private Runner must use the staged runtime and approved results tree.")
    checkout = _protected_checkout(runtime, git, root)
    expected_sid = identity.read_text(encoding="ascii").strip()
    context = json.loads(context_path.read_bytes())

    def git_state(*args):
        _protected_checkout(runtime, git, root)
        return subprocess.check_output(
            [str(git), "--no-optional-locks", "-c", f"safe.directory={checkout.as_posix()}", *args],
            cwd=checkout, encoding="utf-8", timeout=5,
        ).strip()

    with connect_runner(context, verify_peer=lambda sock: verify_authority_socket(sock, expected_sid)) as channel:
        def coordinator(verified):
            if verified != context:
                raise ValueError("Verified context differs from the authenticated channel.")
            return channel.exchange

        return runner._run(
            ["--mode", "llm", "--model", context["candidate"]["tag"],
             "--full-dataset", "--limit", "200", "--formal-context", os.fspath(context_path)],
            coordinator=coordinator, results_dir=results, git_state=git_state,
        )


if __name__ == "__main__":
    raise SystemExit(main())
