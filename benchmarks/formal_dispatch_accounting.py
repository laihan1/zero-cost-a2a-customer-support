"""Reconcile the completed local schedule against protected dispatch evidence."""

from itertools import chain
import json
from math import isfinite

from benchmarks import compare_intent_runs as comparison
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256


def _require(condition, detail):
    if not condition:
        raise ClaimError(f"Protected dispatch accounting: {detail}")


def _grants(document, ledger, attempts, session_binding):
    session = document["session_id"]
    authorization = document["authorization_id"]
    grants = {grant["id"]: grant for grant in ledger["grants"]}
    _require(ledger["excluded_from_formal_review"] and tuple(ledger["registered_grant"] or ()) == (authorization,)
             and len(ledger["grants"]) == len(grants) == 6
             and all(grant["consumed"] for grant in grants.values())
             and set(grants) == {authorization, *(event["authorization_id"] for event in attempts)}
             and grants[authorization]["binding"] == session_binding,
             "session registration or consumed grants differ from the completed schedule")
    for event in attempts:
        binding = grants[event["authorization_id"]]["binding"]
        expected = {
            "kind": "attempt_execution_authorization", "session_id": session,
            "execution_commit": document["execution_commit"], "authorization_id": event["authorization_id"],
            "item_id": event["attempt_id"], "slot_id": event["slot_id"],
        }
        _require(all(binding.get(key) == value for key, value in expected.items()),
                 f"{event['slot_id']} consumed grant binding mismatch")
    _require([tuple(row) for row in ledger["cold_admissions"]] == [(slot,) for slot in comparison.COLD_IDS],
             "cold admissions differ from the six scheduled cold slots")
    actual_claims = {row["attempt"]: row for row in ledger["attempts"]}
    _require(len(ledger["attempts"]) == len(actual_claims) == len(attempts)
             and all(actual_claims.get(event["attempt_id"]) == {
                 "attempt": event["attempt_id"], "slot": event["slot_id"],
                 "authorization_id": event["authorization_id"], "state": "final",
             } for event in attempts), "final claims differ from the scheduled attempts")


def _classifications(attempts, journal, case_ids):
    kinds = {"permit_issued", "dispatch_intent", "dispatch", "outcome", "finish_ack", "stop"}
    events = iter(row for row in journal if row["kind"] in kinds)
    permits = set()
    counts = {}
    for attempt in attempts:
        slot = attempt["slot_id"]
        llm = slot in comparison.SLOTS

        def take(kind):
            event = next(events, None)
            _require(event is not None and event["kind"] == kind and event["attempt"] == attempt["attempt_id"],
                     f"{slot} expected {kind} in its protected journal")
            return event["data"]

        dispatches = inference = 0
        for sequence, case_id in enumerate(case_ids, 1):
            permit = take("permit_issued") if llm else None
            intent = take("dispatch_intent") if llm else None
            dispatch = take("dispatch")
            receipt = take("outcome")
            target = {"sequence": sequence, "case_id": case_id, "permit_id": dispatch.get("permit_id")}
            permit_id = target["permit_id"]
            _require(type(dispatch.get("sequence")) is int and isinstance(permit_id, str)
                     and bool(permit_id) and permit_id not in permits
                     and {key: receipt.get(key) for key in target} == target,
                     f"{slot} case {sequence} has an invalid dispatch or outcome identity")
            if llm:
                authorization_time = dispatch.get("authorized_monotonic")
                issued = permit.get("authorized_monotonic")
                _require(intent == target and permit == {**target, "authorized_monotonic": issued}
                         and dispatch == {**target, "authorized_monotonic": authorization_time}
                         and type(issued) in (int, float) and type(authorization_time) in (int, float)
                         and isfinite(issued) and isfinite(authorization_time) and 0 <= issued <= authorization_time,
                         f"{slot} case {sequence} lacks a matching inference permit and handoff")
                inference += 1
            else:
                _require(dispatch == target, f"{slot} case {sequence} carries unexpected inference attribution")
            permits.add(permit_id)
            dispatches += 1
        _require(take("finish_ack") == {"attempted": comparison.CASE_COUNT},
                 f"{slot} has an invalid completion acknowledgment")
        counts[slot] = {"classification_dispatches": dispatches, "inference_requests": inference}
    _require(next(events, None) is None, "unexpected journal dispatch, permit, outcome or stop")
    return counts


