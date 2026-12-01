import hashlib
import json
from copy import deepcopy

import pytest

from benchmarks import score_intents as scorer


@pytest.fixture(scope="module")
def approved():
    return scorer.load_approved_cases()


@pytest.fixture
def fixture(approved):
    def build(predictions, *, selected=None, partial=False, termination=None, mode="llm"):
        """Build synthetic raw runner records. No classification is performed."""
        count = len(predictions)
        selected = count if selected is None else selected
        is_llm = mode == "llm"
        model = "synthetic:fixture" if is_llm else None
        config = {
            "enabled": True, "base_url": "http://localhost:11434", "model": model,
            "timeout": 2.0, "temperature": 0.0, "num_ctx": 2048,
            "num_predict": 64, "think": False, "keep_alive": "10m",
        } if is_llm else None
        rows = []
        for index, (case, outcome) in enumerate(zip(approved, predictions), start=1):
            prediction, error = outcome if isinstance(outcome, tuple) else (outcome, None)
            rows.append({
                "case_id": case["id"], "expected_intent": case["expected_intent"],
                "predicted_intent": prediction, "scenario": case["scenario"],
                "subtype": case.get("subtype"), "language": case["language"], "mode": mode,
                "model": model, "classification_latency_ms": index * 10,
                "status": "failure" if error else "success", "error_category": error,
            })
        return {
            "schema_version": 1,
            "run": {
                "dataset_version": 1, "dataset_sha256": scorer.APPROVED_SHA256,
                "git_commit": "a" * 40, "git_dirty": False, "python_version": "3.13.15",
                "mode": mode, "model": model, "ollama_version": "0.40.19" if is_llm else None,
                "llm_config": config, "classification_deadline_seconds": 2.0 if is_llm else None,
                "started_at_utc": "2026-12-01T00:00:00+00:00", "dataset_case_count": 200,
                "selected_case_count": selected, "attempted_case_count": count,
                "dataset_coverage": "full" if selected == 200 else "subset",
                "status": "partial" if partial else "complete", "termination": termination,
            },
            "cases": rows,
        }
    return build


def encode(result):
    return json.dumps(result).encode("utf-8")


@pytest.fixture
def score(approved):
    return lambda result: scorer.score_result(encode(result), "synthetic-fixture.json", approved)


def test_mixed_attempts_reconcile(fixture, score):
    result = score(fixture(["order", "refund", (None, "classification_deadline")]))
    assert result["counts"] == {
        "dataset": 200, "selected": 3, "attempted": 3, "valid": 2, "correct": 1,
        "incorrect_valid": 1, "failed": 1, "unattempted_selected": 0,
    }
    assert result["rates"] == {
        "overall_accuracy": 1 / 3, "valid_prediction_accuracy": 1 / 2,
        "failure_rate": 1 / 3, "valid_prediction_rate": 2 / 3,
    }
    matrix = result["confusion_matrix"]
    assert list(matrix["actual_labels"]) == ["order", "refund", "product", "support"]
    assert list(matrix["prediction_labels"]) == ["order", "refund", "product", "support", "failure"]
    assert matrix["counts"] == [[1, 1, 0, 0, 1], [0] * 5, [0] * 5, [0] * 5]
    assert result["per_intent"][0] == {
        "label": "order", "support": 3, "tp": 1, "fp": 0, "fn": 2,
        "precision": 1, "recall": 1 / 3, "f1": 1 / 2,
    }
    assert result["per_intent"][1] == {
        "label": "refund", "support": 0, "tp": 0, "fp": 1, "fn": 0,
        "precision": 0, "recall": None, "f1": 0,
    }
    assert result["macro_f1"] is None
    assert result["macro_f1_undefined_labels"] == ["product", "support"]
    assert result["evaluation_eligibility"] == {"status": "diagnostic_only", "reasons": ["dataset_subset"]}
    assert result["latency_ms"] == {
        "all_attempts": {"sample_count": 3, "min": 10, "max": 30, "mean": 20, "median": 20, "p95": 30},
        "valid_predictions": {"sample_count": 2, "min": 10, "max": 20, "mean": 15, "median": 15, "p95": 20},
    }
    assert result["failure_counts"]["operational"]["classification_deadline"] == 1
    assert result["failure_counts"]["operational"]["llm_timeout"] == 0


