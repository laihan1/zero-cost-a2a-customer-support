"""Authority-owned grant consumption and independent review records.

The database and its parent must be provisioned and ACL-verified before use.
This module has no process-launch or inference entry point.
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from benchmarks.compare_intent_runs import EvidenceError, TrustRequest, _Reader
from benchmarks.formal_attempt_store import ClaimError, json_bytes, sha256
from benchmarks.formal_intent_run import matches


_GRANTS = {
    "execution_authorization",
    "attempt_execution_authorization",
    "replacement_execution_authorization",
    "simulated_chat_authorization",
    "simulated_termination_authorization",
    "isolated_conditional_termination_authorization",
    "live_diagnostic_chat_authorization",
    "live_diagnostic_monitor_authorization",
}
_REVIEW_GRANT = {
    "session_authorization": {"execution_authorization"},
    "cold_probe": {"execution_authorization"},
    "attempt_completion": {"attempt_execution_authorization", "replacement_execution_authorization"},
    "run_provenance": {"attempt_execution_authorization", "replacement_execution_authorization"},
    "monitoring_continuity": {"attempt_execution_authorization", "replacement_execution_authorization"},
    "replacement_authorization": {"replacement_execution_authorization"},
}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
    id TEXT PRIMARY KEY COLLATE NOCASE,
    binding BLOB NOT NULL,
    expires TEXT NOT NULL,
    consumed TEXT
);
CREATE TABLE IF NOT EXISTS admitted_launches (
    grant_id TEXT PRIMARY KEY COLLATE NOCASE REFERENCES grants(id),
    admitted TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revoked_diagnostic_grants (
    grant_id TEXT PRIMARY KEY COLLATE NOCASE REFERENCES grants(id),
    revoked TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conditional_termination_consumptions (
    grant_id TEXT PRIMARY KEY COLLATE NOCASE REFERENCES grants(id),
    event_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS diagnostic_dispatch_stops (
    session_id TEXT PRIMARY KEY COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS admitted_samplers (
    grant_id TEXT PRIMARY KEY COLLATE NOCASE REFERENCES grants(id),
    admitted TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS formal_sessions (
    session_id TEXT PRIMARY KEY COLLATE NOCASE,
    grant_id TEXT UNIQUE NOT NULL REFERENCES grants(id)
);
CREATE TABLE IF NOT EXISTS isolated_sessions (
    session_id TEXT PRIMARY KEY COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS admitted_cold_probes (
    session_id TEXT COLLATE NOCASE NOT NULL,
    slot_id TEXT COLLATE NOCASE NOT NULL,
    PRIMARY KEY (session_id, slot_id)
);
CREATE TABLE IF NOT EXISTS reviews (
    binding BLOB PRIMARY KEY,
    grant_id TEXT NOT NULL REFERENCES grants(id),
    observation_name TEXT NOT NULL,
    observation_sha256 TEXT NOT NULL
);
"""


def _binding(request):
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


