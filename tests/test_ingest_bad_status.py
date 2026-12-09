"""A bad epistemic_status is refused before anything is stored.

It used to be stored and then raise AttributeError, which left a record the
saved file could not reload."""
from __future__ import annotations

import pytest

from ccc import Actor, CCCSystem, EpistemicStatus


def _system(path=None):
    return CCCSystem(persistence_path=path, allow_unguarded_writes=True, allow_unverified_humans=True)


def test_an_invalid_status_raises_and_stores_nothing_and_the_saved_file_reloads(tmp_path):
    path = tmp_path / "state.json"
    system = _system(path)
    kept = system.ingest("kept", actor=Actor.human("w"), epistemic_status=EpistemicStatus.THEORY)
    before = set(system.store.artifacts)
    audit_before = len(system.store.audit_events)
    decisions_before = len(system.store.rule_decisions)

    with pytest.raises(TypeError, match="epistemic_status must be an EpistemicStatus"):
        system.ingest("bogus one", actor=Actor.human("w"), epistemic_status="bogus")

    assert set(system.store.artifacts) == before
    assert len(system.store.audit_events) == audit_before
    assert len(system.store.rule_decisions) == decisions_before

    system.save()
    again = _system(path)
    assert set(again.store.artifacts) == {kept.artifact_id}
