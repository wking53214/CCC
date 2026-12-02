"""Session resume packet, built on demand from CCC's own open items.

Read-only. Nothing is stored and nothing is written to the audit trail. The
packet is a snapshot of what is still unresolved in a CCCSystem at the moment
it is built.

What CCC can supply:
- active_pins: uncertainty records still waiting for a human choice, and
  conflict records not yet resolved.
- active_concepts: the road sign categories linked to those open pins.

What CCC does not store, so the caller must supply: id, title,
current_problem and next_action.

The output uses the same packet type and version as Synapsis's resume packet.
Synapsis was retired on 2026-10-09 without merging its reader, so the reader
lives here: read_resume_packet checks a packet and returns its state, and
load_resume_packet does the same for a JSON file. Ported from Synapsis PR #5
(commit 693e912), buried in Graveyard at
synapsis/2026-10-09-full-retirement/synapsis-full-history.bundle.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from .models import ConflictStatus

RESUME_PACKET_TYPE = "synapsis_resume_packet"
RESUME_PACKET_VERSION = "1.0"

_TEXT_FIELDS = ("packet_id", "title", "current_problem", "next_action")
_STATE_TEXT = ("id", "title", "current_problem", "next_action")
_STATE_LISTS = ("active_concepts", "active_pins")


def open_pins(system: Any) -> list[str]:
    """Ids of open uncertainty and unresolved conflict records, in store order."""
    store = system.store
    pins = [
        record.uncertainty_id
        for record in store.uncertainties.values()
        if record.requires_human_resolution and record.resolved_choice is None
    ]
    pins.extend(
        record.conflict_id
        for record in store.conflicts.values()
        if record.status is not ConflictStatus.RESOLVED
    )
    return pins


def active_concepts(system: Any, pins: list[str]) -> list[str]:
    """Road sign categories linked to any open pin, deduplicated in store order."""
    pin_set = set(pins)
    concepts: list[str] = []
    for sign in system.store.road_signs.values():
        if not pin_set.intersection(sign.linked_ids):
            continue
        value = sign.category.value
        if value not in concepts:
            concepts.append(value)
    return concepts


def build_resume_packet(
    system: Any,
    *,
    packet_id: str,
    title: str,
    current_problem: str,
    next_action: str,
    created: datetime | None = None,
) -> dict[str, Any]:
    """Build a resume packet dict from the system's open items. Read-only."""
    values = {
        "packet_id": packet_id,
        "title": title,
        "current_problem": current_problem,
        "next_action": next_action,
    }
    for name in _TEXT_FIELDS:
        if not isinstance(values[name], str):
            raise TypeError(f"resume packet field {name!r} must be a string")

    pins = open_pins(system)
    when = created if created is not None else datetime.now(UTC)
    return {
        "packet_type": RESUME_PACKET_TYPE,
        "version": RESUME_PACKET_VERSION,
        "state": {
            "id": packet_id,
            "title": title,
            "current_problem": current_problem,
            "next_action": next_action,
            "active_concepts": active_concepts(system, pins),
            "active_pins": pins,
            "created": when.isoformat(),
        },
    }


def read_resume_packet(data: Any) -> dict[str, Any]:
    """Check a resume packet and return a copy of its state.

    Refuses anything that does not match, so a damaged or foreign packet fails
    loudly instead of resuming from wrong data: the packet type, the version,
    every required field and each field's type are checked. In the returned
    state, "created" is a datetime. Raises ValueError.
    """
    if not isinstance(data, dict):
        raise ValueError("resume packet must be a JSON object")
    if data.get("packet_type") != RESUME_PACKET_TYPE:
        raise ValueError(f"not a resume packet (packet_type={data.get('packet_type')!r})")
    if data.get("version") != RESUME_PACKET_VERSION:
        raise ValueError(f"unsupported resume packet version {data.get('version')!r}")

    state = data.get("state")
    if not isinstance(state, dict):
        raise ValueError("resume packet has no state object")
    for name in _STATE_TEXT:
        if not isinstance(state.get(name), str):
            raise ValueError(f"resume packet field {name!r} must be a string")
    for name in _STATE_LISTS:
        value = state.get(name)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"resume packet field {name!r} must be a list of strings")

    created = state.get("created")
    if not isinstance(created, str):
        raise ValueError("resume packet field 'created' must be an ISO timestamp")
    try:
        when = datetime.fromisoformat(created)
    except ValueError as exc:
        raise ValueError("resume packet field 'created' is not a valid ISO timestamp") from exc

    result = {name: state[name] for name in _STATE_TEXT}
    result.update({name: list(state[name]) for name in _STATE_LISTS})
    result["created"] = when
    return result


def load_resume_packet(path: str) -> dict[str, Any]:
    """Read a resume packet from a JSON file and check it (see read_resume_packet)."""
    with open(path, encoding="utf-8") as handle:
        return read_resume_packet(json.load(handle))
