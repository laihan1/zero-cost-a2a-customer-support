from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from benchmarks import compare_intent_runs as comparison
from benchmarks import formal_authority_entrypoint as entry
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_launcher import FormalIndexProducer, seal_formal_evidence
from benchmarks.formal_scope import SINGLE_DEVELOPER_SCOPE, formal_initial_index, formal_session_scope_bytes
from test_formal_session import calibrated


def expiry():
    return datetime.now(UTC) + timedelta(hours=8)


def approval(prompt, seconds):
    assert seconds == entry.CONFIRM_SECONDS
    return prompt.split("type ", 1)[1].split(" to authorize", 1)[0]


@pytest.mark.parametrize(("action", "status"), [
    ("wrong digest", "refused"), ("timeout", "expired"), ("absent", "confirmation_unavailable"),
    ("drift", "freshness_rejected"),
])
def test_owner_decision_fails_closed_and_preserves_scope(tmp_path, monkeypatch, action, status):
    moment = 0

    def respond(prompt, seconds):
        nonlocal moment
        if action == "timeout":
            moment = seconds
        if action == "absent":
            return None
        return "APPROVE wrong" if action == "wrong digest" else approval(prompt, seconds)

    def recheck():
        assert action == "drift"
        raise ClaimError("preflight drift")

    monkeypatch.setattr(entry, "monotonic", lambda: moment)
    payload = {"scope_sha256": "a" * 64}
    with pytest.raises(ClaimError):
        entry.confirm_owner(tmp_path, "attempt", payload, expiry(), recheck, prompt=respond)
    assert (tmp_path / "attempt-scope.json").read_bytes() == json_bytes(payload)
    expected = json.loads((tmp_path / "attempt-decision.json").read_bytes())
    assert expected["outcome"] == status and expected["scope_sha256"] == sha256(json_bytes(payload))


def test_expired_owner_scope_does_not_prompt(tmp_path):
    with pytest.raises(ClaimError, match="expired"):
        entry.confirm_owner(tmp_path, "session", {}, datetime.now(UTC), lambda: None,
                            prompt=lambda *_: pytest.fail("Expired request was presented"))


def test_plan_is_deterministic_and_binds_model_store(tmp_path, monkeypatch, calibrated):
    root = tmp_path.resolve()
    protected = root / "protected"
    raw = root / "raw" / "one"
    runtime = root / "trusted" / "runtime"
    for path in (protected / "approval", protected / "proposal", raw, runtime):
        path.mkdir(parents=True)
    for path in (protected / "authority.sqlite3", protected / "frozen.json"):
        path.touch()
    (protected / "proposal/applicability.json").write_bytes(json_bytes({"expires_at_utc": expiry().isoformat()}))
    monkeypatch.setattr(entry, "ROOT", root)
    monkeypatch.setattr(entry, "load_calibration", lambda _: calibrated)
    config = {"runtime": str(runtime), "ledger": str(protected / "authority.sqlite3"), "results": str(raw),
              "calibration": str(protected / "frozen.json"), "mapping_approval": str(protected / "approval"),
              "mapping_proposal": str(protected / "proposal"), "mapping_approval_sha256": "b" * 64,
              "mapping_supplement_sha256": "c" * 64, "mapping_proposal_sha256": "d" * 64,
              "ledger_sha256": "e" * 64, "expires_at_utc": expiry().isoformat(), "runtime_hashes": {},
              "python": "3.13.15", "dependencies": {}, "session_id": "local-test", "authorization_id": "grant-test",
              "execution_commit": "a" * 40,
              "service_settings": {"ollama_model_store_identity": {"device": 1, "inode": 2},
                                   "ollama_model_store": str(root / "trusted/models")}}
    plan = entry.OperatingPlan(config)
    assert json_bytes(plan.document) == json_bytes(entry.OperatingPlan(config).document)
    assert plan.document["budget"] == dict(keyword=200, cold=6, warmup=12, classification=800, inference=818)
    assert tuple(plan.document["scope"]["schedule"]) == comparison.SCHEDULE
    assert plan.document["model_management"] == []
    assert plan.settings["acceptance_scope"] == SINGLE_DEVELOPER_SCOPE
    assert not list(raw.iterdir())
    changed = {**config, "service_settings": {**config["service_settings"],
                                             "ollama_model_store_identity": {"device": 1, "inode": 3}}}
    assert entry.OperatingPlan(changed).request.index_sha256 != plan.request.index_sha256


