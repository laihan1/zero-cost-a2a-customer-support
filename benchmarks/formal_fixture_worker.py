"""Fixed synthetic child for the isolated Authority launcher."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from benchmarks import formal_intent_run as formal
from benchmarks import formal_transport as transport
from benchmarks import run_intent_benchmark as runner
from benchmarks.formal_windows_runner import verify_authority_socket
from shared import llm_client


def main():
    context_path, results, calls = map(Path, sys.argv[1:])
    context = json.loads(context_path.read_bytes())
    runner.RESULTS_DIR = results
    runner.git_output = lambda command, *args: context["execution_commit"] if command == "rev-parse" else ""
    client_class = httpx.AsyncClient
    sequence = 0

    async def synthetic_response(request):
        nonlocal sequence
        if request.url.path != "/api/chat":
            raise ValueError("Unexpected synthetic request.")
        sequence += 1
        with calls.open("a", encoding="ascii") as stream:
            stream.write(f"{sequence}\n")
        return httpx.Response(200, json={
            "message": {"content": '{"intent":"order"}'},
            "done": True, "done_reason": "stop",
        })

    # Install the fixed non-network transport before opening the fixture channel.
    llm_client.httpx = SimpleNamespace(
        AsyncClient=lambda **options: client_class(transport=httpx.MockTransport(synthetic_response), **options),
        TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
        HTTPStatusError=httpx.HTTPStatusError,
    )
    def verify_peer(socket):
        identity = Path(sys.executable).resolve().parent / "authority.sid"
        verify_authority_socket(socket, identity.read_text(encoding="ascii").strip())

    with transport.connect_runner(
        context, verify_peer=verify_peer if os.environ.get("A2A_FIXTURE_VERIFY_AUTHORITY") == "1" else None,
    ) as channel:
        formal.open_coordinator = lambda _: channel.exchange
        return runner.main([
            "--mode", "llm", "--model", context["candidate"]["tag"],
            "--full-dataset", "--limit", "200", "--formal-context", str(context_path),
        ])


if __name__ == "__main__":
    raise SystemExit(main())
