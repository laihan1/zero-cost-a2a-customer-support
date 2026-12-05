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
from types import SimpleNamespace
from uuid import uuid4

import httpx

from agents.supervisor_agent.supervisor_logic import detect_intent
from benchmarks import formal_intent_run as formal
from benchmarks.formal_attempt_store import json_bytes, publish, raw_path, sha256, utc_now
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


def new_result(mode, config, digest, selected_count, control=None):
    if control is None:
        commit = git_output("rev-parse", "HEAD")
        status = git_output("status", "--porcelain", "--untracked-files=normal")
        version = ollama_version(config.base_url) if config else None
    else:
        commit, status = control.context["execution_commit"], ""
        version = control.ollama_version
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
            "ollama_version": version,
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


def collect_cases(result, cases, classify, control=None):
    run = result["run"]
    rows = result["cases"]
    for sequence, case in enumerate(cases, start=1):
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
        if control is not None and not control.before_case(sequence, case["id"]):
            return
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
        if control is not None and not control.after_case(record):
            return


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


def _publish_receipt(path, attempt, count, execution_error, restoration_error, publication_error,
                     stop_reason, additional_stop_reasons):
    publish(path.with_name("runner-exit.json"), json_bytes({
        "attempt_id": attempt, "ended_at_utc": utc_now(), "raw_name": path.name,
        "raw_sha256": sha256(path.read_bytes()) if publication_error is None else None,
        "attempted_case_count": count, "execution_error": type(execution_error).__name__ if execution_error else None,
        "restoration_error": type(restoration_error).__name__ if restoration_error else None,
        "publication_error": type(publication_error).__name__ if publication_error else None,
        "stop_reason": stop_reason, "additional_stop_reasons": additional_stop_reasons,
    }))


def run_offline_keyword(store, claim, context):
    """Run the deterministic keyword slot through its isolated persistent claim."""
    pending, _, _ = store.evidence(claim)
    if (pending["context"] != context or context["slot_id"] != "keyword"
            or datetime.now(UTC) >= formal.expires_at(context)):
        raise formal.FormalControlError("Invalid or expired keyword claim.")
    cases, digest = load_approved_dataset()
    store.start(claim)
    result = new_result("keyword", None, digest, len(cases),
                        SimpleNamespace(context=context, ollama_version=None))

    class Journal:
        def before_case(self, sequence, case_id):
            if datetime.now(UTC) >= formal.expires_at(context):
                store.record(claim, "stop", {"reasons": ["identity_drift"], "sequence": sequence})
                return False
            self.current = {"sequence": sequence, "case_id": case_id, "permit_id": uuid4().hex}
            store.record(claim, "dispatch", self.current)
            return True

        def after_case(self, row):
            store.record(claim, "outcome", {**self.current, "outcome": {
                key: row[key] for key in ("status", "error_category", "classification_latency_ms", "predicted_intent")
            }})
            return True

    path = raw_path(store.results, context)
    execution_error = publication_error = None
    try:
        collect_cases(result, cases, detect_intent, Journal())
    except BaseException as exc:
        execution_error = exc
        raise
    finally:
        rows = result["cases"]
        count = len(rows)
        run = result["run"]
        run["attempted_case_count"] = count
        if rows and rows[-1]["error_category"] in TERMINAL_ERRORS:
            run["termination"] = rows[-1]["error_category"]
        finished = count == CASE_COUNT and execution_error is None and datetime.now(UTC) < formal.expires_at(context)
        if finished:
            run["status"] = "complete"
        try:
            write_result(path, result)
        except OSError as exc:
            publication_error = exc
        finally:
            _publish_receipt(path, context["attempt_id"], count, execution_error, None, publication_error,
                             None if finished or execution_error else "identity_drift", [])
    if finished and publication_error is None:
        store.record(claim, "finish_ack", {"attempted": CASE_COUNT})
        return 0
    return 1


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
    return _run(argv)


