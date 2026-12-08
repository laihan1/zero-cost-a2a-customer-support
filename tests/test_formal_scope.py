from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from benchmarks import formal_session
from benchmarks.compare_intent_runs import TrustRequest
from benchmarks.formal_attempt_store import ClaimError
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_scope import (
    authority_binding_bytes, formal_attempt_scope_bytes, formal_session_scope_bytes,
)


INDEX = {"schema_version": 1, "session_id": "session-1", "events": []}
ENVIRONMENT = {"service_settings": {"ollama_model_store": "C:/trusted/模型", "ollama_model_store_identity": {"device": 17, "inode": 29}}}
RUNTIME = {"python.exe": "a" * 64}
KEYWORD = {"slot_id": "keyword", "attempt_id": "keyword-1", "effective_config": None}
LLM = {"slot_id": "round-1-4b", "attempt_id": "llm-1", "effective_config": {"temperature": 0.0}}
BEFORE = {"checked_at_utc": "2026-01-01T00:00:00+00:00", "server": None}
GRANT = {"authorization_id": "grant-2", "context_sha256": "b" * 64,
         "replaces": None, "cause": None, "correction": None}
PREFIX = {**INDEX, "events": [{"kind": "attempt", "slot_id": "keyword"}]}
REQUEST = TrustRequest("execution_authorization", "session-1", "c" * 40, "grant-1", "session-1",
                       "d" * 64, (("calibration/範例.json", "e" * 64),))
MAPPED = replace(REQUEST, mapping_supplement_sha256="f" * 64, mapping_proposal_sha256="0" * 64)

# Captured from the pre-refactoring scope expressions and serializer.
FORMAL_SESSION = (
    '{"environment": {"service_settings": {"ollama_model_store": "C:/trusted/模型", '
    '"ollama_model_store_identity": {"device": 17, "inode": 29}}}, '
    '"index": {"events": [], "schema_version": 1, "session_id": "session-1"}, '
    '"runtime_hashes": {"python.exe": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, '
    '"schedule": ["keyword", "cold-1", "cold-2", "cold-3", "cold-4", "cold-5", "cold-6", '
    '"round-1-4b", "round-1-8b", "round-2-8b", "round-2-4b"]}\n'
)
LEGACY_SESSION = '{"events": [], "schema_version": 1, "session_id": "session-1"}\n'
GRANT_SUFFIX = (
    '"grant": {"authorization_id": "grant-2", "cause": null, '
    '"context_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", '
    '"correction": null, "replaces": null}}, "session_id": "session-1"}\n'
)
KEYWORD_ATTEMPT = (
    '{"events": [], "schema_version": 1, "scope": {"before": '
    '{"checked_at_utc": "2026-01-01T00:00:00+00:00", "server": null}, '
    '"context": {"attempt_id": "keyword-1", "effective_config": null, "slot_id": "keyword"}, '
    + GRANT_SUFFIX
)
LLM_ATTEMPT = (
    '{"events": [{"kind": "attempt", "slot_id": "keyword"}], "schema_version": 1, "scope": {"before": '
    '{"checked_at_utc": "2026-01-01T00:00:00+00:00", "server": {"pid": 42}}, '
    '"context": {"attempt_id": "llm-1", "effective_config": {"temperature": 0.0}, "slot_id": "round-1-4b"}, '
    + GRANT_SUFFIX
)
BINDING_PREFIX = (
    '{"artifacts": [["calibration/範例.json", "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"]], '
    '"authorization_id": "grant-1", "execution_commit": "cccccccccccccccccccccccccccccccccccccccc", '
    '"index_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd", '
    '"item_id": "session-1", "kind": "execution_authorization", '
)
BINDING_SUFFIX = '"session_id": "session-1", "slot_id": null}\n'


@pytest.mark.parametrize(("runtime", "golden", "digest"), [
    (RUNTIME, FORMAL_SESSION, "d3e22cba3a0d681fa9bccea4b1a5f15c058f2c0f2e9bd9aaed1283a777f4bc53"),
    (None, LEGACY_SESSION, "efa0620974e6458f10dcdf1840cdd3269d1c524e5b80df6cb188502fbeb8fa62"),
])
def test_session_scope_golden(runtime, golden, digest):
    data = formal_session_scope_bytes(INDEX, environment=ENVIRONMENT, runtime_hashes=runtime)
    assert data == golden.encode("utf-8")
    assert sha256(data).hexdigest() == digest