def _probes(document, inventory):
    session = document["session_id"]
    expected_paths = set()
    cold = warmups = 0

    def verify(ref, context, model, sequence, rank, probe_id, attempt_id, kind):
        raw = inventory.readers["raw"]
        probe = comparison._strict_json(inventory.recheck(raw, ref, probe_id), probe_id)
        dispatch = {"context": context, "model": model, "rank": rank, "sequence": sequence}
        identity = {"session_id": session, "probe_id": probe_id, "attempt_id": attempt_id,
                    "kind": kind, "candidate": comparison._model(model)}
        log = inventory.recheck(raw, probe["producer_log"], probe_id)
        _require(all(probe.get(key) == value for key, value in identity.items())
                 and comparison._strict_json(log, probe_id) == dispatch
                 and json_bytes(json.loads(log)) == log,
                 f"{probe_id} does not match its scheduled dispatch")
        records = {}
        for record_kind in ("dispatch", "outcome"):
            name = f"formal-probe-{record_kind}-{sha256(log)}.json"
            expected_paths.add(name)
            record = comparison._strict_json(inventory.read(name), name)
            _require(record.get("origin") == "authority_native_runner" and record.get("context") == dispatch,
                     f"{probe_id} protected {record_kind} identity mismatch")
            records[record_kind] = record["observation"]
        outcome = records["outcome"]["outcome"]
        published_outcome = {key: value for key, value in probe.items()
                             if key not in {*identity, "schema_version", "message", "expected_intent", "producer_log"}}
        _require(outcome == published_outcome and outcome.get("completion") == "confirmed"
                 and records["outcome"]["stop_reason"] is None,
                 f"{probe_id} lacks a matching confirmed outcome")

    for sequence, event in enumerate(document["events"]):
        slot = event["slot_id"]
        if event["kind"] == "cold":
            model = comparison.COLD_MODELS[comparison.COLD_IDS.index(slot)]
            verify(event["evidence"], {"session_id": session}, model, sequence, 1, slot, None, "cold")
            cold += 1
        elif slot in comparison.SLOTS:
            raw = inventory.readers["raw"]
            manifest = comparison._strict_json(inventory.recheck(raw, event["manifest"], slot), slot)
            context = manifest["context"]
            attempt = event["attempt_id"]
            _require(all(context.get(key) == value for key, value in {
                "session_id": session, "slot_id": slot, "attempt_id": attempt,
                "candidate": comparison._model(comparison.SLOTS[slot]),
            }.items()), f"{slot} warm-up context does not match the attempt")
            for rank, ref in enumerate(event["warmups"], 1):
                verify(ref, context, comparison.SLOTS[slot], sequence, rank,
                       f"{attempt}-warmup-{rank}", attempt, "warmup")
                warmups += 1
    native = inventory.readers["native"]
    for path in chain(native.root.glob("formal-probe-dispatch-*.json"),
                      native.root.glob("formal-probe-outcome-*.json")):
        if path.name in expected_paths:
            continue
        record = comparison._strict_json(native.read(path.name), path.name)
        _require(record["context"]["context"]["session_id"] != session,
                 f"unexpected protected probe record {path.name}")
    return cold, warmups


def completed_dispatch_accounting(document, ledger, inventory, case_ids, session_binding):
    """Count journal handoffs and protected probe dispatches independently."""
    attempts = [event for event in document["events"] if event["kind"] == "attempt"]
    _require(tuple(event["slot_id"] for event in attempts) == (comparison.KEYWORD, *comparison.SLOTS)
             and all(event["replacement"] is None for event in attempts)
             and len(case_ids) == comparison.CASE_COUNT, "invalid classification schedule")
    _grants(document, ledger, attempts, session_binding)
    slots = _classifications(attempts, ledger["dispatch_journal"], case_ids)
    cold, warmups = _probes(document, inventory)
    dispatches = sum(slot["classification_dispatches"] for slot in slots.values())
    llm = sum(slot["inference_requests"] for slot in slots.values())
    _require((dispatches, llm, cold, warmups) == (1000, 800, 6, 12) and llm + cold + warmups == 818,
             "completed schedule differs from the frozen inference budget")
    return {"slots": slots, "classification_dispatches": dispatches, "cold_probes": cold,
            "warmups": warmups, "inference_requests": llm + cold + warmups}
