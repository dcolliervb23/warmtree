"""`sweep` judges the branch a slot has checked out, not the name it was taken
under. Agents take a slot under a placeholder and rename the branch once they
know what the work is; the recorded name then never merges."""

import os
from pathlib import Path

from tests.conftest import git as run_git
from tests.test_sweep import merge_into_main
from tests.test_sweep_squash import squash_into_main
from warmtree import git
from warmtree.cli import main
from warmtree.config import Config
from warmtree.pool import BASE_REASON, Pool


def renamed_slot(repo: Path, pool: Pool, taken_as: str = "tmp-1") -> Path:
    """A slot taken as `taken_as` whose branch was renamed to feat/real."""
    slot, _ = pool.take(taken_as)
    path = Path(slot.path)
    run_git("branch", "-q", "-m", "feat/real", cwd=path)
    (path / "real.txt").write_text("real\n")
    run_git("add", ".", cwd=path)
    run_git("commit", "-q", "-m", "real work", cwd=path)
    return path


def test_sweep_releases_a_renamed_slot_whose_branch_was_squash_merged(repo: Path):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)
    sha = squash_into_main(repo, "feat/real")

    [result] = pool.sweep()

    assert (result.branch, result.taken_as, result.action, result.reason) == (
        "feat/real",
        "tmp-1",
        "released",
        f"squash-merged as {sha}; branch kept",
    )
    [slot] = pool.status()
    assert (slot.state, slot.branch) == ("ready", None)
    assert git.branch_exists(repo, "feat/real")


def test_sweep_releases_a_renamed_slot_whose_branch_was_merged(repo: Path):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)
    merge_into_main(repo, "feat/real")

    [result] = pool.sweep()

    assert (result.branch, result.taken_as, result.action, result.reason) == (
        "feat/real",
        "tmp-1",
        "released",
        "merged",
    )
    assert pool.status()[0].state == "ready"
    assert not git.branch_exists(repo, "feat/real")


def test_sweep_keeps_a_renamed_slot_whose_branch_is_not_merged(repo: Path):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)

    [result] = pool.sweep()

    assert (result.branch, result.taken_as, result.action, result.reason) == (
        "feat/real",
        "tmp-1",
        "kept",
        "not merged",
    )
    [slot] = pool.status()
    assert (slot.state, slot.branch) == ("taken", "tmp-1")


def test_sweep_keeps_a_slot_switched_to_the_base_branch(repo: Path):
    pool = Pool(repo, Config(size=0))
    slot, _ = pool.take("tmp-1")
    path = Path(slot.path)
    run_git("checkout", "-q", "--ignore-other-worktrees", "main", cwd=path)
    run_git("branch", "-q", "-D", "tmp-1", cwd=path)

    [result] = pool.sweep()

    assert (result.taken_as, result.action, result.reason) == (
        "tmp-1",
        "kept",
        BASE_REASON,
    )
    assert pool.status()[0].state == "taken"
    assert git.branch_exists(repo, "main")


def test_sweep_skips_a_renamed_slot_whose_new_name_another_slot_holds(repo: Path):
    pool = Pool(repo, Config(size=0))
    other, _ = pool.take("feat/real")
    run_git("checkout", "-q", "--detach", cwd=Path(other.path))
    (Path(other.path) / "uncommitted.txt").write_text("keeps it taken\n")
    slot, _ = pool.take("tmp-1")
    run_git("checkout", "-q", "feat/real", cwd=Path(slot.path))
    run_git("branch", "-q", "-D", "tmp-1", cwd=Path(slot.path))
    (Path(slot.path) / "real.txt").write_text("real\n")
    run_git("add", ".", cwd=Path(slot.path))
    run_git("commit", "-q", "-m", "real work", cwd=Path(slot.path))
    merge_into_main(repo, "feat/real")

    results = {r.name: r for r in pool.sweep()}

    renamed = results[slot.name]
    assert renamed.action == "skipped"
    assert f"{other.name} is also taken for feat/real" in renamed.reason
    assert {s.name: (s.state, s.branch) for s in pool.status()} == {
        other.name: ("taken", "feat/real"),
        slot.name: ("taken", "tmp-1"),
    }
    assert git.branch_exists(repo, "feat/real")


def test_sweep_keeps_the_recorded_name_when_a_live_session_holds_the_slot(
    repo: Path,
):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)
    merge_into_main(repo, "feat/real")
    pool._update_slot("slot-1", lease_pid=os.getpid())  # alive, not our parent

    [result] = pool.sweep()

    assert result.action == "skipped"
    assert "is held by process" in result.reason
    assert pool.taken("tmp-1").name == "slot-1"


def test_cli_sweep_names_the_placeholder_beside_the_branch(
    repo: Path, capsys, monkeypatch
):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "slot-1 (feat/real, taken as tmp-1): not merged\n" in out
    assert "(squash-merged branches show here" in out


def test_sweep_judges_the_recorded_branch_while_it_still_exists(repo: Path):
    pool = Pool(repo, Config(size=0))
    slot, _ = pool.take("tmp-1")
    path = Path(slot.path)
    run_git("switch", "-q", "-c", "feat/next", cwd=path)
    merge_into_main(repo, "feat/next")

    [result] = pool.sweep()

    assert result.branch == "tmp-1"
    assert result.action == "skipped"
    assert git.head_branch(path) == "feat/next"


def test_sweep_keeps_a_slot_moved_on_to_a_fresh_branch_after_the_rename(
    repo: Path,
):
    pool = Pool(repo, Config(size=0))
    path = renamed_slot(repo, pool)
    merge_into_main(repo, "feat/real")
    run_git("switch", "-q", "-c", "feat/next", "main", cwd=path)

    [result] = pool.sweep()

    assert (result.branch, result.action, result.reason) == (
        "tmp-1",
        "kept",
        "not merged",
    )
    [slot] = pool.status()
    assert (slot.state, slot.branch) == ("taken", "tmp-1")
    assert git.head_branch(path) == "feat/next"


def test_dry_run_predicts_the_renamed_release_and_records_nothing(repo: Path):
    pool = Pool(repo, Config(size=0))
    renamed_slot(repo, pool)
    squash_into_main(repo, "feat/real")

    planned = pool.sweep(dry_run=True)
    [slot] = pool.status()
    assert (slot.state, slot.branch) == ("taken", "tmp-1")
    done = pool.sweep()

    assert [(r.branch, r.action, r.reason) for r in planned] == [
        (r.branch, r.action, r.reason) for r in done
    ]
