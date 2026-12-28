"""Public orchestration facade for the Cognitive Continuity Constitution."""

from __future__ import annotations

import functools
import inspect
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from .audit import AuditTrail
from .conflict import ConflictManager
from .constitutional_rules import ConstitutionalRuleEngine
from .discovery import DiscoveryManager
from .text_matching import (
    DEFAULT_DUPLICATE_THRESHOLD,
    DEFAULT_RECURRENCE_THRESHOLD,
    TextMatcherMissing,
    apply_duplicate_cutoff,
    apply_recurrence_cutoff,
    check_matcher_cutoffs,
    checked_cutoff,
    checked_duplicate,
    checked_recurrence,
    require_matcher,
)
from .text_matching import INSTALL_HINT as _MATCHER_HINT
from .errors import (ErasedContentRefused, HumanVerificationRefused, InvalidTransition, PrivateSourcesNotStated, UnguardedSystemError,
                     WritePermissionRefused)
from .semantic import DEFAULT_SEMANTIC_THRESHOLD, evaluate_recurrence
from .epistemic_state import EpistemicManager
from .evidence import EvidenceManager
from .human_auth import HumanVerifier, build_human_request
from .human_resolution import HumanResolutionManager
from .lineage import LineageManager
from .models import (
    TOMBSTONE_PREFIX,
    tombstone_digest,
    content_digest,
    loose_content_digest,
    Actor,
    ActorType,
    AnalysisStage,
    Artifact,
    ArtifactState,
    DiscoveryRecord,
    EpistemicStatus,
    ProvenanceStatus,
    RelationshipType,
    RoadSignCategory,
    new_id,
    utc_now,
)
from .permission import WritePermission, build_request
from .provenance import ProvenanceManager
from .query import QueryEngine
from .road_signs import RoadSignManager
from .store import CCCStore, _require_integrity_key


def _asks_permission(operation: str):
    """Make a public method ask the system's write permission once, before it does anything.

    The wrapped function keeps its own signature (``inspect.signature`` follows ``__wrapped__``), so binding a call
    to it, as the CNS connector does, is unchanged. With no permission given the call goes straight through."""

    def decorate(method):
        @functools.wraps(method)
        def asks(self, *args, **kwargs):
            self._require_write_permission(operation, args, kwargs)
            marks = self._store_marks() if self._permission_settles() else None
            try:
                result = method(self, *args, **kwargs)
            except BaseException:
                # A yes was given. If nothing was written the permission is given back; if anything was, it is used.
                if marks is not None:
                    self._tell_permission("abort" if self._store_marks() == marks else "commit")
                raise
            self._tell_permission("commit")
            return result

        asks.__name__ = operation
        asks.__qualname__ = f"CCCSystem.{operation}"
        return asks

    return decorate


def _stated_private_sources(value) -> tuple[str, ...] | None:
    """The caller's private-source list, checked. None means not stated."""
    if value is None:
        return None
    if isinstance(value, str) or not all(isinstance(m, str) and m for m in value):
        raise TypeError(
            "private_source_markers must be a collection of non-empty strings "
            f"(an empty one states there are none); got {value!r}"
        )
    return tuple(value)


def _has_saved_state(path: str | Path) -> bool:
    """A persistence file worth loading: exists and isn't empty. An empty
    file (a bare `touch` of the path) is treated as "fresh, nothing to
    resume" rather than a corrupt-JSON error."""
    p = Path(path)
    return p.is_file() and p.stat().st_size > 0


# APM ladder position, for picking a recurrence cluster's representative:
# the member that has climbed furthest is the one escalation must branch on.
_STAGE_RANK = {
    AnalysisStage.ANOMALY: 0,
    AnalysisStage.PATTERN: 1,
    AnalysisStage.MANDATE: 2,
}


def _effective_event_time(record: "DiscoveryRecord") -> tuple:
    """Temporal sort key for a discovery: event-time if known, else ingest time.

    Returns a tuple that gives event times priority over ingest times, so a
    finding from an older conversation sorts earlier even if it was processed
    later. For discoveries with no known event time, created_at is the fallback.
    """
    if record.event_start_date is not None:
        return (0, record.event_start_date)
    return (1, record.created_at)

# Substring stamped into a discovery's `method` when it was recorded as an
# anti-probability duplicate. A duplicate is a re-observation, not an
# independent occurrence: it stays reachable through `relationships` for
# transitive cluster resolution, but is excluded from the occurrence count
# and from representative selection.
_DUPLICATE_METHOD_MARKER = "duplicate detection"
_BASIS_NOT_STATED = "not stated by caller"


def _reconstructed_match_text(record) -> str | None:
    """Best-effort recovery of the text a discovery was matched on for
    duplicate / recurrence detection, for state files written before
    discovery_match_texts was persisted. The live value is the joined
    evidence excerpts, or the conclusion when there is no evidence;
    supporting_evidence stores them as ``f"{source}: {excerpt}"``, so
    splitting on the first ": " recovers the excerpt unless a source id
    itself contains ": ". Imperfect, but a stable approximation beats the
    discovery being invisible to both matchers forever after an upgrade."""
    if record.supporting_evidence:
        return "\n".join(
            line.split(": ", 1)[1] if ": " in line else line
            for line in record.supporting_evidence
        )
    return record.conclusion or None


def _decision_record(options, selected_option, rejected, deferred, assumptions) -> dict[str, Any]:
    """How a decision was reached, validated before anything is written.

    Returns the metadata keys to store, or an empty dict when nothing was
    given, so a plain decision is recorded exactly as before. Raises
    ValueError on an incomplete or contradictory record.
    """

    def strings(name: str, values) -> tuple[str, ...]:
        if isinstance(values, str):
            raise ValueError(f"{name} must be a sequence of strings, not a string")
        items = tuple(values or ())
        if any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError(f"{name} may contain only non-empty strings")
        if len(items) != len(set(items)):
            raise ValueError(f"{name} may not repeat an entry")
        return items

    options = strings("options", options)
    deferred = strings("deferred", deferred)
    assumptions = strings("assumptions", assumptions)
    rejected = dict(rejected or {})
    for option, why in rejected.items():
        if not isinstance(option, str) or not isinstance(why, str) or not why.strip():
            raise ValueError("each rejected option needs a non-empty reason")

    record: dict[str, Any] = {}
    if assumptions:
        record["assumptions"] = assumptions
    if not options:
        if selected_option is not None or rejected or deferred:
            raise ValueError("selected_option, rejected and deferred need the options considered")
        return record

    if selected_option not in options:
        raise ValueError("selected_option must be one of the options considered")
    disposed = set(rejected) | set(deferred)
    if not disposed <= set(options):
        raise ValueError("rejected and deferred options must be among the options considered")
    if selected_option in disposed:
        raise ValueError("the selected option cannot also be rejected or deferred")
    if set(rejected) & set(deferred):
        raise ValueError("an option is either rejected or deferred, not both")
    silent = [option for option in options if option != selected_option and option not in disposed]
    if silent:
        raise ValueError(
            "every option not selected needs a disposition (rejected with a reason, or deferred): "
            + ", ".join(silent)
        )
    record.update({
        "options": options,
        "selected_option": selected_option,
        "rejected": tuple((option, rejected[option]) for option in options if option in rejected),
        "deferred": deferred,
    })
    return record


#: Metadata keys that hold what a human weighed in a decision. Erasing or redacting the record removes them.
_DECISION_TEXT_KEYS = ("options", "selected_option", "rejected", "deferred", "assumptions")

#: Where a removed record keeps the fingerprint that ignores case and spacing (see loose_content_digest).
_REMOVED_TEXT_KEY = "removed_text_digest"


def _without_decision_text(values):
    if not isinstance(values, Mapping):
        return values
    return {key: value for key, value in values.items() if key not in _DECISION_TEXT_KEYS}


def _refuses_removed_text(operation: str):
    """Make a write door refuse text that a human erased or redacted. Human-only operations (correct, amend,
    supersede, decide) do not pass through it, so a human can still bring the text back."""

    def decorate(method):
        @functools.wraps(method)
        def refuses(self, content, *args, **kwargs):
            self._refuse_removed_text(operation, content)
            return method(self, content, *args, **kwargs)

        return refuses

    return decorate


def _state(artifact: Artifact) -> dict[str, Any]:
    return {
        "artifact_id": artifact.artifact_id,
        "state": artifact.state.value,
        "provenance_status": artifact.provenance_status.value,
        "epistemic_status": artifact.epistemic_status.value,
        "origin_actor": artifact.origin.actor_id,
        "origin_actor_type": artifact.origin.kind.value,
        "content_available": artifact.content is not None,
    }


