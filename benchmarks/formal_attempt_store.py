"""Persistent C.3 claims and exclusive evidence publication for offline verification."""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from benchmarks.formal_intent_run import CONTEXT_FIELDS, PROTOCOL_SHA256, SLOTS, expires_at, matches, validate_context
from benchmarks.score_intents import APPROVED_SHA256
from shared.config import LLMConfig


class ClaimError(ValueError):
    """The attempt or its evidence cannot be safely admitted."""


def utc_now():
    return datetime.now(UTC).isoformat()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _component(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)
            or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", value)):
        raise ClaimError("Unsafe attempt path component.")
    return value


def attempt_dir(results, context):
    root = Path(results).resolve() / "formal"
    path = root.joinpath(*(_component(context[key]) for key in ("session_id", "slot_id", "attempt_id")))
    if path.resolve() != path:
        raise ClaimError("Attempt path must not redirect through a filesystem link.")
    return path


def raw_path(results, context):
    mode = "keyword" if context["slot_id"] == "keyword" else "llm"
    return attempt_dir(results, context) / f"intent-{mode}-{context['attempt_id']}.json"


def _validate_claim_context(context):
    if context["slot_id"] != "keyword":
        validate_context(context, LLMConfig(**context["effective_config"]), APPROVED_SHA256,
                         context["execution_commit"], "", PROTOCOL_SHA256)
    elif (context.keys() != CONTEXT_FIELDS or context["protocol_version"] != "1.0"
          or context["protocol_sha256"] != PROTOCOL_SHA256 or context["dataset_sha256"] != APPROVED_SHA256
          or context["candidate"] is not None or context["effective_config"] is not None
          or not matches(r"[0-9a-f]{40}", context["execution_commit"])
          or not matches(r"[0-9a-f]{64}", context["calibration_sha256"])
          or not all(_component(context[key]) for key in ("session_id", "attempt_id", "monitoring_id", "channel_id"))
          or datetime.now(UTC) >= expires_at(context)):
        raise ClaimError("Invalid keyword context.")


def publish(path, payload):
    """Publish closed bytes exclusively. Preserve the destination on collision."""
    path = Path(path)
    temporary = None
    primary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".formal-", delete=False) as file:
            temporary = Path(file.name)
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            os.rename(temporary, path)
            temporary = None
        else:
            os.link(temporary, path)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                if primary is None:
                    raise
                primary.add_note(f"Could not clean temporary evidence: {type(exc).__name__}")


@dataclass(frozen=True)
class OfflineGrant:
    authorization_id: str
    context_sha256: str
    replaces: str | None = None
    cause: str | None = None
    correction: str | None = None


@dataclass(frozen=True)
class Claim:
    attempt_id: str
    owner: str


