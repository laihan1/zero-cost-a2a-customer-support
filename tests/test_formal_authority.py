from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import subprocess
import sys
from threading import Barrier

import pytest

from benchmarks.compare_intent_runs import TrustRequest
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_authority import AuthorityLedger


def grant():
    return TrustRequest(
        "attempt_execution_authorization", "session", "a" * 40, "grant",
        "attempt", "b" * 64, (("calibration/snapshot.json", "c" * 64),), "round-1-4b",
    )


def expiry():
    return datetime.now(UTC) + timedelta(minutes=1)


def test_missing_expired_or_changed_scope_cannot_consume(tmp_path, monkeypatch):
    ledger = AuthorityLedger(tmp_path)
    request = grant()
    assert not ledger.consume(request)
    expires = expiry()
    ledger.issue(request, expires)
    assert not ledger.consume(replace(request, slot_id="round-1-8b"))
    assert not ledger.consume(replace(request, index_sha256="f" * 64))

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz):
            return expires.astimezone(tz)

    monkeypatch.setattr("benchmarks.formal_authority.datetime", ExpiredClock)
    assert not ledger.consume(request)


def test_concurrent_consumption_has_one_winner_and_survives_reopen(tmp_path):
    request = grant()
    ledger = AuthorityLedger(tmp_path)
    ledger.issue(request, expiry())
    barrier = Barrier(4)

    def attempt():
        barrier.wait(timeout=5)
        return ledger.consume(request)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: attempt(), range(4))) == 1
    assert not AuthorityLedger(tmp_path).consume(request)
    with pytest.raises(ClaimError, match="already issued"):
        ledger.issue(replace(request, authorization_id="GRANT"), expiry())


def test_consumption_survives_authority_exit_before_launch(tmp_path):
    request = grant()
    ledger = AuthorityLedger(tmp_path)
    ledger.issue(request, expiry())
    code = """
import ast, os, sys
from pathlib import Path
from benchmarks.formal_authority import AuthorityLedger, TrustRequest
request = TrustRequest(*ast.literal_eval(sys.argv[2]))
os._exit(73 if AuthorityLedger(Path(sys.argv[1])).consume(request) else 74)
"""
    args = (request.kind, request.session_id, request.execution_commit, request.authorization_id,
            request.item_id, request.index_sha256, request.artifacts, request.slot_id)
    child = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), repr(args)], timeout=10)
    assert child.returncode == 73
    assert not AuthorityLedger(tmp_path).consume(request)


def test_review_needs_consumed_scope_and_intact_protected_observation(tmp_path):
    ledger = AuthorityLedger(tmp_path)
    request = grant()
    review = replace(request, kind="run_provenance", index_sha256="d" * 64)
    path = tmp_path / "observation.json"
    path.write_bytes(b'{"origin":"authority_independent_observation","source":"authority-fixture"}')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert not ledger.verify_review(review)
    ledger.issue(request, expiry())
    with pytest.raises(ClaimError, match="consumed"):
        ledger.record_review(review, path.name, digest)
    assert ledger.consume(request)
    with pytest.raises(ClaimError, match="outside"):
        ledger.record_review(replace(review, slot_id="round-1-8b"), path.name, digest)
    with pytest.raises(ClaimError, match="filename"):
        ledger.record_review(review, "../raw/observation.json", digest)
    isolated = tmp_path / "isolated.json"
    isolated.write_bytes(b'{"origin":"isolated_offline_verification"}')
    with pytest.raises(ClaimError, match="not from the independent"):
        ledger.record_review(review, isolated.name, hashlib.sha256(isolated.read_bytes()).hexdigest())
    ledger.record_review(review, path.name, digest)
    assert ledger.verify_review(review)
    assert not ledger.verify_review(replace(review, artifacts=(("raw.json", "e" * 64),)))
    path.write_bytes(b'{"source":"changed"}')
    assert not ledger.verify_review(review)


def test_offline_producer_uses_exact_one_time_authority_grant(tmp_path):
    from test_formal_session import CALIBRATION, create_session
    from benchmarks import compare_intent_runs as comparison
    from benchmarks.formal_calibration import load_calibration

    if not CALIBRATION.is_file():
        pytest.skip("The accepted hardware record is local and ignored.")
    calibrated = load_calibration(CALIBRATION)
    protected = tmp_path / "authority"
    protected.mkdir()
    ledger = AuthorityLedger(protected)
    seen = []

    def capture_request(request):
        seen.append(request)
        return False

    with pytest.raises(comparison.EvidenceError):
        create_session(tmp_path, calibrated, capture_request)
    assert not (tmp_path / "results").exists()
    ledger.issue(seen[0], expiry())
    session = create_session(tmp_path, calibrated, ledger.consume)
    assert session.index["origin"] == "isolated_offline_verification"
    with pytest.raises(comparison.EvidenceError, match="rejected"):
        create_session(tmp_path, calibrated, ledger.consume)