class _AsksPermission:
    """The face a manager shows callers: the methods named in ``doors`` ask the system's write permission first, under
    their own names, and everything else is the manager's own. CCC's calls beneath a door that has already asked use the
    manager itself, so a yes is asked for once."""

    def __init__(self, manager, system, doors: Sequence[str]) -> None:
        self._manager = manager
        self._system = system
        self._doors = frozenset(doors)

    def __getattr__(self, name: str):
        if name in ("_manager", "_system", "_doors"):  # not built yet (a copy being made): no manager to ask
            raise AttributeError(name)
        attribute = getattr(self._manager, name)
        if name not in self._doors:
            return attribute

        @functools.wraps(attribute)
        def asks(*args, **kwargs):
            self._system._require_write_permission(name, args, kwargs)
            return attribute(*args, **kwargs)

        return asks


#: What derive, infer and interpret make. Ingest takes material in and does not.
_CONCLUSIONS = frozenset({EpistemicStatus.INFERENCE, EpistemicStatus.INTERPRETATION})


def _not_a_conclusion(method):
    """Make an ingest door refuse a record it is asked to make as a conclusion. A conclusion is made by derive, infer
    or interpret, which keep the evidence it rests on, so a permission that allows only ingest does not allow
    inferences. The signature is the wrapped method's own."""

    @functools.wraps(method)
    def takes_material(self, *args, **kwargs):
        if kwargs.get("epistemic_status") in _CONCLUSIONS:
            self.rules.evaluate(
                "CCC-EPISTEMIC-001",
                False,
                reason=f"ingest takes material in and cannot make {kwargs['epistemic_status'].value}; "
                       "a conclusion is made by derive, infer or interpret, which keep the evidence it rests on",
            )
        return method(self, *args, **kwargs)

    return takes_material


#: The epistemic statuses a human holds a record at. Moving to one is a promotion, off one a demotion.
_HUMAN_HELD = frozenset({EpistemicStatus.HISTORICAL_RECORD, EpistemicStatus.EVIDENCE})


def _is_human_held_change(system, arguments) -> bool:
    """Whether a classify call moves a record to or off a status a human holds it at."""
    if arguments["status"] in _HUMAN_HELD:
        return True
    artifact = system.store.get_artifact(arguments["artifact_id"])
    return artifact is not None and artifact.epistemic_status in _HUMAN_HELD


def _human_only(operation: str, *, targets: Sequence[str] = (), content: str | None = None, forwards_to=None,
                when=None):
    """Make a human-only public method ask the system's human verifier once, before it does anything.

    ``targets`` names the parameters that hold the ids the act is about, ``content`` the one that holds new text,
    and ``forwards_to`` the function whose signature names the arguments of a method that only forwards
    ``*args, **kwargs``. ``when(system, arguments)`` limits the ask to the calls that are a human act (a MANDATE
    advance, not a PATTERN one). The caller's ``attestation`` keyword is taken off here and carried to the verifier;
    the method never sees it, so its signature and the digest of its call are what they were. With no verifier the
    call goes straight through."""

    def decorate(method):
        signature = inspect.signature(forwards_to if forwards_to is not None else method)

        @functools.wraps(method)
        def verified(self, *args, **kwargs):
            attestation = kwargs.pop("attestation", None)
            if self._human_verifier is None or self._human_depth:
                return method(self, *args, **kwargs)
            try:
                bound = signature.bind(None if forwards_to is not None else self, *args, **kwargs)
            except TypeError:
                return method(self, *args, **kwargs)  # a call that cannot bind fails in the method, writing nothing
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            if when is not None and not when(self, arguments):
                return method(self, *args, **kwargs)
            ids: list[str] = []
            for name in targets:
                value = arguments.get(name)
                if isinstance(value, str):
                    ids.append(value)
                elif value is not None:
                    ids.extend(value)
            self._verify_human(operation, arguments.get("actor"), tuple(ids), arguments.get(content) if content else None,
                               arguments.get("authorization_basis"), attestation)
            self._human_depth += 1
            try:
                return method(self, *args, **kwargs)
            finally:
                self._human_depth -= 1

        return verified

    return decorate