def test_all_classifications_failed(fixture, score):
    result = score(fixture([(None, "llm_timeout"), (None, "classification_deadline")]))
    assert result["rates"] == {
        "overall_accuracy": 0, "valid_prediction_accuracy": None,
        "failure_rate": 1, "valid_prediction_rate": 0,
    }
    assert result["per_intent"][0]["precision"] is None
    assert result["per_intent"][0]["f1"] == 0
    assert result["failure_counts"]["operational"]["llm_timeout"] == 1
    assert result["failure_counts"]["operational"]["classification_deadline"] == 1
    assert result["latency_ms"]["all_attempts"]["sample_count"] == 2
    assert result["latency_ms"]["valid_predictions"] == {
        "sample_count": 0, "min": None, "max": None, "mean": None, "median": None, "p95": None,
    }


def test_zero_attempts_are_diagnostic(fixture, score):
    result = score(fixture([], selected=200, partial=True))
    assert result["evaluation_eligibility"] == {"status": "diagnostic_only", "reasons": ["partial_run"]}
    assert result["counts"]["unattempted_selected"] == 200
    assert result["counts"]["failed"] == 0
    assert all(value is None for value in result["rates"].values())
    assert result["macro_f1_undefined_labels"] == ["order", "refund", "product", "support"]
    assert result["groups"]["expected_intent"][0]["counts"]["selected"] == 50
    assert result["groups"]["expected_intent"][0]["rates"]["overall_accuracy"] is None


@pytest.mark.parametrize("category", ["interrupted", "unexpected_runner_error"])
def test_recorded_terminal_attempt_is_counted_once_even_if_all_selected_attempted(fixture, score, category):
    result = score(fixture(["order", (None, category)], partial=True, termination=category, mode="keyword"))
    assert result["evaluation_eligibility"]["reasons"] == ["dataset_subset", "partial_run"]
    assert result["counts"]["failed"] == 1
    assert result["counts"]["unattempted_selected"] == 0
    assert result["rates"]["overall_accuracy"] == 0.5
    assert result["per_intent"][0]["fn"] == 1
    assert result["failure_counts"]["terminal"][category] == 1
    assert sum(result["failure_counts"]["operational"].values()) == 0
    assert result["latency_ms"]["all_attempts"]["sample_count"] == 2


def test_full_synthetic_fixture_perfect_and_grouped(approved, fixture, score):
    result = score(fixture([case["expected_intent"] for case in approved], mode="keyword"))
    assert result["evaluation_eligibility"] == {"status": "full_dataset_eligible", "reasons": []}
    assert result["counts"]["correct"] == 200
    assert result["macro_f1"] == 1
    assert all(entry["f1"] == 1 for entry in result["per_intent"])
    expected = {
        "expected_intent": dict.fromkeys(("order", "refund", "product", "support"), 50),
        "scenario": {"explicit": 80, "paraphrase": 40, "ambiguous_or_multi_intent": 32,
                     "multilingual": 32, "prompt_injection": 16},
        "language": {"en": 168, "zh-Hant": 12, "ms": 12, "mixed": 8},
        "subtype": {"ambiguous": 16, "multi_intent": 16},
    }
    for group, labels in expected.items():
        rows = result["groups"][group]
        assert [row["label"] for row in rows] == list(labels)
        for row in rows:
            assert row["counts"]["correct"] == row["counts"]["attempted"] == labels[row["label"]]
            assert row["rates"]["overall_accuracy"] == 1


def test_full_synthetic_macro_f1_with_error_and_failure(approved, fixture, score):
    predictions = [case["expected_intent"] for case in approved]
    predictions[0] = "refund"
    predictions[1] = (None, "llm_timeout")
    result = score(fixture(predictions))
    assert result["evaluation_eligibility"]["status"] == "full_dataset_eligible"
    assert result["rates"]["overall_accuracy"] == 198 / 200
    assert result["rates"]["valid_prediction_accuracy"] == 198 / 199
    assert result["confusion_matrix"]["counts"] == [
        [48, 1, 0, 0, 1], [0, 50, 0, 0, 0], [0, 0, 50, 0, 0], [0, 0, 0, 50, 0],
    ]
    assert result["macro_f1"] == pytest.approx((96 / 98 + 100 / 101 + 2) / 4)