def test_launch_admission_requires_consumed_grant_and_survives_reopen(tmp_path):
    request = grant()
    ledger = AuthorityLedger(tmp_path)
    assert not ledger.admit_launch(request)
    ledger.issue(request, expiry())
    assert not ledger.admit_launch(request)
    assert ledger.consume(request)
    assert not ledger.admit_launch(replace(request, item_id="different-attempt"))
    assert ledger.admit_launch(request)
    assert not AuthorityLedger(tmp_path).admit_launch(request)


def test_mapping_bound_consume_and_sampler_admission_are_exact_and_single_use(tmp_path):
    ledger = AuthorityLedger(tmp_path)
    request = replace(grant(), mapping_supplement_sha256="d" * 64, mapping_proposal_sha256="e" * 64)
    ledger.issue(request, expiry())
    assert not ledger.consume(replace(request, mapping_proposal_sha256="f" * 64))
    assert not ledger.admit_sampler(request)
    assert ledger.consume(request)
    assert not ledger.admit_sampler(replace(request, mapping_supplement_sha256="f" * 64))
    assert ledger.admit_sampler(request)
    assert not AuthorityLedger(tmp_path).admit_sampler(request)


def test_formal_producer_requires_exact_consumed_session_grant(tmp_path):
    import json

    from benchmarks import compare_intent_runs as comparison
    from benchmarks.formal_attempt_store import json_bytes, sha256
    from benchmarks.formal_calibration import load_calibration
    from benchmarks.formal_launcher import FormalIndexProducer
    from test_formal_session import CALIBRATION

    if not CALIBRATION.is_file():
        pytest.skip("The approved calibration is local and ignored.")
    calibration = load_calibration(CALIBRATION)
    authority = tmp_path / "authority"
    results = tmp_path / "results"
    authority.mkdir()
    results.mkdir()
    ledger = AuthorityLedger(authority)
    ref = {"path": "calibration/session-v1.json", "sha256": calibration.sha256,
           "size_bytes": len(calibration.payload)}
    draft = {
        "schema_version": 1, "origin": "formal_execution", "session_id": "session",
        "protocol_sha256": comparison.PROTOCOL_SHA256, "dataset_sha256": comparison.scorer.APPROVED_SHA256,
        "execution_commit": "a" * 40, "authorization_id": "session-grant", "calibration": ref, "events": [],
    }
    request = TrustRequest(
        "execution_authorization", "session", "a" * 40, "session-grant", "session",
        sha256(json_bytes(draft)), ((ref["path"], ref["sha256"]),),
    )
    with pytest.raises(ClaimError, match="missing"):
        FormalIndexProducer(ledger, results, request, calibration)
    assert not list(results.iterdir())
    ledger.issue(request, expiry())
    producer = FormalIndexProducer(ledger, results, request, calibration)
    with pytest.raises(ClaimError, match="replayed"):
        FormalIndexProducer(ledger, results, request, calibration)
    index = producer.publish_index([])
    assert json.loads(index.read_bytes()) == draft
    assert comparison.validate_session(results, index.name).status == "incomplete"


def test_formal_session_and_cold_admission_are_durable_single_use(tmp_path):
    from benchmarks.compare_intent_runs import COLD_IDS

    ledger = AuthorityLedger(tmp_path)
    request = replace(grant(), kind="execution_authorization", item_id="session", slot_id=None)
    alternate = replace(request, authorization_id="alternate")
    another = replace(request, authorization_id="another", session_id="another", item_id="another")
    for binding in (request, alternate, another):
        ledger.issue(binding, expiry())
    assert not ledger.admit_cold_probe(request, COLD_IDS[0])
    assert ledger.consume_formal_session(request)
    assert not ledger.consume_formal_session(alternate)
    assert not ledger.consume_formal_session(another)
    assert not ledger.admit_cold_probe(alternate, COLD_IDS[0])
    assert not ledger.admit_cold_probe(request, "round-1-4b")
    assert ledger.admit_cold_probe(request, COLD_IDS[0])
    reopened = AuthorityLedger(tmp_path)
    assert not reopened.admit_cold_probe(request, COLD_IDS[0])
    assert reopened.admit_cold_probe(request, COLD_IDS[1])
    isolated = replace(request, authorization_id="isolated", session_id="synthetic", item_id="synthetic")
    reopened.mark_isolated("synthetic")
    reopened.issue(isolated, expiry())
    assert not reopened.consume_formal_session(isolated)
