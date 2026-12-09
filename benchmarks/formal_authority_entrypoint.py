"""Owner-approved local execution. This entrypoint cannot issue a formal review."""

import argparse
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from getpass import GetPassWarning, getpass
from hashlib import file_digest
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from time import monotonic, sleep
from uuid import uuid4
import warnings

from benchmarks import compare_intent_runs as comparison
from benchmarks import formal_authority_native as native
from benchmarks import formal_intent_run as formal
from benchmarks import run_intent_benchmark as runner
from benchmarks.formal_attempt_store import ClaimError, OfflineGrant, json_bytes, publish, sha256
from benchmarks.formal_authority import AuthorityLedger
from benchmarks.formal_authority_operator import verify_listener_model_store
from benchmarks.formal_calibration import load_calibration
from benchmarks.formal_completion_observation import _matches_model, _native_observation, _ollama_model_metadata
from benchmarks.formal_dispatch_accounting import completed_dispatch_accounting
from benchmarks.formal_execution import ProtectedSession
from benchmarks.formal_gpu_mapping import protected_mapping_verifier
from benchmarks.formal_launcher import _verify_native_attempts
from benchmarks.formal_local_evidence import ArtifactIntegrityError, ArtifactInventory
from benchmarks.formal_scope import (
    SINGLE_DEVELOPER_SCOPE, authority_binding_bytes, formal_attempt_scope_bytes,
    formal_initial_index, formal_session_scope_bytes,
)
from benchmarks.formal_windows_runner import WindowsRunner, _windows_tcp_rows, loopback_listener_pid
from benchmarks.score_intents import APPROVED_SHA256


ROOT = Path("C:/A2A-Benchmark")
DESIGNATION = "Single-Developer Local LLM Benchmark — Protocol v1.0 Measurement Design, Without Independent Human Review"
CONFIRM_SECONDS = 120  # Allow inspection of the exact scope, then require a fresh run on timeout.
NONRESIDENCY_SECONDS = 660  # Frozen ten-minute keep-alive plus sixty seconds for observation.
MAX_INFERENCE = 818
LIMITATIONS = (
    "Project Owner and Authority are the same human; local administrators can bypass local controls.",
    "AI-assisted technical verification is not independent human review or identity authentication.",
    "Diagnostic-induced and natural 15-second live timeout drain are unverified.",
    "Active-inference /api/ps timing and cross-process session resumption are unverified.",
    "Actual inference-process termination is disabled.",
)
RUNTIME_INPUTS = {
    "python.exe", "python313._pth", "authority.sid", "git/cmd/git.exe",
    "app/benchmarks/formal_worker.py", "app/benchmarks/formal_authority_entrypoint.py",
    "app/benchmarks/formal_authority_native.py",
}


def _require(condition, message):
    if not condition:
        raise ClaimError(message)


def _path(value, boundary, *, directory=False):
    path = Path(value)
    _require(path.is_absolute() and path.is_relative_to(boundary) and path.resolve(strict=True) == path,
             "Authority input is outside its approved boundary or redirects.")
    for part in (path, *path.parents):
        info = part.lstat()
        _require(not stat.S_ISLNK(info.st_mode) and
                 not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                 "Authority input contains a reparse point.")
    _require(path.is_dir() if directory else path.is_file(), "Authority input has the wrong path type.")
    return path


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _utc(value):
    try:
        time = datetime.fromisoformat(value)
        _require(time.utcoffset() == timedelta(0), "Authorization expiry must use UTC.")
        return time
    except (TypeError, ValueError) as exc:
        raise ClaimError("Invalid authorization timestamp.") from exc


def _read(path, label):
    with path.open("rb") as stream:
        payload = stream.read(4 * 1024 * 1024 + 1)
    _require(len(payload) <= 4 * 1024 * 1024, "Authority input exceeds its size limit.")
    comparison._strict_json(payload, label)
    return json.loads(payload)


def _console_confirmation(prompt, seconds):
    """Obtain a bounded console response without leaving a background reader."""
    import msvcrt

    _require(sys.stdin.isatty() and sys.stdout.isatty(), "An interactive Authority console is required.")
    # Reject typeahead so an earlier response cannot authorize a later attempt.
    while msvcrt.kbhit():
        msvcrt.getwch()
    print(prompt, flush=True)
    end = monotonic() + seconds
    value = []
    while monotonic() < end:
        if not msvcrt.kbhit():
            sleep(0.05)
            continue
        char = msvcrt.getwch()
        if char == "\r":
            print(flush=True)
            return "".join(value)
        if char == "\x03":
            raise KeyboardInterrupt
        if char == "\b":
            if value:
                value.pop()
                print("\b \b", end="", flush=True)
        elif char.isascii() and char.isprintable() and len(value) < 80:
            value.append(char)
            print(char, end="", flush=True)
        else:
            return None
    print(flush=True)
    return None