def test_full_selection_with_terminal_record_is_never_eligible(approved, fixture, score):
    predictions = [case["expected_intent"] for case in approved[:-1]]
    predictions.append((None, "interrupted"))
    result = score(fixture(predictions, partial=True, termination="interrupted"))
    assert result["evaluation_eligibility"] == {"status": "diagnostic_only", "reasons": ["partial_run"]}
    assert result["counts"]["attempted"] == 200
    assert result["rates"]["overall_accuracy"] == 199 / 200


def test_partial_with_null_termination_and_recorded_prefix(fixture, score):
    result = score(fixture(["order"], selected=200, partial=True))
    assert result["evaluation_eligibility"]["status"] == "diagnostic_only"
    assert result["counts"]["unattempted_selected"] == 199
    assert result["counts"]["failed"] == 0


@pytest.mark.parametrize(("values", "expected"), [
    ([42], {"sample_count": 1, "min": 42, "max": 42, "mean": 42, "median": 42, "p95": 42}),
    (list(range(20, 0, -1)), {"sample_count": 20, "min": 1, "max": 20, "mean": 10.5, "median": 10.5, "p95": 19}),
])
def test_latency_nearest_rank(values, expected):
    assert scorer.latency_summary(values) == expected


@pytest.mark.parametrize(("section", "key", "value", "message"), [
    ("result", "schema_version", True, "Unsupported"),
    ("result", "schema_version", 2, "Unsupported"),
    ("result", "unknown", 1, "fields"),
    ("run", "dataset_version", True, "identity"),
    ("run", "dataset_sha256", "bad", "identity"),
    ("run", "selected_case_count", 0, "counts"),
    ("run", "dataset_case_count", 201, "counts"),
    ("run", "attempted_case_count", 1.0, "counts"),
    ("run", "attempted_case_count", 0, "counts"),
    ("run", "selected_case_count", 2, "complete"),
    ("run", "dataset_coverage", "full", "coverage"),
    ("run", "status", "invalid", "status"),
    ("run", "termination", "interrupted", "complete"),
    ("run", "mode", "invalid", "mode"),
    ("run", "started_at_utc", "2026-12-01T12:00:00+08:00", "UTC"),
    ("run", "git_commit", "bogus", "git_commit"),
    ("run", "git_dirty", 0, "git_dirty"),
    ("run", "python_version", "\ud800", "python_version"),
    ("run", "ollama_version", False, "Ollama"),
    ("run", "model", "other:tag", "model"),
    ("run", "classification_deadline_seconds", True, "timeout"),
    ("config", "timeout", 3, "timeout"),
    ("config", "num_ctx", True, "num_ctx"),
    ("config", "num_predict", 64.0, "num_predict"),
    ("config", "temperature", float("inf"), "constant"),
    ("config", "temperature", -0.1, "temperature"),
    ("config", "enabled", False, "boolean"),
    ("config", "think", 0, "boolean"),
    ("config", "base_url", "https://example.invalid", "configuration"),
    ("config", "keep_alive", " ", "string"),
    ("case", "case_id", "intent-002", "order and identity"),
    ("case", "expected_intent", "refund", "metadata"),
    ("case", "scenario", "paraphrase", "metadata"),
    ("case", "subtype", "ambiguous", "metadata"),
    ("case", "language", "ms", "metadata"),
    ("case", "mode", "keyword", "mode"),
    ("case", "model", "other:tag", "model"),
    ("case", "classification_latency_ms", -0.01, "latency"),
    ("case", "classification_latency_ms", True, "latency"),
    ("case", "classification_latency_ms", float("nan"), "constant"),
    ("case", "predicted_intent", "unsupported", "success"),
    ("case", "predicted_intent", None, "success"),
    ("case", "status", "failure", "failure"),
    ("case", "error_category", "llm_timeout", "success"),
])
def test_strict_validation(fixture, score, section, key, value, message):
    raw = fixture(["order"])
    section_map = {"result": raw, "run": raw["run"], "config": raw["run"]["llm_config"], "case": raw["cases"][0]}
    section_map[section][key] = value
    with pytest.raises(scorer.ScoringInputError, match=message):
        score(raw)


@pytest.mark.parametrize("raw", [
    b'{"schema_version":1,"schema_version":1}',
    b'{"run":{"mode":"keyword","mode":"llm"}}',
    b'{"cases":[{"status":"success","status":"failure"}]}',
    b'{"x": NaN}',
    b'{"x": "\xff"}',
])
def test_invalid_json(raw):
    with pytest.raises(scorer.ScoringInputError):
        scorer.decode_result(raw)


