"""Score intent benchmark result schema v1 offline."""

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import mean

from benchmarks.validate_dataset import CASE_COUNT, DATASET_PATH, INTENTS, SCENARIO_QUOTAS, SUBTYPE_QUOTAS
from shared.config import load_llm_config


APPROVED_SHA256 = "f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75"
RESULTS_DIR = DATASET_PATH.parent.parent / "results"
RUN_FIELDS = set("""
    dataset_version dataset_sha256 git_commit git_dirty python_version mode model
    ollama_version llm_config classification_deadline_seconds started_at_utc
    dataset_case_count selected_case_count attempted_case_count dataset_coverage status termination
""".split())
CASE_FIELDS = set("""
    case_id expected_intent predicted_intent scenario subtype language mode model
    classification_latency_ms status error_category
""".split())
CONFIG_FIELDS = set("""
    enabled base_url model timeout temperature num_ctx num_predict think keep_alive
""".split())
OPERATIONAL_ERRORS = (
    "llm_disabled", "llm_unavailable", "llm_timeout", "llm_response_error",
    "llm_http_error", "classification_deadline",
)
TERMINAL_ERRORS = ("interrupted", "unexpected_runner_error")
GROUPS = (
    ("expected_intent", INTENTS),
    ("scenario", tuple(SCENARIO_QUOTAS)),
    ("language", ("en", "zh-Hant", "ms", "mixed")),
    ("subtype", tuple(SUBTYPE_QUOTAS)),
)


class ScoringInputError(ValueError):
    """A benchmark result or dataset did not satisfy the scoring contract."""


def require(condition, message):
    if not condition:
        raise ScoringInputError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "JSON contains a duplicate key.")
        result[key] = value
    return result


def reject_constant(_value):
    raise ScoringInputError("JSON contains a nonstandard numeric constant.")


def decode_result(raw):
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_float=Decimal,
            parse_constant=reject_constant,
        )
    except ScoringInputError:
        raise
    except (ValueError, RecursionError, InvalidOperation):
        raise ScoringInputError("Expected a valid UTF-8 JSON result.") from None


def load_approved_cases(path=DATASET_PATH):
    try:
        text = path.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError:
        raise ScoringInputError("Dataset v1 must be UTF-8.") from None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    require(digest == APPROVED_SHA256, "Local dataset fingerprint does not match approved Dataset v1.")
    return json.loads(text)["cases"]


def check_fields(value, fields, context):
    require(isinstance(value, dict) and value.keys() == fields, f"{context} has missing or unknown fields.")


def is_number(value, minimum=0):
    if type(value) not in (int, float, Decimal):
        return False
    try:
        if value < minimum:
            return False
        converted = float(value)
        return math.isfinite(converted) and (converted != 0 or value == 0)
    except (OverflowError, InvalidOperation, ValueError):
        return False


def nonblank(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def validate_provenance(run):
    commit = run["git_commit"]
    require(commit is None or isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit),
            "Invalid git_commit.")
    require(run["git_dirty"] is None or type(run["git_dirty"]) is bool, "Invalid git_dirty.")
    require(nonblank(run["python_version"]), "Invalid python_version.")
    timestamp = run["started_at_utc"]
    try:
        require(isinstance(timestamp, str), "Invalid started_at_utc.")
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        raise ScoringInputError("Invalid started_at_utc.") from None
    require("T" in timestamp and parsed.utcoffset() == timedelta(0), "started_at_utc must be UTC.")


