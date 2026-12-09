"""Authority-side launch, native exit observations, and protected evidence sealing."""

import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from benchmarks import compare_intent_runs as comparison
from benchmarks.formal_attempt_store import ClaimError, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_scope import SINGLE_DEVELOPER_SCOPE, formal_initial_index, formal_session_scope_bytes
from benchmarks.formal_session import OfflineSession
from benchmarks.formal_transport import launch_runner
from benchmarks.formal_windows_runner import WindowsRunner


_WINDOWS_RUNTIME = Path("C:/A2A-Benchmark/trusted/offline-2d-supplement")
_FULL_FIXTURE_SHA256 = "92c6f3e4b554f560612d2b3d41cccfdbf587f1a6723354b5d234ff073e9d8907"
_FIXTURE_SHA256 = "846d3396e6e8c3a796115a3ad4d7227d85e99eb034c53a13dbc9aafdd92fb471"


def observe_windows_child(child):
    """Query OS process metadata while the authenticated peer is still waiting."""
    if os.name != "nt" or child.poll() is not None:
        raise ClaimError("Live Windows child identity is unavailable.")
    system_root = Path(os.environ["SystemRoot"]).resolve(strict=True)
    powershell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if powershell.resolve(strict=True) != powershell:
        raise ClaimError("Windows process observer path redirects.")
    command = (
        "$ErrorActionPreference='Stop';"
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={child.pid}' -OperationTimeoutSec 5;"
        "if(!$p -or !$p.CreationDate -or !$p.ExecutablePath){throw 'Process metadata missing'};"
        "[pscustomobject]@{pid=$p.ProcessId;parent_pid=$p.ParentProcessId;"
        "started_utc=$p.CreationDate.ToUniversalTime().ToString('o');"
        "executable=$p.ExecutablePath}|ConvertTo-Json -Compress"
    )
    try:
        query = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=system_root, capture_output=True, check=True, timeout=8,
        )
        observed = json.loads(query.stdout)
        started = datetime.fromisoformat(observed["started_utc"])
        executable = Path(observed["executable"]).resolve(strict=True)
        if (observed["pid"] != child.pid or observed["parent_pid"] != os.getpid()
                or started.utcoffset() != UTC.utcoffset(None) or started > datetime.now(UTC)
                or child.poll() is not None):
            raise ClaimError("Observed process does not match the launched child.")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise ClaimError("Independent Windows process observation failed.") from exc
    return {**observed, "executable": str(executable)}