def test_five_attempt_bindings_require_explicit_confirmation(tmp_path, monkeypatch):
    grants = []
    decisions = []
    time = expiry()
    session = SimpleNamespace(
        grant=SimpleNamespace(session_id="owner-test", execution_commit="a" * 40,
                              mapping_supplement_sha256="b" * 64, mapping_proposal_sha256="c" * 64),
        calibration=SimpleNamespace(sha256="d" * 64), calibration_path="calibration/owner-test-v1.json",
        index={"events": []}, blocked=False, ledger=SimpleNamespace(issue=lambda request, _: grants.append(request)),
    )
    identity = comparison.ProcessIdentity(42, datetime.now(UTC).isoformat(), 1)
    plan = SimpleNamespace(expires=time, fresh=lambda **_: SimpleNamespace(identity=identity))
    actual = entry.confirm_owner

    def confirm(*args):
        decisions.append(args[1])
        return actual(*args, prompt=approval)

    monkeypatch.setattr(entry, "confirm_owner", confirm)
    approve = entry._attempt_approver(plan, session, tmp_path, "e" * 64)
    for slot in (comparison.KEYWORD, *entry.formal.SLOTS):
        model = entry.formal.SLOTS.get(slot)
        snapshot = {"candidate": comparison._model(model), "server": asdict(identity),
                    "effective_config": {**entry.formal.FIXED_SETTINGS, "model": model} if model else None}
        context, grant = approve(slot, snapshot)
        assert context["slot_id"] == slot and grant.context_sha256 == sha256(json_bytes(context))
        assert json.loads((tmp_path / f"{slot}-scope.json").read_bytes())["scope"]["scope"]["before"] == snapshot
        session.index["events"].append({"slot_id": slot})
    assert decisions == [comparison.KEYWORD, *entry.formal.SLOTS]
    assert [grant.slot_id for grant in grants] == decisions
    with pytest.raises(ClaimError, match="extra or out-of-order"):
        approve("keyword", snapshot)


def test_changed_event_prefix_cannot_issue_grant(tmp_path, monkeypatch):
    session = SimpleNamespace(
        grant=SimpleNamespace(session_id="owner-test", execution_commit="a" * 40,
                              mapping_supplement_sha256="b" * 64, mapping_proposal_sha256="c" * 64),
        calibration=SimpleNamespace(sha256="d" * 64), calibration_path="calibration/owner-test-v1.json",
        index={"events": []}, blocked=False,
        ledger=SimpleNamespace(issue=lambda *_: pytest.fail("A changed scope cannot issue a grant")),
    )
    plan = SimpleNamespace(expires=expiry(), fresh=lambda **_: None)
    actual = entry.confirm_owner

    def respond(prompt, seconds):
        session.index["events"].append({"slot_id": "unexpected"})
        return approval(prompt, seconds)

    monkeypatch.setattr(entry, "confirm_owner", lambda *args: actual(*args, prompt=respond))
    with pytest.raises(ClaimError, match="scope changed"):
        entry._attempt_approver(plan, session, tmp_path, "e" * 64)(
            "keyword", {"candidate": None, "effective_config": None},
        )


def test_plan_substitution_and_refusal_never_open_ledger(tmp_path, monkeypatch):
    results = tmp_path / "raw"
    protected = tmp_path / "protected"
    results.mkdir()
    protected.mkdir()
    plan = SimpleNamespace(document={"scope": "fixture"}, protected=protected, results=results,
                           request=SimpleNamespace(session_id="test"), expires=expiry(), fresh=lambda **_: None)
    monkeypatch.setattr(entry, "_check_output_paths", lambda *_: None)
    monkeypatch.setattr(entry, "AuthorityLedger", lambda *_: pytest.fail("Ledger opened without approval"))
    monkeypatch.setattr(entry, "_runner_password", lambda: pytest.fail("Credential requested before approval"))
    actual = entry.confirm_owner
    monkeypatch.setattr(entry, "confirm_owner", lambda *args: actual(*args, prompt=lambda *_: "NO"))
    with pytest.raises(ClaimError, match="digest"):
        entry.run(plan, expected_plan_sha256="f" * 64)
    assert not list(protected.iterdir())
    with pytest.raises(ClaimError, match="refused"):
        entry.run(plan, expected_plan_sha256=sha256(json_bytes(plan.document)))
    package = json.loads((entry._package_directory(protected, "test") / "package.json").read_bytes())
    assert package["formal_recommendation"] is None and package["schedule_state"] == "incomplete"
    assert {row["path"] for row in package["artifacts"]} == {"session-decision.json", "session-scope.json"}
    with pytest.raises(FileExistsError):
        entry.run(plan, expected_plan_sha256=sha256(json_bytes(plan.document)))


