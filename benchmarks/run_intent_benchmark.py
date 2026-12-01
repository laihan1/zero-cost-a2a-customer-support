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
    load_dataset,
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


class ClassificationDeadlineExpired(Exception):
    """The benchmark's classification budget expired."""


def load_approved_dataset(path=DATASET_PATH):
    cases = load_dataset(path)
    try:
        normalized = path.read_text(encoding="utf-8").encode("utf-8")
    except (OSError, UnicodeError):
        raise DatasetValidationError("Dataset could not be fingerprinted.") from None
    digest = hashlib.sha256(normalized).hexdigest()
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
    loop = asyncio.get_running_loop()
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            prediction = await classify_intent(message)
    except TimeoutError as exc:
        if deadline.expired() and isinstance(exc.__cause__, asyncio.CancelledError):
            raise ClassificationDeadlineExpired from None
        raise
    if deadline.expired() or loop.time() >= deadline.when():
        raise ClassificationDeadlineExpired
    return prediction


def collect_cases(result, cases, classify):
    run = result["run"]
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
        try:
            prediction = classify(case["message"])
        except ClassificationDeadlineExpired:
            record["error_category"] = "classification_deadline"
        except tuple(ERROR_CATEGORIES) as exc:
            record["error_category"] = next(
                category for error_type, category in ERROR_CATEGORIES.items()
                if isinstance(exc, error_type)
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            record["error_category"] = "interrupted"
            run["termination"] = "interrupted"
            raise
        except Exception:
            record["error_category"] = "unexpected_runner_error"
            run["termination"] = "unexpected_runner_error"
            raise
        else:
            record["predicted_intent"] = prediction
            record["status"] = "success"
        finally:
            record["classification_latency_ms"] = (perf_counter_ns() - start) / 1_000_000
            result["cases"].append(record)
            run["attempted_case_count"] += 1
    run["status"] = "complete"


def write_result(path, result):
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(payload + "\n")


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
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        os.environ.update(overrides)
        with (asyncio.Runner() if config else nullcontext()) as event_loop:
            if config:
                def classify(message):
                    return event_loop.run(classify_with_deadline(message, config.timeout))
            else:
                classify = detect_intent
            collect_cases(result, selected, classify)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        try:
            write_result(path, result)
        except OSError as exc:
            print(f"Could not persist benchmark result: {exc}", file=sys.stderr)
            output_failed = True
        else:
            print(f"{result['run']['status']} {result['run']['dataset_coverage']} run: "
                  f"{result['run']['attempted_case_count']}/{CASE_COUNT} dataset cases. {path}")
    return int(output_failed)


if __name__ == "__main__":
    raise SystemExit(main())