class CCCSystem:
    """A dependency-free, auditable CCC enforcement layer."""

    version = "0.1.0"

    #: Read before __init__ has run (a half-built or unpickled system), where no permission was given.
    _write_permission: WritePermission | None = None
    _human_verifier: HumanVerifier | None = None
    #: How many human-only calls are open on this system, so a call beneath one (ratify calls accept) does not ask again.
    _human_depth: int = 0

    def __init__(self, *, store: CCCStore | None = None,
                 persistence_path: str | Path | None = None,
                 semantic_index=None,
                 semantic_threshold: float = DEFAULT_SEMANTIC_THRESHOLD,
                 text_matcher=None,
                 duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
                 recurrence_threshold: float = DEFAULT_RECURRENCE_THRESHOLD,
                 private_source_markers=None,
                 write_permission: WritePermission | None = None,
                 human_verifier: HumanVerifier | None = None,
                 allow_unguarded_writes: bool = False,
                 allow_unverified_humans: bool = False,
                 integrity_key: bytes | None = None,
                 tombstone_key: bytes | None = None) -> None:
        """
        tombstone_key: optional bytes (at least 16), the caller's. With it, a record erased or redacted keeps a keyed
            fingerprint instead of the plain one (in ``content_digest`` and in a ``text_digest`` it carries), so its
            text still matches for this system (``record_status``) but a guess at it cannot be confirmed by anyone
            reading the store or the saved file. Records removed before a key was set keep their plain fingerprint.
        integrity_key: optional bytes (at least 16), the caller's. With it, every save carries an HMAC over the
            state written, and resuming from ``persistence_path`` refuses a file whose HMAC does not verify
            (``StateIntegrityError``), so a record added or edited in the file by hand is never loaded. CCC keeps no
            key of its own. Without it, saves and loads are as before.
        human_verifier: an optional callable the application supplies. When given,
            every human-only operation (decide, correct, amend, supersede,
            redact, erase, accept, establish_provenance, reject, ratify,
            record_resolution, resolve_uncertainty, adopt_discovery, a MANDATE
            advance and an epistemic promotion) calls it once, first, with a
            ccc.human_auth.HumanRequest, and goes on only if it returns exactly
            True; anything else raises HumanVerificationRefused before anything
            is written. The caller may pass an `attestation` keyword to those
            operations, carried to the verifier untouched. A verifier
            is required: building a system without one raises
            UnguardedSystemError unless allow_unverified_humans=True says that
            is deliberate. A human operation never asks write_permission.
            It is not saved with the store. See ccc/human_auth.py.
        write_permission: an optional callable the application supplies. When
            given, ingest, record, derive, infer, interpret, record_external_finding,
            discover, detect_road_sign, record_road_sign, attach_evidence and
            relate each call it once, first, with a ccc.permission.WriteRequest,
            and go on only if it returns exactly True; anything else raises
            WritePermissionRefused before the store, the rules or the audit
            trail are touched. The private _ingest and _derive, and the
            discover and road sign methods of system.discovery and
            system.road_signs, ask at the same doors. Human-only methods
            (decide, correct, amend, supersede, accept, redact, erase and the
            rest) never ask; they ask human_verifier. A write permission is
            required: building a system without one raises
            UnguardedSystemError unless allow_unguarded_writes=True says that
            is deliberate. It is not saved with the store. See
            ccc/permission.py.
        allow_unguarded_writes: True says a system with no write_permission is
            deliberate, so every write door works without asking. Greppable on
            purpose. False, the default, refuses to build such a system.
        allow_unverified_humans: True says a system with no human_verifier is
            deliberate, so every human-only operation goes straight through.
            Greppable on purpose. False, the default, refuses to build one.
        private_source_markers: the sources a machine finding must not cite
            unless allow_private_source=True, matched as substrings of each
            source_material entry. CCC names no repositories; the application
            states them. Required by record_external_finding, which refuses
            until it is stated; an empty collection states there are none.
        text_matcher: provider satisfying ccc.text_matching.TextMatcher
            (cccb.TextMatcher). Injected, never imported. Required only by
            record_external_finding, which refuses without one; see
            ccc/text_matching.py.
        duplicate_threshold, recurrence_threshold: CCC's own cut-offs for what
            counts as a duplicate (anti-probability below this) and as the
            same pattern (overlap at or above this). CCC applies them to
            every matcher answer, and refuses a matcher that reports a
            stricter number. The defaults are DEFAULT_DUPLICATE_THRESHOLD and
            DEFAULT_RECURRENCE_THRESHOLD in ccc/text_matching.py. None is
            refused: there is no "use the matcher's own" any more.
        semantic_index: optional provider satisfying ccc.semantic.SemanticIndex.
            Injected, never imported -- CCC defines the interface and owns the
            policy; the model lives outside. None (the default) means
            recurrence stays purely lexical and behaves exactly as it did
            before the interface existed.
        semantic_threshold: CCC's declared policy for how similar counts.
            Provider-dependent and uncalibrated; see ccc/semantic.py.
        """
        if write_permission is None and not allow_unguarded_writes:
            raise UnguardedSystemError(
                "CCCSystem built without a write_permission: every write would go through unasked. Pass "
                "write_permission=..., or allow_unguarded_writes=True if that is deliberate."
            )
        if human_verifier is None and not allow_unverified_humans:
            raise UnguardedSystemError(
                "CCCSystem built without a human_verifier: every human-only operation would go through unverified. "
                "Pass human_verifier=..., or allow_unverified_humans=True if that is deliberate."
            )
        if integrity_key is not None:
            _require_integrity_key(integrity_key)
        if tombstone_key is not None:
            _require_integrity_key(tombstone_key)
        self._tombstone_key = bytes(tombstone_key) if tombstone_key is not None else None
        if store is not None:
            self.store = store
        elif persistence_path is not None and _has_saved_state(persistence_path):
            # persistence_path meant "resume from here if there's something
            # to resume" -- it used to only mean "save here later," so
            # CCCSystem(persistence_path=p) silently started empty even when
            # p held a real prior state, and the only way to actually load
            # was CCCStore.load(p) + CCCSystem(store=...) as two steps.
            self.store = CCCStore.load(persistence_path, integrity_key=integrity_key)
        else:
            self.store = CCCStore(persistence_path)
        if self._tombstone_key is None and any(
                (a.content_digest or "").startswith(TOMBSTONE_PREFIX) for a in self.store.artifacts.values()):
            # Without the key a keyed tombstone matches nothing, so text a human removed would answer held again
            # under a new id. Refuse rather than fail open; CCCStore.load still reads the store for inspection.
            raise UnguardedSystemError(
                "this store holds keyed tombstones (records erased or redacted under a tombstone_key), and the "
                "system was built without one, so removed text could come back under a new id. Pass tombstone_key=..."
            )
        self._integrity_key = integrity_key
        self.audit_trail = AuditTrail(self.store)
        self.rules = ConstitutionalRuleEngine(self.store)
        self.lineage = LineageManager(self.store, self.audit_trail, self.rules)
        self.evidence = EvidenceManager(self.store, self.audit_trail, self.rules)
        self.provenance = ProvenanceManager(self.store, self.audit_trail, self.lineage, self.rules, self.evidence,
                                            human_gate=self._gate_human)
        self.epistemic = EpistemicManager(self.store, self.audit_trail, self.rules, self.evidence,
                                          human_gate=self._gate_human)
        self.human_resolution = HumanResolutionManager(self.store, self.audit_trail, self.rules)
        # The managers that create findings and road signs are kept raw for CCC's own calls, which are already under
        # an ask, and shown to callers through a face that asks the write permission at the same doors.
        self._road_signs = RoadSignManager(self.store, self.audit_trail, self.rules)
        self._discovery = DiscoveryManager(self.store, self.audit_trail, self.rules, self.evidence,
                                           refuse_removed_text=self._refuse_removed_text)
        self.road_signs = _AsksPermission(self._road_signs, self, ("detect_road_sign", "record_road_sign"))
        self.discovery = _AsksPermission(self._discovery, self, ("discover",))
        require_matcher(text_matcher)
        self.text_matcher = text_matcher
        self.duplicate_threshold = checked_cutoff(duplicate_threshold, "duplicate_threshold", allow_none=False)
        self.recurrence_threshold = checked_cutoff(recurrence_threshold, "recurrence_threshold", allow_none=False)
        check_matcher_cutoffs(text_matcher, self.duplicate_threshold, self.recurrence_threshold)
        self.private_source_markers = _stated_private_sources(private_source_markers)
        if write_permission is not None and not callable(write_permission):
            raise TypeError("write_permission must be a callable that takes a WriteRequest, or None")
        self._write_permission = write_permission
        if human_verifier is not None and not callable(human_verifier):
            raise TypeError("human_verifier must be a callable that takes a HumanRequest, or None")
        self._human_verifier = human_verifier
        self.semantic_index = semantic_index
        self.semantic_threshold = semantic_threshold
        self.conflict = ConflictManager(self.store, self.audit_trail, self.rules, self.human_resolution)
        self.query_engine = QueryEngine(self.store)
        self._restore_derived_indexes()

    def _index_match_text(self, discovery_id: str, text: str) -> None:
        if self.text_matcher is not None:
            self.text_matcher.add(discovery_id, text)

    def _restore_derived_indexes(self) -> None:
        """Rebuild the accelerators that live outside CCCStore: the attached
        text matcher's indexes.
        CCCStore persists the facts; these are derived
        structures built empty in __init__, so after CCCStore.load() they
        would start empty while the store is full -- occurrence #2 arriving
        in a new session would then match nothing and the
        anomaly -> pattern -> mandate ladder would never climb across a
        session boundary, which is the exact case this system exists for.

        A no-op for a fresh store (every source is empty), so it is always
        safe to run at the end of __init__.
        """
        indexed = set()
        for did, text in self.store.discovery_match_texts.items():
            if did in self.store.discoveries:
                self._index_match_text(did, text)
                indexed.add(did)

        # State file predates discovery_match_texts: reconstruct so prior
        # findings are not permanently invisible to the matchers. Only in
        # this case -- a current file's missing entries are direct
        # discover() records that were never indexed and must stay that way.
        if not self.store.match_texts_persisted:
            reconstructed = 0
            for did, record in self.store.discoveries.items():
                if did in indexed:
                    continue
                text = _reconstructed_match_text(record)
                if not text:
                    continue
                self._index_match_text(did, text)
                reconstructed += 1
            if reconstructed:
                warnings.warn(
                    f"CCC: rebuilt the duplicate/recurrence index for {reconstructed} "
                    "discovery(ies) from a state file predating discovery_match_texts; "
                    "the recovered texts are approximate. Re-save to persist exact values.",
                    stacklevel=3,
                )

        # The semantic index is a derived structure too. Before this the
        # lexical detectors were rebuilt on load and the semantic index was
        # not, so after a reopen every prior finding was invisible to a
        # non-persistent provider -- the cross-session case the rebuild
        # above exists for (measured 2026-09-08).
        if self.semantic_index is not None:
            for did, text in self.store.discovery_match_texts.items():
                if did in self.store.discoveries:
                    try:
                        self.semantic_index.add(did, text)
                    except Exception:  # noqa: BLE001 -- losing the provider costs reach, never integrity
                        pass

    @property
    def system_actor(self) -> Actor:
        return Actor.system()

    @property
    def write_permission(self) -> WritePermission | None:
        """The permission this system was built with, or None. Read-only, for a caller deciding whether it is one they
        trust. It is not saved with the store."""
        return self._write_permission

    @property
    def has_write_permission(self) -> bool:
        """Whether this system asks a permission before it writes. Says nothing about what the permission will answer."""
        return self._write_permission is not None

    def _permission_settles(self) -> bool:
        """Whether the write permission offers `commit` and `abort`, to be told how a write it allowed ended."""
        check = self._write_permission
        return check is not None and callable(getattr(check, "commit", None)) and callable(getattr(check, "abort", None))

    def _tell_permission(self, how: str) -> None:
        """Tell a settling permission how the write it allowed ended. One that raises while being told does not hide
        the write or its failure."""
        if self._permission_settles():
            try:
                getattr(self._write_permission, how)()
            except Exception:  # noqa: BLE001 - the write has happened or failed; the permission's trouble stays its own
                pass

    def _store_marks(self) -> tuple[int, ...]:
        """The number of records in every section the store keeps, to tell whether a failed write changed anything.

        A change that replaces a record in place without adding any would not show; the gated methods that write also
        append to the audit trail or add a record, so a write that got far enough to matter does show."""
        store = self.store
        return tuple(len(section) for section in (
            store.artifacts, store.provenance_events, store.epistemic_events, store.evidence_links, store.lineage_events,
            store.audit_events, store.road_signs, store.discoveries, store.uncertainties, store.conflicts,
            store.rule_decisions))

    def _require_write_permission(self, operation: str, args: tuple, kwargs: Mapping[str, Any]) -> None:
        """Ask the write permission, if one was given. Only the value True permits; the store is not touched."""
        check = self._write_permission
        if check is None:
            return
        try:
            verdict = check(build_request(operation, args, kwargs))
        except Exception as exc:  # a check that cannot answer never permits
            raise WritePermissionRefused(
                operation, f"the write permission raised {type(exc).__name__}: {exc}; nothing was written"
            ) from exc
        if verdict is not True:
            raise WritePermissionRefused(
                operation, "the write permission did not say yes (only True permits); nothing was written"
            )

    def _verify_human(self, operation: str, actor, target_ids: tuple[str, ...], content: str | None,
                      authorization_basis: str | None, attestation) -> None:
        """Ask the human verifier. Only the value True permits; the store is not touched."""
        check = self._human_verifier
        if check is None:
            return
        try:
            verdict = check(build_human_request(operation, actor, target_ids, content, authorization_basis,
                                                attestation))
        except Exception as exc:  # a verifier that cannot answer never permits
            raise HumanVerificationRefused(
                operation, f"the human verifier raised {type(exc).__name__}: {exc}; nothing was written"
            ) from exc
        if verdict is not True:
            raise HumanVerificationRefused(
                operation, "the human verifier did not say yes (only True permits); nothing was written"
            )

    def _gate_human(self, operation: str, actor, target_ids: tuple[str, ...], content: str | None,
                    authorization_basis: str | None) -> None:
        """The managers' way to ask the human verifier, for a demotion they are about to make. A call beneath a
        facade method that has already asked does not ask again."""
        if self._human_verifier is not None and not self._human_depth:
            self._verify_human(operation, actor, target_ids, content, authorization_basis, None)

    def _refuse_removed_text(self, operation: str, content) -> None:
        """Raise ErasedContentRefused when ``content`` is text a human erased or redacted: the same text, or the same
        ignoring case and spacing. A record removed before that second fingerprint was kept matches exact text only."""
        if not isinstance(content, str):
            return  # not text, so it matches nothing; what takes it says what is wrong with it
        removed = [a for a in self.store.artifacts.values()
                   if a.state in (ArtifactState.ERASED, ArtifactState.REDACTED)]
        loose = loose_content_digest(content) if removed else None
        if loose is None:
            return
        exact_matches, loose_matches = {content_digest(content)}, {loose}
        if self._tombstone_key is not None:
            exact_matches |= {tombstone_digest(self._tombstone_key, d) for d in exact_matches}
            loose_matches |= {tombstone_digest(self._tombstone_key, d) for d in loose_matches}
        ids = tuple(a.artifact_id for a in removed
                    if a.content_digest in exact_matches or (a.metadata or {}).get(_REMOVED_TEXT_KEY) in loose_matches)
        if ids:
            raise ErasedContentRefused(operation, ids)

    def _store_artifact(
        self,
        content: str,
        *,
        actor: Actor | None = None,
        provenance_status: ProvenanceStatus | None = None,
        epistemic_status: EpistemicStatus = EpistemicStatus.UNKNOWN,
        source_material: tuple[str, ...] = (),
        topics: tuple[str, ...] = (),
        instrument: str | None = None,
        confidence: float | None = None,
        presentation_priority: int = 0,
        thread_id: str | None = None,
        branch_id: str | None = None,
        machine_processing: tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        human_independent_origin: bool = False,
        reason: str = "material ingested",
        authorization_basis: str | None = None,
    ) -> Artifact:
        if not isinstance(epistemic_status, EpistemicStatus):
            raise TypeError(f"epistemic_status must be an EpistemicStatus; got {epistemic_status!r}")
        actor = actor or Actor.system()
        metadata = dict(metadata or {})
        for source_id in source_material:
            self.store.require_artifact(source_id)
        machine_source_ids = tuple(
            source_id
            for source_id in source_material
            if self.store.require_artifact(source_id).machine_origin
        )
        if provenance_status is None:
            if actor.kind is ActorType.HUMAN:
                # User-established only when a human states a basis and no
                # machine material is in the lineage. A human who states no
                # basis stays uncertain until one is given.
                provenance_status = (
                    ProvenanceStatus.USER_ESTABLISHED
                    if authorization_basis and not machine_source_ids
                    else ProvenanceStatus.PROVENANCE_UNCERTAIN
                )
            elif actor.kind is ActorType.MODEL:
                provenance_status = ProvenanceStatus.ASSISTANT_PROPOSED
            else:
                provenance_status = ProvenanceStatus.PROVENANCE_UNCERTAIN
        if machine_source_ids:
            metadata["machine_source_ids"] = machine_source_ids
            metadata["human_independent_origin"] = human_independent_origin
            self.rules.evaluate(
                "CCC-PROVENANCE-003",
                True,
                reason="machine source lineage is retained separately from container authorship",
                evidence=machine_source_ids,
            )
        self.epistemic.validate_initial(actor=actor, status=epistemic_status)
        if provenance_status in {ProvenanceStatus.USER_ESTABLISHED, ProvenanceStatus.USER_ACCEPTED}:
            self.rules.evaluate(
                "CCC-PROVENANCE-002",
                actor.kind is ActorType.HUMAN,
                reason="user-level provenance at ingestion requires a human actor",
            )
        user_level = provenance_status in {ProvenanceStatus.USER_ESTABLISHED, ProvenanceStatus.USER_ACCEPTED}
        if actor.kind is ActorType.HUMAN and not authorization_basis and (user_level or not machine_source_ids):
            # The caller named no basis. The record says so, rather than
            # inventing one. Uncertain human material with machine lineage is
            # not marked: its status already carries the doubt. A user-level
            # status without a basis is always marked, whatever its lineage.
            authorization_basis = _BASIS_NOT_STATED
            metadata["authorization_basis_stated"] = False
        if actor.kind in {ActorType.MODEL, ActorType.SYSTEM}:
            metadata["machine_generated"] = True
            machine_processing = tuple(machine_processing) or (reason,)
        artifact = Artifact(
            artifact_id=new_id("artifact"),
            content=content,
            origin=actor,
            provenance_status=provenance_status,
            epistemic_status=epistemic_status,
            topics=tuple(topics),
            source_material=tuple(source_material),
            instrument=instrument,
            confidence=confidence,
            presentation_priority=presentation_priority,
            thread_id=thread_id,
            branch_id=branch_id,
            machine_processing_history=tuple(machine_processing),
            metadata=metadata or {},
        )
        self.provenance.register(
            artifact,
            actor=actor,
            status=provenance_status,
            reason=reason,
            authorization_basis=authorization_basis,
        )
        self.store.add_artifact(artifact)
        self.audit_trail.record(
            actor=actor,
            operation="INGEST",
            object_id=artifact.artifact_id,
            previous_state=None,
            new_state=_state(artifact),
            reason=reason,
            provenance=artifact.provenance_status,
            constitutional_rule="CCC-PROVENANCE-001",
            authorization_basis=authorization_basis,
        )
        return artifact

    # The front door: asks the write permission once, then does exactly what _store_artifact does. decide and _version
    # call _store_artifact directly, so a human's decision and a corrected, amended or superseding version never ask.
    # _ingest is the same door under the name callers already reach for, so it asks too.
    ingest = _asks_permission("ingest")(_refuses_removed_text("ingest")(_not_a_conclusion(_store_artifact)))
    _ingest = _asks_permission("ingest")(_refuses_removed_text("ingest")(_not_a_conclusion(_store_artifact)))

    @_asks_permission("record")
    @_refuses_removed_text("record")
    @_not_a_conclusion
    def record(self, content: str, **kwargs) -> Artifact:
        return self._store_artifact(content, **kwargs)

    def _make_conclusion(
        self,
        conclusion: str,
        *,
        evidence_ids: tuple[str, ...] = (),
        actor: Actor | None = None,
        method: str = "machine inference",
        confidence: float | None = None,
        source_material: tuple[str, ...] = (),
        machine_consensus: bool = False,
        topics: tuple[str, ...] = (),
    ) -> Artifact:
        self._refuse_removed_text("conclusion", conclusion)
        actor = actor or Actor.model()
        artifact = self._store_artifact(
            conclusion,
            actor=actor,
            provenance_status=ProvenanceStatus.ASSISTANT_PROPOSED,
            epistemic_status=EpistemicStatus.INFERENCE,
            source_material=tuple(dict.fromkeys((*source_material, *evidence_ids))),
            confidence=confidence,
            topics=topics,
            machine_processing=(method,),
            metadata={"machine_consensus": machine_consensus, "method": method},
            reason=method,
        )
        for evidence_id in evidence_ids:
            self.evidence.attach_evidence(
                artifact.artifact_id,
                evidence_id,
                actor=actor,
                rationale=f"{method} uses this material",
            )
        return self.store.require_artifact(artifact.artifact_id)

    derive = _asks_permission("derive")(_make_conclusion)
    _derive = _asks_permission("derive")(_make_conclusion)

    @_asks_permission("infer")
    def infer(self, conclusion: str, **kwargs) -> Artifact:
        return self._make_conclusion(conclusion, **kwargs)

    @_asks_permission("interpret")
    def interpret(self, interpretation: str, **kwargs) -> Artifact:
        kwargs.setdefault("method", "machine interpretation")
        artifact = self._make_conclusion(interpretation, **kwargs)
        return self.epistemic.transition(
            artifact.artifact_id,
            EpistemicStatus.INTERPRETATION,
            actor=kwargs.get("actor") or Actor.model(),
            reason="interpretive status explicitly recorded",
            evidence_ids=tuple(kwargs.get("evidence_ids", ())),
        )

    @_asks_permission("attach_evidence")
    def attach_evidence(self, claim_id: str, evidence_id: str, *, actor: Actor | None = None, rationale: str, support_strength: float | None = None):
        return self.evidence.attach_evidence(
            claim_id,
            evidence_id,
            actor=actor or Actor.system(),
            rationale=rationale,
            support_strength=support_strength,
        )

    def evidence_root(self, artifact_id: str) -> tuple[str, ...]:
        return self.evidence.evidence_root(artifact_id)

    def trace_evidence_chain(self, artifact_id: str):
        return self.evidence.trace_evidence_chain(artifact_id)

    def validate_evidence_chain(self, artifact_id: str):
        return self.evidence.validate_evidence_chain(artifact_id)

    @_human_only("establish_provenance", targets=("artifact_id", "evidence_ids"))
    def establish_provenance(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str, evidence_ids: tuple[str, ...] = ()):
        return self.provenance.establish_provenance(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, evidence_ids=evidence_ids)

    @_human_only("accept", targets=("artifact_id", "evidence_ids"))
    def accept(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str, evidence_ids: tuple[str, ...] = ()):
        return self.provenance.accept(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, evidence_ids=evidence_ids)

    @_human_only("reject", targets=("artifact_id",))
    def reject(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str):
        return self.provenance.reject(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis)

    @_human_only("classify", targets=("artifact_id", "evidence_ids"),
                 when=lambda system, a: _is_human_held_change(system, a))
    def classify(self, artifact_id: str, status: EpistemicStatus, *, actor: Actor, reason: str, evidence_ids: tuple[str, ...] = ()):
        return self.epistemic.classify(artifact_id, status, actor=actor, reason=reason, evidence_ids=evidence_ids)

    @_human_only("ratify", targets=("artifact_id", "evidence_ids"))
    def ratify(
        self,
        artifact_id: str,
        *,
        actor: Actor,
        reason: str,
        authorization_basis: str,
        status: ProvenanceStatus = ProvenanceStatus.USER_ACCEPTED,
        evidence_ids: tuple[str, ...] = (),
    ):
        if status is ProvenanceStatus.USER_ESTABLISHED:
            return self.establish_provenance(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, evidence_ids=evidence_ids)
        return self.accept(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, evidence_ids=evidence_ids)

    @_human_only("decide", targets=("recommendation_id",), content="choice")
    def decide(
        self,
        choice: str,
        *,
        actor: Actor,
        reason: str,
        authorization_basis: str,
        recommendation_id: str | None = None,
        options: Sequence[str] = (),
        selected_option: str | None = None,
        rejected: Mapping[str, str] | None = None,
        deferred: Sequence[str] = (),
        assumptions: Sequence[str] = (),
    ) -> Artifact:
        """Record a human decision; a model recommendation is never a decision.

        Optionally records how it was reached, in the shape of the decision
        records in decisions/: the options considered, the one selected,
        each other option's disposition (rejected with a reason, or deferred,
        which is not rejection), and the assumptions the decision rests on.
        When options are given, every option other than the selected one
        must be rejected or deferred, so no alternative is dismissed
        silently. All of it is stored with the decision and in its audit
        entry; a decision recorded without it is unchanged.
        """

        self.rules.evaluate(
            "CCC-HUMAN-001",
            actor.kind is ActorType.HUMAN and bool(authorization_basis),
            reason="decision authority belongs to the human actor",
            evidence=(recommendation_id,) if recommendation_id else (),
        )
        if recommendation_id is not None:
            self.store.require_artifact(recommendation_id)
        how = _decision_record(options, selected_option, rejected, deferred, assumptions)
        decision = self._store_artifact(
            choice,
            actor=actor,
            provenance_status=ProvenanceStatus.USER_ESTABLISHED,
            epistemic_status=EpistemicStatus.HISTORICAL_RECORD,
            source_material=(recommendation_id,) if recommendation_id else (),
            metadata={"decision": True, "recommendation_id": recommendation_id, **how},
            reason=reason,
            authorization_basis=authorization_basis,
        )
        self.audit_trail.record(
            actor=actor,
            operation="DECIDE",
            object_id=decision.artifact_id,
            previous_state=None,
            new_state={"decision": True, "recommendation_id": recommendation_id, **how},
            reason=reason,
            provenance=decision.provenance_status,
            evidence=(recommendation_id,) if recommendation_id else (),
            constitutional_rule="CCC-HUMAN-001",
            authorization_basis=authorization_basis,
        )
        return decision

    @_human_only("correct", targets=("artifact_id",), content="content")
    def correct(self, artifact_id: str, *, content: str, actor: Actor, reason: str, authorization_basis: str) -> Artifact:
        return self._version(artifact_id, content=content, actor=actor, reason=reason, authorization_basis=authorization_basis, relationship=RelationshipType.CORRECTS, operation="CORRECT")

    @_human_only("amend", targets=("artifact_id",), content="content")
    def amend(self, artifact_id: str, *, content: str, actor: Actor, reason: str, authorization_basis: str) -> Artifact:
        return self._version(artifact_id, content=content, actor=actor, reason=reason, authorization_basis=authorization_basis, relationship=RelationshipType.AMENDS, operation="AMEND")

    @_human_only("supersede", targets=("artifact_id",), content="content")
    def supersede(self, artifact_id: str, *, content: str, actor: Actor, reason: str, authorization_basis: str) -> Artifact:
        return self._version(artifact_id, content=content, actor=actor, reason=reason, authorization_basis=authorization_basis, relationship=RelationshipType.SUPERSEDES, operation="SUPERSEDE")

    def _version(self, artifact_id: str, *, content: str, actor: Actor, reason: str, authorization_basis: str, relationship: RelationshipType, operation: str) -> Artifact:
        old = self.store.require_artifact(artifact_id)
        self.rules.evaluate(
            "CCC-HUMAN-001",
            actor.kind is ActorType.HUMAN and bool(authorization_basis),
            reason="historical lifecycle changes require an explicit human operation",
        )
        if relationship is RelationshipType.SUPERSEDES:
            # One successor per record (carried over from innovation_os's
            # "superseded_decision_cannot_be_current", 2026-10-07). Superseding
            # a record twice would leave two replacements that each look
            # current, a conflict nothing records. Supersede the newest one
            # instead. Corrections and amendments of an old version stay
            # allowed: fixing the historical record is legitimate.
            successors = [
                event.source_id
                for event in self.lineage.related(artifact_id, RelationshipType.SUPERSEDES)
                if event.target_id == artifact_id
            ]
            if successors:
                raise InvalidTransition(
                    f"{artifact_id} is already superseded by {successors[0]}; "
                    "supersede that record instead"
                )
        new_artifact = self._store_artifact(
            content,
            actor=actor,
            provenance_status=ProvenanceStatus.USER_ESTABLISHED,
            epistemic_status=old.epistemic_status,
            source_material=(artifact_id,),
            topics=old.topics,
            instrument=old.instrument,
            confidence=old.confidence,
            presentation_priority=old.presentation_priority,
            thread_id=old.thread_id,
            branch_id=old.branch_id,
            metadata={"version_of": artifact_id, "operation": operation},
            reason=reason,
            authorization_basis=authorization_basis,
        )
        self.lineage.link(
            new_artifact.artifact_id,
            artifact_id,
            relationship,
            actor=actor,
            reason=reason,
            previous_state=_state(old)["epistemic_status"],
            new_state=_state(new_artifact)["epistemic_status"],
            provenance=new_artifact.provenance_status,
        )
        self.audit_trail.record(
            actor=actor,
            operation=operation,
            object_id=artifact_id,
            previous_state=_state(old),
            new_state={"replacement_id": new_artifact.artifact_id, "relationship": relationship.value},
            reason=reason,
            provenance=new_artifact.provenance_status,
            constitutional_rule="CCC-HISTORY-001",
            authorization_basis=authorization_basis,
        )
        return new_artifact

    # Relationship types that have their own gated lifecycle methods -- they
    # must not be recorded through the generic relate() door, which would
    # skip the state changes and human-authorization those operations carry.
    _LIFECYCLE_RELATIONSHIPS = frozenset({
        RelationshipType.CORRECTS, RelationshipType.AMENDS, RelationshipType.SUPERSEDES,
        RelationshipType.REDACTS, RelationshipType.ERASES,
    })

    @_asks_permission("relate")
    def relate(self, source_id: str, target_id: str, relationship: RelationshipType, *,
               actor: Actor, reason: str, evidence: tuple[str, ...] = ()):
        """Record a typed, immutable relationship edge between two objects
        that is not a lifecycle change -- e.g. INSTANTIATES ("Citadel
        instantiates the VSA principle"), DERIVED_FROM, RELATED_TO. Lifecycle
        relationships (CORRECTS/AMENDS/SUPERSEDES/REDACTS/ERASES) are refused
        here; use correct()/amend()/supersede()/redact()/erase()."""
        if relationship in self._LIFECYCLE_RELATIONSHIPS:
            raise ValueError(
                f"{relationship.value} is a lifecycle relationship -- record it via its "
                "own method (correct/amend/supersede/redact/erase), not relate()"
            )
        return self.lineage.link(
            source_id, target_id, relationship, actor=actor, reason=reason, evidence=evidence,
        )

    @_human_only("redact", targets=("artifact_id",))
    def redact(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str) -> Artifact:
        return self._make_unavailable(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, state=ArtifactState.REDACTED, relationship=RelationshipType.REDACTS, operation="REDACT")

    @_human_only("erase", targets=("artifact_id",))
    def erase(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str) -> Artifact:
        return self._make_unavailable(artifact_id, actor=actor, reason=reason, authorization_basis=authorization_basis, state=ArtifactState.ERASED, relationship=RelationshipType.ERASES, operation="ERASE")

    def _negative_finding_grounds(self, artifact: Artifact) -> tuple[str, ...]:
        """Why this record is a negative finding (Article XVIII), or () if it is not.

        Covers what CCC can see: a human rejection, material to a conflict (open
        or resolved), or a CONTRADICTS edge. It does not cover every kind of
        non-confirmed claim.
        """
        grounds = []
        if artifact.provenance_status is ProvenanceStatus.REJECTED:
            grounds.append("rejected")
        if any(artifact.artifact_id in c.material_ids for c in self.store.conflicts.values()):
            grounds.append("material to a conflict")
        if self.lineage.related(artifact.artifact_id, RelationshipType.CONTRADICTS):
            grounds.append("contradiction edge")
        return tuple(grounds)

    def _make_unavailable(self, artifact_id: str, *, actor: Actor, reason: str, authorization_basis: str, state: ArtifactState, relationship: RelationshipType, operation: str) -> Artifact:
        old = self.store.require_artifact(artifact_id)
        self.rules.evaluate(
            "CCC-HUMAN-001",
            actor.kind is ActorType.HUMAN and bool(authorization_basis),
            reason=f"{operation.lower()} is a human sovereign operation",
        )
        grounds = self._negative_finding_grounds(old)
        self.rules.evaluate(
            "CCC-HISTORY-003",
            not grounds,
            reason=f"{operation.lower()} refused: negative finding ({', '.join(grounds)}); supersede it instead",
            evidence=(artifact_id,),
        )
        metadata = {**old.metadata, f"{operation.lower()}_reason": reason}
        metadata = _without_decision_text(metadata)
        kept_digest = old.content_digest
        if old.content is not None:
            loose = loose_content_digest(old.content)
            if loose:
                metadata[_REMOVED_TEXT_KEY] = loose
        if self._tombstone_key is not None:
            # A plain fingerprint of removed text lets anyone confirm a guess at it; a keyed one does not (A16).
            # A record removed once already holds keyed ones; keying them again would lose the match.
            def keyed(digest: str) -> str:
                return digest if digest.startswith(TOMBSTONE_PREFIX) else tombstone_digest(self._tombstone_key, digest)

            if kept_digest:
                kept_digest = keyed(kept_digest)
            for name in ("text_digest", _REMOVED_TEXT_KEY):
                if isinstance(metadata.get(name), str):
                    metadata[name] = keyed(metadata[name])
        updated = replace(
            old,
            content=None,
            content_digest=kept_digest,
            state=state,
            updated_at=utc_now(),
            metadata=metadata,
        )
        self.store.replace_artifact(updated)
        # The decision's own audit entry repeats what was weighed, so it loses the same text.
        self.store.audit_events[:] = [
            replace(event, new_state=_without_decision_text(event.new_state))
            if event.object_id == artifact_id and event.operation == "DECIDE" else event
            for event in self.store.audit_events
        ]
        self.lineage.link(
            artifact_id,
            artifact_id,
            relationship,
            actor=actor,
            reason=reason,
            previous_state=old.state.value,
            new_state=state.value,
            provenance=old.provenance_status,
        )
        invalidated = self.evidence.invalidate_dependents(artifact_id, actor=self.system_actor, reason=f"{operation.lower()} root unavailable: {reason}")
        self.audit_trail.record(
            actor=actor,
            operation=operation,
            object_id=artifact_id,
            previous_state=_state(old),
            new_state={**_state(updated), "invalidated_dependents": list(invalidated)},
            reason=reason,
            provenance=updated.provenance_status,
            constitutional_rule="CCC-HISTORY-002",
            authorization_basis=authorization_basis,
        )
        return updated

    # record_road_sign is the same act as detect_road_sign under another name, so both ask. Neither calls the
    # other here (each goes straight to the road sign manager), so a yes is asked for once, never twice.
    @_asks_permission("detect_road_sign")
    def detect_road_sign(self, **kwargs):
        return self._road_signs.detect_road_sign(**kwargs)

    @_asks_permission("record_road_sign")
    def record_road_sign(self, **kwargs):
        return self._road_signs.record_road_sign(**kwargs)

    def link_road_sign(self, *args, **kwargs):
        return self.road_signs.link_road_sign(*args, **kwargs)

    def query_road_signs(self, **kwargs):
        return self.road_signs.query_road_signs(**kwargs)

    # discover is the bare way to create a finding, for any actor; record_external_finding is the strict way. Both
    # create the same kind of record, so both ask.
    @_asks_permission("discover")
    def discover(self, **kwargs):
        return self._discovery.discover(**kwargs)

    def recurring_groups(self, *, min_occurrences: int = 1):
        """Read-only: the groups of linked machine findings CCC has recorded,
        most serious first (see ccc/recurring.py). Each group carries its
        stage, its independent occurrences, its re-observed duplicates, its
        first and last dates, and whether it has reached the point where CCC
        raises REPEATED_RETURN road signs (needs_human_review). Recomputed
        from the store on every call; nothing is written."""
        from .recurring import recurring_groups

        return recurring_groups(self.store.discoveries, min_occurrences=min_occurrences)

    @_asks_permission("record_external_finding")
    def record_external_finding(self, finding, *, actor: Actor,
                                 epistemic_status: EpistemicStatus = EpistemicStatus.INFERENCE,
                                 allow_private_source: bool = False):
        """Record a finding from an external evidence-search system (such as
        Ecology's FindingRecord) as a CCC anomaly.

        This package does not import the producing system. Anything
        supplying `.conclusion`, `.method`, `.source_material`,
        `.confidence`, `.verified`, and (optionally) `.evidence` -- a tuple
        of (source, excerpt) pairs -- can be recorded this way; the contract
        is structural, not a dependency.

        Four refusals, none of them silent downgrades:

        - A finding whose `.source_material` names a private source is
          refused unless `allow_private_source=True` is passed explicitly.
          Which sources are private is the caller's statement
          (`private_source_markers` at construction), not CCC's: CCC names
          no repositories. Until it is stated, every machine finding is
          refused (PrivateSourcesNotStated), so the guard cannot be lost by
          forgetting to configure it. A content-search system pointed at a
          private corpus by mistake must not silently leak into an audit
          trail. This is a narrow substring check, not a general secrets
          scanner.

        - An unverified finding (`.verified` is False) is refused outright:
          an honest non-answer is not an anomaly worth recording.
        - A finding can only be machine-originated -- pass a MODEL or
          SYSTEM actor, never HUMAN, since nothing external to CCC gets to
          assert something as a human-established fact.
        - Internal self-inconsistency is refused: `.verified` True with no
          `.source_material`, or a `.confidence` outside [0, 1], is not a
          finding CCC can trust just because the boolean says so. This
          catches sloppy or malformed input; it does not, by itself, stop a
          deliberately forged one -- nothing here cryptographically proves
          `.verified` was honestly computed by whatever produced it. That
          requires a sealed, hash-verified claim (HERALD's discipline, not
          this intake), and isn't solved here.

        Duplicate detection is content-based and anti-probabilistic
        (measured by the attached text matcher, cccb.matching), not a path comparison: it asks how implausible this
        finding's content overlap with an existing discovery would be as
        pure coincidence between two independent, honest processes, using
        the entropy of the matched text, not whether file paths line up.
        This is never proof either finding is genuine -- two forgeries can
        match each other perfectly and this will say so with full
        confidence. It only says the overlap is not plausibly accidental.

        A duplicate is still recorded, not silently absorbed: the point is
        an auditable, timestamped fact that this was re-observed, locked in
        via `relationships` pointing at what it matches and a `method`
        string carrying the anti-probability and match length -- not a
        second ANOMALY that would let a re-run query inflate an
        independent-occurrence count into a false pattern. Anything
        counting toward pattern-advancement later must exclude
        duplicate-tagged records; that filtering isn't built yet, but the
        tag it depends on now exists and is on the record.
        """
        if not isinstance(epistemic_status, EpistemicStatus):
            raise TypeError(f"epistemic_status must be an EpistemicStatus; got {epistemic_status!r}")
        if self.text_matcher is None:
            raise TextMatcherMissing(
                "refusing to record a machine finding with no text matcher "
                "attached: without it a re-submitted finding could count as a "
                "new occurrence and climb the anomaly -> pattern ladder. "
                + _MATCHER_HINT
            )
        if self.private_source_markers is None:
            raise PrivateSourcesNotStated(
                "refusing to record a machine finding before the private sources "
                "are stated: pass CCCSystem(private_source_markers=...), an empty "
                "collection if there are none, so the private-source guard cannot "
                "be lost by omission"
            )
        if not finding.verified:
            raise ValueError(
                "refusing to record an unverified finding as a discovery -- "
                "an honest non-answer is not an anomaly"
            )
        if actor.kind not in (ActorType.MODEL, ActorType.SYSTEM):
            raise ValueError(
                "an external finding is machine-originated by construction; "
                "pass a MODEL or SYSTEM actor, not HUMAN"
            )
        if not finding.source_material:
            raise ValueError(
                "a verified finding with no source_material is "
                "self-inconsistent -- refusing to record it"
            )
        if not all(isinstance(s, str) and s for s in finding.source_material):
            raise ValueError(
                f"source_material {finding.source_material!r} contains a "
                "non-string or empty entry -- refusing a self-inconsistent finding"
            )
        # Shape is validated (all entries are real, non-empty strings) --
        # only now is it safe to search them for a private-source marker.
        if not allow_private_source and any(
            marker in source
            for source in finding.source_material
            for marker in self.private_source_markers
        ):
            raise ValueError(
                f"source_material {finding.source_material!r} names a known-private "
                "source (one of the stated private_source_markers) -- refusing to "
                "record it into the audit trail without allow_private_source=True"
            )
        if not finding.conclusion or (
                isinstance(finding.conclusion, str) and not finding.conclusion.strip()):
            raise ValueError(
                "a verified finding with an empty conclusion (or one that is only "
                "whitespace) is self-inconsistent -- refusing to record it"
            )
        if finding.confidence is not None and not 0.0 <= finding.confidence <= 1.0:
            raise ValueError(
                f"confidence {finding.confidence!r} is outside [0, 1] -- "
                "refusing a self-inconsistent finding"
            )

        evidence = getattr(finding, "evidence", ())
        for pair in evidence:
            if (not isinstance(pair, tuple) or len(pair) != 2
                    or not all(isinstance(x, str) and x.strip() for x in pair)):
                raise ValueError(
                    f"evidence entry {pair!r} is not a (source, excerpt) pair "
                    "of non-empty strings -- refusing a malformed finding "
                    "rather than raising a bare TypeError deeper in the call"
                )
        supporting_evidence = tuple(f"{source}: {excerpt}" for source, excerpt in evidence)
        # Before anything is written: a finding must not carry removed text back, as its conclusion or as an excerpt.
        for text in (finding.conclusion, *(excerpt for _source, excerpt in evidence)):
            self._refuse_removed_text("record_external_finding", text)
        comparison_text = "\n".join(excerpt for _source, excerpt in evidence) or finding.conclusion

        # Duplicate check first. The matcher measures; CCC decides what a
        # duplicate means (below: linked, tagged, never counted).
        known = self.store.discoveries
        duplicate = apply_duplicate_cutoff(
            checked_duplicate(self.text_matcher.duplicate_of(comparison_text), known),
            self.duplicate_threshold)

        method = finding.method
        relationships: tuple = ()
        if duplicate is not None:
            matched_id, anti_probability, match_length = duplicate
            relationships = (matched_id,)
            method = (
                f"{finding.method} -- {_DUPLICATE_METHOD_MARKER}: anti-probability "
                f"{anti_probability:.3e} of coincidental match, "
                f"{match_length} char overlap with {matched_id}"
            )

        # Recurrence: a non-duplicate finding whose concept signature
        # matches an existing discovery is a fresh, independent occurrence
        # of the same pattern -- APM's 2nd (or 3rd). Checked only when this
        # is NOT an anti-probability duplicate: a re-observation of the same
        # content is the opposite signal and must not advance a pattern.
        is_duplicate = bool(relationships)
        recurrence = None if is_duplicate else apply_recurrence_cutoff(
            checked_recurrence(self.text_matcher.recurrence_of(comparison_text), known),
            self.recurrence_threshold)

        # Semantic evidence, when a provider is attached. Consulted for its
        # opinion and recorded either way; it never overrides the lexical
        # verdict, because a semantic-only match is a CANDIDATE and
        # establishes nothing. See ccc/semantic.py for why that asymmetry
        # exists -- a model's judgement does not silently become
        # authoritative in a governed store.
        recurrence_decision = None
        if not is_duplicate:
            recurrence_decision = evaluate_recurrence(
                text=comparison_text,
                lexical_match=recurrence is not None,
                semantic_index=self.semantic_index,
                semantic_threshold=self.semantic_threshold,
            )
            if recurrence_decision.is_candidate:
                # Lexical found nothing and semantic did. Recorded as an
                # observable indicator, not acted on: escalation still
                # requires the mechanism CCC actually trusts.
                self._flag_semantic_candidate(record_actor=actor,
                                              decision=recurrence_decision)

        representative_id = None
        if recurrence is not None:
            _best_id, best_jaccard, matches = recurrence
            # A pattern is a cluster of linked occurrences, not one record,
            # and lexical drift fragments it: occurrence #5 can match #2 and
            # #4 without matching #1. Expand each lexical match to its whole
            # cluster by following relationships back to roots already on
            # record, so a chain d1 <- d2 <- d3 resolves as one cluster even
            # when this finding only matched d3. Without this, escalation
            # branches on a fragment and mints a parallel PATTERN.
            cluster: set = {did for did, _j in matches}
            frontier = list(cluster)
            while frontier:
                did = frontier.pop()
                for rel in self.store.discoveries[did].relationships:
                    if rel in self.store.discoveries and rel not in cluster:
                        cluster.add(rel)
                        frontier.append(rel)
            # A duplicate is a re-observation, not an independent occurrence.
            # It stays in `cluster` for reachability -- a recurrence that
            # only matched a re-observation still has to reach the real root
            # through it -- but it is not itself an occurrence, so it is
            # excluded from the count and from representative selection.
            occurrences = [
                did for did in cluster
                if _DUPLICATE_METHOD_MARKER not in self.store.discoveries[did].method
            ] or list(cluster)
            # Representative: the occurrence furthest along the APM ladder,
            # ordered by event-time (when the underlying evidence occurred),
            # breaking ties by discovery_id for determinism. Event time is
            # preserved separately from created_at (when CCC learned of it);
            # discoveries with no known event time fall back to created_at.
            representative_id = min(
                occurrences,
                key=lambda did: (
                    -_STAGE_RANK[self.store.discoveries[did].stage],
                    _effective_event_time(self.store.discoveries[did]),
                    did,
                ),
            )
            rep = self.store.discoveries[representative_id]
            # Link the representative only, not every cluster member: a
            # strong pattern can recur hundreds of times, and every member
            # links the representative anyway, so the star is fully
            # reconstructable without an O(cluster) tuple on each record.
            relationships = (*relationships, representative_id)
            method = (
                f"{method} -- recurrence of {representative_id} "
                f"(best concept overlap {best_jaccard:.0%}, cluster stage "
                f"{rep.stage.value}, {len(occurrences)} prior occurrence(s))"
            )

        event_start_date = getattr(finding, "event_start_date", None)
        event_end_date = getattr(finding, "event_end_date", None)

        record = self._discovery.discover(
            source_material=finding.source_material,
            method=method,
            conclusion=finding.conclusion,
            confidence=finding.confidence,
            supporting_evidence=supporting_evidence,
            actor=actor,
            epistemic_status=epistemic_status,
            stage=AnalysisStage.ANOMALY,
            relationships=relationships,
            event_start_date=event_start_date,
            event_end_date=event_end_date,
        )

        if representative_id is not None:
            rep = self.store.discoveries[representative_id]
            if rep.stage is AnalysisStage.ANOMALY:
                # 2nd independent occurrence -> the pattern is real enough
                # to investigate. A machine may make this transition;
                # discovery.py only gates MANDATE behind a human.
                self._discovery.advance(
                    representative_id, stage=AnalysisStage.PATTERN, actor=actor,
                    reason=f"2nd independent occurrence detected: {record.discovery_id}",
                )
            elif rep.stage is AnalysisStage.PATTERN:
                # 3rd (or later) occurrence. MANDATE is human-only -- this
                # advances nothing. Every 3rd-and-later occurrence records
                # its OWN REPEATED_RETURN road sign (an observable
                # indicator, explicitly not a conclusion): APM's rule is
                # halt-and-review on the third strike, and a per-occurrence
                # trail is the pressure that produces -- each sign still
                # carries pattern_id + occurrence_count, so a reviewer can
                # still collapse them by pattern.
                self._flag_repeated_return(
                    representative_id, record.discovery_id, actor,
                    occurrence_count=len(occurrences) + 1,
                )
            # rep.stage is MANDATE: a human already established it. The new
            # occurrence is linked (via relationships, above) and nothing
            # else -- the machine does not get to add to a human's mandate.

        self.store.discovery_match_texts[record.discovery_id] = comparison_text
        # A provider that failed used to leave no trace at all: the decision
        # went out of scope and the trail filled with correct-looking
        # lexical_only verdicts while a whole signal was dead (measured
        # 2026-09-08). The failure is now an audit event on the finding.
        if recurrence_decision is not None and recurrence_decision.semantic_error:
            self.audit_trail.record(
                actor=self.system_actor,
                operation="semantic_provider_failed",
                object_id=record.discovery_id,
                previous_state=None,
                new_state={
                    "semantic_provider": recurrence_decision.semantic_provider,
                    "semantic_threshold": recurrence_decision.semantic_threshold,
                    "semantic_error": recurrence_decision.semantic_error,
                    "decision": recurrence_decision.decision,
                },
                reason="the semantic provider did not answer; this decision is lexical-only",
            )
        self._index_match_text(record.discovery_id, comparison_text)
        if self.semantic_index is not None:
            try:
                self.semantic_index.add(record.discovery_id, comparison_text)
            except Exception:  # noqa: BLE001
                # A provider that cannot index must not stop CCC recording a
                # finding. Losing the provider costs reach, never integrity.
                pass
        return record

    def _flag_repeated_return(
        self, pattern_id: str, occurrence_id: str, actor: Actor, *, occurrence_count: int
    ) -> None:
        """Record a REPEATED_RETURN road sign for the 3rd-or-later
        occurrence of a pattern. One sign per occurrence -- APM halts and
        reviews on the third strike, and the per-occurrence trail is that
        pressure made visible. `occurrence_count` is the true count of
        independent (non-duplicate) occurrences on record including this
        one; `pattern_id` groups the signs for a reviewer who wants them
        collapsed."""
        self._road_signs.detect_road_sign(
            category=RoadSignCategory.REPEATED_RETURN,
            observation=(
                f"occurrence {occurrence_count} of pattern {pattern_id}: {occurrence_id} "
                "-- MANDATE candidate, human establishment required"
            ),
            actor=actor,
            linked_ids=(pattern_id, occurrence_id),
            metadata={"pattern_id": pattern_id, "occurrence_count": occurrence_count},
        )

    def _flag_semantic_candidate(self, *, record_actor: Actor, decision) -> None:
        """Record an UNEXPECTED_CONNECTION road sign for a semantic-only match.

        Lexical recurrence found nothing and the semantic provider did. That
        is a relationship worth a reviewer's attention and NOT a recurrence:
        it establishes nothing, advances no stage, and joins no cluster.

        A road sign is the right shape for it precisely because a road sign is
        an observable indicator and explicitly not a conclusion -- which is
        exactly what a model's similarity score is. The threshold, provider
        and nearest score travel in the metadata so the reviewer can judge the
        claim rather than take it.
        """
        nearest = decision.semantic_matches[0] if decision.semantic_matches else None
        self._road_signs.detect_road_sign(
            category=RoadSignCategory.UNEXPECTED_CONNECTION,
            observation=(
                "semantic-only recurrence candidate: lexical matching found no "
                "prior occurrence, "
                + (f"but {decision.semantic_provider} places this nearest to "
                   f"{nearest.finding_id} at similarity {nearest.similarity:.3f} "
                   f"(threshold {decision.semantic_threshold}). "
                   if nearest else "")
                + "Candidate only -- establishes no recurrence and advances no stage."
            ),
            actor=record_actor,
            linked_ids=tuple(m.finding_id for m in decision.semantic_matches[:3]),
            metadata={
                "decision": decision.decision,
                "semantic_provider": decision.semantic_provider,
                "semantic_threshold": decision.semantic_threshold,
                "nearest_similarity": nearest.similarity if nearest else None,
                "established": False,
            },
        )

    @_human_only("advance_discovery", targets=("discovery_id", "evidence_ids"), forwards_to=DiscoveryManager.advance,
                 when=lambda system, a: a["stage"] is AnalysisStage.MANDATE)
    def advance_discovery(self, *args, **kwargs):
        return self.discovery.advance(*args, **kwargs)

    @_human_only("adopt_discovery", targets=("discovery_id",), forwards_to=DiscoveryManager.adopt)
    def adopt_discovery(self, *args, **kwargs):
        return self.discovery.adopt(*args, **kwargs)

    def detect_conflict(self, **kwargs):
        return self.conflict.detect_conflict(**kwargs)

    def classify_conflict(self, *args, **kwargs):
        return self.conflict.classify_conflict(*args, **kwargs)

    def present_conflict(self, *args, **kwargs):
        return self.conflict.present_conflict(*args, **kwargs)

    def request_human_resolution(self, *args, **kwargs):
        return self.conflict.request_human_resolution(*args, **kwargs)

    @_human_only("record_resolution", targets=("conflict_id",), content="choice",
                 forwards_to=ConflictManager.record_resolution)
    def record_resolution(self, *args, **kwargs):
        return self.conflict.record_resolution(*args, **kwargs)

    def ask(self, **kwargs):
        return self.human_resolution.ask(**kwargs)

    @_human_only("resolve_uncertainty", targets=("uncertainty_id",), content="choice",
                 forwards_to=HumanResolutionManager.resolve)
    def resolve_uncertainty(self, *args, **kwargs):
        return self.human_resolution.resolve(*args, **kwargs)

    def query(self, **kwargs):
        return self.query_engine.query(**kwargs)

    def present(self, *args, **kwargs):
        return self.query_engine.present(*args, **kwargs)

    def audit(self, *, object_id: str | None = None, operation: str | None = None):
        if object_id is not None:
            return self.audit_trail.for_object(object_id)
        return self.query_engine.query_audit(operation=operation)

    def resolve(self, object_id: str, *, kind: str = "uncertainty", actor: Actor, reason: str, authorization_basis: str, **kwargs):
        """Resolve one explicitly named human-resolution surface."""

        if kind == "uncertainty":
            return self.resolve_uncertainty(
                object_id,
                choice=kwargs["choice"],
                actor=actor,
                reason=reason,
                authorization_basis=authorization_basis,
            )
        if kind == "conflict":
            return self.record_resolution(
                object_id,
                choice=kwargs["choice"],
                actor=actor,
                reason=reason,
                authorization_basis=authorization_basis,
            )
        raise ValueError(f"unknown resolution kind: {kind}")

    def validate_constitution(self) -> dict[str, Any]:
        violations: list[str] = []
        checks = 0
        for artifact in self.store.artifacts.values():
            checks += 1
            if artifact.machine_origin and artifact.provenance_status in {ProvenanceStatus.USER_ACCEPTED, ProvenanceStatus.USER_ESTABLISHED}:
                events = self.provenance.history(artifact.artifact_id)
                if not any(event.human_originating and event.to_status in {ProvenanceStatus.USER_ACCEPTED, ProvenanceStatus.USER_ESTABLISHED} for event in events):
                    violations.append(f"{artifact.artifact_id}: machine-origin user status lacks human event")
            if artifact.state in {ArtifactState.REDACTED, ArtifactState.ERASED}:
                checks += 1
                if artifact.content is not None:
                    violations.append(f"{artifact.artifact_id}: unavailable state retains content")
        for link in self.store.evidence_links.values():
            checks += 1
            if link.active:
                evidence = self.store.get_artifact(link.evidence_id)
                if evidence is None or not evidence.available:
                    violations.append(f"{link.link_id}: active link points to unavailable evidence")
        for sign in self.store.road_signs.values():
            checks += 1
            if sign.is_conclusion:
                violations.append(f"{sign.road_sign_id}: road sign is marked conclusion")
        for event in self.store.audit_events:
            checks += 1
            if event.actor.kind not in {ActorType.HUMAN, ActorType.SYSTEM, ActorType.MODEL, ActorType.EXTERNAL}:
                violations.append(f"{event.event_id}: unknown audit actor")
        return {
            "valid": not violations,
            "checks": checks,
            "violations": tuple(violations),
            "rule_version": self.rules.version,
            "constitutional_source": "BUILD_DIRECTIVE_ONLY; RATIFIED CCC TEXT NOT PRESENT",
        }

    def save(self, path: str | Path | None = None) -> Path:
        return self.store.save(path, integrity_key=self._integrity_key)

    @classmethod
    def load(cls, path: str | Path, *, semantic_index=None,
             semantic_threshold: float = DEFAULT_SEMANTIC_THRESHOLD,
             text_matcher=None,
             duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
             recurrence_threshold: float = DEFAULT_RECURRENCE_THRESHOLD,
             private_source_markers=None,
             write_permission: WritePermission | None = None,
             human_verifier: HumanVerifier | None = None,
             allow_unguarded_writes: bool = False,
             allow_unverified_humans: bool = False,
             integrity_key: bytes | None = None,
             tombstone_key: bytes | None = None) -> "CCCSystem":
        # The provider is attached at load so the derived semantic index is
        # rebuilt from the store along with the lexical ones. Neither guard is
        # saved with the store, so a reloaded system has them only if they are
        # given here again, or the flags say building without them is deliberate.
        return cls(store=CCCStore.load(path, integrity_key=integrity_key), semantic_index=semantic_index,
                   semantic_threshold=semantic_threshold, text_matcher=text_matcher,
                   duplicate_threshold=duplicate_threshold, recurrence_threshold=recurrence_threshold,
                   private_source_markers=private_source_markers,
                   write_permission=write_permission, human_verifier=human_verifier,
                   allow_unguarded_writes=allow_unguarded_writes, allow_unverified_humans=allow_unverified_humans,
                   integrity_key=integrity_key, tombstone_key=tombstone_key)
