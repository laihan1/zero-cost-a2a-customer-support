"""Collect raw intent predictions from the approved benchmark dataset."""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from dataclasses import asdict
from datetime import UTC, datetime
from time import perf_counter_ns
from uuid import uuid4

import httpx

from agents.supervisor_agent.supervisor_logic import detect_intent
from benchmarks.validate_dataset import (
    CASE_COUNT,
    DATASET_PATH,
    DatasetValidationError,
    read_dataset_snapshot,
    validate_dataset_snapshot,
)
from shared.config import load_llm_config
from shared.exceptions import (
    LLMDisabledError,
    LLMResponseError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from shared.intent_classifier import classify_intent


APPROVED_SHA256 = "f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75"
RESULTS_DIR = DATASET_PATH.parent.parent / "results"
REPO_ROOT = DATASET_PATH.parents[2]
ERROR_CATEGORIES = {
    LLMDisabledError: "llm_disabled",
    LLMUnavailableError: "llm_unavailable",
    LLMTimeoutError: "llm_timeout",
    LLMResponseError: "llm_response_error",
    httpx.HTTPStatusError: "llm_http_error",
}
TERMINAL_ERRORS = ("interrupted", "unexpected_runner_error")


class ClassificationDeadlineExpired(Exception):
    """The benchmark's classification budget expired."""


def load_approved_dataset(path=DATASET_PATH):
    snapshot = read_dataset_snapshot(path)
    cases = validate_dataset_snapshot(snapshot)
    normalized = snapshot.replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    if digest != APPROVED_SHA256:
        raise DatasetValidationError("Dataset SHA-256 differs from the approved Dataset v1.")
    return cases, digest


def git_output(*args):
    try:
        return subprocess.check_output(
            ["git", *args], cwd=REPO_ROOT, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def ollama_version(base_url):
    try:
        with httpx.Client(timeout=1.0, trust_env=False, follow_redirects=False) as client:
            response = client.get(f"{base_url}/api/version")
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    version = payload.get("version") if isinstance(payload, dict) else None
    if isinstance(version, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", version):
        return version
    return None


def new_result(mode, config, digest, selected_count):
    commit = git_output("rev-parse", "HEAD")
    status = git_output("status", "--porcelain", "--untracked-files=normal")
    return {
        "schema_version": 1,
        "run": {
            "dataset_version": 1,
            "dataset_sha256": digest,
            "git_commit": commit,
            "git_dirty": None if status is None else bool(status),
            "python_version": platform.python_version(),
            "mode": mode,
            "model": config.model if config else None,
            "ollama_version": ollama_version(config.base_url) if config else None,
            "llm_config": asdict(config) if config else None,
            "classification_deadline_seconds": config.timeout if config else None,
            "started_at_utc": datetime.now(UTC).isoformat(),
            "dataset_case_count": CASE_COUNT,
            "selected_case_count": selected_count,
            "attempted_case_count": 0,
            "dataset_coverage": "full" if selected_count == CASE_COUNT else "subset",
            "status": "partial",
            "termination": None,
        },
        "cases": [],
    }


async def classify_with_deadline(message, timeout):
    """Reject observable cancellation even if the dependency suppresses it.

    A dependency can clear cancellation state, block, or never return control.
    Client cancellation does not guarantee that Ollama stops generating.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    initial_cancellations = task.cancelling()
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            prediction = await classify_intent(message)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # The timeout context has already removed its own cancellation request.
        if task.cancelling() > initial_cancellations:
            raise asyncio.CancelledError from exc
        if (isinstance(exc, TimeoutError) and deadline.expired()
                and isinstance(exc.__cause__, asyncio.CancelledError)):
            raise ClassificationDeadlineExpired from None
        raise
    if task.cancelling() > initial_cancellations:
        raise asyncio.CancelledError
    if deadline.expired() or loop.time() >= deadline.when():
        raise ClassificationDeadlineExpired
    return prediction


def collect_cases(result, cases, classify):
    run = result["run"]
    rows = result["cases"]
    for case in cases:
        record = {
            "case_id": case["id"],
            "expected_intent": case["expected_intent"],
            "predicted_intent": None,
            "scenario": case["scenario"],
            "subtype": case.get("subtype"),
            "language": case["language"],
            "mode": run["mode"],
            "model": run["model"],
            "classification_latency_ms": None,
            "status": "failure",
            "error_category": None,
        }
        start = perf_counter_ns()
        classification_error = None
        try:
            record["predicted_intent"] = classify(case["message"])
            record["status"] = "success"
        except ClassificationDeadlineExpired:
            record["error_category"] = "classification_deadline"
        except tuple(ERROR_CATEGORIES) as exc:
            record["error_category"] = next(
                category for error_type, category in ERROR_CATEGORIES.items()
                if isinstance(exc, error_type)
            )
        except (asyncio.CancelledError, KeyboardInterrupt, Exception) as exc:
            classification_error = exc
            record["predicted_intent"] = None
            record["status"] = "failure"
            record["error_category"] = (
                "interrupted" if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
                else "unexpected_runner_error"
            )
            raise
        finally:
            try:
                record_case(rows, record, start)
            except BaseException as exc:
                if classification_error is None:
                    raise
                print(f"Benchmark case recording was interrupted or failed: {exc}", file=sys.stderr)


def record_case(rows, record, start):
    attempted = len(rows)
    try:
        record["classification_latency_ms"] = (perf_counter_ns() - start) / 1_000_000
        rows.append(record)
    except (asyncio.CancelledError, KeyboardInterrupt):
        # The append may already have committed before the interrupt surfaced.
        if len(rows) == attempted:
            try:
                if record["classification_latency_ms"] is None:
                    record["classification_latency_ms"] = (perf_counter_ns() - start) / 1_000_000
                rows.append(record)
            except BaseException as exc:
                print(f"Could not recover benchmark case record: {exc}", file=sys.stderr)
        raise


def write_result(path, result):
    """Publish a closed, complete file without overwriting a destination.

    Forced termination, power loss, or repeated interruption can leave a
    temporary file or prevent persistence.
    """
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent,
        prefix=".intent-", suffix=".tmp", delete=False,
    )
    temporary = output.name
    identity = None
    failure = None
    stage = "write"
    try:
        try:
            identity = os.fstat(output.fileno())
            output.write(payload + "\n")
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                output.close()
            except BaseException as exc:
                if failure is None:
                    stage = "close"
                    raise
                print(f"Could not close benchmark temporary file: {exc}", file=sys.stderr)
        stage = "publish"
        if os.name == "nt":
            os.rename(temporary, path)
            temporary = None
        else:
            os.link(temporary, path)
    except BaseException as exc:
        failure = exc
        if isinstance(exc, OSError):
            exc.add_note(f"Could not {stage} benchmark result.")
        raise
    finally:
        if temporary is not None:
            try:
                if identity is None or not identity.st_ino or not os.path.samestat(
                    identity, os.lstat(temporary)
                ):
                    raise OSError("Could not confirm benchmark temporary file ownership.")
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except BaseException as exc:
                if failure is None:
                    exc.add_note("Could not clean up benchmark temporary file.")
                    raise
                print(f"Could not clean up benchmark temporary file: {exc}", file=sys.stderr)


def restore_environment(previous):
    failure = None
    for key, value in previous.items():
        # Retry an interrupted assignment once, then still restore other keys.
        for _ in range(2):
            try:
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            except BaseException as exc:
                if failure is None:
                    failure = exc
                else:
                    print(f"Could not restore benchmark environment variable {key}: {exc}", file=sys.stderr)
            else:
                break
    if failure is not None:
        raise failure


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("keyword", "llm"))
    parser.add_argument("--model", help="Override LLM_MODEL for this run (LLM mode only).")
    parser.add_argument("--limit", type=int, default=5, help="Select the first N cases (default: 5).")
    args = parser.parse_args(argv)
    maximum = CASE_COUNT if args.mode == "keyword" else CASE_COUNT - 1
    if not 1 <= args.limit <= maximum:
        parser.error(f"--limit must be between 1 and {maximum} in {args.mode} mode.")
    if args.model is not None and (args.mode != "llm" or not args.model.strip()):
        parser.error("--model must be non-blank and is only valid in LLM mode.")

    config = None
    overrides = {}
    try:
        cases, digest = load_approved_dataset()
        if args.mode == "llm":
            overrides["LLM_ENABLED"] = "true"
            if args.model is not None:
                overrides["LLM_MODEL"] = args.model
            config = load_llm_config(os.environ | overrides)
    except ValueError as exc:
        parser.error(str(exc))

    selected = cases[:args.limit]
    result = new_result(args.mode, config, digest, len(selected))
    path = RESULTS_DIR / f"intent-{args.mode}-{uuid4().hex}.json"
    output_failed = False
    previous = {key: os.environ.get(key) for key in ("LLM_ENABLED", "LLM_MODEL")} if config else {}
    execution_finished = False
    execution_error = None
    try:
        os.environ.update(overrides)
        with (asyncio.Runner() if config else nullcontext()) as event_loop:
            try:
                if config:
                    def classify(message):
                        return event_loop.run(classify_with_deadline(message, config.timeout))
                else:
                    classify = detect_intent
                collect_cases(result, selected, classify)
            except BaseException as exc:
                execution_error = exc
                raise
        execution_finished = True
    except BaseException as exc:
        if execution_error is not None and exc is not execution_error:
            print(f"Benchmark runner finalization failed: {exc}", file=sys.stderr)
            raise execution_error from None
        execution_error = exc
        raise
    finally:
        restoration_error = None
        try:
            restore_environment(previous)
        except BaseException as exc:
            restoration_error = exc
            print(f"Benchmark environment restoration was interrupted or failed: {exc}", file=sys.stderr)
        finally:
            run = result["run"]
            rows = result["cases"]
            run["attempted_case_count"] = len(rows)
            last_error = rows[-1]["error_category"] if rows else None
            run["termination"] = last_error if last_error in TERMINAL_ERRORS else None
            if execution_finished and restoration_error is None:
                run["status"] = "complete"
            try:
                write_result(path, result)
            except BaseException as exc:
                print(f"Could not persist benchmark result: {exc}", file=sys.stderr)
                for note in getattr(exc, "__notes__", ()):
                    print(note, file=sys.stderr)
                if execution_error is None and restoration_error is None and not isinstance(exc, OSError):
                    raise
                output_failed = True
            else:
                print(f"{run['status']} {run['dataset_coverage']} run: "
                      f"{run['attempted_case_count']}/{CASE_COUNT} dataset cases. {path}")
        if restoration_error is not None and execution_error is None:
            raise restoration_error
    return int(output_failed)


if __name__ == "__main__":
    raise SystemExit(main())
