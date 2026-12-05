import ctypes as c
from ctypes import wintypes as w
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from benchmarks.compare_intent_runs import _Reader
from benchmarks.formal_attempt_store import ClaimError, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_completion_observation import (
    ChatAttribution, ObservedProcess, _native_observation, isolated_loopback_chat_grant, observe_isolated_loopback_chat,
)
from benchmarks.formal_intent_run import MODELS, FormalControlError, open_coordinator
from benchmarks.formal_monitor import ProcessIdentity, ResourceMonitor, Phase
from benchmarks.formal_windows_runner import WindowsRunner, _api, _checked
from test_formal_completion_observation import observed
from test_formal_independent_monitoring import frame


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Uses native Windows TCP owner verification")

FIXTURE = """
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
mode = sys.argv[1]
class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_POST(self):
        assert self.path == "/authority-fixture/chat"
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "qwen3:4b" and request["stream"] is False
        assert request["options"]["num_ctx"] == 2048
        request_id = self.headers["X-Authority-Request-Id"]
        assert request_id == (None if mode == "no-echo" else "fixture-one")
        response = json.dumps({"model": request["model"], "done": True, "done_reason": "stop",
                               "message": {"content": "isolated fixture"}}).encode()
        self.send_response(200)
        if mode != "no-echo":
            self.send_header("X-Authority-Request-Id", "other" if mode == "wrong-id" else request_id)
        if mode != "close-framed":
            self.send_header("Content-Length", str(len(response) + (3 if mode == "truncated" else 0)))
        self.end_headers()
        self.wfile.write(response)
        print("DISPATCH fixture-one", flush=True)
with HTTPServer(("127.0.0.1", 0), Fixture) as server:
    server.timeout = 5
    print(server.server_port, flush=True)
    server.handle_request()
"""


@pytest.mark.parametrize("mode", ["complete", "no-echo", "wrong-id", "truncated", "close-framed",
                                  "wrong-native-start", "monitor-stopped"])
def test_actual_fixture_exchange_under_native_listener_handle(tmp_path, mode):
    executable = str(Path(sys._base_executable).resolve(strict=True))
    process = subprocess.Popen([executable, "-I", "-B", "-c", FIXTURE, mode], stdout=subprocess.PIPE, text=True)
    native = None
    try:
        port = int(process.stdout.readline())
        open_process = _api("kernel32", "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        handle = open_process(0x1000 | 0x100000, False, process.pid)
        assert handle
        times = [w.FILETIME() for _ in range(4)]
        read = _api("kernel32", "GetProcessTimes", w.BOOL, w.HANDLE, *[c.POINTER(w.FILETIME)] * 4)
        _checked(read, handle, *(c.byref(value) for value in times))
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        start = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks // 10)
        server = ProcessIdentity(process.pid, start.isoformat(), os.getpid())
        native_child = ProcessIdentity(process.pid + 1000000, (start + timedelta(seconds=1)).isoformat(), process.pid)
        approved_ticks = ticks
        if mode == "wrong-native-start":
            approved_ticks += 1 if ticks % 10 < 9 else -1
        listener = ObservedProcess(server, executable, approved_ticks)
        child = observed(native_child, r"C:\fixture\simulated-child.exe")
        clock = [0.25]
        monitor = ResourceMonitor(anchor=0, monitoring_id="fixture-monitor", adapter_id="fixture", server=server,
                                  phase=Phase("formal", "resident", native_child), clock=lambda: clock[0])
        peer = SimpleNamespace(monitor=monitor, context={"monitoring_id": monitor.monitoring_id})

        def sample(slot):
            clock[0] = slot + .25
            assert monitor.ingest(frame(peer, slot, server=server.__dict__, child=native_child.__dict__))

        class FixtureProcess(WindowsRunner):
            def identify(self, connection):
                result = super().identify(connection)
                sample(1)
                if mode == "monitor-stopped":
                    monitor.sampler_failed("fixture interruption")
                return result

        native = FixtureProcess(SimpleNamespace(pid=process.pid, process=handle), executable)
        assert _native_observation(native).identity == server
        sample(0)
        ledger = AuthorityLedger(tmp_path)
        scope = dict(session_id="fixture-session", authorization_id="fixture-grant", execution_commit="a"*40,
                     request_id="fixture-one", model="qwen3:4b", listener=listener,
                     monitoring_id=monitor.monitoring_id, message="Isolated fixture.",
                     mapping_binding={"supplement_sha256": "d"*64, "proposal_sha256": "e"*64})
        grant = isolated_loopback_chat_grant(port=port, echo=mode != "no-echo", **scope)
        ledger.issue(grant, datetime.now(UTC) + timedelta(minutes=1))

        def run():
            return observe_isolated_loopback_chat(
                ledger, grant, port=port, process=native, model=scope["model"], message=scope["message"],
                listener=listener, monitor=monitor,
                echo=mode != "no-echo",
                observe=lambda request_id: ChatAttribution(request_id, scope["model"], MODELS[scope["model"]][1],
                                                          listener, child),
            )

        if mode in ("complete", "no-echo"):
            ref = run()
            observation = json.loads(_Reader(tmp_path).artifact(ref, "actual fixture completion"))
            assert observation["status"] == "completed"
            expected = json.dumps({"model": scope["model"], "done": True, "done_reason": "stop",
                                   "message": {"content": "isolated fixture"}}).encode()
            assert observation["response_sha256"] == sha256(expected)
            assert observation["attribution"]["listener"]["creation_filetime"] == ticks
            with pytest.raises(ClaimError, match="replayed"):
                run()
            with pytest.raises(FormalControlError):
                open_coordinator({})
        else:
            with pytest.raises(ClaimError):
                run()
            assert not list(tmp_path.glob("*-completed.json"))
        assert not ledger.admit_launch(grant)
        assert ledger.verify_simulated_chat_consumption(grant)
        assert process.wait(timeout=7) == 0
        output = process.stdout.read()
        assert output.count("DISPATCH fixture-one") == (0 if mode in ("wrong-native-start", "monitor-stopped") else 1)
    finally:
        if native is not None:
            native.close()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=3)
        process.stdout.close()
