"""A save never writes over a state file that changed since this system read or wrote it.

Without this, a system loaded before an erasure and saved after it put the erased text back on disk
and dropped the erase events.
"""

import pytest

from ccc import Actor, ArtifactState, CCCSystem
from ccc.errors import StaleStateError

OPEN = dict(allow_unguarded_writes=True, allow_unverified_humans=True)
HUMAN = Actor.human("h")
MODEL = Actor.model("m")


def _erase(system, artifact_id):
    system.erase(artifact_id, actor=HUMAN, reason="withdrawn", authorization_basis="test")


def _saved_with_one_record(tmp_path):
    path = tmp_path / "state.json"
    system = CCCSystem(**OPEN)
    record = system.ingest("secret text", actor=MODEL)
    system.save(path)
    return path, system, record.artifact_id


def test_a_copy_loaded_before_an_erasure_cannot_save_over_it(tmp_path):
    path, first, artifact_id = _saved_with_one_record(tmp_path)
    older = CCCSystem.load(path, **OPEN)
    _erase(first, artifact_id)
    first.save(path)
    erased_file = path.read_bytes()

    with pytest.raises(StaleStateError):
        older.save(path)

    assert path.read_bytes() == erased_file
    assert CCCSystem.load(path, **OPEN).store.artifacts[artifact_id].state is ArtifactState.ERASED


def test_the_persistence_path_is_protected_too(tmp_path):
    path, first, artifact_id = _saved_with_one_record(tmp_path)
    older = CCCSystem(persistence_path=path, **OPEN)
    _erase(first, artifact_id)
    first.save(path)

    with pytest.raises(StaleStateError):
        older.save()


def test_a_fresh_system_cannot_overwrite_a_saved_state_it_never_read(tmp_path):
    path, _first, _artifact_id = _saved_with_one_record(tmp_path)
    before = path.read_bytes()

    with pytest.raises(StaleStateError):
        CCCSystem(**OPEN).save(path)

    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_one_system_can_keep_saving_and_a_reload_can_save(tmp_path):
    path, first, artifact_id = _saved_with_one_record(tmp_path)
    first.ingest("more", actor=MODEL)
    first.save(path)
    _erase(first, artifact_id)
    first.save(path)

    reloaded = CCCSystem.load(path, **OPEN)
    reloaded.ingest("after reload", actor=MODEL)
    reloaded.save(path)

    assert len(CCCSystem.load(path, **OPEN).store.artifacts) == 3


def test_an_empty_file_is_not_a_saved_state(tmp_path):
    path = tmp_path / "state.json"
    path.touch()
    CCCSystem(**OPEN).save(path)
    assert path.stat().st_size > 0
