"""state.json written by a newer version or a fork loads, and keeps its fields."""

import json
from pathlib import Path

from warmtree.config import Config
from warmtree.pool import Pool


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