def _runner_password():
    _require(sys.stdin.isatty(), "Runner credentials require an interactive console.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Password for local a2a_runner: ")
    _require(bool(password), "Runner password was not provided.")
    return password


def confirm_owner(evidence, name, payload, expires, revalidate, *, prompt=_console_confirmation):
    """Record the exact proposed scope and one Owner decision before issuance."""
    data = json_bytes(payload)
    digest = sha256(data)
    publish(evidence / f"{name}-scope.json", data)
    print(data.decode("utf-8"), end="", flush=True)
    started = monotonic()
    outcome = "interrupted"
    try:
        _require(datetime.now(UTC) < expires, "Owner confirmation scope expired.")
        answer = prompt(f"Project Owner: type APPROVE {digest} to authorize this scope.", CONFIRM_SECONDS)
        if monotonic() - started >= CONFIRM_SECONDS or datetime.now(UTC) >= expires:
            outcome = "expired"
        elif answer != f"APPROVE {digest}":
            outcome = "refused" if answer is not None else "confirmation_unavailable"
        else:
            outcome = "freshness_rejected"
            revalidate()
            outcome = ("approved" if monotonic() - started < CONFIRM_SECONDS and datetime.now(UTC) < expires
                       else "expired")
    finally:
        publish(evidence / f"{name}-decision.json", json_bytes({
            "scope_sha256": digest, "outcome": outcome,
            "recorded_at_utc": datetime.now(UTC).isoformat(), "identity": "project_owner_self_attested",
        }))
    _require(outcome == "approved", f"Owner authorization {outcome}.")
    return digest


