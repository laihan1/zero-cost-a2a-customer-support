import asyncio
import json
import os
import platform
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from benchmarks import run_intent_benchmark as runner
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