@pytest.mark.parametrize(
    ("token", "message"),
    [
        (b"-1e-999", "latency"),
        (b"-0.01", "latency"),
        (b"1e-999", "latency"),
        (b"1e999", "latency"),
        (b"-1e999", "latency"),
        (b"NaN", "constant"),
        (b"Infinity", "constant"),
        (b"-Infinity", "constant"),
        (b"true", "latency"),
    ],
)
def test_raw_invalid_latency(approved, fixture, token, message):
    raw = encode(fixture(["order"])).replace(b'"classification_latency_ms": 10',
                                             b'"classification_latency_ms": ' + token)
    with pytest.raises(scorer.ScoringInputError, match=message):
        scorer.score_result(raw, "synthetic-fixture.json", approved)


@pytest.mark.parametrize(
    ("token", "expected"),
    [(b"0", 0), (b"-0", 0), (b"-0.0", 0), (b"-0e-999", 0), (b"5e-324", 5e-324), (b"0.0078", 0.0078)],
)
def test_raw_valid_latency(approved, fixture, token, expected):
    raw = encode(fixture(["order"])).replace(b'"classification_latency_ms": 10',
                                             b'"classification_latency_ms": ' + token)
    result = scorer.score_result(raw, "synthetic-fixture.json", approved)
    latency = result["latency_ms"]["all_attempts"]
    assert latency == {"sample_count": 1, **dict.fromkeys(("min", "max", "mean", "median", "p95"), expected)}
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    ("field", "original", "token", "message"),
    [
        (b"temperature", b"0.0", b"-1e-999", "temperature"),
        (b"temperature", b"0.0", b"1e-999", "temperature"),
        (b"timeout", b"2.0", b"1e-999", "timeout"),
        (b"classification_deadline_seconds", b"2.0", b"1e-999", "deadline"),
        (b"timeout", b"2.0", b"2.00000000000000001", "deadline"),
    ],
)
def test_raw_invalid_configuration(approved, fixture, field, original, token, message):
    prefix = b'"' + field + b'": '
    raw = encode(fixture(["order"])).replace(prefix + original, prefix + token, 1)
    with pytest.raises(scorer.ScoringInputError, match=message):
        scorer.score_result(raw, "synthetic-fixture.json", approved)


def test_raw_runner_configuration_remains_serializable(approved, fixture):
    raw = encode(fixture(["order"])).replace(b"2.0", b"0.1").replace(b'"temperature": 0.0', b'"temperature": -0e-999')
    result = scorer.score_result(raw, "synthetic-fixture.json", approved)
    assert result["execution"]["llm_config"]["temperature"] == 0
    assert result["execution"]["llm_config"]["timeout"] == result["execution"]["classification_deadline_seconds"] == 0.1
    json.dumps(result, allow_nan=False)


def test_duplicate_records_and_missing_fields(fixture, score):
    raw = fixture(["order", "order"])
    raw["cases"][1] = deepcopy(raw["cases"][0])
    with pytest.raises(scorer.ScoringInputError, match="duplicate"):
        score(raw)
    del raw["cases"][0]["subtype"]
    with pytest.raises(scorer.ScoringInputError, match="fields"):
        score(raw)


def test_keyword_requires_null_and_no_operational_llm_errors(fixture, score):
    raw = fixture(["order"], mode="keyword")
    raw["run"]["ollama_version"] = "0.40.19"
    with pytest.raises(scorer.ScoringInputError, match="null LLM metadata"):
        score(raw)
    with pytest.raises(scorer.ScoringInputError, match="LLM error in keyword"):
        score(fixture([(None, "llm_timeout")], mode="keyword"))


@pytest.mark.parametrize(("predictions", "selected", "partial", "termination"), [
    ([(None, "interrupted")], 1, False, None),
    ([(None, "interrupted"), "order"], 2, True, "interrupted"),
    ([(None, "interrupted")], 2, True, "unexpected_runner_error"),
    ([(None, "interrupted")], 2, True, None),
    (["order"], 2, True, "interrupted"),
    ([(None, "unknown")], 1, False, None),
])
def test_invalid_failure_or_terminal_records(fixture, score, predictions, selected, partial, termination):
    with pytest.raises(scorer.ScoringInputError, match="terminal|termination|failure"):
        score(fixture(predictions, selected=selected, partial=partial, termination=termination))