class OperatingPlan:
    def __init__(self, config):
        self.config = config
        self.runtime = _path(config["runtime"], ROOT / "trusted", directory=True)
        self.protected = ROOT / "protected"
        self.ledger = _path(config["ledger"], self.protected)
        self.results = _path(config["results"], ROOT / "raw", directory=True)
        _require(self.ledger == self.protected / "authority.sqlite3", "Unexpected Authority ledger.")
        _require(self.results != ROOT / "raw" and not any(self.results.iterdir()),
                 "The session requires a dedicated, empty results directory.")
        self.calibration_path = _path(config["calibration"], self.protected)
        self.calibration = load_calibration(self.calibration_path)
        self.approval = _path(config["mapping_approval"], self.protected, directory=True)
        self.proposal = _path(config["mapping_proposal"], self.protected, directory=True)
        self.proposal_record = _read(self.proposal / "applicability.json", "mapping proposal")
        self.expires = _utc(config["expires_at_utc"])
        self.runtime_hashes = config["runtime_hashes"]
        self.settings = dict(config["service_settings"])
        self.settings.update(
            acceptance_scope=SINGLE_DEVELOPER_SCOPE, ledger=str(self.ledger), results=str(self.results),
            ledger_preissue_sha256=config["ledger_sha256"], authorization_expires_at_utc=config["expires_at_utc"],
            model_management="passive_wait_only", inference_budget=MAX_INFERENCE,
            mapping_approval_sha256=config["mapping_approval_sha256"],
            authority_plan_metadata_sha256=sha256(json_bytes({
                "approval": str(self.approval), "proposal": str(self.proposal),
                "calibration": str(self.calibration_path),
            })),
        )
        self.mapping = protected_mapping_verifier(
            self.approval, self.proposal, approval_sha256=config["mapping_approval_sha256"],
            supplement_sha256=config["mapping_supplement_sha256"],
            proposal_sha256=config["mapping_proposal_sha256"], observe_current=self.observe_current,
        )
        self.binding = {"supplement_sha256": config["mapping_supplement_sha256"],
                        "proposal_sha256": config["mapping_proposal_sha256"]}
        self.environment = {"host": self.calibration.host, "python": config["python"],
                            "dependencies": config["dependencies"], "service_settings": self.settings}
        session = config["session_id"]
        request = comparison.TrustRequest(
            "execution_authorization", session, config["execution_commit"], config["authorization_id"],
            session, "0" * 64, ((f"calibration/{session}-v1.json", self.calibration.sha256),),
            mapping_supplement_sha256=self.binding["supplement_sha256"],
            mapping_proposal_sha256=self.binding["proposal_sha256"],
        )
        authority_binding_bytes(request)
        index = formal_initial_index(request, self.calibration)
        scope = formal_session_scope_bytes(index, environment=self.environment, runtime_hashes=self.runtime_hashes)
        self.request = replace(request, index_sha256=sha256(scope))
        self.document = {
            "designation": DESIGNATION, "purpose": "owner_session_authorization",
            "scope": json.loads(scope), "scope_sha256": sha256(scope),
            "request": asdict(self.request), "request_binding_sha256": sha256(authority_binding_bytes(self.request)),
            "expires_at_utc": config["expires_at_utc"], "mapping_expires_at_utc": self.proposal_record["expires_at_utc"],
            "calibration_path": str(self.calibration_path), "mapping_approval_path": str(self.approval),
            "mapping_proposal_path": str(self.proposal),
            "cold_model_order": comparison.COLD_MODELS, "formal_model_order": list(formal.SLOTS.values()),
            "budget": {"keyword": 200, "cold": 6, "warmup": 12, "classification": 800, "inference": MAX_INFERENCE},
            "model_management": [], "limitations": LIMITATIONS,
        }

    def observe_current(self):
        current = native.observe_current(self.proposal_record)
        frozen = comparison._strict_json(self.calibration.payload, "calibration")["hardware_environment"]
        _require(current["power"] == frozen["power"] and current["cpu"].strip() == frozen["cpu"]["Name"].strip()
                 and current["os"] == frozen["os"], "Host or power plan drift.")
        return current

    def _trusted_runtime(self):
        _require(os.name == "nt" and sys.flags.isolated and sys.dont_write_bytecode
                 and Path(sys.executable).resolve() == self.runtime / "python.exe"
                 and runner.REPO_ROOT == self.runtime / "app", "Use the protected Python checkout with -I -B.")
        _require(sys.version.split()[0] == self.config["python"].split()[0], "Authority Python version drift.")
        _require(RUNTIME_INPUTS <= self.runtime_hashes.keys(), "Protected runtime hashes are incomplete.")
        for relative, expected in self.runtime_hashes.items():
            path = _path(self.runtime / relative, self.runtime)
            _require(not Path(relative).is_absolute() and ".." not in Path(relative).parts
                     and _digest(path) == expected, "Protected runtime fingerprint changed.")
        sid = (self.runtime / "authority.sid").read_text(encoding="ascii").strip()
        security = native.powershell(
            "$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
            "$paths=$env:A2A_ARG_0|ConvertFrom-Json;"
            "$trusted=@($sid,'S-1-5-18','S-1-5-32-544');"
            "$runner=(Get-LocalUser a2a_runner).SID.Value;"
            "if(@(Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object {$_.SID.Value -eq $runner}).Count)"
            "{throw 'Runner is an administrator'};"
            "foreach($p in $paths){$a=Get-Acl -LiteralPath $p.path;"
            "if($a.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted)"
            "{throw 'Unexpected Authority input owner'};"
            "foreach($r in $a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])){"
            "if($r.AccessControlType -eq 'Allow' -and $r.IdentityReference.Value -notin $trusted -and"
            " (!$p.runner_read -or $r.IdentityReference.Value -ne $runner -or"
            " ([int]$r.FileSystemRights -band (-bnot 0x1200a9)))){throw 'Unexpected Authority input ACL'}}};"
            "@{sid=$sid}|ConvertTo-Json -Compress",
            json_bytes([
                {"path": str(path), "runner_read": not path.is_relative_to(self.protected)}
                for path in {self.protected, self.ledger, self.runtime, self.runtime.parent, self.approval,
                             self.proposal, self.calibration_path,
                             *(self.runtime / key for key in self.runtime_hashes),
                             *(Path(self.settings[key]) for key in (
                                 "ollama_executable", "inference_executable", "ollama_log",
                                 "ollama_model_store", "sampler_path"))}
            ]).decode("utf-8"),
        )
        _require(security["sid"] == sid, "Use the approved Authority account.")
        git = self.runtime / "git/cmd/git.exe"
        for args, expected in [(("rev-parse", "HEAD"), self.request.execution_commit), (("status", "--porcelain"), "")]:
            result = subprocess.check_output([str(git), "--no-optional-locks", *args],
                                             cwd=self.runtime / "app", timeout=5, text=True).strip()
            _require(result == expected, "Protected checkout changed.")
        _require(_digest(comparison._PROTOCOL) == formal.PROTOCOL_SHA256, "Frozen protocol changed.")
        runner.load_approved_dataset()

    def listener(self):
        pid = loopback_listener_pid(11434)
        with WindowsRunner.existing(pid) as handle:
            observed = _native_observation(handle)
            _require(handle.user_sid() == (self.runtime / "authority.sid").read_text(encoding="ascii").strip(),
                     "Ollama listener no longer belongs to the Authority.")
            _require(asdict(observed) == self.settings["ollama_listener"], "Approved listener identity changed.")
            _require(Path(observed.executable) == Path(self.settings["ollama_executable"]),
                     "Approved listener executable changed.")
            version = _ollama_model_metadata(handle, observed, "/api/version", field="version")
            tags = _ollama_model_metadata(handle, observed, "/api/tags")
            resident = _ollama_model_metadata(handle, observed, "/api/ps")
        frozen = comparison._strict_json(self.calibration.payload, "calibration")["hardware_environment"]
        _require(version == frozen["ollama_version"]["version"] and self.settings["ollama_cli"] == frozen["ollama_cli"],
                 "Ollama version drift.")
        _require(all(sum(_matches_model(tag, model) for tag in tags) == 1 for model in formal.MODELS),
                 "Frozen model metadata changed.")
        return observed, resident

    def fresh(self, *, initial):
        self._trusted_runtime()
        for name in ("ollama_executable", "inference_executable", "sampler_path"):
            boundary = self.protected if name == "sampler_path" else ROOT / "trusted"
            path = _path(self.settings[name], boundary)
            key = "sampler_sha256" if name == "sampler_path" else f"{name}_sha256"
            _require(_digest(path) == self.settings[key], "Service input fingerprint changed.")
        log = _path(self.settings["ollama_log"], self.protected)
        model_root = _path(self.settings["ollama_model_store"], ROOT / "trusted", directory=True)
        store = model_root.stat()
        _require(self.settings["ollama_model_store_identity"] == {"device": store.st_dev, "inode": store.st_ino},
                 "Service model-store identity changed.")
        mapping = self.mapping(self.binding, self.calibration)
        pdh = native.powershell(
            "$paths=@($env:A2A_ARG_0|ConvertFrom-Json);"
            "$r=(Get-Counter -Counter $paths -MaxSamples 2|Select-Object -Last 1).CounterSamples;"
            "@{paths=@($r|ForEach-Object Path);valid=@($r|Where-Object {$_.Status -eq 0 -and "
            "-not [double]::IsNaN($_.CookedValue) -and -not [double]::IsInfinity($_.CookedValue)}).Count}"
            "|ConvertTo-Json -Compress",
            json_bytes(list(mapping["paths"].values())).decode("utf-8"),
        )
        expected = {rf"\\{mapping['host']}{path}".casefold() for path in mapping["paths"].values()}
        _require(pdh["valid"] == len(expected) and {path.casefold() for path in pdh["paths"]} == expected,
                 "Approved PDH counters are unavailable.")
        mapping_expiry = _utc(mapping["expires_at_utc"])
        now = datetime.now(UTC)
        _require(now < self.expires <= mapping_expiry, "Authorization window is invalid.")
        if initial:
            _require(min(mapping_expiry, self.expires) - now >= timedelta(hours=7),
                     "Seven hours of approved validity are required at start.")
            _require(_digest(self.ledger) == self.config["ledger_sha256"] and not any(self.results.iterdir()),
                     "Pre-issuance ledger or results state changed.")
        for state, _, _, _ in self.port_connections():
            _require(state not in (3, 4, 5, 8), "An Ollama connection is active.")
        observed, resident = self.listener()
        _require(not resident, "The expected nonresident boundary changed.")
        self.no_inference_child(observed.identity.pid)
        verify_listener_model_store(log, model_root, observed.identity)
        return observed

    @staticmethod
    def port_connections():
        return [row for row in _windows_tcp_rows(5) if row[1][1] == 11434]

    @staticmethod
    def no_inference_child(pid):
        result = native.powershell(
            "$kids=Get-CimInstance Win32_Process -Filter ('ParentProcessId='+[int]$env:A2A_ARG_0);"
            "@{unexpected=@($kids|Where-Object Name -NotIn @('conhost.exe','OpenConsole.exe')).Count}"
            "|ConvertTo-Json -Compress", pid,
        )
        _require(result["unexpected"] == 0, "The unloaded listener still has an unexpected child.")

    def prepare(self, session, slot, model):
        now = datetime.now(UTC)
        _require(not session.blocked and session.last_end is not None and session.last_end <= now,
                 "Previous request completion is unavailable.")
        deadline = monotonic() + NONRESIDENCY_SECONDS
        while monotonic() < deadline and datetime.now(UTC) < self.expires:
            _require(not any(row[0] in (3, 4, 5, 8) for row in self.port_connections()),
                     "Another Ollama client is active.")
            observed, resident = self.listener()
            if not resident:
                self.no_inference_child(observed.identity.pid)
                self.mapping(self.binding, self.calibration)
                return True
            _require(len(resident) == 1 and any(
                (resident[0].get("name"), resident[0].get("digest")) == (tag, digest)
                for tag, (_, digest) in formal.MODELS.items()
            ), "Unexpected resident model.")
            sleep(2)
        raise ClaimError("Passive wait for nonresidency expired.")


