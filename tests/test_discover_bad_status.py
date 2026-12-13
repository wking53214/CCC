"""A bad epistemic_status is refused before anything is stored, by both ways of
making a finding: discover and record_external_finding.

Each used to store the record and then raise AttributeError, leaving a record
with no audit event."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import pytest

from ccc import Actor, CCCSystem
from cccb import TextMatcher


@dataclass(frozen=True)
class _Finding:
    conclusion: str
    method: str
    source_material: Tuple[str, ...]
    confidence: Optional[float]
    verified: bool
    evidence: Tuple[Tuple[str, str], ...] = ()


def _system():
    return CCCSystem(
        text_matcher=TextMatcher(),
        private_source_markers=(),
        allow_unguarded_writes=True,
        allow_unverified_humans=True,
    )


def _counts(system):
    store = system.store
    return (
        set(store.discoveries),
        len(store.audit_events),
        len(store.rule_decisions),
        len(store.road_signs),
    )


def test_discover_with_a_string_status_raises_and_stores_nothing():
    system = _system()
    before = _counts(system)

    with pytest.raises(TypeError, match="epistemic_status must be an EpistemicStatus"):
        system.discover(
            source_material=("a.md",),
            method="m",
            conclusion="c",
            confidence=0.5,
            actor=Actor.model("m"),
            epistemic_status="bogus",
        )

    assert _counts(system) == before


def test_record_external_finding_with_a_string_status_raises_and_stores_nothing():
    system = _system()
    before = _counts(system)
    finding = _Finding(
        conclusion="The README oversells the code.",
        method="m",
        source_material=("a.md", "b.py"),
        confidence=0.6,
        verified=True,
    )

    with pytest.raises(TypeError, match="epistemic_status must be an EpistemicStatus"):
        system.record_external_finding(finding, actor=Actor.model("m"), epistemic_status="bogus")

    assert _counts(system) == before
    assert not system.store.discovery_match_texts