def test_local_dataset_snapshot_fingerprint(tmp_path, approved):
    path = tmp_path / "dataset.json"
    normalized = scorer.DATASET_PATH.read_text(encoding="utf-8")
    path.write_bytes(normalized.replace("\n", "\r\n").encode("utf-8"))
    assert scorer.load_approved_cases(path) == approved
    path.write_bytes((normalized + "\n").encode("utf-8"))
    with pytest.raises(scorer.ScoringInputError, match="fingerprint"):
        scorer.load_approved_cases(path)


def test_cli_output(tmp_path, monkeypatch, capsys, fixture):
    output = tmp_path / "results"
    monkeypatch.setattr(scorer, "RESULTS_DIR", output)
    raw = fixture(["order"])
    input_path = tmp_path / "synthetic-fixture.json"
    payload = encode(raw)
    input_path.write_bytes(payload)
    argv = ["--input", str(input_path)]
    assert scorer.main(argv) == 0
    digest = hashlib.sha256(payload).hexdigest()
    artifact = output / f"score-v1-{digest}.json"
    rendered = artifact.read_bytes()
    result = json.loads(rendered)
    assert result["schema_version"] == 1
    assert result["source"] == {
        "result_schema_version": 1, "result_filename": "synthetic-fixture.json", "result_sha256": digest,
    }
    assert result["execution"] == {key: value for key, value in raw["run"].items()
                                   if key not in {"dataset_version", "dataset_sha256"}}
    assert "diagnostic_only" in capsys.readouterr().out
    assert scorer.main(argv) == 1
    assert "Scoring I/O error" in capsys.readouterr().err
    assert artifact.read_bytes() == rendered
    assert input_path.read_bytes() == payload
    artifact.unlink()
    assert scorer.main(argv) == 0
    assert artifact.read_bytes() == rendered


def test_cli_invalid_input_and_help(tmp_path, monkeypatch, capsys):
    output = tmp_path / "results"
    monkeypatch.setattr(scorer, "RESULTS_DIR", output)
    bad_input = tmp_path / "bad.json"
    assert scorer.main(["--input", str(bad_input)]) == 1
    bad_input.write_text("{}", encoding="utf-8")
    assert scorer.main(["--input", str(bad_input)]) == 2
    assert "Invalid scoring input" in capsys.readouterr().err
    assert not output.exists()
    with pytest.raises(SystemExit, match="0"):
        scorer.main(["--help"])
    assert "--input" in capsys.readouterr().out


@pytest.mark.parametrize("cleanup", ["remove", "denied", "replaced"])
def test_write_cleanup(tmp_path, monkeypatch, capsys, fixture, cleanup):
    monkeypatch.setattr(scorer, "RESULTS_DIR", tmp_path)
    input_path = tmp_path / "raw.json"
    payload = encode(fixture(["order"]))
    input_path.write_bytes(payload)
    artifact = tmp_path / f"score-v1-{hashlib.sha256(payload).hexdigest()}.json"
    path_type = type(artifact)
    open_file = path_type.open

    class FailingOutput:
        def __init__(self, output):
            self.output = output

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.output.close()
            if cleanup == "replaced":
                artifact.rename(tmp_path / "moved")
                with open_file(artifact, "x", encoding="utf-8") as existing:
                    existing.write("replacement output")

        def fileno(self):
            return self.output.fileno()

        def write(self, text):
            self.output.write(text[:8])
            raise OSError("simulated output write failure")

    def fail_output(path, mode="r", *args, **kwargs):
        output = open_file(path, mode, *args, **kwargs)
        return FailingOutput(output) if path == artifact and mode == "x" else output

    def deny_unlink(_path):
        raise PermissionError("simulated cleanup denial")

    with monkeypatch.context() as patches:
        patches.setattr(path_type, "open", fail_output)
        if cleanup == "denied":
            patches.setattr(path_type, "unlink", deny_unlink)
        assert scorer.main(["--input", str(input_path)]) == 1
    error = capsys.readouterr().err
    assert "simulated output write failure" in error
    assert input_path.read_bytes() == payload
    if cleanup == "remove":
        assert not artifact.exists()
        assert scorer.main(["--input", str(input_path)]) == 0
        assert json.loads(artifact.read_bytes())["schema_version"] == 1
    else:
        assert "Could not clean up incomplete score" in error
        if cleanup == "denied":
            assert "simulated cleanup denial" in error
            assert artifact.read_bytes() == b'{\n  "con'
        else:
            assert artifact.read_text(encoding="utf-8") == "replacement output"
