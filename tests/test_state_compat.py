"""state.json written by a newer version or a fork loads, and keeps its fields."""

import json
from pathlib import Path

import pytest

from warmtree.cli import main
from warmtree.config import Config
from warmtree.pool import Pool, PoolError, Slot


def _add_slot_field(pool: Pool, name: str, value: object) -> None:
    """Write a field this version does not know into every slot in state.json."""
    data = json.loads(pool.state_path.read_text(encoding="utf-8"))
    for slot in data["slots"]:
        slot[name] = value
    pool.state_path.write_text(json.dumps(data), encoding="utf-8")


def test_state_with_an_unknown_slot_field_loads(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    _add_slot_field(pool, "warm_pid", 4242)

    [slot] = pool.status()
    assert slot.name == "slot-1"
    assert slot.state == "ready"


def test_an_unknown_slot_field_survives_take_and_release(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    _add_slot_field(pool, "warm_pid", 4242)

    pool.take("feature")
    pool.release("feature")

    data = json.loads(pool.state_path.read_text(encoding="utf-8"))
    assert [slot.get("warm_pid") for slot in data["slots"]] == [4242]


def test_a_slot_round_trips_with_no_extra_key_on_disk(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    pool.take("feature")

    data = json.loads(pool.state_path.read_text(encoding="utf-8"))
    [slot] = pool.status()
    assert slot.to_dict() == data["slots"][0]
    assert "extra" not in data["slots"][0]


def test_remove_refuses_a_slot_in_a_state_it_does_not_know(repo: Path):
    pool = Pool(repo, Config(size=2))
    pool.fill()
    data = json.loads(pool.state_path.read_text(encoding="utf-8"))
    data["slots"][1]["state"] = "held"
    data["slots"][1]["held_by"] = "someone"
    pool.state_path.write_text(json.dumps(data), encoding="utf-8")
    held = Path(data["slots"][1]["path"])
    (held / "work.txt").write_text("unsaved\n", encoding="utf-8")

    with pytest.raises(PoolError, match="slot-2 is in state 'held'"):
        pool.remove(["slot-2"])
    with pytest.raises(PoolError, match="slot-2 is in state 'held'"):
        pool.remove(all_slots=True)

    assert (held / "work.txt").exists()
    assert [slot.name for slot in pool.status()] == ["slot-1", "slot-2"]


def test_known_fields_win_over_extras_and_are_written_first():
    slot = Slot(
        name="slot-1",
        path="p",
        state="ready",
        extra={"state": "taken", "fork_note": 1},
    )
    data = slot.to_dict()
    assert data["state"] == "ready"
    assert data["fork_note"] == 1
    assert list(data)[0] == "name"


def test_status_json_shows_only_fields_this_version_knows(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.chdir(repo)
    main(["fill"])
    pool = Pool(repo, Config(size=2))
    _add_slot_field(pool, "du_bytes", 999)
    _add_slot_field(pool, "fork_note", "x")
    capsys.readouterr()

    assert main(["status", "--json"]) == 0
    slots = json.loads(capsys.readouterr().out)
    assert all("du_bytes" not in slot and "fork_note" not in slot for slot in slots)
