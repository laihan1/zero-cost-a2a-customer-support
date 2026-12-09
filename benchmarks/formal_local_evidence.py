"""Original artifact bindings for the single-developer evidence package."""

from pathlib import Path

from benchmarks import compare_intent_runs as comparison
from benchmarks.formal_attempt_store import ClaimError, sha256


class ArtifactIntegrityError(ClaimError):
    def __init__(self, role, reference, reason, observed=None):
        super().__init__(f"{role}: {reason}")
        expected = ({key: value if type(value) in (int, str) or value is None else repr(value)
                     for key, value in reference.items() if key in ("path", "size_bytes", "sha256")}
                    if isinstance(reference, dict) else None)
        self.detail = {"role": role, "expected": expected, "observed": observed, "reason": str(reason)}


class ArtifactInventory:
    """Bind package paths to original references and checked Authority observations."""

    def __init__(self, raw, protected):
        self.readers = {"raw": comparison._Reader(raw), "native": comparison._Reader(protected)}
        self.references = {}
        self.validated_index = None
        self.validated_ledger = None
        self.dispatch_accounting = None
        self.prefix_problems = None

    def add(self, ref, role, *, area="raw"):
        try:
            data = self.recheck(self.readers[area], ref, role)
            key = f"{area}/{ref['path']}".casefold()
            if key in self.references:
                raise ArtifactIntegrityError(role, ref, "Conflicting or reused artifact path.", self.references[key][2])
            self.references[key] = (area, role, dict(ref), False)
            return data
        except ArtifactIntegrityError as exc:
            if self.prefix_problems is None:
                raise
            self.prefix_problems.append(exc.detail)
            return None

    def read(self, path):
        """Capture the exact bytes passed to protected native corroboration."""
        reader = self.readers["native"]
        try:
            data = reader.read(path)
        except comparison.EvidenceError as exc:
            raise ArtifactIntegrityError("protected native observation", {"path": path}, exc) from exc
        # Native observations have no producer-published content digest. This
        # pins the bytes actually corroborated by the existing native verifier,
        # rather than claiming a historical digest for a separate raw artifact.
        ref = {"path": path, "size_bytes": len(data), "sha256": sha256(data)}
        key = f"native/{path}".casefold()
        if key in self.references:
            raise ArtifactIntegrityError("protected native observation", ref, "Reused native observation path.")
        self.references[key] = ("native", "protected native observation", ref, True)
        if path.startswith("formal-monitor-"):
            monitor = comparison._strict_json(data, "protected native monitoring")
            self.add(monitor.get("pre_cleanup"), "protected sampler pre-cleanup evidence", area="native")
        return data

    def recheck(self, reader, ref, role):
        try:
            return reader.artifact(ref, role)
        except comparison.EvidenceError as exc:
            observed = None
            if isinstance(ref, dict) and isinstance(ref.get("path"), str):
                try:
                    data = reader.read(ref["path"])
                    observed = {"size_bytes": len(data), "sha256": sha256(data)}
                except comparison.EvidenceError as read_error:
                    observed = {"condition": str(read_error)}
            raise ArtifactIntegrityError(role, ref, exc, observed) from exc

    def required_documents(self, document, *, prefix=False):
        self.add(document.get("calibration"), "calibration")
        for event in document["events"]:
            slot = event["slot_id"]
            if event["kind"] == "cold":
                self._probe(event.get("evidence"), f"{slot} cold probe")
                continue
            self.add(event.get("pending"), f"{slot} pending manifest")
            manifest = self._document(event.get("manifest"), f"{slot} final manifest")
            if not prefix and manifest.get("status") != "complete":
                raise ArtifactIntegrityError(slot, event["manifest"], "Attempt is not complete.")
            provenance = self._document(event.get("provenance"), f"{slot} provenance")
            if provenance:
                self.add(provenance.get("producer_log"), f"{slot} producer log")
            artifacts = manifest.get("artifacts")
            if prefix and not manifest:
                artifacts = {}
            if not isinstance(artifacts, dict) or artifacts.keys() != {"raw", "score", "runner_evidence", "monitoring"}:
                issue = ArtifactIntegrityError(slot, event["manifest"], "Missing or invalid attempt artifact map.")
                if not prefix:
                    raise issue
                self.prefix_problems.append(issue.detail)
                artifacts = artifacts if isinstance(artifacts, dict) else {}
            for name, ref in artifacts.items():
                if name == "monitoring" and slot == comparison.KEYWORD and ref is None:
                    continue
                if prefix and manifest.get("status") != "complete" and ref is None:
                    continue
                self.add(ref, f"{slot} {name}")
            warmups = event["warmups"]
            if (not prefix or manifest.get("status") == "complete") and len(warmups) != (0 if slot == comparison.KEYWORD else 3):
                issue = ArtifactIntegrityError(slot, None, "Missing original warm-up references.", {"count": len(warmups)})
                if not prefix:
                    raise issue
                self.prefix_problems.append(issue.detail)
            for rank, ref in enumerate(warmups, 1):
                self._probe(ref, f"{slot} warm-up {rank}")

    def _document(self, ref, role):
        data = self.add(ref, role)
        if data is None:
            return {}
        try:
            document = comparison._strict_json(data, role)
            if isinstance(document, dict):
                return document
        except comparison.EvidenceError as exc:
            issue = ArtifactIntegrityError(role, ref, exc)
        else:
            issue = ArtifactIntegrityError(role, ref, "Evidence must be a JSON object.")
        if self.prefix_problems is None:
            raise issue
        self.prefix_problems.append(issue.detail)
        return {}

    def _probe(self, ref, role):
        probe = self._document(ref, role)
        if probe:
            self.add(probe.get("producer_log"), f"{role} producer log")

    def packaged_reference(self, area, ref):
        return {**ref, "path": (Path(area) / ref["path"]).as_posix()}