_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT COLLATE NOCASE PRIMARY KEY,
    session_id TEXT COLLATE NOCASE NOT NULL,
    slot_id TEXT COLLATE NOCASE NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal IN (0, 1)),
    authorization_id TEXT COLLATE NOCASE UNIQUE NOT NULL,
    owner TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    context BLOB NOT NULL,
    grant BLOB NOT NULL,
    state TEXT NOT NULL,
    pending BLOB NOT NULL,
    final BLOB,
    UNIQUE (session_id, slot_id, ordinal)
);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY,
    attempt_id TEXT COLLATE NOCASE NOT NULL REFERENCES attempts(attempt_id),
    observed_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    data BLOB NOT NULL
);
"""


class AttemptStore:
    def __init__(self, results, *, protected_state=None):
        self.results = Path(results).resolve()
        root = self.results / "formal"
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root:
            raise ClaimError("Formal ledger path redirects through a filesystem link.")
        self.formal = protected_state is not None
        state = root if protected_state is None else Path(protected_state)
        if self.formal and (state.resolve() != state or not state.is_dir()
                            or state.is_relative_to(self.results) or self.results.is_relative_to(state)):
            raise ClaimError("Formal attempt state must be outside the Runner results tree.")
        self.path = state / "attempts.sqlite3"
        if self.path.resolve() != self.path:
            raise ClaimError("Formal ledger redirects through a filesystem link.")
        with self._transaction() as db:
            for statement in _SCHEMA.strip().split(";"):
                if statement.strip():
                    db.execute(statement)

    @contextmanager
    def _transaction(self):
        if any(path.resolve() != path for path in
               (self.path, *(self.path.with_name(self.path.name + ext) for ext in ("-journal", "-wal", "-shm")))):
            raise ClaimError("Attempt ledger or sidecar redirects.")
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _get(self, db, attempt_id):
        row = db.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if row is None or row["attempt_id"] != attempt_id:
            raise ClaimError("Unknown attempt.")
        return row

    def _owned(self, db, claim, *states):
        row = self._get(db, claim.attempt_id)
        if row["owner"] != claim.owner or row["owner_pid"] != os.getpid() or row["state"] not in states:
            raise ClaimError("Attempt owner or lifecycle state mismatch.")
        return row

    def claim_attempt(self, context, grant, evidence):
        """Exclusively reserve one offline attempt, then publish its pending evidence."""
        if not isinstance(grant, OfflineGrant) or sha256(json_bytes(context)) != grant.context_sha256:
            raise ClaimError("Missing context-bound offline authorization.")
        try:
            _validate_claim_context(context)
        except (KeyError, TypeError, ValueError) as exc:
            raise ClaimError("Attempt identity or context is invalid.") from exc
        _component(grant.authorization_id)
        directory = attempt_dir(self.results, context)
        raw = raw_path(self.results, context)
        session, slot, attempt = (context[key] for key in ("session_id", "slot_id", "attempt_id"))
        slots = ("keyword", *SLOTS)
        ordinal = int(grant.replaces is not None)
        if not ordinal and (grant.cause is not None or grant.correction is not None):
            raise ClaimError("An original attempt cannot carry replacement evidence.")
        owner = uuid4().hex
        created = utc_now()
        grant_record = {
            "authorization_id": grant.authorization_id, "scope": "formal_execution" if self.formal else "isolated_offline",
            "context_sha256": grant.context_sha256, "replaces": grant.replaces,
            "cause": grant.cause, "correction": grant.correction,
        }
        pending = json_bytes({
            "manifest_schema_version": 1, "status": "pending", "context": context,
            "authorization": grant_record, "created_at_utc": created,
            "model_evidence": evidence, "monitoring_id": context["monitoring_id"],
            "intended_raw_path": raw.relative_to(self.results).as_posix(),
        })
        try:
            with self._transaction() as db:
                rows = db.execute("SELECT * FROM attempts WHERE session_id = ?", (session,)).fetchall()
                for row in rows:
                    previous = json.loads(row["context"])
                    if row["session_id"] != session or any(
                        previous[key] != context[key] for key in (
                            "execution_commit", "protocol_sha256", "dataset_sha256", "calibration_sha256",
                        )
                    ):
                        raise ClaimError("Session baseline changed.")
                if ordinal:
                    original = self._get(db, grant.replaces)
                    final = json.loads(original["final"]) if original["final"] is not None else None
                    if (original["session_id"] != session or original["slot_id"] != slot
                            or original["ordinal"] != 0 or original["state"] != "final"
                            or final["status"] not in ("failed", "partial", "interrupted")
                            or not all(isinstance(x, str) and x.strip() for x in (grant.cause, grant.correction))
                            or any(slots.index(row["slot_id"]) > slots.index(slot) for row in rows)):
                        raise ClaimError("Slot replacement has no qualifying reconciled original.")
                db.execute(
                    "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed', ?, NULL)",
                    (attempt, session, slot, ordinal, grant.authorization_id, owner, os.getpid(),
                     created, json_bytes(context), json_bytes(grant_record), pending),
                )
        except sqlite3.IntegrityError as exc:
            raise ClaimError("Attempt, authorization or slot reservation already exists.") from exc

        # The durable claim stays reserved even if directory creation or publication fails.
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=False)
        publish(directory / "pending.json", pending)
        claim = Claim(attempt, owner)
        self.activate_pending(claim)
        return claim

    def activate_pending(self, claim):
        with self._transaction() as db:
            row = self._owned(db, claim, "claimed")
            context = json.loads(row["context"])
            directory = attempt_dir(self.results, context)
            pending = directory / "pending.json"
            if (not pending.is_file() or pending.is_symlink() or pending.read_bytes() != row["pending"]
                    or os.path.lexists(raw_path(self.results, context))
                    or os.path.lexists(directory / "runner-exit.json")
                    or os.path.lexists(directory / "final.json")):
                raise ClaimError("Missing, altered or conflicting pending evidence.")
            db.execute("UPDATE attempts SET state='pending' WHERE attempt_id=?", (claim.attempt_id,))

    def start(self, claim):
        with self._transaction() as db:
            row = self._owned(db, claim, "pending")
            context = json.loads(row["context"])
            directory = attempt_dir(self.results, context)
            pending = directory / "pending.json"
            if (pending.is_symlink() or pending.read_bytes() != row["pending"]
                    or any(os.path.lexists(path) for path in (
                        raw_path(self.results, context), directory / "runner-exit.json", directory / "final.json",
                    ))):
                raise ClaimError("Readiness evidence was changed or an artifact already exists.")
            db.execute("UPDATE attempts SET state='running' WHERE attempt_id=?", (claim.attempt_id,))
            self._event(db, claim, "start", {})

    def _event(self, db, claim, kind, data):
        db.execute("INSERT INTO events(attempt_id, observed_at, kind, data) VALUES (?, ?, ?, ?)",
                   (claim.attempt_id, utc_now(), kind, json_bytes(data)))

    def record(self, claim, kind, data):
        with self._transaction() as db:
            self._owned(db, claim, "running")
            self._event(db, claim, kind, data)

    def evidence(self, claim):
        with self._transaction() as db:
            row = self._owned(db, claim, "claimed", "pending", "running", "interrupted")
            events = db.execute("SELECT observed_at, kind, data FROM events WHERE attempt_id=? ORDER BY event_id",
                                (claim.attempt_id,)).fetchall()
            return (
                json.loads(row["pending"]),
                [{"utc": event["observed_at"], "kind": event["kind"], **json.loads(event["data"])}
                 for event in events],
                row["state"],
            )

    def finalize(self, claim, evidence):
        """Seal exact final bytes in SQLite, then exclusively publish them."""
        payload = json_bytes(evidence)
        with self._transaction() as db:
            self._owned(db, claim, "claimed", "pending", "running", "interrupted")
            db.execute("UPDATE attempts SET state='finalizing', final=? WHERE attempt_id=?",
                       (payload, claim.attempt_id))
        return self._publish_final(claim)

    def _publish_final(self, claim, *, recovering=False):
        with self._transaction() as db:
            row = self._owned(db, claim, "finalizing")
            directory = attempt_dir(self.results, json.loads(row["context"]))
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "final.json"
            if recovering and os.path.lexists(path):
                if path.is_symlink() or path.read_bytes() != row["final"]:
                    raise ClaimError("Existing final artifact conflicts with sealed evidence.")
            else:
                publish(path, row["final"])
            db.execute("UPDATE attempts SET state='final' WHERE attempt_id=?", (claim.attempt_id,))
            return path

    def recover(self, attempt_id, *, confirm_owner_stopped):
        """Operator-injected recovery. No restart or reuse as an executable claim.

        The confirmation callback receives the original PID, owner UUID and claim
        timestamp. Confirm both owner exit and that no owned writer remains.
        A PID match alone cannot establish this.
        """
        with self._transaction() as db:
            row = self._get(db, attempt_id)
            if row["state"] == "final" or confirm_owner_stopped(
                row["owner_pid"], row["owner"], row["created_at"],
            ) is not True:
                raise ClaimError("Recovery requires confirmed owner exit and an unfinished claim.")
            claim = Claim(attempt_id, uuid4().hex)
            state = "finalizing" if row["state"] == "finalizing" else "interrupted"
            db.execute("UPDATE attempts SET owner=?, owner_pid=?, state=? WHERE attempt_id=?",
                       (claim.owner, os.getpid(), state, attempt_id))
        if state == "finalizing":
            return self._publish_final(claim, recovering=True)
        return claim

