"""Text a human erased or redacted does not come back through a write door, and erasing a decision
takes its options with it.

The match ignores case, spacing, invisible format characters and Unicode compatibility forms. It does
not catch a rewording. A human who wants the text back says so with ``correct``.
"""

import json
import unicodedata
from dataclasses import dataclass, replace

import pytest

from ccc import Actor, CCCSystem, EpistemicStatus
from ccc.errors import ErasedContentRefused

OPEN = dict(allow_unguarded_writes=True, allow_unverified_humans=True)
HUMAN = Actor.human("h")
MODEL = Actor.model("m")
KEY = b"k" * 32
TEXT = "Caf\u00e9 patient has a withdrawn finding"

VARIANTS = [
    TEXT,
    TEXT + " ",
    "  " + TEXT.replace(" ", "  "),
    TEXT.upper(),
    unicodedata.normalize("NFD", TEXT),
    TEXT.replace("finding", "find\u200bing"),
    TEXT.replace(" ", "\n"),
]


def _erased(remove="erase", **kwargs):
    system = CCCSystem(**OPEN, **kwargs)
    record = system.ingest(TEXT, actor=MODEL)
    getattr(system, remove)(record.artifact_id, actor=HUMAN, reason="r", authorization_basis="b")
    return system, record.artifact_id


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("remove", ["erase", "redact"])
@pytest.mark.parametrize("variant", VARIANTS)
def test_removed_text_is_refused_at_ingest(variant, remove, key):
    system, artifact_id = _erased(remove, tombstone_key=key)
    with pytest.raises(ErasedContentRefused) as info:
        system.ingest(variant, actor=Actor.model("other"))
    assert info.value.artifact_ids == (artifact_id,)
    assert len(system.store.artifacts) == 1


@pytest.mark.parametrize("door", [
    lambda s, t: s.ingest(t, actor=HUMAN, authorization_basis="b"),
    lambda s, t: s._ingest(t, actor=MODEL),
    lambda s, t: s.record(t, actor=MODEL),
    lambda s, t: s.derive(t, actor=MODEL),
    lambda s, t: s.infer(t, actor=MODEL),
    lambda s, t: s.interpret(t, actor=MODEL),
])
def test_every_artifact_write_door_refuses_it(door):
    system, _ = _erased()
    with pytest.raises(ErasedContentRefused):
        door(system, TEXT.upper())
    assert len(system.store.artifacts) == 1


@pytest.mark.parametrize("door", [
    lambda s, t: s.discover(source_material=(), method="m", conclusion=t, confidence=None, actor=MODEL),
    lambda s, t: s.discovery.discover(source_material=(), method="m", conclusion=t, confidence=None, actor=MODEL),
])
def test_a_discovery_cannot_carry_it_back(door):
    system, _ = _erased()
    with pytest.raises(ErasedContentRefused):
        door(system, TEXT + " ")
    assert not system.store.discoveries


def test_the_refusal_survives_save_and_load(tmp_path):
    system, _ = _erased(tombstone_key=KEY)
    path = system.save(tmp_path / "s.json")
    reloaded = CCCSystem.load(path, tombstone_key=KEY, **OPEN)
    with pytest.raises(ErasedContentRefused):
        reloaded.ingest(TEXT.upper(), actor=MODEL)


def test_redacting_an_erased_record_does_not_lose_the_fingerprint():
    system, artifact_id = _erased(tombstone_key=KEY)
    system.redact(artifact_id, actor=HUMAN, reason="r", authorization_basis="b")
    for variant in (TEXT, TEXT.upper()):
        with pytest.raises(ErasedContentRefused):
            system.ingest(variant, actor=MODEL)


def test_a_record_removed_before_this_check_still_refuses_the_exact_text():
    system, artifact_id = _erased()
    artifact = system.store.artifacts[artifact_id]
    old = {k: v for k, v in artifact.metadata.items() if k != "removed_text_digest"}
    system.store.replace_artifact(replace(artifact, metadata=old))
    with pytest.raises(ErasedContentRefused):
        system.ingest(TEXT, actor=MODEL)


def test_a_human_brings_it_back_with_correct():
    system, artifact_id = _erased()
    restored = system.correct(artifact_id, content=TEXT, actor=HUMAN, reason="erased by mistake",
                              authorization_basis="b")
    assert restored.content == TEXT


def test_other_text_is_still_taken_in():
    system, _ = _erased()
    assert system.ingest(TEXT + " but a different one", actor=MODEL).content
    assert system.ingest("unrelated", actor=MODEL, epistemic_status=EpistemicStatus.UNKNOWN).content


def test_erasing_a_decision_removes_what_was_weighed():
    system = CCCSystem(**OPEN)
    decision = system.decide("choose A", actor=HUMAN, reason="r", authorization_basis="b",
                             options=("choose A", "SECRET-OPTION", "SECRET-LATER"), selected_option="choose A",
                             rejected={"SECRET-OPTION": "SECRET-WHY"}, deferred=("SECRET-LATER",),
                             assumptions=("SECRET-ASSUMPTION",))
    system.erase(decision.artifact_id, actor=HUMAN, reason="r", authorization_basis="b")

    saved = json.dumps(system.store.snapshot(), default=str)
    for secret in ("SECRET-OPTION", "SECRET-LATER", "SECRET-WHY", "SECRET-ASSUMPTION", "choose A"):
        assert secret not in saved
    assert system.store.artifacts[decision.artifact_id].metadata["decision"] is True
    assert [e.operation for e in system.store.audit_events if e.object_id == decision.artifact_id][-1] == "ERASE"


class _Matcher:
    """The shape CCC needs from a text matcher, matching nothing."""

    def add(self, key, text):
        pass

    def duplicate_of(self, text):
        return None

    def recurrence_of(self, text):
        return None


@dataclass
class _Finding:
    conclusion: str
    excerpt: str
    method: str = "m"
    source_material: tuple = ("notes.md",)
    confidence: float = 0.5
    verified: bool = True

    @property
    def evidence(self):
        return (("notes.md", self.excerpt),)


@pytest.mark.parametrize("finding", [
    _Finding(conclusion=TEXT.upper(), excerpt="something else"),
    _Finding(conclusion="something else", excerpt=TEXT + " "),
])
def test_an_external_finding_cannot_carry_it_back(finding):
    system, _ = _erased(text_matcher=_Matcher(), private_source_markers=())
    with pytest.raises(ErasedContentRefused):
        system.record_external_finding(finding, actor=MODEL)
    assert not system.store.discoveries


def test_an_external_finding_with_other_text_is_still_recorded():
    system, _ = _erased(text_matcher=_Matcher(), private_source_markers=())
    system.record_external_finding(_Finding(conclusion="unrelated", excerpt="other"), actor=MODEL)
    assert len(system.store.discoveries) == 1