def attempt_request(session, slot, before, expires, *, identity):
    """Build the request the protected session will later consume verbatim."""
    context = {
        "protocol_version": "1.0", "protocol_sha256": formal.PROTOCOL_SHA256,
        "dataset_sha256": APPROVED_SHA256, "execution_commit": session.grant.execution_commit,
        "session_id": session.grant.session_id, "slot_id": slot, "attempt_id": f"attempt-{identity}",
        "candidate": before["candidate"], "effective_config": before["effective_config"],
        "calibration_sha256": session.calibration.sha256, "monitoring_id": f"monitor-{identity}",
        "channel_id": f"channel-{identity}", "expires_at_utc": expires.isoformat(),
    }
    grant = OfflineGrant(f"grant-{identity}", sha256(json_bytes(context)))
    scope = formal_attempt_scope_bytes(session.index, context=context, grant=asdict(grant), before=before)
    request = comparison.TrustRequest(
        "attempt_execution_authorization", context["session_id"], context["execution_commit"],
        grant.authorization_id, context["attempt_id"], sha256(scope),
        ((session.calibration_path, session.calibration.sha256),), slot,
        session.grant.mapping_supplement_sha256, session.grant.mapping_proposal_sha256,
    )
    authority_binding_bytes(request)
    return context, grant, request, scope


