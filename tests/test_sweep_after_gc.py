"""`sweep` still judges worktrees after git gc empties their HEAD history.

`git gc` expires reflogs, which leaves a linked worktree's logs/HEAD empty
and freshly written. Sweep must not read that as "used today" or lose the
proof that nothing happened in the tree; HEAD itself, which gc leaves
alone, still says when it last moved.
"""

import os
import time
from pathlib import Path

from tests.conftest import git as run_git
from tests.test_sweep_nested import nested, ready_slot, result_for
from warmtree import git
from warmtree.config import Config
from warmtree.pool import DETACHED_IDLE_DAYS, Pool


def made_days_ago(path: Path, days: int) -> None:
    """Backdate everything git wrote when it made this worktree."""
    git_dir = git.git_dir(path)
    then = time.time() - days * 86400
    for name in ("HEAD", "commondir", "gitdir", "logs/HEAD"):
        os.utime(git_dir / name, (then, then))


def gc_expires_reflogs(repo: Path) -> None:
    run_git(
        "reflog",
        "expire",
        "--expire=now",
        "--expire-unreachable=now",
        "--all",
        cwd=repo,
    )


def test_sweep_removes_an_old_untouched_nested_tree_after_gc(repo: Path):
    pool, slot_path = ready_slot(repo)
    tree = nested(repo, slot_path, untouched=False)
    made_days_ago(tree, 30)
    gc_expires_reflogs(repo)

    result = result_for(pool.sweep(), tree)

    assert (result.action, result.reason) == (
        "removed",
        "nested in slot-1, untouched since created",
    )
    assert not tree.exists()


def test_sweep_keeps_a_recent_nested_tree_after_gc_as_in_flight(repo: Path):
    pool, slot_path = ready_slot(repo)
    tree = nested(repo, slot_path, untouched=False)
    gc_expires_reflogs(repo)

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        f"nested in slot-1, but was used within the last {DETACHED_IDLE_DAYS} days"
    )
    assert result.group == "in-flight"
    assert tree.exists()


def test_sweep_keeps_a_nested_tree_whose_head_moved_before_gc(repo: Path):
    pool, slot_path = ready_slot(repo)
    tree = nested(repo, slot_path, untouched=False)
    run_git("commit", "-q", "--allow-empty", "-m", "made here", cwd=tree)
    made_days_ago(tree, 30)
    moved = time.time() - 20 * 86400  # HEAD moved ten days after the tree was made
    os.utime(git.git_dir(tree) / "HEAD", (moved, moved))
    gc_expires_reflogs(repo)

    result = result_for(pool.sweep(), tree)

    assert result.reason == "nested in slot-1, but may hold work made inside it"
    assert tree.exists()


def test_sweep_keeps_a_nested_tree_on_a_branch_after_gc(repo: Path):
    pool, slot_path = ready_slot(repo)
    tree = nested(repo, slot_path, untouched=False)
    run_git("switch", "-q", "-c", "review-notes", cwd=tree)
    made_days_ago(tree, 30)
    gc_expires_reflogs(repo)

    result = result_for(pool.sweep(), tree)

    assert result.reason == "nested in slot-1, but may hold work made inside it"
    assert tree.exists()


def test_sweep_detached_removes_an_old_merged_checkout_after_gc(repo: Path):
    pool = Pool(repo, Config(size=0))
    path = repo.parent / "wt-old"
    run_git("worktree", "add", "-q", "--detach", str(path), "main", cwd=repo)
    made_days_ago(path, 30)
    gc_expires_reflogs(repo)

    [result] = [r for r in pool.sweep(detached=True) if r.name == str(path)]

    assert (result.action, result.reason) == ("removed", "detached, merged")
    assert not path.exists()
