"""Canonical byte layouts for formal authorization scopes and ledger bindings."""

from dataclasses import asdict

from benchmarks.compare_intent_runs import SCHEDULE, TrustRequest, _index_document
from benchmarks.formal_attempt_store import ClaimError, json_bytes
from benchmarks.formal_intent_run import PROTOCOL_SHA256, matches
from benchmarks.score_intents import APPROVED_SHA256


SINGLE_DEVELOPER_SCOPE = "single_developer_v1"


def formal_initial_index(grant, calibration):
    reference = {"path": f"calibration/{grant.session_id}-v1.json",
                 "sha256": calibration.sha256, "size_bytes": len(calibration.payload)}
    index = {
        "schema_version": 1, "origin": "formal_execution", "session_id": grant.session_id,
        "protocol_sha256": PROTOCOL_SHA256, "dataset_sha256": APPROVED_SHA256,
        "execution_commit": grant.execution_commit, "authorization_id": grant.authorization_id,
        "calibration": reference, "events": [],
    }
    if grant.mapping_supplement_sha256 is not None or grant.mapping_proposal_sha256 is not None:
        index["mapping_binding"] = {
            "supplement_sha256": grant.mapping_supplement_sha256,
            "proposal_sha256": grant.mapping_proposal_sha256,
        }
    return _index_document(json_bytes(index))


def formal_session_scope_bytes(initial_index, *, environment, runtime_hashes):
    """Serialize the initial index and, when supplied, its protected runtime scope."""
    if runtime_hashes is None:
        return json_bytes(initial_index)
    return json_bytes({
        "index": initial_index, "schedule": SCHEDULE,
        "environment": environment, "runtime_hashes": runtime_hashes,
    })


def formal_attempt_scope_bytes(index, *, context, grant, before):
    """Serialize the exact event prefix with the context, grant document and preflight."""
    return json_bytes({**index, "scope": {"context": context, "grant": grant, "before": before}})


def authority_binding_bytes(request):
    """Validate a TrustRequest and serialize its existing ledger binding."""
    if (not isinstance(request, TrustRequest)
            or not matches(r"[0-9a-f]{40}", request.execution_commit)
            or not matches(r"[0-9a-f]{64}", request.index_sha256)
            or not all(matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)
                       for value in (request.session_id, request.authorization_id, request.item_id))
            or (request.slot_id is not None
                and not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", request.slot_id))
            or ((request.mapping_supplement_sha256 is not None or request.mapping_proposal_sha256 is not None)
                and not all(matches(r"[0-9a-f]{64}", digest) for digest in
                            (request.mapping_supplement_sha256, request.mapping_proposal_sha256)))
            or not request.artifacts
            or not all(isinstance(path, str) and path and matches(r"[0-9a-f]{64}", digest)
                       for path, digest in request.artifacts)):
        raise ClaimError("Invalid authority binding.")
    value = asdict(request)
    # Preserve existing unsupplemented grant/review identities in issued ledgers.
    if request.mapping_supplement_sha256 is None:
        del value["mapping_supplement_sha256"]
        del value["mapping_proposal_sha256"]
    return json_bytes(value)