class AuthorityLedger:
    """Persist one-time execution grants separately from reviewed artifacts."""

    def __init__(self, protected_root):
        root = Path(protected_root)
        if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
            raise ClaimError("Authority state requires an existing, unredirected protected directory.")
        self.path = root / "authority.sqlite3"
        with closing(self._connect()) as db:
            db.executescript(_SCHEMA)

    def _connect(self):
        if any(path.resolve() != path for path in
               (self.path, *(self.path.with_name(self.path.name + ext) for ext in ("-journal", "-wal", "-shm")))):
            raise ClaimError("Authority database or sidecar redirects outside its configured path.")
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
        except BaseException:
            db.close()
            raise
        return db

    def mark_isolated(self, session_id):
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO isolated_sessions VALUES (?)", (session_id,))

    def is_isolated(self, session_id):
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM isolated_sessions WHERE session_id=?", (session_id,)).fetchone() is not None

    def admit_cold_probe(self, session, slot_id):
        """Debit one frozen cold slot against the exact consumed session grant."""
        from benchmarks.compare_intent_runs import COLD_IDS

        if session.kind != "execution_authorization" or slot_id not in COLD_IDS:
            return False
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT binding,expires,consumed FROM grants JOIN formal_sessions ON grants.id=formal_sessions.grant_id "
                "WHERE grants.id=? AND formal_sessions.session_id=?",
                (session.authorization_id, session.session_id),
            ).fetchone()
            if (row is None or row[0] != _binding(session) or row[2] is None
                    or datetime.fromisoformat(row[1]) <= datetime.now(UTC)):
                return False
            return db.execute("INSERT OR IGNORE INTO admitted_cold_probes VALUES (?,?)",
                              (session.session_id, slot_id)).rowcount == 1

    def issue(self, request, expires):
        binding = _binding(request)
        if (request.kind not in _GRANTS or not isinstance(expires, datetime)
                or expires.utcoffset() != UTC.utcoffset(None) or expires <= datetime.now(UTC)):
            raise ClaimError("Invalid authorization kind or expiry.")
        try:
            with closing(self._connect()) as db, db:
                db.execute("INSERT INTO grants (id,binding,expires) VALUES (?,?,?)",
                           (request.authorization_id, binding, expires.isoformat()))
        except sqlite3.IntegrityError as exc:
            raise ClaimError("Authorization ID already issued.") from exc

    def native_session_registered(self, session_id, authorization_id):
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM formal_sessions WHERE session_id=? AND grant_id=?",
                              (session_id, authorization_id)).fetchone() is not None

    def formal_grant_covers(self, session, until):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT binding,expires,consumed FROM grants JOIN formal_sessions ON grants.id=formal_sessions.grant_id "
                "WHERE grants.id=? AND formal_sessions.session_id=?",
                (session.authorization_id, session.session_id),
            ).fetchone()
        return (row is not None and row[0] == _binding(session) and row[2] is not None
                and datetime.fromisoformat(row[1]) >= until and datetime.now(UTC) < datetime.fromisoformat(row[1]))

    def consume_formal_attempt(self, request, until):
        if request.kind not in {"attempt_execution_authorization", "replacement_execution_authorization"}:
            return False
        return self._consume(request, valid_through=until)

    def consume_formal_session(self, request):
        if request.kind != "execution_authorization":
            return False
        return self._consume(request, formal_session=True)

    def consume(self, request):
        if request.kind == "isolated_conditional_termination_authorization":
            return False
        return self._consume(request)

    def consume_isolated_termination(self, request, reference):
        if request.kind != "isolated_conditional_termination_authorization":
            return False
        try:
            event = json.loads(_Reader(self.path.parent).artifact(reference, "isolated interruption"))
            chat = event["grant"]
            binding = sha256(json_bytes(chat))
            original = TrustRequest(**{**chat, "artifacts": tuple(map(tuple, chat["artifacts"]))})
            if (event["origin"] != "isolated_offline_verification"
                    or event["kind"] != "injected_diagnostic_interruption"
                    or request.index_sha256 != binding or request.artifacts != (("isolated-timeout-dispatch", binding),)
                    or original.kind != "simulated_chat_authorization"
                    or request.session_id != original.session_id or request.item_id != original.item_id
                    or request.execution_commit != original.execution_commit):
                return False
        except (EvidenceError, ValueError, KeyError, TypeError):
            return False
        return self._consume(request, event_sha256=reference["sha256"], original=original)

    def _consume(self, request, *, event_sha256=None, original=None, formal_session=False, valid_through=None):
        binding = _binding(request)
        if request.kind not in _GRANTS:
            return False
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                now = datetime.now(UTC)
                if request.kind in {"live_diagnostic_chat_authorization", "simulated_chat_authorization"} and db.execute(
                        "SELECT 1 FROM diagnostic_dispatch_stops WHERE session_id=?", (request.session_id,)).fetchone():
                    return False
                row = db.execute("SELECT binding,expires,consumed FROM grants WHERE id=? AND id NOT IN "
                                 "(SELECT grant_id FROM revoked_diagnostic_grants)",
                                 (request.authorization_id,)).fetchone()
                if row is None or row[0] != binding or row[2] is not None or datetime.fromisoformat(row[1]) <= now:
                    return False
                if valid_through is not None and datetime.fromisoformat(row[1]) < valid_through:
                    return False
                if original is not None:
                    source = db.execute("SELECT binding,consumed FROM grants WHERE id=?",
                                        (original.authorization_id,)).fetchone()
                    if source is None or source[0] != _binding(original) or source[1] is None:
                        return False
                if formal_session:
                    if db.execute(
                        "SELECT 1 FROM isolated_sessions WHERE session_id=? UNION ALL "
                        "SELECT 1 FROM formal_sessions",
                        (request.session_id,),
                    ).fetchone():
                        return False
                    db.execute("INSERT INTO formal_sessions VALUES (?,?)",
                               (request.session_id, request.authorization_id))
                db.execute("UPDATE grants SET consumed=? WHERE id=?", (now.isoformat(), request.authorization_id))
                if event_sha256 is not None:
                    db.execute("INSERT INTO conditional_termination_consumptions VALUES (?,?)",
                               (request.authorization_id, event_sha256))
        except sqlite3.Error as exc:
            raise ClaimError("Protected authorization state is unavailable.") from exc
        return True

    def block_diagnostic_dispatch(self, session_id):
        """Persist a session stop independently of the still-running monitor."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO diagnostic_dispatch_stops VALUES (?)", (session_id,))

    def admit_launch(self, request):
        """Commit one launch admission before creating an attempt process."""
        return self._admit_resource(request, "admitted_launches")

    def verify_simulated_chat_consumption(self, request):
        """Confirm the exact isolated chat grant was consumed before reviewing its timeout."""
        if request.kind != "simulated_chat_authorization":
            return False
        try:
            with closing(self._connect()) as db:
                row = db.execute("SELECT binding,consumed FROM grants WHERE id=?",
                                 (request.authorization_id,)).fetchone()
            return row is not None and row[0] == _binding(request) and row[1] is not None
        except sqlite3.Error as exc:
            raise ClaimError("Protected authorization state is unavailable.") from exc

    def pending_diagnostic_chat(self, request):
        """Check an exact live grant before any connection; dispatch still atomically consumes it."""
        if request.kind != "live_diagnostic_chat_authorization":
            return False
        try:
            with closing(self._connect()) as db:
                row = db.execute("SELECT binding,expires,consumed FROM grants WHERE id=? AND id NOT IN "
                                 "(SELECT grant_id FROM revoked_diagnostic_grants)",
                                 (request.authorization_id,)).fetchone()
            return (row is not None and row[0] == _binding(request) and row[2] is None
                    and datetime.fromisoformat(row[1]) > datetime.now(UTC))
        except sqlite3.Error as exc:
            raise ClaimError("Protected authorization state is unavailable.") from exc

    def revoke_unused_diagnostic_chat(self, request):
        """Retire an exact unused diagnostic grant without recording a consumption."""
        if request.kind != "live_diagnostic_chat_authorization":
            return False
        return self._revoke_unused(request, "superseded_cross_session_predecessor_binding")

    def revoke_isolated_termination(self, request):
        if request.kind != "isolated_conditional_termination_authorization":
            return False
        return self._revoke_unused(request, "isolated_termination_cancelled")

    def _revoke_unused(self, request, reason):
        binding = _binding(request)
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT binding,consumed FROM grants WHERE id=?",
                                 (request.authorization_id,)).fetchone()
                if row != (binding, None):
                    return False
                db.execute("INSERT OR IGNORE INTO revoked_diagnostic_grants VALUES (?,?,?)",
                           (request.authorization_id, datetime.now(UTC).isoformat(),
                            reason))
        except sqlite3.Error as exc:
            raise ClaimError("Protected authorization state is unavailable.") from exc
        return True

    @staticmethod
    def verify_retained_diagnostic_consumption(root, request, *, dispatched_at):
        """Read a completed diagnostic ledger without opening it for writes."""
        if request.kind not in {"live_diagnostic_chat_authorization", "live_diagnostic_monitor_authorization"}:
            return False
        path = root / "authority.sqlite3"
        if path.resolve() != path or not path.is_file() or any(
                path.with_name(path.name + ext).exists() for ext in ("-journal", "-wal", "-shm")):
            return False
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                row = db.execute("SELECT binding,expires,consumed FROM grants WHERE id=?",
                                 (request.authorization_id,)).fetchone()
            return (row is not None and row[0] == _binding(request) and row[2] is not None
                    and datetime.fromisoformat(row[2]) <= dispatched_at < datetime.fromisoformat(row[1]))
        except (sqlite3.Error, ValueError, TypeError) as exc:
            raise ClaimError("Retained diagnostic authorization state is unavailable.") from exc

    def admit_sampler(self, request):
        """Reserve one supplemented sampler against a consumed attempt grant."""
        if request.mapping_supplement_sha256 is None:
            return False
        kinds = {"attempt_execution_authorization", "replacement_execution_authorization",
                 "live_diagnostic_monitor_authorization"}
        return self._admit_resource(request, "admitted_samplers", kinds=kinds)

    def _admit_resource(self, request, table, *, kinds=("attempt_execution_authorization",
                                                        "replacement_execution_authorization")):
        binding = _binding(request)
        if request.kind not in kinds:
            return False
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                now = datetime.now(UTC)
                row = db.execute("SELECT binding,expires,consumed FROM grants WHERE id=?",
                                 (request.authorization_id,)).fetchone()
                if (row is None or row[0] != binding or row[2] is None
                        or datetime.fromisoformat(row[1]) <= now):
                    return False
                cursor = db.execute(f"INSERT INTO {table} VALUES (?,?) ON CONFLICT DO NOTHING",
                                    (request.authorization_id, now.isoformat()))
                admitted = cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise ClaimError("Protected resource admission state is unavailable.") from exc
        return admitted

    def _observation_digest(self, name, request=None):
        if not matches(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.json", name):
            raise ClaimError("Invalid protected observation filename.")
        path = self.path.parent / name
        if path.resolve() != path or not path.is_file():
            raise ClaimError("Protected observation is missing or redirected.")
        with path.open("rb") as stream:
            data = stream.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise ClaimError("Protected observation exceeds the review bound.")
        try:
            document = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise ClaimError("Protected observation is malformed.") from exc
        if not isinstance(document, dict) or document.get("origin") != "authority_independent_observation":
            raise ClaimError("Protected observation is not from the independent review workflow.")
        if request is not None and request.kind == "monitoring_continuity":
            expected = {
                "origin": "authority_independent_observation", "subject_origin": "formal_execution",
                "kind": request.kind, "session_id": request.session_id, "attempt_id": request.item_id,
                "slot_id": request.slot_id, "execution_commit": request.execution_commit,
                "authorization_id": request.authorization_id, "index_sha256": request.index_sha256,
                "mapping_binding": {"supplement_sha256": request.mapping_supplement_sha256,
                                    "proposal_sha256": request.mapping_proposal_sha256},
                "monitoring_artifact": list(request.artifacts[0]) if len(request.artifacts) == 1 else None,
            }
            if (expected["monitoring_artifact"] is None or None in expected["mapping_binding"].values()
                    or any(document.get(key) != value for key, value in expected.items())):
                raise ClaimError("Independent continuity observation does not bind formal monitoring.")
        return hashlib.sha256(data).hexdigest()

    def record_review(self, request, observation_name, observation_sha256):
        """Authority operator records an independently verified observation digest."""
        binding = _binding(request)
        if self.is_isolated(request.session_id):
            raise ClaimError("Isolated sessions cannot receive formal evidence reviews.")
        if request.kind not in _REVIEW_GRANT or not matches(r"[0-9a-f]{64}", observation_sha256):
            raise ClaimError("Invalid independent review.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT binding,consumed FROM grants WHERE id=?",
                             (request.authorization_id,)).fetchone()
            if row is None or row[1] is None:
                raise ClaimError("Review requires a consumed execution grant.")
            grant = json.loads(row[0])
            if (grant["kind"] not in _REVIEW_GRANT[request.kind]
                    or any(grant[key] != getattr(request, key)
                           for key in ("execution_commit", "session_id", "authorization_id"))
                    or any(grant.get(key) != getattr(request, key) for key in
                           ("mapping_supplement_sha256", "mapping_proposal_sha256"))
                    or (grant["kind"] != "execution_authorization"
                        and any(grant[key] != getattr(request, key) for key in ("slot_id", "item_id")))):
                raise ClaimError("Review is outside the consumed execution grant.")
            if self._observation_digest(observation_name, request) != observation_sha256:
                raise ClaimError("Protected observation fingerprint mismatch.")
            db.execute("INSERT INTO reviews VALUES (?,?,?,?)",
                       (binding, request.authorization_id, observation_name, observation_sha256))

    def verify_review(self, request):
        """Comparison callback. Only the exact independently recorded binding passes."""
        binding = _binding(request)
        try:
            if self.is_isolated(request.session_id):
                return False
            with closing(self._connect()) as db:
                row = db.execute("SELECT observation_name,observation_sha256 FROM reviews WHERE binding=?",
                                 (binding,)).fetchone()
            return row is not None and self._observation_digest(row[0], request) == row[1]
        except (ClaimError, OSError, sqlite3.Error):
            return False
