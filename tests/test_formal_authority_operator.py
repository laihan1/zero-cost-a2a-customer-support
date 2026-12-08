from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import shutil

import httpx
import pytest

from benchmarks import formal_authority_operator as native
from benchmarks import formal_completion_observation as observation
from benchmarks import formal_independent_monitoring as monitoring
from benchmarks import formal_sampler_admission as admission
from benchmarks import formal_execution as execution
from benchmarks.compare_intent_runs import TrustRequest
from benchmarks.formal_attempt_store import AttemptStore, ClaimError, json_bytes, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_intent_run import MODELS
from benchmarks.formal_monitor import GIB
from test_formal_attempt_store import context_for, grant_for
from test_formal_session import calibrated
from types import SimpleNamespace
from shared import llm_client
from test_formal_independent_monitoring import send


@pytest.fixture
def model_store(tmp_path, monkeypatch):
    root = tmp_path / "protected Ollama models"
    (root / "blobs").mkdir(parents=True)
    paths = {}
    for model in MODELS:
        name, tag = model.split(":")
        payload = b"GGUF" + model.encode()
        blob = root / "blobs" / f"sha256-{sha256(payload)}"
        blob.write_bytes(payload)
        layer = {"mediaType": "application/vnd.ollama.image.model",
                 "digest": f"sha256:{sha256(payload)}", "size": len(payload)}
        data = json_bytes({"schemaVersion": 2, "layers": [layer]})
        manifest = root / "manifests/registry.ollama.ai/library" / name / tag
        manifest.parent.mkdir(parents=True, exist_ok=True)
        digest = sha256(data)
        selected = root / "blobs" / f"sha256-{digest}"
        if tag == "4b":
            selected.write_bytes(data)
            reference = {"mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                         "digest": f"sha256:{digest}", "size": len(data)}
            manifest.write_bytes(json_bytes({"schemaVersion": 2, "layers": [layer, reference]}))
        else:
            manifest.write_bytes(data)
        monkeypatch.setitem(MODELS, model, (len(payload), digest))
        paths[model] = (manifest, selected, blob)
    info = root.stat()
    return root, {"device": info.st_dev, "inode": info.st_ino}, paths


@pytest.fixture
def native_slot(tmp_path, monkeypatch, calibrated, model_store):
    model_root, model_identity, model_paths = model_store
    protected = tmp_path / "authority"
    protected.mkdir()
    ledger = AuthorityLedger(protected)
    results = tmp_path / "raw"
    ctx, _ = context_for()
    ctx["calibration_sha256"] = calibrated.sha256
    model = ctx["candidate"]["tag"]
    grant = grant_for(ctx)
    root = tmp_path / "Ollama"
    root.mkdir()
    paths = {key: root / name for key, name in (
        ("ollama_executable", "ollama.exe"), ("inference_executable", "llama-server.exe"),
        ("ollama_log", "server.log"),
    )}
    paths["sampler_path"] = protected / "sampler.ps1"
    for path in paths.values():
        path.touch()
    sampler_hash = admission.sha256(b"")
    gpu = {"current_luid": "current", "paths": {}, "expires_at_utc": ctx["expires_at_utc"],
           "supplement_sha256": "d"*64, "proposal_sha256": "e"*64}
    expires = datetime.fromisoformat(ctx["expires_at_utc"])
    binding = {key: gpu[key] for key in ("supplement_sha256", "proposal_sha256")}
    calibration_ref = (("calibration/v1.json", ctx["calibration_sha256"]),)
    session_request = TrustRequest(
        "execution_authorization", ctx["session_id"], ctx["execution_commit"],
        "session-grant", ctx["session_id"], "a"*64, calibration_ref,
        mapping_supplement_sha256=binding["supplement_sha256"], mapping_proposal_sha256=binding["proposal_sha256"],
    )
    ledger.issue(session_request, expires)
    assert ledger.consume_formal_session(session_request)
    state = {"mono": 0.0, "slot": -1, "resident": False, "sampler": None, "health": None}
    wall = datetime.now(UTC) - timedelta(seconds=100)

    class Clock:
        @classmethod
        def now(cls, tz):
            return (wall + timedelta(seconds=state["mono"])).astimezone(tz)

        fromisoformat = datetime.fromisoformat

    from benchmarks.formal_monitor import ProcessIdentity
    from benchmarks.formal_completion_observation import ObservedProcess

    def observed(pid, seconds, parent, path):
        when = wall + timedelta(seconds=seconds)
        delta = when - datetime(1601, 1, 1, tzinfo=UTC)
        ticks = (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10
        return ObservedProcess(ProcessIdentity(pid, when.isoformat(), parent), str(path), ticks)

    server = observed(101, -10, 1, paths["ollama_executable"])
    child = observed(202, 66, 101, paths["inference_executable"])
    initial_log = (f'time={server.identity.started_utc} msg="server config" env='
                   + json.dumps(f"map[OLLAMA_MODELS:{model_root} OLLAMA_NOPRUNE:true]") + "\n")
    paths["ollama_log"].write_text(initial_log, encoding="utf-8")

    class Sampler:
        returncode = None
        cleanup = None
        pid = 555
        identity = {"pid": 555}

        def __init__(self, argv, monitor, **options):
            self.monitor = monitor
            self.config = json.loads(Path(argv[-1]).read_bytes())
            state["sampler"] = self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.returncode = 0

        def close_owned(self, owner, snapshot, digest):
            assert admission.sha256(snapshot.read_bytes()) == digest
            self.returncode = 0
            self.cleanup = {"exit_code": 0}

    def advance(seconds):
        target = state["mono"] + seconds
        sampler = state["sampler"]
        if sampler is not None:
            monitor = sampler.monitor
            while monitor.anchor + state["slot"] + 1.1 <= target:
                slot = state["slot"] + 1
                instant = monitor.anchor + slot + .1
                state.update(mono=instant, slot=slot)
                resident = state["resident"]
                values = {"cpu_percent": 10, "available_ram": 12*GIB, "dedicated_vram": GIB}
                if resident:
                    values.update(working_set=GIB, private_bytes=GIB)
                assert monitor.ingest({
                    "monitoring_id": monitor.monitoring_id, "slot": slot, "monotonic": instant,
                    "utc": Clock.now(UTC).isoformat(), "adapter_id": monitor.adapter_id,
                    "server": asdict(server.identity), "server_status": "ok",
                    "child": asdict(child.identity) if resident else None,
                    "child_status": "ok" if resident else "absent", "values": values,
                })
        state["mono"] = target

    def metadata(_handle, _listener, resource, *, field):
        candidate = {"name": model, "digest": MODELS[model][1], "size": MODELS[model][0],
                     "details": {"format": "gguf", "quantization_level": "Q4_K_M"},
                     "context_length": 2048, "size_vram": GIB}
        if resource == "/api/version":
            return calibrated_data["ollama_version"]["version"]
        return [candidate] if resource == "/api/tags" or state["resident"] else []

    calibrated_data = json.loads(calibrated.payload)["hardware_environment"]
    for module in (native, execution):
        monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(module, "monotonic", lambda: state["mono"])
    monkeypatch.setattr(native, "sleep", advance)
    original_init = monitoring.AuthorityMonitoring.__init__

    def timed_init(self, **options):
        original_init(self, **options, clock=lambda: state["mono"])
    monkeypatch.setattr(monitoring.AuthorityMonitoring, "__init__", timed_init)
    monkeypatch.setattr(native, "loopback_listener_pid", lambda port: 101 if port == 11434 else 202)
    monkeypatch.setattr(native.WindowsRunner, "existing", lambda pid: __import__("contextlib").nullcontext(pid))
    monkeypatch.setattr(native, "_native_observation", lambda pid: server if pid == 101 else state.get("child", child))
    monkeypatch.setattr(native, "_ollama_model_metadata", metadata)
    monkeypatch.setattr(admission, "SamplerProcess", Sampler)
    # External mapping observations are supplied here; admission and collection remain real.
    monkeypatch.setattr(monitoring, "review_supplement", lambda *args, **kwargs: gpu)
    monkeypatch.setattr(admission, "review_supplement", lambda *args, **kwargs: gpu)
    session = object.__new__(execution.ProtectedSession)
    session.ledger = ledger
    session.store = AttemptStore(results, protected_state=protected)
    session.grant = session_request
    session.calibration = calibrated
    session.environment = {"host": calibrated.host, "service_settings": {
        **{key: str(path) for key, path in paths.items()}, "sampler_sha256": sampler_hash,
        "ollama_executable_sha256": sampler_hash, "inference_executable_sha256": sampler_hash,
        "ollama_cli": calibrated_data["ollama_cli"], "adapter_luid": "current",
        "ollama_model_store": str(model_root), "ollama_model_store_identity": model_identity,
    }}
    session.index = {**{key: ctx[key] for key in ("execution_commit", "session_id", "dataset_sha256", "protocol_sha256")},
                     "events": [{"slot_id": slot} for slot in execution.comparison.SCHEDULE[:7]],
                     "mapping_binding": binding, "authorization_id": "session-grant", "origin": "formal_execution"}
    session.producer = SimpleNamespace(mapping=gpu)
    session.mapping_verifier = lambda binding, cal: gpu
    session.calibration_path = "calibration/v1.json"
    session.last_end = wall - timedelta(seconds=1)
    session.active = None
    session.blocked = False
    # These external boundaries were verified separately by the protected launcher tests.
    monkeypatch.setattr(session, "_check_checkout", lambda _: None)

    def grant_fixture(slot, before):
        scope = {"context": ctx, "grant": asdict(grant), "before": before}
        request = TrustRequest(
            "attempt_execution_authorization", ctx["session_id"], ctx["execution_commit"],
            grant.authorization_id, ctx["attempt_id"], sha256(json_bytes({**session.index, "scope": scope})),
            calibration_ref, slot, session_request.mapping_supplement_sha256, session_request.mapping_proposal_sha256,
        )
        ledger.issue(request, expires)
        return ctx, grant

    operator = native.AuthorityOperator(
        session, attempt_grant=grant_fixture, prepare=lambda *_: True,
        observe_current=lambda: {"luid": "current"}, sampler_path=paths["sampler_path"],
        sampler_sha256=sampler_hash, approval_root=protected, proposal_root=protected, approval_sha256="a"*64,
    )

    async def mock_chat(request):
        assert request.url.path == "/api/chat"
        assert json.loads(request.content)["model"] == model
        if not state["resident"]:
            advance(max(0, 66 - state["mono"]))
            start = Clock.now(UTC).isoformat()
            blob = state.get("startup_blob", model_paths[model][2])
            command = f'{paths["inference_executable"]} --model {blob} --port 12000'
            with paths["ollama_log"].open("a", encoding="utf-8") as log:
                log.write(f'time={start} msg="starting llama-server" cmd={json.dumps(command)}\n'
                          "loaded ROCm backend ggml-hip.dll\noffloaded 37/37 layers to GPU\n")
            state["resident"] = True
        advance(.15)
        return httpx.Response(200, json={
            "message": {"content": '{"intent":"order"}'}, "done": True, "done_reason": "stop",
        })

    monkeypatch.setattr(llm_client, "httpx", SimpleNamespace(
        AsyncClient=lambda **options: httpx.AsyncClient(transport=httpx.MockTransport(mock_chat), **options),
        TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError,
        HTTPStatusError=httpx.HTTPStatusError,
    ))
    return session, operator, state, child, advance


def test_bound_store_and_diagnostic_default_are_independent(model_store, tmp_path, monkeypatch):
    root, identity, paths = model_store
    default = tmp_path / "profile/.ollama/models"
    shutil.copytree(root, default)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "profile")
    tag, _, blob = paths["qwen3:4b"]
    (default / tag.relative_to(root)).write_bytes(json_bytes(
        {"layers": [{"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:" + "f" * 64}]},
    ))
    assert observation._model_blob_digest("qwen3:4b") == "sha256:" + "f" * 64
    store = observation._FormalModelStore(str(root), identity)
    assert store.blob("qwen3:4b") == blob
    assert store.blob("qwen3:8b-q4_K_M") == paths["qwen3:8b-q4_K_M"][2]


@pytest.mark.parametrize("fault", ["manifest", "selected", "blob", "ambiguous", "traversal"])
def test_bound_store_rejects_invalid_model_evidence(model_store, fault):
    root, identity, paths = model_store
    tag, selected, blob = paths["qwen3:4b"]
    if fault in ("manifest", "ambiguous", "traversal"):
        document = json.loads(tag.read_bytes())
        if fault == "manifest":
            document["layers"][-1]["digest"] = "sha256:" + "f" * 64
        elif fault == "ambiguous":
            document["layers"].append(document["layers"][-1])
        else:
            document["layers"][-1]["digest"] = "../selected"
        tag.write_bytes(json_bytes(document))
    elif fault == "selected":
        selected.write_bytes(selected.read_bytes() + b" ")
    else:
        blob.write_bytes(b"GGUF" + b"x" * (blob.stat().st_size - 4))
    with pytest.raises(ClaimError):
        observation._FormalModelStore(str(root), identity)


def test_bound_store_rejects_wrong_identity_and_store_substitution(model_store, tmp_path):
    root, identity, _ = model_store
    alternate = tmp_path / "substitute"
    shutil.copytree(root, alternate)
    with pytest.raises(ClaimError, match="identity"):
        observation._FormalModelStore(str(alternate), identity)
    with pytest.raises(ClaimError, match="canonical"):
        observation._FormalModelStore(str(root / ".." / root.name), identity)
    store = observation._FormalModelStore(str(root), identity)
    root.rename(tmp_path / "original")
    alternate.rename(root)
    with pytest.raises(ClaimError, match="identity"):
        store.blob("qwen3:4b")


def test_bound_store_rejects_reparse_point(model_store, monkeypatch):
    root, identity, paths = model_store
    blob = paths["qwen3:4b"][2]
    original_lstat = Path.lstat

    def reparse(path):
        if path == blob:
            return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", reparse)
    with pytest.raises(ClaimError, match="reparse"):
        observation._FormalModelStore(str(root), identity)


@pytest.mark.parametrize("key", ["ollama_model_store", "ollama_model_store_identity"])
def test_formal_operator_requires_model_store_binding(native_slot, key):
    session, operator, _, _, _ = native_slot
    session.environment["service_settings"].pop(key)
    with pytest.raises(ClaimError, match="binding"):
        native.AuthorityOperator(
            session, attempt_grant=operator.attempt_grant, prepare=operator.prepare,
            observe_current=operator.observe_current,
            **{k: v for k, v in operator.sampler.items() if k != "sampler_path"},
            sampler_path=operator.sampler["sampler_path"],
        )


@pytest.mark.parametrize("fault", ["wrong", "missing", "duplicate"])
def test_formal_operator_rejects_listener_store_before_preparation(native_slot, tmp_path, monkeypatch, fault):
    _, operator, _, _, _ = native_slot
    log = operator.log_path.read_text(encoding="utf-8")
    if fault == "wrong":
        wrong = str(tmp_path / "other models")
        log = log.replace(json.dumps(str(operator.model_store.root))[1:-1], json.dumps(wrong)[1:-1])
    elif fault == "missing":
        log = ""
    else:
        log += log
    operator.log_path.write_text(log, encoding="utf-8")
    monkeypatch.setattr(operator, "prepare", lambda *_: pytest.fail("Model preparation was called"))
    with pytest.raises(ClaimError, match="listener model store differs"):
        operator.attempt("round-1-4b")


def test_formal_probe_rejects_same_blob_from_other_store(native_slot, tmp_path):
    session, operator, state, _, _ = native_slot
    source = operator.model_store.blob("qwen3:4b")
    other = tmp_path / "other models" / source.name
    other.parent.mkdir()
    shutil.copyfile(source, other)
    state["startup_blob"] = other
    session.index["events"] = [{"slot_id": "keyword"}]
    with operator.cold_observation("cold-1", "qwen3:4b"), pytest.raises(ClaimError, match="blob path"):
        session._observe_probe(operator, "qwen3:4b", "fixture")


def test_cold_probe_collects_native_baseline_and_retains_sampler_evidence(native_slot):
    session, operator, state, child, _ = native_slot
    session.index["events"] = [{"slot_id": "keyword"}]
    slot = "cold-1"
    assert session.ledger.admit_cold_probe(session.grant, slot)
    with operator.cold_observation(slot, "qwen3:4b"):
        session.cold(slot, lambda model, message: session._observe_probe(operator, model, message))
    event = session.index["events"][-1]
    outcome = json.loads((session.store.results / event["evidence"]["path"]).read_bytes())
    assert outcome["resident_before"] == []
    assert outcome["child"] == asdict(child.identity)
    assert outcome["stabilization"]["wait_seconds"] == 60
    evidence = next(session.ledger.path.parent.glob("formal-cold-*.evidence.json"))
    saved = json.loads(evidence.read_bytes())
    assert saved["slot_id"] == slot
    assert any(row["phase"]["residency"] == "resident" for row in saved["samples"])
    assert state["sampler"].returncode == 0


@pytest.mark.parametrize("stale_at_dispatch", [False, True])
def test_formal_slot_uses_native_observation_and_real_collection(native_slot, monkeypatch, stale_at_dispatch):
    session, operator, state, child, advance = native_slot
    ctx, grant, before = operator.attempt("round-1-4b")

    def runner_boundary(password):
        sample = session.active["monitor"]
        peer = session.coordinator()
        assert peer.monitor is sample
        assert sample.state().permits_allowed
        assert state["sampler"].config["formal_child_executable"] == child.executable
        assert state["sampler"].config["child_names"] == ["llama-server.exe"]
        assert session.active["binding"]["child"] == asdict(child.identity)
        assert send(peer, "hello", context=ctx)["status"] == "ready"
        target = {"sequence": 1, "case_id": "intent-001"}
        permit = send(peer, "permit", **target)
        assert permit["status"] == "permit"
        if stale_at_dispatch:
            monkeypatch.setattr(monitoring, "monotonic", lambda: sample._last_mapping_review + 4)
        dispatch = send(peer, "dispatch", **target, permit_id=permit["permit_id"])
        assert dispatch["status"] == ("stop" if stale_at_dispatch else "ready")
        assert peer.in_flight is not stale_at_dispatch
        if not stale_at_dispatch:
            send(peer, "outcome", **target, permit_id=permit["permit_id"], boundary_stop=None,
                 outcome={"status": "success", "error_category": None,
                          "classification_latency_ms": 1, "predicted_intent": "order"})
        advance(.3)
        return 1  # No Runner was spawned by the test.

    monkeypatch.setattr(session, "_run_worker", runner_boundary)
    final = session._run_llm_slot(operator, ctx, grant, before, "fixture")
    assert final["runner_exit_status"] == 1
    assert final["status"] == "failed"
    assert final["dispatch_count"] == (0 if stale_at_dispatch else 1)
    assert len(session.index["events"][-1]["warmups"]) == 3
    sealed = list(session.ledger.path.parent.glob("formal-monitor-*.json"))
    assert any(json.loads(path.read_bytes()).get("origin") == "authority_formal_monitoring" for path in sealed)


@pytest.mark.parametrize("fault", ["wrong_image", "unavailable", "stale"])
def test_formal_slot_fails_before_runner_on_native_fault(native_slot, monkeypatch, fault):
    session, operator, state, child, advance = native_slot
    ctx, grant, before = operator.attempt("round-1-4b")
    if fault == "wrong_image":
        from dataclasses import replace
        state["child"] = replace(child, executable=str(Path(child.executable).with_name("untrusted.exe")))
    elif fault == "unavailable":
        original = native._native_observation

        def observe(pid):
            if pid == 202:
                raise ClaimError("native query unavailable")
            return original(pid)
        monkeypatch.setattr(native, "_native_observation", observe)
    else:
        start = operator._observe_current

        def stale():
            answer = start()
            state["mono"] += 4
            return answer
        monkeypatch.setattr(operator, "_observe_current", stale)
        monkeypatch.setattr(monitoring, "monotonic", lambda: state["mono"])
    monkeypatch.setattr(session, "_run_worker", lambda **_: pytest.fail("Worker admission after failed monitoring"))
    with pytest.raises(ClaimError):
        session._run_llm_slot(operator, ctx, grant, before, "fixture")
    assert session.blocked or not session.active["monitor"].state().permits_allowed