def test_isolated_session_keeps_its_existing_authorization_digest(tmp_path, monkeypatch):
    calibration = SimpleNamespace(sha256="f" * 64, verify_host=lambda _: None)
    monkeypatch.setattr(formal_session, "load_calibration", lambda _: calibration)
    observed = []

    def deny(request):
        observed.append(request.index_sha256)
        return False

    with pytest.raises(formal_session.comparison.EvidenceError, match="authorization"):
        formal_session.OfflineSession(
            tmp_path, None, session_id="session-1", execution_commit="c" * 40,
            authorization_id="grant-1", environment={"host": {}, "service_settings": {"synthetic": True}},
            authorize=deny,
        )
    assert observed == ["e2e9184d0c918f724e2d500657a8249e529a1ab610411f0566f25ece136fbd9e"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("index", "context", "before", "golden", "digest"), [
    (INDEX, KEYWORD, BEFORE, KEYWORD_ATTEMPT, "35a4995c2699a0d69f11cadba0c4a8ca1100612946879029bac28b641ed155ba"),
    (PREFIX, LLM, {**BEFORE, "server": {"pid": 42}}, LLM_ATTEMPT,
     "186e320373a76dcc353162f6f822ff097ada4f3474ba1a89c266e3eef813f495"),
])
def test_attempt_scope_golden(index, context, before, golden, digest):
    data = formal_attempt_scope_bytes(index, context=context, grant=GRANT, before=before)
    assert data == golden.encode("utf-8")
    assert sha256(data).hexdigest() == digest


@pytest.mark.parametrize(("request_value", "mapping", "digest"), [
    (REQUEST, "", "94c636eddc6c5fe2085fb072340a0fd38459eb20539707a98bcf9eefd91e56af"),
    (MAPPED,
     '"mapping_proposal_sha256": "0000000000000000000000000000000000000000000000000000000000000000", '
     '"mapping_supplement_sha256": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff", ',
     "fc7b87aec288666fb826285b8051b5ec08edd542f5fe75d00bf26cfeb6dadf47"),
])
def test_authority_binding_golden(request_value, mapping, digest):
    data = authority_binding_bytes(request_value)
    assert data == (BINDING_PREFIX + mapping + BINDING_SUFFIX).encode("utf-8")
    assert sha256(data).hexdigest() == digest


@pytest.mark.parametrize("change", [
    {"ollama_model_store": "C:/other/模型"},
    {"ollama_model_store_identity": {"device": 17, "inode": 30}},
])
def test_session_digest_binds_model_store(change):
    service = ENVIRONMENT["service_settings"]
    changed = {"service_settings": {**service, **change}}
    data = formal_session_scope_bytes(INDEX, environment=changed, runtime_hashes=RUNTIME)
    assert sha256(data).hexdigest() != sha256(FORMAL_SESSION.encode()).hexdigest()


@pytest.mark.parametrize(("index", "context", "grant", "before"), [
    (PREFIX, KEYWORD, GRANT, BEFORE),
    (INDEX, {**KEYWORD, "attempt_id": "other"}, GRANT, BEFORE),
    (INDEX, KEYWORD, {**GRANT, "context_sha256": "a" * 64}, BEFORE),
    (INDEX, KEYWORD, GRANT, {**BEFORE, "checked_at_utc": "2026-01-01T00:00:01+00:00"}),
])
def test_attempt_digest_binds_prefix_context_grant_and_preflight(index, context, grant, before):
    data = formal_attempt_scope_bytes(index, context=context, grant=grant, before=before)
    assert sha256(data).hexdigest() != sha256(KEYWORD_ATTEMPT.encode()).hexdigest()


@pytest.mark.parametrize("request_value", [
    {},
    replace(REQUEST, execution_commit="invalid"),
    replace(REQUEST, index_sha256="invalid"),
    replace(REQUEST, session_id="../session"),
    replace(REQUEST, slot_id="bad/slot"),
    replace(REQUEST, artifacts=()),
    replace(REQUEST, artifacts=(("", "e" * 64),)),
    replace(MAPPED, mapping_supplement_sha256=None),
    replace(MAPPED, mapping_proposal_sha256=None),
])
def test_authority_binding_preserves_validation(request_value):
    with pytest.raises(ClaimError, match="Invalid authority binding"):
        authority_binding_bytes(request_value)


def test_scope_rejects_nan_using_existing_serializer():
    with pytest.raises(ValueError):
        formal_session_scope_bytes(INDEX, environment={"invalid": float("nan")}, runtime_hashes=RUNTIME)
    with pytest.raises(ValueError):
        formal_attempt_scope_bytes(INDEX, context=KEYWORD, grant=GRANT, before={"invalid": float("nan")})


def test_binding_preserves_isolated_test_ledger_consumption(tmp_path):
    ledger = AuthorityLedger(tmp_path)
    expires = datetime.now(UTC) + timedelta(minutes=5)
    ledger.issue(MAPPED, expires)
    assert not ledger.consume_formal_session(replace(MAPPED, index_sha256="a" * 64))
    assert ledger.consume_formal_session(MAPPED)
    assert not AuthorityLedger(tmp_path).consume_formal_session(MAPPED)
    attempt = replace(MAPPED, kind="attempt_execution_authorization", authorization_id="attempt-grant",
                      item_id="attempt-1", slot_id="keyword")
    ledger.issue(attempt, expires)
    assert not ledger.consume_formal_attempt(attempt, expires + timedelta(seconds=1))
    assert ledger.consume_formal_attempt(attempt, expires)
    assert not ledger.consume_formal_attempt(attempt, expires)
