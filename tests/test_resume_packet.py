"""CCC resume packet: built on demand from open items, read-only.

Covers which items become pins, which road sign categories become concepts,
that building a packet changes nothing in the system, the packet shape
shared with Synapsis, and reading a packet back.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ccc import Actor, CCCSystem, RoadSignCategory
from ccc.models import ConflictClass, ConflictRecord, ConflictStatus
from ccc.resume_packet import build_resume_packet, load_resume_packet, read_resume_packet


def _build(system, **overrides):
    values = {
        "packet_id": "STATE-0001",
        "title": "Example thread",
        "current_problem": "Preserve and continue the analysis",
        "next_action": "Re-run the scan",
        "created": datetime(2026, 10, 9, 12, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return build_resume_packet(system, **values)


def _ask(system, question="Which reading holds?"):
    return system.ask(
        context="test context",
        question=question,
        actor=Actor.system(),
    )


def _conflict(conflict_id="conflict_test"):
    return ConflictRecord(
        conflict_id=conflict_id,
        material_ids=("artifact_a", "artifact_b"),
        classification=ConflictClass.EVIDENCE_VS_EVIDENCE,
        why_material="two sources disagree",
        choices=("keep a", "keep b"),
        downstream_consequences=(),
        remaining_uncertainty=(),
        detected_by=Actor.system(),
    )


def test_empty_system_has_no_pins_or_concepts():
    packet = _build(CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True))

    assert packet["state"]["active_pins"] == []
    assert packet["state"]["active_concepts"] == []


def test_open_uncertainty_is_a_pin():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    record = _ask(system)

    packet = _build(system)

    assert packet["state"]["active_pins"] == [record.uncertainty_id]


def test_resolved_uncertainty_is_not_a_pin():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    record = _ask(system)
    system.resolve_uncertainty(
        record.uncertainty_id,
        choice="keep the first reading",
        actor=Actor.human(),
        reason="human chose",
        authorization_basis="test",
    )

    packet = _build(system)

    assert packet["state"]["active_pins"] == []


def test_unresolved_conflict_is_a_pin_and_resolved_one_is_not():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    open_conflict = _conflict("conflict_open")
    system.store.add_conflict(open_conflict)
    system.store.add_conflict(
        replace(_conflict("conflict_done"), status=ConflictStatus.RESOLVED)
    )

    packet = _build(system)

    assert packet["state"]["active_pins"] == ["conflict_open"]


def test_road_sign_linked_to_open_pin_contributes_its_category():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    record = _ask(system)
    system.detect_road_sign(
        observation="the same question came back",
        category=RoadSignCategory.REPEATED_RETURN,
        actor=Actor.system(),
        linked_ids=(record.uncertainty_id,),
    )

    packet = _build(system)

    assert packet["state"]["active_concepts"] == ["repeated_return"]


def test_road_sign_linked_to_nothing_open_is_left_out():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    _ask(system)
    system.detect_road_sign(
        observation="an unrelated shift",
        category=RoadSignCategory.BREAKTHROUGH,
        actor=Actor.system(),
        linked_ids=("uncertainty_already_closed",),
    )

    packet = _build(system)

    assert packet["state"]["active_concepts"] == []


def test_building_a_packet_changes_nothing():
    system = CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True)
    record = _ask(system)
    system.detect_road_sign(
        observation="the same question came back",
        category=RoadSignCategory.REPEATED_RETURN,
        actor=Actor.system(),
        linked_ids=(record.uncertainty_id,),
    )
    system.store.add_conflict(_conflict())

    audit_before = len(system.audit_trail.all())
    counts_before = (
        len(system.store.uncertainties),
        len(system.store.road_signs),
        len(system.store.conflicts),
    )

    _build(system)
    _build(system)

    assert len(system.audit_trail.all()) == audit_before
    assert counts_before == (
        len(system.store.uncertainties),
        len(system.store.road_signs),
        len(system.store.conflicts),
    )


def test_packet_has_the_shared_shape():
    packet = _build(CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True))

    assert packet["packet_type"] == "synapsis_resume_packet"
    assert packet["version"] == "1.0"
    assert set(packet["state"]) == {
        "id",
        "title",
        "current_problem",
        "next_action",
        "active_concepts",
        "active_pins",
        "created",
    }
    assert packet["state"]["id"] == "STATE-0001"
    assert packet["state"]["created"] == "2026-10-09T12:00:00+00:00"


def test_created_defaults_to_now_in_utc():
    packet = build_resume_packet(
        CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True),
        packet_id="STATE-0002",
        title="t",
        current_problem="p",
        next_action="n",
    )

    created = datetime.fromisoformat(packet["state"]["created"])
    assert created.tzinfo is not None


@pytest.mark.parametrize(
    "field", ["packet_id", "title", "current_problem", "next_action"]
)
def test_rejects_a_non_string_field(field):
    values = {
        "packet_id": "STATE-0001",
        "title": "t",
        "current_problem": "p",
        "next_action": "n",
    }
    values[field] = None

    with pytest.raises(TypeError, match=field):
        build_resume_packet(CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True), **values)


# Reading packets back. Ported from Synapsis PR #5 (never merged); see the
# module docstring.


def _packet_dict():
    return _build(CCCSystem(allow_unguarded_writes=True, allow_unverified_humans=True))


def test_built_packet_reads_back_with_every_field(tmp_path):
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(_packet_dict()), encoding="utf-8")

    state = load_resume_packet(str(path))

    assert state == {
        "id": "STATE-0001",
        "title": "Example thread",
        "current_problem": "Preserve and continue the analysis",
        "next_action": "Re-run the scan",
        "active_concepts": [],
        "active_pins": [],
        "created": datetime(2026, 10, 9, 12, 0, tzinfo=UTC),
    }


def test_read_rejects_wrong_packet_type():
    data = _packet_dict()
    data["packet_type"] = "some_other_packet"

    with pytest.raises(ValueError, match="not a resume packet"):
        read_resume_packet(data)


def test_read_rejects_unsupported_version():
    data = _packet_dict()
    data["version"] = "2.0"

    with pytest.raises(ValueError, match="unsupported resume packet version"):
        read_resume_packet(data)


def test_read_rejects_missing_state():
    data = _packet_dict()
    del data["state"]

    with pytest.raises(ValueError, match="no state object"):
        read_resume_packet(data)


def test_read_rejects_missing_required_text_field():
    data = _packet_dict()
    del data["state"]["next_action"]

    with pytest.raises(ValueError, match="next_action"):
        read_resume_packet(data)


def test_read_rejects_list_field_given_as_a_string():
    data = _packet_dict()
    data["state"]["active_pins"] = "PIN-0001"

    with pytest.raises(ValueError, match="active_pins"):
        read_resume_packet(data)


def test_read_rejects_bad_timestamp():
    data = _packet_dict()
    data["state"]["created"] = "not a time"

    with pytest.raises(ValueError, match="created"):
        read_resume_packet(data)


def test_load_rejects_non_object_file(tmp_path):
    path = tmp_path / "packet.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(ValueError, match="JSON object"):
        load_resume_packet(str(path))


def test_reading_does_not_change_the_packet():
    data = _packet_dict()
    before = json.dumps(data, sort_keys=True)

    state = read_resume_packet(data)
    state["active_pins"].append("PIN-X")

    assert json.dumps(data, sort_keys=True) == before