def test_windows_nested_evidence_path_budget_reserves_before_authorization():
    if entry.os.name != "nt":
        pytest.skip("Windows path budget")
    protected = Path("C:/A2A-Benchmark/protected")
    raw = Path("C:/A2A-Benchmark/raw/benchmark-" + "a" * 32)
    short = SimpleNamespace(protected=protected, results=raw, request=SimpleNamespace(session_id="session-test"))
    long = SimpleNamespace(protected=protected, results=raw, request=SimpleNamespace(session_id="a" * 128))
    assert entry._package_directory(protected, short.request.session_id).parent == protected
    assert len(entry._package_directory(protected, long.request.session_id).name) == 23
    assert entry._package_directory(protected, "a" * 128) != entry._package_directory(protected, "b" * 128)
    with pytest.MonkeyPatch.context() as monkeypatch:
        # This is path planning only, with no access to the production root.
        monkeypatch.setattr(entry, "_path", lambda path, *_args, **_kwargs: path)
        entry._check_output_paths(short, entry._package_directory(protected, short.request.session_id))
        with pytest.raises(ClaimError, match="Windows evidence path"):
            entry._check_output_paths(long, entry._package_directory(protected, long.request.session_id))


def test_runner_password_rejects_echo_fallback(monkeypatch, capsys):
    import warnings

    monkeypatch.setattr(entry.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(entry, "getpass", lambda _: warnings.warn("fallback", entry.GetPassWarning))
    with pytest.raises(entry.GetPassWarning):
        entry._runner_password()
    monkeypatch.setattr(entry, "getpass", lambda _: "fixture-password")
    assert entry._runner_password() == "fixture-password"
    assert "fixture-password" not in capsys.readouterr().out


def test_local_scope_is_durably_excluded_from_formal_review_and_archive(tmp_path, calibrated):
    protected, raw = tmp_path / "protected", tmp_path / "raw"
    protected.mkdir()
    raw.mkdir()
    ledger = AuthorityLedger(protected)
    environment = {"service_settings": {"acceptance_scope": SINGLE_DEVELOPER_SCOPE}}
    request = comparison.TrustRequest(
        "execution_authorization", "owner-test", "a" * 40, "grant-test", "owner-test", "0" * 64,
        (("calibration/owner-test-v1.json", calibrated.sha256),),
        mapping_supplement_sha256="b" * 64, mapping_proposal_sha256="c" * 64,
    )
    index = formal_initial_index(request, calibrated)
    request = replace(request, index_sha256=sha256(
        formal_session_scope_bytes(index, environment=environment, runtime_hashes={}),
    ))
    ledger.issue(request, expiry())
    producer = FormalIndexProducer(
        ledger, raw, request, calibrated, environment=environment, runtime_hashes={},
        mapping_verifier=lambda binding, _: {**binding, "execution_authorized": False},
    )
    path = producer.publish_index([])
    reopened = AuthorityLedger(protected)
    assert reopened.native_session_registered(request.session_id, request.authorization_id)
    assert not reopened.is_isolated(request.session_id)  # Native monitoring can still collect.
    assert reopened.excludes_formal_review(request.session_id)
    assert reopened.formal_grant_covers(request, datetime.now(UTC))
    assert not reopened.consume_formal_session(request)
    review = replace(request, kind="session_authorization", index_sha256=sha256(path.read_bytes()))
    with pytest.raises(ClaimError, match="Isolated"):
        reopened.record_review(review, "fake.json", "a" * 64)
    assert not reopened.verify_review(review)
    with pytest.raises(ClaimError, match="recorded this session as isolated"):
        seal_formal_evidence(reopened, raw, path.name, expected_index_sha256=review.index_sha256)


def test_synthetic_or_incomplete_index_cannot_claim_completed_local_run(tmp_path):
    plan = SimpleNamespace(results=tmp_path, request=SimpleNamespace(session_id="owner-test"))
    (tmp_path / "index.json").write_text('{"origin":"isolated_offline_verification"}', encoding="utf-8")
    with pytest.raises(comparison.EvidenceError):
        entry._validate_completed_run(plan, Path("index.json"))
