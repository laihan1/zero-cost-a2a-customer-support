"""Canonical byte layouts for formal authorization scopes and ledger bindings."""

from dataclasses import asdict

from benchmarks.compare_intent_runs import SCHEDULE, TrustRequest
from benchmarks.formal_attempt_store import ClaimError, json_bytes
from benchmarks.formal_intent_run import matches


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