def _attempt_approver(plan, session, evidence, session_digest):
    slots = iter((comparison.KEYWORD, *formal.SLOTS))

    def approve(slot, before):
        _require(next(slots, None) == slot, "An extra or out-of-order attempt was requested.")
        snapshot = json_bytes(before)
        context, grant, request, scope = attempt_request(session, slot, before, plan.expires, identity=uuid4().hex)

        def revalidate():
            server = plan.fresh(initial=False)
            _require(json_bytes(before) == snapshot and not session.blocked
                     and (slot == comparison.KEYWORD or before["server"] == asdict(server.identity)),
                     "The approved preflight no longer matches the observed state.")
            _require(sha256(formal_attempt_scope_bytes(
                session.index, context=context, grant=asdict(grant), before=before,
            )) == request.index_sha256, "The attempt scope changed while awaiting confirmation.")

        confirm_owner(evidence, slot, {
            "purpose": "owner_attempt_authorization", "parent_approval_sha256": session_digest,
            "scope": json.loads(scope), "scope_sha256": request.index_sha256,
            "request": asdict(request), "binding_sha256": sha256(authority_binding_bytes(request)),
            "expires_at_utc": plan.expires.isoformat(),
        }, plan.expires, revalidate)
        session.ledger.issue(request, plan.expires)
        return context, grant

    return approve