class OfflineAuthorityLauncher:
    """Use an independently issued ledger grant with an authenticated fixture child."""

    def __init__(self, ledger, session):
        if (not isinstance(ledger, AuthorityLedger) or type(session) is not OfflineSession
                or session.authorize != ledger.consume
                or session.index["origin"] != "isolated_offline_verification"):
            raise ClaimError("Launcher requires a ledger-authorized isolated session.")
        if (ledger.path.parent == session.store.results
                or ledger.path.parent.is_relative_to(session.store.results)
                or session.store.results.is_relative_to(ledger.path.parent)):
            raise ClaimError("Protected observations must be separate from the results tree.")
        ledger.mark_isolated(session.index["session_id"])
        self.ledger = ledger
        self.session = session

    def run_cross_account_fixture(self, *, password, full=False, runtime=None):
        """Prove one simulated permit and stop before any case dispatch."""
        if os.name != "nt":
            raise ClaimError("Cross-account verification requires Windows.")
        if not isinstance(password, str) or not password or "\0" in password:
            raise ClaimError("A valid local Runner credential is required.")
        peer = self.session.coordinator()
        active = self.session.active
        context_path = active["directory"] / "fixture-context.json"
        calls = active["directory"] / "fixture-calls.log"
        runtime = _WINDOWS_RUNTIME if runtime is None else Path(runtime)
        if runtime.parent != _WINDOWS_RUNTIME.parent or runtime.resolve(strict=True) != runtime:
            raise ClaimError("Synthetic worker requires an unredirected staged runtime.")
        executable = runtime / "python.exe"
        worker = runtime / "app/benchmarks/formal_fixture_worker.py"
        identity = None

        def spawn(argv, *, env, cwd):
            return WindowsRunner.spawn(argv, env=env, cwd=cwd, password=password)

        def verify_peer(child, connection):
            nonlocal identity
            identity = child.identify(connection)
            if self.session.coordinator() is not peer:
                raise ClaimError("The isolated coordinator changed during Runner launch.")
            self._seal("process", {"context": peer.context, "process": identity})

        try:
            root = Path(os.environ["SystemRoot"]).resolve(strict=True)
            raw = _WINDOWS_RUNTIME.parents[1] / "raw"
            protected = raw.with_name("protected")
            if (raw.resolve(strict=True) != raw or protected.resolve(strict=True) != protected
                    or not self.session.store.results.is_relative_to(raw)
                    or not self.ledger.path.parent.is_relative_to(protected)
                    or active["directory"].resolve(strict=True) != active["directory"]):
                raise ClaimError("Cross-account fixture requires the accepted raw and protected roots.")
            allowed_workers = {_FULL_FIXTURE_SHA256} if full else {_FIXTURE_SHA256, _FULL_FIXTURE_SHA256}
            if (executable.resolve(strict=True) != executable or worker.resolve(strict=True) != worker
                    or sha256(worker.read_bytes()) not in allowed_workers):
                raise ClaimError("Fixed worker does not match the accepted protected runtime.")
            if not self.ledger.admit_launch(active["authorization"]):
                raise ClaimError("Missing, expired or replayed launch admission.")
            publish(context_path, json_bytes(peer.context))
            env = {"SystemRoot": str(root), "WINDIR": str(root), "PATH": str(root / "System32"),
                   "PATHEXT": ".EXE", "PYTHONNOUSERSITE": "1"}
            if full:
                env["A2A_FIXTURE_VERIFY_AUTHORITY"] = "1"
            argv = [str(executable), "-I", "-B", "-m", "benchmarks.formal_fixture_worker",
                    str(context_path), str(self.session.store.results), str(calls)]
            with launch_runner(argv, peer.context, env=env, cwd=runtime, timeout=15,
                               spawn=spawn, verify_peer=verify_peer) as (channel, child):
                response = (self.session.serve_runner(channel) if full else
                            self._exercise_cross_account_peer(peer, channel, child))
                exit_code = child.wait(timeout=10)
                if full and (exit_code != 0 or not peer.finished):
                    raise ClaimError("The synthetic Runner did not complete its authenticated attempt.")
                if not full and (exit_code != 1 or calls.exists()):
                    raise ClaimError("Cross-account fixture did not verify a clean pre-dispatch stop.")
                self._seal("exit", {
                    "context": peer.context, "process": identity, "exit_code": exit_code,
                    "control_status": response["status"], "dispatch_allowed": full,
                })
                return response, exit_code
        except BaseException:
            if not peer.stop_reason:
                peer.cancel()
            raise
        finally:
            if not full or not peer.finished:
                self.session.blocked = True

    @staticmethod
    def _exercise_cross_account_peer(peer, channel, child):
        """Allow a permit handshake without ever acknowledging dispatch."""
        def step(*kinds):
            request = channel.receive(5)
            if request["kind"] not in kinds:
                raise ClaimError("Unexpected request from the cross-account fixture.")

            def send(reply):
                if child.poll() is not None:
                    raise ClaimError("Cross-account fixture exited before its control reply.")
                channel.reply(reply, 0.5)

            return peer.handle(request, send=send)

        try:
            if step("hello")["status"] != "ready":
                raise ClaimError("Cross-account fixture hello was rejected.")
            permit = step("permit")
            if permit["status"] == "pause":
                permit = step("resume")
            if permit["status"] != "permit":
                raise ClaimError("Cross-account fixture permit was rejected.")
            peer.cancel()
            stopped = step("dispatch", "permit", "resume")
            if stopped["status"] != "stop":
                raise ClaimError("Cross-account fixture did not receive a stop.")
            return stopped
        finally:
            if not peer.stop_reason:
                peer.cancel()

    def run_fixture(self):
        """Launch the fixed synthetic child through the existing control channel."""
        peer = self.session.coordinator()
        active = self.session.active
        context_path = active["directory"] / "fixture-context.json"
        calls = active["directory"] / "fixture-calls.log"
        executable = Path(sys.executable).resolve(strict=True)
        argv = [str(executable), "-B", "-m", "benchmarks.formal_fixture_worker",
                str(context_path), str(self.session.store.results), str(calls)]
        working_directory = Path(__file__).resolve().parents[1]
        env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
        env["PYTHONNOUSERSITE"] = "1"
        try:
            if not self.ledger.admit_launch(active["authorization"]):
                raise ClaimError("Missing, expired or replayed launch admission.")
            publish(context_path, json_bytes(peer.context))
            with launch_runner(argv, peer.context, env=env, cwd=working_directory) as (channel, child):
                identity = observe_windows_child(child)
                if identity["executable"] != str(executable):
                    raise ClaimError("Child executable differs from the resolved launch path.")
                self._seal("process", {"context": peer.context, "process": identity})
                response = self.session.serve_runner(channel)
                exit_code = child.wait(timeout=10)
            samples = [
                {"slot": row.slot, "utc": row.utc.isoformat(), "values": row.values}
                for row in peer.monitor.samples()
            ]
            self._seal("exit", {
                "context": peer.context, "process": identity, "exit_code": exit_code,
                "control_status": response["status"], "samples": samples,
            })
            return response, exit_code
        except BaseException:
            self.session.blocked = True
            raise

    def _seal(self, stage, evidence):
        context = evidence["context"]
        identity = sha256(json_bytes([context["session_id"], context["attempt_id"]]))
        path = self.ledger.path.parent / f"offline-{identity}-{stage}.json"
        publish(path, json_bytes({"origin": "isolated_offline_verification", **evidence}))

    def seal_index(self, path):
        """Seal the exact produced index and validate it without promoting fixture evidence."""
        path = Path(path)
        reader = comparison._Reader(self.session.store.results)
        if path.parent != reader.root:
            raise ClaimError("Index does not belong to the isolated session.")
        data = reader.read(path.name)
        index = comparison._strict_json(data, "isolated session index")
        if index != self.session.index or index["origin"] != "isolated_offline_verification":
            raise ClaimError("Index does not match the isolated producer.")
        digest = sha256(data)
        destination = Path(tempfile.mkdtemp(prefix="s-", dir=self.ledger.path.parent))
        self._copy_references(reader, destination, index)
        publish(destination / path.name, data)
        result = comparison.compare_session(destination, path.name)
        if result["status"] != "isolated_offline" or result["formal_recommendation"] is not None:
            raise ClaimError("Sealed isolated comparison evidence was rejected.")
        publish(self.ledger.path.parent / f"offline-index-{digest}.json", json_bytes({
            "origin": "isolated_offline_verification", "snapshot": destination.name,
            "index": path.name, "index_sha256": digest,
        }))
        return result

    @staticmethod
    def _copy_references(reader, destination, index):
        pending = [index]
        copied = {}
        while pending:
            value = pending.pop()
            if isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, dict):
                if value.keys() != {"path", "size_bytes", "sha256"}:
                    pending.extend(value.values())
                    continue
                payload = reader.artifact(value, "isolated snapshot")
                path = value["path"]
                if path in copied:
                    if copied[path] != value:
                        raise ClaimError("Conflicting references to the same evidence path.")
                    continue
                if len(copied) >= 256:
                    raise ClaimError("Isolated snapshot contains too many referenced artifacts.")
                target = destination.joinpath(*path.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                publish(target, payload)
                copied[path] = value
                if target.name in {"manifest.json", "provenance.json"} or target.name.endswith("-manifest.json"):
                    pending.append(comparison._strict_json(payload, "isolated evidence document"))
                elif target.suffix == ".json":
                    try:
                        document = json.loads(payload)
                    except (ValueError, UnicodeError):
                        continue
                    # Only evidence container documents may introduce further paths.
                    if isinstance(document, dict) and ("artifacts" in document or "producer_log" in document):
                        pending.append(document)


def seal_formal_evidence(ledger, results, index_name, *, expected_index_sha256, mapping_verifier=None):
    """Copy a formal-format evidence bundle and require the protected ledger's review."""
    if not isinstance(ledger, AuthorityLedger) or not comparison._hex(expected_index_sha256, 64):
        raise ClaimError("Protected authority and independent index fingerprint are required.")
    reader = comparison._Reader(results)
    protected = ledger.path.parent
    if protected.is_relative_to(reader.root) or reader.root.is_relative_to(protected):
        raise ClaimError("Formal evidence and protected storage must be separate.")
    data = reader.read(index_name, digest=expected_index_sha256)
    index = comparison._strict_json(data, "formal evidence index")
    if not isinstance(index, dict) or index.get("origin") != "formal_execution":
        raise ClaimError("Only formal-origin evidence can enter this verifier.")
    # Reject unaudited submission before copying any Runner-supplied artifacts.
    index = comparison._index_document(data)
    if ledger.excludes_formal_review(index["session_id"]):
        raise ClaimError("Authority recorded this session as isolated or single-developer.")
    binding = index.get("mapping_binding", {})
    calibration = index["calibration"]
    reader.artifact(calibration, "frozen calibration")
    request = comparison.TrustRequest(
        "session_authorization", index["session_id"], index["execution_commit"],
        index["authorization_id"], index["session_id"], expected_index_sha256,
        ((calibration["path"], calibration["sha256"]),),
        mapping_supplement_sha256=binding.get("supplement_sha256"),
        mapping_proposal_sha256=binding.get("proposal_sha256"),
    )
    if not ledger.verify_review(request):
        raise ClaimError("Independent session review is missing.")
    if ledger.native_session_registered(index["session_id"], index["authorization_id"]):
        _verify_native_attempts(protected, reader, index)
    destination = Path(tempfile.mkdtemp(prefix="s-", dir=protected))
    OfflineAuthorityLauncher._copy_references(reader, destination, index)
    publish(destination / index_name, data)
    report = comparison.compare_session(destination, index_name, authority=ledger.verify_review,
                                        mapping_verifier=mapping_verifier)
    if report["validation"].status != "compliant":
        raise ClaimError("Sealed evidence lacks complete independent verification.")
    publish(protected / f"formal-index-{expected_index_sha256}.json", json_bytes({
        "origin": "formal_execution", "snapshot": destination.name,
        "index": index_name, "index_sha256": expected_index_sha256,
    }))
    return report


def _verify_native_attempts(protected, reader, index, *, trusted_reader=None):
    """Require Authority-owned launch, exit and sampler evidence for native LLM slots."""
    trusted = comparison._Reader(protected) if trusted_reader is None else trusted_reader
    for event in index["events"]:
        if event["kind"] != "attempt" or event["slot_id"] == comparison.KEYWORD:
            continue
        manifest_bytes = reader.artifact(event["manifest"], "attempt")
        manifest = comparison._strict_json(manifest_bytes, "attempt")
        if manifest["status"] != "complete":
            continue
        context = manifest["context"]
        context_bytes = json_bytes(json.loads(manifest_bytes)["context"])
        if comparison._strict_json(context_bytes, "native context") != context:
            raise ClaimError("Native context cannot be represented as canonical writer bytes.")
        digest = sha256(context_bytes)
        process, exit_record, monitor = (
            comparison._strict_json(trusted.read(f"formal-{kind}-{digest}.json"), "native observation")
            for kind in ("process", "exit", "monitor")
        )
        observation = process.get("observation")
        monitoring = comparison._strict_json(
            reader.artifact(manifest["artifacts"]["monitoring"], "monitoring"), "monitoring",
        )
        if (any(item.get("context") != context for item in (process, exit_record, monitor))
                or any(item.get("origin") != "authority_native_runner" for item in (process, exit_record))
                or not isinstance(observation, dict) or type(observation.get("pid")) is not int
                or type(observation.get("creation_filetime")) is not int
                or exit_record.get("observation") != {"process": observation, "exit_code": 0}
                or monitor.get("origin") != "authority_formal_monitoring"
                or monitor.get("sampler_exit_code") != 0
                or monitor.get("mapping_binding") != index.get("mapping_binding")
                or monitoring["samples"] != monitor.get("samples", [])[:len(monitoring["samples"])]):
            raise ClaimError("Attempt is missing matching protected native observations.")


class FormalIndexProducer:
    """Build a formal evidence index from Authority events. This does not launch a worker."""

    def __init__(self, ledger, results, grant, calibration, *, mapping_verifier=None,
                 environment=None, runtime_hashes=None):
        reader = comparison._Reader(results)
        if (not isinstance(ledger, AuthorityLedger) or reader.root.is_relative_to(ledger.path.parent)
                or ledger.path.parent.is_relative_to(reader.root)
                or grant.kind != "execution_authorization"
                or grant.item_id != grant.session_id or grant.slot_id is not None):
            raise ClaimError("A separate protected Authority and session grant are required.")
        draft = formal_initial_index(grant, calibration)
        reference = draft["calibration"]
        if (calibration.sha256 != comparison.CALIBRATION_SHA256
                or sha256(calibration.payload) != calibration.sha256
                or sha256(comparison._PROTOCOL.read_bytes()) != comparison.PROTOCOL_SHA256
                or grant.index_sha256 != sha256(formal_session_scope_bytes(
                    draft, environment=environment, runtime_hashes=runtime_hashes,
                ))
                or grant.artifacts != ((reference["path"], reference["sha256"]),)):
            raise ClaimError("Session grant does not bind the exact initial formal index.")
        target = reader.root / "calibration"
        if target.resolve() != target:
            raise ClaimError("Calibration publication path redirects.")
        if "mapping_binding" in draft:
            if mapping_verifier is None:
                raise ClaimError("Independent supplemental mapping verification is unavailable.")
            approved = mapping_verifier(draft["mapping_binding"], calibration)
            if (not isinstance(approved, dict) or approved.get("execution_authorized") is not False
                    or any(approved.get(key) != digest for key, digest in draft["mapping_binding"].items())):
                raise ClaimError("Independent supplemental mapping does not match the session grant.")
        local_run = (environment or {}).get("service_settings", {}).get("acceptance_scope") == SINGLE_DEVELOPER_SCOPE
        if local_run and (runtime_hashes is None or "mapping_binding" not in draft):
            raise ClaimError("Local benchmark authorization must bind the protected runtime and mapping.")
        if not ledger.consume_formal_session(grant, exclude_formal_review=local_run):
            raise ClaimError("Session authorization is missing, expired, mismatched or replayed.")
        target.mkdir(exist_ok=True)
        publish(reader.root.joinpath(*reference["path"].split("/")), calibration.payload)
        self.reader = reader
        self._draft_bytes = json_bytes(draft)
        self.published_index = None
        self.mapping = approved if "mapping_binding" in draft else None

    def publish_index(self, events):
        if type(events) is not list:
            raise ClaimError("An ordered Authority event list is required.")
        draft = comparison._index_document(self._draft_bytes)
        index = comparison._index_document(json_bytes({**draft, "events": events}))
        session = comparison._Session(self.reader, index, "", None)
        session.schedule()
        path = self.reader.root / f"{index['session_id']}-index.json"
        payload = json_bytes(index)
        publish(path, payload)
        self.published_index = (path, payload)
        return path
