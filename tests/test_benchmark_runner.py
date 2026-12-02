import asyncio
import json
import os
import platform
import signal
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from benchmarks import run_intent_benchmark as runner
from benchmarks import score_intents as scorer
from shared import llm_client


@pytest.fixture
def output_dir(monkeypatch, tmp_path):
    path = tmp_path / "results"
    monkeypatch.setattr(runner, "RESULTS_DIR", path)
    monkeypatch.setattr(runner, "git_output", Mock(side_effect=["a" * 40, " M README.md"]))
    monkeypatch.setattr(runner, "ollama_version", Mock(return_value="0.40.19"))
    return path


def read_result(directory):
    (path,) = directory.glob("*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_approved_dataset_and_normalized_digest(tmp_path):
    cases, digest = runner.load_approved_dataset()
    assert len(cases) == 200
    assert digest == "f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75"
    copy = tmp_path / "dataset.json"
    text = runner.DATASET_PATH.read_text(encoding="utf-8")
    copy.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert runner.load_approved_dataset(copy) == (cases, digest)
    copy.write_text(text + "\n", encoding="utf-8")
    with pytest.raises(runner.DatasetValidationError, match="SHA-256"):
        runner.load_approved_dataset(copy)


def test_invalid_dataset(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(runner.DatasetValidationError, match="schema_version"):
        runner.load_approved_dataset(path)


def test_keyword_subset_schema_order_and_metadata(output_dir, monkeypatch):
    classify = AsyncMock()
    monkeypatch.setattr(runner, "classify_intent", classify)
    monkeypatch.setenv("LLM_TIMEOUT", "invalid")
    monkeypatch.setenv("PRIVATE_SETTING", "private-test-value")
    ticks = iter([10, 1_250_010] * 5)
    monkeypatch.setattr(runner, "perf_counter_ns", lambda: next(ticks))
    assert runner.main(["--mode", "keyword"]) == 0
    result = read_result(output_dir)
    expected_cases, digest = runner.load_approved_dataset()
    assert set(result) == {"schema_version", "run", "cases"}
    assert result["schema_version"] == 1
    run = result["run"]
    timestamp = datetime.fromisoformat(run.pop("started_at_utc"))
    assert timestamp.utcoffset().total_seconds() == 0
    assert run == {
        "dataset_version": 1, "dataset_sha256": digest, "git_commit": "a" * 40,
        "git_dirty": True, "python_version": platform.python_version(),
        "mode": "keyword", "model": None, "ollama_version": None, "llm_config": None,
        "classification_deadline_seconds": None, "dataset_case_count": 200,
        "selected_case_count": 5, "attempted_case_count": 5, "dataset_coverage": "subset",
        "status": "complete", "termination": None,
    }
    assert "private-test-value" not in json.dumps(result)
    assert result["cases"] == [
        {
            "case_id": case["id"], "expected_intent": case["expected_intent"],
            "predicted_intent": runner.detect_intent(case["message"]),
            "scenario": case["scenario"], "subtype": case.get("subtype"),
            "language": case["language"], "mode": "keyword", "model": None,
            "classification_latency_ms": 1.25, "status": "success", "error_category": None,
        }
        for case in expected_cases[:5]
    ]
    classify.assert_not_called()
    runner.ollama_version.assert_not_called()


def test_full_keyword_run(output_dir):
    assert runner.main(["--mode", "keyword", "--limit", "200"]) == 0
    result = read_result(output_dir)
    assert result["run"]["dataset_coverage"] == "full"
    assert result["run"]["status"] == "complete"
    assert result["run"]["attempted_case_count"] == len(result["cases"]) == 200


@pytest.fixture
def llm_transport(monkeypatch):
    handler = Mock()
    make_client = httpx.AsyncClient

    def client(**kwargs):
        return make_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(llm_client.httpx, "AsyncClient", client)
    monkeypatch.setattr(runner, "detect_intent", Mock(side_effect=AssertionError("keyword fallback")))
    monkeypatch.setenv("LLM_ENABLED", "false")
    monkeypatch.setenv("LLM_MODEL", "original:tag")
    monkeypatch.delenv("LLM_TIMEOUT", raising=False)
    return handler


def test_llm_uses_real_classifier_and_sends_only_message(output_dir, llm_transport):
    llm_transport.return_value = httpx.Response(
        200, json={"done": True, "done_reason": "stop", "message": {"content": '{"intent":"refund"}'}}
    )
    assert runner.main(["--mode", "llm", "--model", "chosen:tag", "--limit", "2"]) == 0
    result = read_result(output_dir)
    assert len(llm_transport.call_args_list) == 2
    cases, _ = runner.load_approved_dataset()
    for call, case in zip(llm_transport.call_args_list, cases[:2], strict=True):
        request = call.args[0]
        payload = json.loads(request.content)
        assert payload["model"] == "chosen:tag"
        assert payload["messages"][1:] == [{"role": "user", "content": case["message"]}]
        assert case["id"] not in request.content.decode()
        assert case["rationale"] not in request.content.decode()
        assert payload["messages"][0]["role"] == "system"
    assert all(case["predicted_intent"] == "refund" for case in result["cases"])
    assert result["run"]["classification_deadline_seconds"] == 15.0
    assert result["run"]["llm_config"]["timeout"] == 15.0
    assert result["run"]["ollama_version"] == "0.40.19"
    assert result["run"]["model"] == "chosen:tag"
    assert os.environ["LLM_ENABLED"] == "false"
    assert os.environ["LLM_MODEL"] == "original:tag"


@pytest.mark.parametrize(("failure", "category"), [
    (httpx.ConnectError, "llm_unavailable"),
    (httpx.ReadTimeout, "llm_timeout"),
    ("invalid json", "llm_response_error"),
    (503, "llm_http_error"),
])
def test_expected_llm_failures_continue_without_fallback(
    output_dir, llm_transport, failure, category
):
    def respond(request):
        if isinstance(failure, type):
            raise failure("test diagnostic", request=request)
        if isinstance(failure, int):
            return httpx.Response(failure)
        return httpx.Response(200, json={
            "done": True, "done_reason": "stop", "message": {"content": failure},
        })

    llm_transport.side_effect = respond
    assert runner.main(["--mode", "llm", "--limit", "2"]) == 0
    result = read_result(output_dir)
    assert result["run"]["status"] == "complete"
    assert llm_transport.call_count == 2
    for case in result["cases"]:
        assert case["status"] == "failure"
        assert case["predicted_intent"] is None
        assert case["error_category"] == category
    runner.detect_intent.assert_not_called()


@pytest.mark.parametrize("return_after_cancellation", [False, True])
def test_classification_deadline_rejects_missing_or_late_results(
    output_dir, monkeypatch, return_after_cancellation
):
    monkeypatch.setenv("LLM_TIMEOUT", "0.01")

    async def blocked(_message):
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            if return_after_cancellation:
                return "support"
            raise

    monkeypatch.setattr(runner, "classify_intent", blocked)
    assert runner.main(["--mode", "llm", "--limit", "1"]) == 0
    result = read_result(output_dir)
    assert result["run"]["classification_deadline_seconds"] == 0.01
    assert result["cases"][0]["error_category"] == "classification_deadline"
    assert result["cases"][0]["predicted_intent"] is None


@pytest.mark.parametrize("error", [RuntimeError("programming error"), TimeoutError("unrelated timeout")])
def test_unexpected_failure_is_partial_and_propagates(output_dir, monkeypatch, error):
    classifier = AsyncMock(side_effect=["order", error])
    monkeypatch.setattr(runner, "classify_intent", classifier)
    with pytest.raises(type(error), match=str(error)):
        runner.main(["--mode", "llm", "--limit", "3"])
    result = read_result(output_dir)
    assert result["run"]["status"] == "partial"
    assert result["run"]["termination"] == "unexpected_runner_error"
    assert result["run"]["selected_case_count"] == 3
    assert result["run"]["attempted_case_count"] == 2
    assert result["cases"][1]["error_category"] == "unexpected_runner_error"
    assert result["cases"][1]["predicted_intent"] is None
    assert classifier.await_count == 2


@pytest.mark.parametrize(("args", "expected"), [
    ([], "--mode"),
    (["--mode", "other"], "invalid choice"),
    (["--mode", "keyword", "--limit", "zero"], "invalid int"),
    (["--mode", "keyword", "--limit", "0"], "between 1 and 200"),
    (["--mode", "llm", "--limit", "200"], "between 1 and 199"),
    (["--mode", "llm", "--model", " "], "non-blank"),
    (["--mode", "keyword", "--model", "qwen3:4b"], "only valid in LLM mode"),
])
def test_cli_argument_errors(args, expected, capsys):
    with pytest.raises(SystemExit, match="2"):
        runner.main(args)
    assert expected in capsys.readouterr().err


def test_result_persistence_is_utf8_and_exclusive(tmp_path):
    path = tmp_path / "nested" / "result.json"
    result = {"text": "繁體中文"}
    runner.write_result(path, result)
    assert "繁體中文".encode("utf-8") in path.read_bytes()
    with pytest.raises(FileExistsError):
        runner.write_result(path, {"text": "replacement"})
    assert json.loads(path.read_text(encoding="utf-8")) == result


def test_unavailable_metadata_is_null(monkeypatch):
    monkeypatch.setattr(runner, "git_output", Mock(return_value=None))
    monkeypatch.setattr(runner, "ollama_version", Mock(return_value=None))
    config = runner.load_llm_config({"LLM_ENABLED": "true"})
    run = runner.new_result("llm", config, runner.APPROVED_SHA256, 1)["run"]
    assert run["git_commit"] is None
    assert run["git_dirty"] is None
    assert run["ollama_version"] is None


def test_dataset_uses_one_snapshot_even_if_source_changes():
    approved = runner.DATASET_PATH.read_bytes()
    path = Mock()
    path.read_bytes.side_effect = [approved, b"{}"]
    cases, digest = runner.load_approved_dataset(path)
    assert len(cases) == 200
    assert digest == runner.APPROVED_SHA256
    path.read_bytes.assert_called_once_with()
    path.read_text.assert_not_called()


def score_output(directory):
    (path,) = directory.glob("*.json")
    return scorer.score_result(path.read_bytes(), path.name, scorer.load_approved_cases())


def test_completed_keyword_result_passes_actual_scorer(output_dir):
    assert runner.main(["--mode", "keyword", "--limit", "200"]) == 0
    score = score_output(output_dir)
    assert score["evaluation_eligibility"]["status"] == "full_dataset_eligible"
    assert score["counts"]["failed"] == 0


def test_completed_llm_subset_passes_actual_scorer(output_dir, llm_transport):
    llm_transport.side_effect = [httpx.Response(
        200, json={"done": True, "done_reason": "stop", "message": {"content": '{"intent":"order"}'}}
    ), httpx.ReadTimeout("test timeout")]
    assert runner.main(["--mode", "llm", "--limit", "2"]) == 0
    score = score_output(output_dir)
    assert score["evaluation_eligibility"]["status"] == "diagnostic_only"
    assert score["counts"]["failed"] == 1
    assert read_result(output_dir)["cases"][-1]["error_category"] == "llm_timeout"


def test_interrupt_during_dataset_preparation_does_not_create_result(output_dir, monkeypatch):
    monkeypatch.setattr(runner, "load_approved_dataset", Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setenv("LLM_ENABLED", "false")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(KeyboardInterrupt):
        runner.main(["--mode", "llm", "--model", "temporary:tag"])
    assert not output_dir.exists()
    assert os.environ["LLM_ENABLED"] == "false"
    assert "LLM_MODEL" not in os.environ


def test_sigint_during_classification_persists_interruption(output_dir, monkeypatch):
    async def classify(_message):
        signal.raise_signal(signal.SIGINT)
        await asyncio.get_running_loop().create_future()

    monkeypatch.setattr(runner, "classify_intent", classify)
    monkeypatch.delenv("LLM_ENABLED", raising=False)
    with pytest.raises(KeyboardInterrupt):
        runner.main(["--mode", "llm", "--limit", "2"])
    result = read_result(output_dir)
    assert result["run"]["termination"] == "interrupted"
    assert result["run"]["attempted_case_count"] == 1
    assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"
    assert "LLM_ENABLED" not in os.environ


@pytest.mark.parametrize("stage", ["before_first", "between", "finalization", "restoration"])
def test_interruption_outside_classification_keeps_valid_prefix(output_dir, monkeypatch, stage):
    original_collect = runner.collect_cases
    original_restore = runner.restore_environment
    classifier = AsyncMock(return_value="order")
    monkeypatch.setattr(runner, "classify_intent", classifier)
    monkeypatch.delenv("LLM_ENABLED", raising=False)
    monkeypatch.setenv("LLM_MODEL", "original:tag")
    interruption = KeyboardInterrupt("test interruption")

    def collect(result, cases, classify):
        if stage == "before_first":
            raise interruption
        original_collect(result, cases[:1] if stage == "between" else cases, classify)
        if stage == "between":
            raise interruption

    class InterruptedRunner(asyncio.Runner):
        def __exit__(self, *exc_info):
            super().__exit__(*exc_info)
            raise interruption

    def restore(previous):
        original_restore(previous)
        raise interruption

    monkeypatch.setattr(runner, "collect_cases", collect)
    if stage == "finalization":
        monkeypatch.setattr(runner.asyncio, "Runner", InterruptedRunner)
    if stage == "restoration":
        monkeypatch.setattr(runner, "restore_environment", restore)
    with pytest.raises(KeyboardInterrupt) as caught:
        runner.main(["--mode", "llm", "--model", "temporary:tag", "--limit", "2"])
    assert caught.value is interruption
    expected = {"before_first": 0, "between": 1, "finalization": 2, "restoration": 2}[stage]
    run = read_result(output_dir)["run"]
    assert (run["status"], run["termination"], run["attempted_case_count"]) == ("partial", None, expected)
    assert classifier.await_count == expected
    assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"
    assert "LLM_ENABLED" not in os.environ
    assert os.environ["LLM_MODEL"] == "original:tag"


@pytest.mark.parametrize(("limit", "outcome"), [
    ("2", "propagate"), ("1", "return"), ("2", "raise"),
])
def test_external_task_cancellation_is_terminal(output_dir, monkeypatch, limit, outcome):
    monkeypatch.setenv("LLM_ENABLED", "false")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    calls = []

    async def classify(message):
        calls.append(message)
        entered = asyncio.Event()
        task = asyncio.current_task()

        async def cancel_in_flight():
            await entered.wait()
            task.cancel("external")

        canceller = asyncio.create_task(cancel_in_flight())
        try:
            entered.set()
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            if outcome == "return":
                return "order"
            if outcome == "raise":
                raise httpx.ReadTimeout("after cancellation")
            raise
        finally:
            await canceller

    monkeypatch.setattr(runner, "classify_intent", classify)
    with pytest.raises(asyncio.CancelledError):
        runner.main(["--mode", "llm", "--model", "temporary:tag", "--limit", limit])
    result = read_result(output_dir)
    run = result["run"]
    assert (run["status"], run["termination"], run["attempted_case_count"]) == ("partial", "interrupted", 1)
    assert result["cases"][0]["error_category"] == "interrupted"
    assert result["cases"][0]["predicted_intent"] is None
    assert len(calls) == 1
    assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"
    assert os.environ["LLM_ENABLED"] == "false"
    assert "LLM_MODEL" not in os.environ


def test_external_cancellation_takes_priority_when_deadline_also_expires(monkeypatch):
    async def scenario():
        deadline = asyncio.timeout(None)
        monkeypatch.setattr(runner.asyncio, "timeout", lambda _seconds: deadline)

        async def classify(_message):
            task = asyncio.current_task()
            loop = asyncio.get_running_loop()
            deadline.reschedule(loop.time())
            loop.call_soon(task.cancel, "external")
            try:
                await loop.create_future()
            except asyncio.CancelledError:
                return "order"

        monkeypatch.setattr(runner, "classify_intent", classify)
        with pytest.raises(asyncio.CancelledError):
            await runner.classify_with_deadline("message", 15)
        assert deadline.expired()

    asyncio.run(scenario())


def test_restoration_retries_interrupted_assignment_and_restores_other_key(monkeypatch):
    class InterruptedEnvironment(dict):
        def __setitem__(self, key, value):
            if key == "LLM_ENABLED" and self.pop("interrupt", False):
                raise KeyboardInterrupt
            super().__setitem__(key, value)

    environment = InterruptedEnvironment(LLM_ENABLED="true", LLM_MODEL="temporary", interrupt=True)
    monkeypatch.setattr(runner.os, "environ", environment)
    with pytest.raises(KeyboardInterrupt):
        runner.restore_environment({"LLM_ENABLED": "false", "LLM_MODEL": None})
    assert environment == {"LLM_ENABLED": "false"}


def test_full_selection_interrupted_on_last_case_is_diagnostic(output_dir, monkeypatch):
    classify = Mock(side_effect=["order"] * 199 + [KeyboardInterrupt()])
    monkeypatch.setattr(runner, "detect_intent", classify)
    with pytest.raises(KeyboardInterrupt):
        runner.main(["--mode", "keyword", "--limit", "200"])
    score = score_output(output_dir)
    assert score["counts"]["attempted"] == 200
    assert score["counts"]["failed"] == 1
    assert score["evaluation_eligibility"]["status"] == "diagnostic_only"


@pytest.mark.parametrize("stage", ["write", "close", "publish"])
def test_persistence_failure_cleans_temporary_file(tmp_path, monkeypatch, stage):
    create = runner.tempfile.NamedTemporaryFile
    failure = OSError(f"injected {stage} failure")

    def create_with_failure(**kwargs):
        output = create(**kwargs)
        if stage == "write":
            output.write = Mock(side_effect=failure)
        if stage == "close":
            close = output.close

            def fail_after_close():
                close()
                raise failure

            output.close = fail_after_close
        return output

    monkeypatch.setattr(runner.tempfile, "NamedTemporaryFile", create_with_failure)
    if stage == "publish":
        monkeypatch.setattr(runner.os, "rename" if os.name == "nt" else "link", Mock(side_effect=failure))
    with pytest.raises(OSError) as caught:
        runner.write_result(tmp_path / "result.json", {})
    assert caught.value is failure
    assert any(stage in note for note in failure.__notes__)
    assert list(tmp_path.iterdir()) == []


def test_cleanup_failure_reports_without_replacing_publication_failure(tmp_path, monkeypatch, capsys):
    publish_failure = OSError("publication failed")
    publish = "rename" if os.name == "nt" else "link"
    with monkeypatch.context() as patch:
        patch.setattr(runner.os, publish, Mock(side_effect=publish_failure))
        patch.setattr(runner.os, "unlink", Mock(side_effect=OSError("cleanup failed")))
        with pytest.raises(OSError) as caught:
            runner.write_result(tmp_path / "result.json", {})
    assert caught.value is publish_failure
    assert "cleanup failed" in capsys.readouterr().err
    assert not (tmp_path / "result.json").exists()
    (temporary,) = tmp_path.glob(".intent-*.tmp")
    temporary.unlink()


@pytest.mark.parametrize("failure", [RuntimeError("original error"), KeyboardInterrupt("original interrupt")])
def test_persistence_failure_does_not_replace_execution_failure(output_dir, monkeypatch, capsys, failure):
    monkeypatch.setattr(runner, "classify_intent", AsyncMock(side_effect=failure))
    monkeypatch.setattr(runner, "write_result", Mock(side_effect=OSError("persistence failure")))
    monkeypatch.delenv("LLM_ENABLED", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(type(failure)) as caught:
        runner.main(["--mode", "llm", "--model", "temporary:tag", "--limit", "1"])
    assert caught.value is failure
    assert "persistence failure" in capsys.readouterr().err
    assert "LLM_ENABLED" not in os.environ
    assert "LLM_MODEL" not in os.environ


@pytest.mark.parametrize("boundary", ["before_append", "after_append"])
@pytest.mark.parametrize("terminal", [False, True])
def test_interruption_at_final_case_append(output_dir, monkeypatch, capsys, boundary, terminal):
    original_result = runner.new_result
    interrupt = KeyboardInterrupt("case recording interrupted")
    original_error = RuntimeError("original classification failure")

    class InterruptedRows(list):
        injected = False

        def append(self, record):
            if len(self) != 1 or self.injected:
                super().append(record)
                return
            self.injected = True
            if boundary == "after_append":
                super().append(record)
            raise interrupt

    def new_result(*args):
        result = original_result(*args)
        result["cases"] = InterruptedRows()
        return result

    classify = Mock(side_effect=["order", original_error if terminal else "refund"])
    monkeypatch.setattr(runner, "new_result", new_result)
    monkeypatch.setattr(runner, "detect_intent", classify)
    expected_error = original_error if terminal else interrupt
    with pytest.raises(type(expected_error)) as caught:
        runner.main(["--mode", "keyword", "--limit", "2"])
    assert caught.value is expected_error
    if terminal:
        assert "case recording interrupted" in capsys.readouterr().err
    result = read_result(output_dir)
    run = result["run"]
    assert run["status"] == "partial"
    assert run["attempted_case_count"] == len(result["cases"]) == classify.call_count == 2
    assert [row["case_id"] for row in result["cases"]] == ["intent-001", "intent-002"]
    assert run["termination"] == ("unexpected_runner_error" if terminal else None)
    last_row = result["cases"][-1]
    assert last_row["error_category"] == run["termination"]
    assert last_row["predicted_intent"] == (None if terminal else "refund")
    assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"


def test_unrecoverable_terminal_append_keeps_scorable_prefix(output_dir, monkeypatch, capsys):
    original_result = runner.new_result
    original_error = RuntimeError("original classification failure")

    class InterruptedRows(list):
        def append(self, record):
            if self:
                raise KeyboardInterrupt("terminal row could not be appended")
            super().append(record)

    def new_result(*args):
        result = original_result(*args)
        result["cases"] = InterruptedRows()
        return result

    classify = Mock(side_effect=["order", original_error])
    monkeypatch.setattr(runner, "new_result", new_result)
    monkeypatch.setattr(runner, "detect_intent", classify)
    with pytest.raises(RuntimeError) as caught:
        runner.main(["--mode", "keyword", "--limit", "3"])
    assert caught.value is original_error
    assert classify.call_count == 2
    assert "Could not recover benchmark case record" in capsys.readouterr().err
    result = read_result(output_dir)
    assert result["run"]["status"] == "partial"
    assert result["run"]["termination"] is None
    assert result["run"]["attempted_case_count"] == 1
    assert [row["case_id"] for row in result["cases"]] == ["intent-001"]
    assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"


@pytest.mark.parametrize(("execution_error", "persistence_fails"), [
    (RuntimeError("original classification failure"), False),
    (KeyboardInterrupt("original interruption"), False),
    (asyncio.CancelledError("original cancellation"), False),
    (None, False),
    (RuntimeError("original classification failure"), True),
])
def test_runner_finalization_preserves_primary_failure(
    output_dir, monkeypatch, capsys, execution_error, persistence_fails
):
    finalization_error = OSError("runner finalization failure")
    finalization = Mock(side_effect=finalization_error)

    class ControlledRunner:
        def __enter__(self):
            return self

        def run(self, coro):
            coro.close()
            if execution_error is not None:
                raise execution_error
            return "order"

        def __exit__(self, *exc_info):
            finalization(*exc_info)

    monkeypatch.setattr(runner.asyncio, "Runner", ControlledRunner)
    monkeypatch.delenv("LLM_ENABLED", raising=False)
    monkeypatch.setenv("LLM_MODEL", "original:tag")
    if persistence_fails:
        monkeypatch.setattr(runner, "write_result", Mock(side_effect=OSError("persistence failure")))
    expected_error = finalization_error if execution_error is None else execution_error
    with pytest.raises(type(expected_error)) as caught:
        runner.main(["--mode", "llm", "--model", "temporary:tag", "--limit", "1"])
    assert caught.value is expected_error
    finalization.assert_called_once()
    assert finalization.call_args.args[1] is execution_error
    assert "LLM_ENABLED" not in os.environ
    assert os.environ["LLM_MODEL"] == "original:tag"
    diagnostics = capsys.readouterr().err
    if execution_error is not None:
        assert "runner finalization failure" in diagnostics
    if persistence_fails:
        assert "persistence failure" in diagnostics
        assert not output_dir.exists()
    else:
        result = read_result(output_dir)
        assert result["run"]["status"] == "partial"
        assert result["run"]["attempted_case_count"] == 1
        assert score_output(output_dir)["evaluation_eligibility"]["status"] == "diagnostic_only"