def _ledger_evidence(plan):
    """Export only this session's records; never copy unrelated ledger rows."""
    session = plan.request.session_id
    with closing(sqlite3.connect(plan.ledger.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id,binding,expires,consumed FROM grants").fetchall()
        grants = [
            {"id": identity, "binding": document, "binding_sha256": sha256(binding),
             "expires": expires, "consumed": consumed}
            for identity, binding, expires, consumed in rows
            if (document := json.loads(binding))["session_id"] == session
        ]
        registered = db.execute("SELECT grant_id FROM formal_sessions WHERE session_id=?", (session,)).fetchone()
        excluded = AuthorityLedger._excludes_formal_review(db, session)
        cold = db.execute("SELECT slot_id FROM admitted_cold_probes WHERE session_id=? ORDER BY slot_id",
                          (session,)).fetchall()
    attempts = []
    journal = []
    path = plan.protected / "attempts.sqlite3"
    if path.exists():
        _path(path, plan.protected)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for attempt, slot, authorization, state in db.execute(
                "SELECT attempt_id,slot_id,authorization_id,state FROM attempts WHERE session_id=?", (session,),
            ):
                attempts.append(dict(attempt=attempt, slot=slot, authorization_id=authorization, state=state))
            journal = [dict(attempt=attempt, time=stamp, kind=kind,
                            data=json.loads(data))
                       for attempt, stamp, kind, data in db.execute(
                           "SELECT e.attempt_id,e.observed_at,e.kind,e.data FROM events e "
                           "JOIN attempts a ON a.attempt_id=e.attempt_id WHERE a.session_id=? ORDER BY e.event_id",
                           (session,),
                       )]
    return {"grants": grants, "registered_grant": registered, "excluded_from_formal_review": bool(excluded),
            "cold_admissions": cold, "attempts": attempts, "dispatch_journal": journal}


def _validate_completed_run(plan, index, *, expected_index=None, inventory=None):
    """Check actual protected native evidence before reporting a completed local run."""
    reader = comparison._Reader(plan.results)
    if expected_index is None:
        association = comparison._index_document(reader.read(index.name))
        raise ArtifactIntegrityError("session index", {"path": index.name},
                                     "The original producer index is unavailable.",
                                     {"session_id": association.get("session_id")})
    ref = {"path": index.name, "size_bytes": len(expected_index), "sha256": sha256(expected_index)}
    data = inventory.add(ref, "session index")
    document = comparison._index_document(data)
    _require(document["origin"] == "formal_execution" and document["session_id"] == plan.request.session_id
             and document["execution_commit"] == plan.request.execution_commit
             and document["authorization_id"] == plan.request.authorization_id
             and tuple(event["slot_id"] for event in document["events"]) == comparison.SCHEDULE,
             "The completed index does not match the authorized local schedule.")
    comparison._Session(reader, document, ref["sha256"], None).schedule()
    inventory.required_documents(document)
    ledger = _ledger_evidence(plan)
    cases, _ = runner.load_approved_dataset()
    try:
        accounting = completed_dispatch_accounting(
            document, ledger, inventory, [case["id"] for case in cases],
            json.loads(authority_binding_bytes(plan.request)),
        )
    except ArtifactIntegrityError:
        raise
    except (ClaimError, comparison.EvidenceError, KeyError, TypeError, AttributeError) as exc:
        raise ArtifactIntegrityError("dispatch accounting for session index", ref, exc) from exc
    try:
        _verify_native_attempts(plan.protected, reader, document, trusted_reader=inventory)
    except ArtifactIntegrityError:
        raise
    except (ClaimError, comparison.EvidenceError, KeyError, TypeError, AttributeError) as exc:
        raise ArtifactIntegrityError("native corroboration for session index", ref, exc) from exc
    inventory.validated_index = index.name
    inventory.validated_ledger = json_bytes(ledger)
    inventory.dispatch_accounting = accounting


def _capture_evidence(plan, evidence, index, failure, *, ledger_opened, inventory=None, integrity_issue=None):
    """Capture the available prefix, even when a slot never reaches publication."""
    problems = [integrity_issue] if integrity_issue is not None else []
    session = plan.request.session_id
    required = {}
    dataset_artifact = None
    if inventory is not None:
        problems.extend(inventory.prefix_problems or ())
        for key, (area, role, ref, observation) in inventory.references.items():
            packaged = inventory.packaged_reference(area, ref)
            required[key] = {**packaged, "role": role, "source_path": ref["path"],
                             "identity_source": "native_observation" if observation else "original_reference"}
            try:
                _path(inventory.readers[area].root / ref["path"], inventory.readers[area].root)
                data = inventory.recheck(inventory.readers[area], ref, role)
                destination = evidence / packaged["path"]
                destination.parent.mkdir(parents=True, exist_ok=True)
                publish(destination, data)
            except ArtifactIntegrityError as exc:
                problems.append(exc.detail)
            except (OSError, ValueError) as exc:
                problems.append({"role": role, "expected": ref,
                                 "observed": {"condition": type(exc).__name__}, "reason": str(exc)})

    def retain(source, boundary, relative):
        if relative.as_posix().casefold() in required:
            return
        try:
            path = _path(source, boundary)
            with path.open("rb") as stream:
                payload = stream.read(64 * 1024 * 1024 + 1)
            _require(len(payload) <= 64 * 1024 * 1024, "Artifact exceeds the local evidence bound.")
            _require(_digest(path) == sha256(payload), "Artifact changed during capture.")
            destination = evidence / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            publish(destination, payload)
        except Exception as exc:
            problems.append({"path": relative.as_posix(), "error": type(exc).__name__})

    for path in sorted(plan.results.rglob("*")):
        if not path.is_dir():
            retain(path, plan.results, Path("raw") / path.relative_to(plan.results))
    if ledger_opened:
        retain(Path(plan.settings["ollama_log"]), plan.protected, Path("native/ollama.log"))
    for path in sorted(plan.protected.glob("formal-*.json")):
        try:
            document = _read(_path(path, plan.protected), "native evidence")
            ctx = document.get("context") or {}
            identity = (document.get("session_id") or ctx.get("session_id")
                        or ctx.get("context", {}).get("session_id")
                        or (document.get("owner") or {}).get("session_id"))
            if identity == session:
                retain(path, plan.protected, Path("native") / path.name)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # A deliberately retained unrelated record must not publish as this session's evidence.
            problems.append({"path": path.name, "error": type(exc).__name__})
    if ledger_opened:
        if index is not None:
            try:
                dataset = runner.DATASET_PATH.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                _require(sha256(dataset) == APPROVED_SHA256, "Frozen Dataset v1 fingerprint changed during capture.")
                name = "intent_cases_v1.json"
                destination = evidence / name
                publish(destination, dataset)
                _require(_digest(destination) == APPROVED_SHA256, "Packaged Dataset v1 fingerprint differs.")
                dataset_artifact = {"path": name, "sha256": APPROVED_SHA256, "size_bytes": len(dataset)}
            except (OSError, ValueError) as exc:
                problems.append({"path": "intent_cases_v1.json", "error": str(exc)})
        try:
            ledger = json_bytes(_ledger_evidence(plan))
            destination = evidence / "ledger-evidence.json"
            publish(destination, ledger)
            if inventory is not None and inventory.validated_ledger is not None:
                _require(ledger == inventory.validated_ledger and _digest(destination) == sha256(ledger),
                         "Protected dispatch evidence changed during capture.")
        except Exception as exc:
            problems.append({"path": "ledger-evidence.json", "error": str(exc)})
    artifacts = []
    for path in sorted(evidence.rglob("*")):
        if path.is_dir():
            continue
        relative = path.relative_to(evidence).as_posix()
        try:
            _path(path, evidence)
            artifacts.append({"path": relative, "sha256": _digest(path), "size_bytes": path.stat().st_size})
        except (OSError, ValueError) as exc:
            problems.append({"path": relative, "error": type(exc).__name__})
    if dataset_artifact is not None and dataset_artifact not in artifacts:
        problems.append({"path": "intent_cases_v1.json", "error": "Packaged dataset differs from the frozen reference."})
    if inventory is not None:
        packaged_reader = comparison._Reader(evidence)
        captured = {artifact["path"]: artifact for artifact in artifacts}
        for entry in required.values():
            ref = {key: entry[key] for key in ("path", "sha256", "size_bytes")}
            try:
                inventory.recheck(packaged_reader, ref, entry["role"])
                if captured.get(ref["path"]) != ref:
                    raise ArtifactIntegrityError(entry["role"], ref, "Package inventory differs from the reference.",
                                                 captured.get(ref["path"]))
            except ArtifactIntegrityError as exc:
                problems.append(exc.detail)
    complete = (index is not None and inventory is not None and inventory.validated_index == index.name
                and not failure and not problems)
    publish(evidence / "package.json", json_bytes({
        "designation": DESIGNATION, "acceptance_scope": SINGLE_DEVELOPER_SCOPE, "session_id": session,
        "formal_recommendation": None, "limitations": LIMITATIONS, "artifacts": artifacts,
        "schedule_state": "completed_local_run" if complete else "incomplete",
        "index": index.name if index else None, "failure": failure, "capture_problems": problems,
        "index_artifact": next((entry for entry in required.values()
                                if entry["role"] == "session index"), None),
        "dataset_artifact": dataset_artifact,
        "required_artifacts": list(required.values()),
        "dispatch_accounting": inventory.dispatch_accounting if complete else None,
    }))
    _require(not problems, "Some artifacts could not be captured; the partial package was retained.")


def _package_directory(protected, session_id):
    return protected / f"sd-{sha256(session_id.encode('ascii'))[:20]}"


def _check_output_paths(plan, evidence):
    _path(plan.protected, plan.protected, directory=True)
    _path(plan.results, plan.results, directory=True)
    if os.name != "nt":
        return
    session = plan.request.session_id
    attempt = "attempt-" + "a" * 32
    slot = max((comparison.KEYWORD, *formal.SLOTS), key=len)
    subtree = Path("formal") / session / slot / attempt
    for root in (plan.results, evidence / "raw"):
        directory = root / subtree
        for path in (directory / f"score-v1-{'a' * 64}.json", directory / ".formal-aaaaaaaa",
                     root / f"{session}-index.json"):
            units = len(str(path).encode("utf-16-le")) // 2
            _require(units < 260, "Planned Windows evidence path exceeds the supported path budget.")


def _recover_prefix(plan, published):
    inventory = ArtifactInventory(plan.results, plan.protected)
    inventory.prefix_problems = []
    if published is None:
        inventory.prefix_problems.append(ArtifactIntegrityError(
            "session index", None, "No authoritative prefix index was published.",
        ).detail)
        return None, inventory
    path, payload = published
    ref = {"path": path.name, "size_bytes": len(payload), "sha256": sha256(payload)}
    if path != plan.results / f"{plan.request.session_id}-index.json":
        inventory.prefix_problems.append(ArtifactIntegrityError(
            "session index", ref, "The producer returned an unexpected index path.",
        ).detail)
        return None, inventory
    data = inventory.add(ref, "session index")
    if data is None:
        return None, inventory
    try:
        document = comparison._index_document(data)
        _require(document["origin"] == "formal_execution" and document["session_id"] == plan.request.session_id
                 and document["execution_commit"] == plan.request.execution_commit
                 and document["authorization_id"] == plan.request.authorization_id,
                 "Prefix index identity differs from the authorized session.")
        comparison._Session(inventory.readers["raw"], document, ref["sha256"], None).schedule()
    except (ClaimError, comparison.EvidenceError) as exc:
        inventory.references.pop(f"raw/{path.name}".casefold(), None)
        inventory.prefix_problems.append(ArtifactIntegrityError("session index", ref, exc).detail)
        return None, inventory
    inventory.required_documents(document, prefix=True)
    return path, inventory


def run(plan, *, expected_plan_sha256):
    _require(sha256(json_bytes(plan.document)) == expected_plan_sha256, "Displayed plan digest does not match.")
    plan.fresh(initial=True)
    evidence = _package_directory(plan.protected, plan.request.session_id)
    _check_output_paths(plan, evidence)
    _require(not (plan.protected / f"single-developer-{plan.request.session_id}").exists(),
             "A legacy evidence reservation already exists.")
    evidence.mkdir()  # Exclusive reservation persists even on refusal or crash.
    index = None
    failure = None
    primary = None
    ledger_opened = False
    inventory = None
    integrity_issue = None
    password = None
    session = None
    try:
        print("Keep other Ollama clients disconnected for the entire session. "
              "Approve only after confirming this exclusive operational window.", flush=True)
        session_digest = confirm_owner(evidence, "session", plan.document, plan.expires,
                                       lambda: plan.fresh(initial=True))
        password = _runner_password()
        plan.fresh(initial=True)
        ledger = AuthorityLedger(plan.protected)
        ledger_opened = True
        ledger.issue(plan.request, plan.expires)
        session = ProtectedSession(
            ledger, plan.results, plan.calibration_path, plan.request, environment=plan.environment,
            runtime=plan.runtime, runtime_hashes=plan.runtime_hashes, mapping_verifier=plan.mapping,
        )
        index = session.run_schedule(
            password=password, attempt_grant=_attempt_approver(plan, session, evidence, session_digest),
            prepare=lambda slot, model: plan.prepare(session, slot, model), observe_current=plan.observe_current,
            approval_root=plan.approval, proposal_root=plan.proposal,
            approval_sha256=plan.config["mapping_approval_sha256"],
            sampler_path=Path(plan.settings["sampler_path"]), sampler_sha256=plan.settings["sampler_sha256"],
        )
        if session.blocked:
            failure = "protected_schedule_stopped"
        else:
            inventory = ArtifactInventory(_path(plan.results, plan.results, directory=True),
                                         _path(plan.protected, plan.protected, directory=True))
            _validate_completed_run(plan, index, expected_index=json_bytes(session.index), inventory=inventory)
    except BaseException as exc:
        primary = exc
        failure = type(exc).__name__
        if isinstance(exc, ArtifactIntegrityError):
            integrity_issue = exc.detail
        raise
    finally:
        password = None
        try:
            if session is not None and inventory is None:
                index, inventory = _recover_prefix(plan, session.producer.published_index)
            _capture_evidence(plan, evidence, index, failure, ledger_opened=ledger_opened,
                              inventory=inventory, integrity_issue=integrity_issue)
        except Exception as exc:
            if primary is None:
                raise
            primary.add_note(f"Evidence capture failed: {type(exc).__name__}")
    _require(failure is None, "Schedule stopped; partial local evidence was retained.")
    return evidence / "package.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--plan-sha256")
    args = parser.parse_args(argv)
    if (args.command == "run") != (args.plan_sha256 is not None):
        parser.error("--plan-sha256 is required only for run.")
    config = _path(args.config, ROOT / "protected")
    plan = OperatingPlan(_read(config, "Authority configuration"))
    if args.command == "plan":
        plan.fresh(initial=True)
        print(json_bytes(plan.document).decode("utf-8"), end="")
        print(f"plan_sha256={sha256(json_bytes(plan.document))}")
    else:
        print(run(plan, expected_plan_sha256=args.plan_sha256))


if __name__ == "__main__":
    main()