def _run(argv, *, coordinator=None, results_dir=None, git_state=None):
    results_dir = RESULTS_DIR if results_dir is None else results_dir
    git_state = git_output if git_state is None else git_state
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("keyword", "llm"))
    parser.add_argument("--model", help="Override LLM_MODEL for this run (LLM mode only).")
    parser.add_argument("--limit", type=int, default=5, help="Select the first N cases (default: 5).")
    parser.add_argument("--full-dataset", action="store_true", help="Opt into controlled full LLM execution.")
    parser.add_argument("--formal-context", help="Path to the coordinator's formal execution context.")
    args = parser.parse_args(argv)
    if args.full_dataset or args.formal_context is not None:
        parser.allow_abbrev = False
        args = parser.parse_args(argv)
    if args.full_dataset:
        if (args.mode != "llm" or args.limit != CASE_COUNT or args.model not in formal.MODELS
                or not args.formal_context):
            parser.error("Formal execution requires LLM mode, an approved model, --limit 200 and --formal-context.")
    elif args.formal_context is not None:
        parser.error("--formal-context requires --full-dataset.")
    maximum = CASE_COUNT if args.mode == "keyword" or args.full_dataset else CASE_COUNT - 1
    if not 1 <= args.limit <= maximum:
        parser.error(f"--limit must be between 1 and {maximum} in {args.mode} mode.")
    if args.model is not None and (args.mode != "llm" or not args.model.strip()):
        parser.error("--model must be non-blank and is only valid in LLM mode.")

    config = None
    control = None
    path = None
    overrides = {}
    try:
        cases, digest = load_approved_dataset()
        if args.mode == "llm":
            overrides["LLM_ENABLED"] = "true"
            if args.model is not None:
                overrides["LLM_MODEL"] = args.model
            config = load_llm_config(os.environ | overrides)
        if args.full_dataset:
            protocol = REPO_ROOT / "benchmarks" / "FORMAL_COMPARISON_PROTOCOL.md"
            try:
                protocol_sha256 = hashlib.sha256(protocol.read_bytes()).hexdigest()
            except OSError as exc:
                raise formal.FormalControlError("Cannot verify formal protocol bytes.") from exc
            context = formal.load_context(
                args.formal_context, config, digest, git_state("rev-parse", "HEAD"),
                git_state("status", "--porcelain", "--untracked-files=normal"), protocol_sha256,
            )
            path = raw_path(results_dir, context)
            control = formal.FormalControl(context, (coordinator or formal.open_coordinator)(context))
    except ValueError as exc:
        parser.error(str(exc))

    selected = cases[:args.limit]
    result_args = (args.mode, config, digest, len(selected))
    result = new_result(*result_args) if control is None else new_result(*result_args, control)
    if path is None:
        path = results_dir / f"intent-{args.mode}-{uuid4().hex}.json"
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
                if control is None:
                    collect_cases(result, selected, classify)
                else:
                    collect_cases(result, selected, classify, control)
            except BaseException as exc:
                execution_error = exc
                raise
        if control is not None and control.stop_reason is None:
            commit = git_state("rev-parse", "HEAD")
            status = git_state("status", "--porcelain", "--untracked-files=normal")
            if commit != control.context["execution_commit"] or status != "":
                control.stop("identity_drift")
        execution_finished = control is None or control.finish()
        if control is not None and control.stop_reason is not None:
            print(f"Formal attempt stopped: {control.stop_reason}", file=sys.stderr)
    except BaseException as exc:
        if execution_error is not None and exc is not execution_error:
            print(f"Benchmark runner finalization failed: {exc}", file=sys.stderr)
            raise execution_error from None
        execution_error = exc
        raise
    finally:
        restoration_error = None
        publication_error = None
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
                publication_error = exc
                print(f"Could not persist benchmark result: {exc}", file=sys.stderr)
                for note in getattr(exc, "__notes__", ()):
                    print(note, file=sys.stderr)
                if execution_error is None and restoration_error is None and not isinstance(exc, OSError):
                    raise
                output_failed = True
            else:
                print(f"{run['status']} {run['dataset_coverage']} run: "
                      f"{run['attempted_case_count']}/{CASE_COUNT} dataset cases. {path}")
            finally:
                if control is not None:
                    try:
                        _publish_receipt(path, context["attempt_id"], len(rows), execution_error, restoration_error,
                                         publication_error, control.stop_reason, control.additional_stop_reasons)
                    except BaseException as exc:
                        print(f"Could not persist formal runner evidence: {exc}", file=sys.stderr)
                        if execution_error is None and restoration_error is None and publication_error is None:
                            if not isinstance(exc, OSError):
                                raise
                        output_failed = True
        if restoration_error is not None and execution_error is None:
            raise restoration_error
    return int(output_failed or not execution_finished)


if __name__ == "__main__":
    raise SystemExit(main())