def validate_configuration(run):
    require(run["mode"] in ("keyword", "llm"), "Unknown execution mode.")
    model, version = run["model"], run["ollama_version"]
    config, deadline = run["llm_config"], run["classification_deadline_seconds"]
    if run["mode"] == "keyword":
        require(all(value is None for value in (model, version, config, deadline)),
                "Keyword mode requires null LLM metadata.")
        return

    check_fields(config, CONFIG_FIELDS, "LLM configuration")
    require(nonblank(model) and config["model"] == model, "Inconsistent LLM model.")
    require(version is None or isinstance(version, str) and re.fullmatch(
        r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", version), "Invalid Ollama version.")
    require(is_number(deadline) and deadline > 0 and is_number(config["timeout"])
            and config["timeout"] == deadline, "Inconsistent LLM timeout and classification deadline.")
    require(config["enabled"] is True and type(config["think"]) is bool, "Invalid LLM boolean settings.")
    require(is_number(config["temperature"]), "Invalid LLM temperature.")
    for field in ("num_ctx", "num_predict"):
        require(type(config[field]) is int and is_number(config[field], 1), f"Invalid LLM {field}.")
    require(all(nonblank(config[field]) for field in ("base_url", "keep_alive")), "Invalid LLM string settings.")
    # Reuse the production configuration parser with an explicit mapping and no environment reads.
    environ = {f"LLM_{key.upper()}": str(value) for key, value in config.items()}
    try:
        normalized = load_llm_config(environ)
    except ValueError as exc:
        raise ScoringInputError(f"Invalid LLM configuration: {exc}") from None
    expected = {**config, "timeout": float(config["timeout"]), "temperature": float(config["temperature"])}
    require(asdict(normalized) == expected, "LLM configuration must use normalized runner values.")


def validate_result(result, approved_cases):
    """Check the runner v1 contract against the approved dataset snapshot."""
    check_fields(result, {"schema_version", "run", "cases"}, "Result")
    require(type(result["schema_version"]) is int and result["schema_version"] == 1,
            "Unsupported result schema version.")
    run, records = result["run"], result["cases"]
    check_fields(run, RUN_FIELDS, "Run")
    require(type(run["dataset_version"]) is int and run["dataset_version"] == 1
            and run["dataset_sha256"] == APPROVED_SHA256, "Result dataset identity differs from approved Dataset v1.")
    total, selected, attempted = (run[key] for key in (
        "dataset_case_count", "selected_case_count", "attempted_case_count"
    ))
    require(all(type(count) is int for count in (total, selected, attempted))
            and total == CASE_COUNT and 1 <= selected <= total and 0 <= attempted <= selected
            and isinstance(records, list) and len(records) == attempted, "Run case counts do not reconcile.")
    require(run["dataset_coverage"] == ("full" if selected == total else "subset"),
            "Dataset coverage does not match the selection.")
    status, termination = run["status"], run["termination"]
    require(status in ("complete", "partial") and termination in (None, *TERMINAL_ERRORS),
            "Invalid run status or termination.")
    if status == "complete":
        require(attempted == selected and termination is None, "A complete run must attempt all selected cases without termination.")
    validate_provenance(run)
    validate_configuration(run)

    seen = set()
    for index, (row, case) in enumerate(zip(records, approved_cases), start=1):
        context = f"Case record {index}"
        check_fields(row, CASE_FIELDS, context)
        case_id = row["case_id"]
        require(nonblank(case_id) and case_id not in seen, f"{context} has a duplicate or invalid case ID.")
        seen.add(case_id)
        require(case_id == case["id"], f"{context} does not match the approved dataset order and identity.")
        require(all(row[key] == case.get(key) for key in ("expected_intent", "scenario", "language", "subtype")),
                f"{context} metadata does not match Dataset v1.")
        require(row["mode"] == run["mode"] and row["model"] == run["model"], f"{context} mode or model differs from the run.")
        require(is_number(row["classification_latency_ms"]), f"{context} has invalid latency.")
        prediction, category = row["predicted_intent"], row["error_category"]
        if row["status"] == "success":
            require(prediction in INTENTS and category is None, f"{context} has an invalid success result.")
        else:
            require(row["status"] == "failure" and prediction is None
                    and category in (*OPERATIONAL_ERRORS, *TERMINAL_ERRORS), f"{context} has an invalid failure result.")
            if category in TERMINAL_ERRORS:
                require(index == attempted and status == "partial" and category == termination,
                        f"{context} has an inconsistent terminal error.")
            else:
                require(run["mode"] == "llm", f"{context} has an LLM error in keyword mode.")
    if termination is not None:
        require(records and records[-1]["error_category"] == termination,
                "Run termination must match its terminal case record.")


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def classification_summary(selected, rows):
    correct = sum(row["predicted_intent"] == row["expected_intent"] for row in rows)
    valid = sum(row["status"] == "success" for row in rows)
    attempted = len(rows)
    failed = attempted - valid
    return {
        "counts": {
            "selected": selected, "attempted": attempted, "valid": valid, "correct": correct,
            "incorrect_valid": valid - correct, "failed": failed, "unattempted_selected": selected - attempted,
        },
        "rates": {
            "overall_accuracy": ratio(correct, attempted),
            "valid_prediction_accuracy": ratio(correct, valid),
            "failure_rate": ratio(failed, attempted),
            "valid_prediction_rate": ratio(valid, attempted),
        },
    }


def grouped_summaries(selected_cases, rows):
    groups = {}
    for field, labels in GROUPS:
        groups[field] = [
            {
                "label": label,
                **classification_summary(
                    sum(case.get(field) == label for case in selected_cases),
                    [row for row in rows if row[field] == label],
                ),
            }
            for label in labels
        ]
    return groups


def confusion_and_intent_metrics(rows):
    pair_counts = Counter((row["expected_intent"], row["predicted_intent"]) for row in rows)
    matrix = [[pair_counts[actual, prediction] for prediction in (*INTENTS, None)] for actual in INTENTS]
    per_intent = []
    for index, label in enumerate(INTENTS):
        tp = matrix[index][index]
        support = sum(matrix[index])
        fp = sum(row[index] for row in matrix) - tp
        fn = support - tp
        per_intent.append({
            "label": label, "support": support, "tp": tp, "fp": fp, "fn": fn,
            "precision": ratio(tp, tp + fp), "recall": ratio(tp, support),
            "f1": ratio(2 * tp, 2 * tp + fp + fn),
        })
    return {"actual_labels": INTENTS, "prediction_labels": (*INTENTS, "failure"), "counts": matrix}, per_intent


def latency_summary(values):
    ordered = sorted(values)
    count = len(ordered)
    return {
        "sample_count": count,
        "min": ordered[0] if count else None,
        "max": ordered[-1] if count else None,
        "mean": mean(ordered) if count else None,
        "median": mean(ordered[(count - 1) // 2:count // 2 + 1]) if count else None,
        "p95": ordered[(95 * count + 99) // 100 - 1] if count else None,
    }


def score_result(raw, filename, approved_cases):
    """Validate raw bytes and return a deterministic scoring document."""
    result = decode_result(raw)
    validate_result(result, approved_cases)
    run, rows = result["run"], result["cases"]
    # Compare decimal inputs during validation and use ordinary JSON numbers for scoring and output.
    if run["llm_config"] is not None:
        run["classification_deadline_seconds"] = float(run["classification_deadline_seconds"])
        for field in ("timeout", "temperature"):
            run["llm_config"][field] = float(run["llm_config"][field])
    for row in rows:
        if isinstance(row["classification_latency_ms"], Decimal):
            row["classification_latency_ms"] = float(row["classification_latency_ms"])
    selected = run["selected_case_count"]
    summary = classification_summary(selected, rows)
    matrix, per_intent = confusion_and_intent_metrics(rows)
    undefined = [entry["label"] for entry in per_intent if entry["f1"] is None]
    failures = Counter(row["error_category"] for row in rows if row["status"] == "failure")
    reasons = []
    if run["dataset_coverage"] == "subset":
        reasons.append("dataset_subset")
    if run["status"] == "partial":
        reasons.append("partial_run")
    excluding_dataset = {"dataset_version", "dataset_sha256"}
    return {
        "schema_version": 1,
        "source": {
            "result_schema_version": result["schema_version"],
            "result_filename": filename,
            "result_sha256": hashlib.sha256(raw).hexdigest(),
        },
        "dataset": {"version": run["dataset_version"], "sha256": run["dataset_sha256"]},
        "execution": {key: value for key, value in run.items() if key not in excluding_dataset},
        "evaluation_eligibility": {
            "status": "diagnostic_only" if reasons else "full_dataset_eligible", "reasons": reasons,
        },
        "counts": {"dataset": CASE_COUNT, **summary["counts"]},
        "rates": summary["rates"],
        "groups": grouped_summaries(approved_cases[:selected], rows),
        "per_intent": per_intent,
        "macro_f1": None if undefined else mean(entry["f1"] for entry in per_intent),
        "macro_f1_undefined_labels": undefined,
        "confusion_matrix": matrix,
        "latency_ms": {
            "all_attempts": latency_summary(row["classification_latency_ms"] for row in rows),
            "valid_predictions": latency_summary(
                row["classification_latency_ms"] for row in rows if row["status"] == "success"
            ),
        },
        "failure_counts": {
            "operational": {key: failures[key] for key in OPERATIONAL_ERRORS},
            "terminal": {key: failures[key] for key in TERMINAL_ERRORS},
        },
    }


def write_score(result):
    digest = result["source"]["result_sha256"]
    path = RESULTS_DIR / f"score-v{result['schema_version']}-{digest}.json"
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    output = path.open("x", encoding="utf-8", newline="\n")
    created = None
    try:
        with output:
            created = os.fstat(output.fileno())
            output.write(payload + "\n")
    except OSError as write_error:
        try:
            if created is None or not created.st_ino or not os.path.samestat(created, path.lstat()):
                raise OSError("could not confirm the path still identifies the newly created output")
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            raise OSError(f"{write_error}. Could not clean up incomplete score {path}: {cleanup_error}") from write_error
        raise
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Path to a raw benchmark result JSON.")
    args = parser.parse_args(argv)
    try:
        result = score_result(args.input.read_bytes(), args.input.name, load_approved_cases())
        path = write_score(result)
    except ScoringInputError as exc:
        print(f"Invalid scoring input: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Scoring I/O error: {exc}", file=sys.stderr)
        return 1
    counts = result["counts"]
    eligibility = result["evaluation_eligibility"]["status"]
    mode, model = result["execution"]["mode"], result["execution"]["model"]
    accuracy = result["rates"]["overall_accuracy"]
    accuracy_display = "undefined" if accuracy is None else f"{accuracy:.2%}"
    print(f"{eligibility} | {mode} | model={model or 'none'} | "
          f"{counts['attempted']}/{CASE_COUNT} attempted | {counts['correct']} correct | "
          f"{counts['failed']} failed | overall accuracy {accuracy_display}")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
