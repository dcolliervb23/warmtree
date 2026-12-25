"""`sweep` removes a review tool's trees once the work they review is finished.

A review tool checks out a PR's commit in a tree nested in a slot, reads
it, and leaves the tree behind. Nothing is made there. Once that commit is
on base, on the slot's own finished branch, or inside a PR GitHub calls
merged or closed, and nobody works in the slot, the tree only takes
space: GitHub keeps every PR's head, so no commit is lost with it. Such
a tree goes without the 14-day wait, once it is an hour old. A tree
reviewing unfinished work, or in a slot still in use, still waits.
"""

# The gh fixture is imported from test_sweep_github and named by each test
# that uses it, which ruff reads as a redefinition.
# ruff: noqa: F811

import os
import time
from pathlib import Path

from tests.conftest import git as run_git
from tests.test_sweep_after_gc import gc_expires_reflogs, made_days_ago
from tests.test_sweep_dry_run import committed_slot
from tests.test_sweep_github import (
    FakeGh,
    gh,  # noqa: F401  (a fixture)
    hours_ago,
    pr,
    pushed,
    tip,
    worked_slot,
)
from tests.test_sweep_nested import ready_slot, result_for, unfinished_commit
from tests.test_sweep_squash import squash_into_main
from warmtree import git, github
from warmtree.config import Config
from warmtree.pool import DETACHED_IDLE_DAYS, Pool


def review_tree(
    repo: Path, slot_path: Path, ref: str, name: str = "r", hours: float = 72
) -> Path:
    """A review tool's untouched tree at `ref`, made `hours` ago."""
    exclude = repo / ".git" / "info" / "exclude"
    if ".loop/" not in exclude.read_text():
        with exclude.open("a") as file:
            file.write(".loop/\n")
    path = slot_path / ".loop" / "reviews" / name
    run_git("worktree", "add", "-q", "--detach", str(path), ref, cwd=repo)
    git_dir = git.git_dir(path)
    then = time.time() - hours * 3600
    for file_name in ("HEAD", "commondir", "gitdir", "logs/HEAD"):
        os.utime(git_dir / file_name, (then, then))
    return path.resolve()


def pr_commit(repo: Path, name: str) -> str:
    """A commit made on a PR branch that was then deleted, as GitHub's
    squash merge leaves it: held locally by no branch or tag."""
    run_git("checkout", "-q", "-b", name, "main", cwd=repo)
    (repo / f"{name}.txt").write_text(f"{name}\n")
    run_git("add", ".", cwd=repo)
    run_git("commit", "-q", "-m", name, cwd=repo)
    sha = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("checkout", "-q", "main", cwd=repo)
    run_git("branch", "-q", "-D", name, cwd=repo)
    return sha


def api_pr(number: int, state: str) -> dict:
    """One entry of GitHub's PRs-for-a-commit answer."""
    return {
        "number": number,
        "state": "open" if state == "OPEN" else "closed",
        "merged_at": hours_ago(1) if state == "MERGED" else None,
        "closed_at": None if state == "OPEN" else hours_ago(1),
        "head": {"sha": "0" * 40},
    }


# Finished by git alone


def test_sweep_removes_a_days_old_tree_at_a_commit_on_base(repo: Path):
    # Reviewed, then base moved on before the slot was parked.
    reviewed = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    pool, slot_path = ready_slot(repo)
    tree = review_tree(repo, slot_path, reviewed)

    result = result_for(pool.sweep(), tree)

    assert (result.action, result.reason) == (
        "removed",
        "nested in slot-1, untouched since created; its commit is on base",
    )
    assert not tree.exists()


def test_sweep_keeps_a_finished_tree_made_within_the_hour(repo: Path):
    # Reviewed, then base moved on before the slot was parked.
    reviewed = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    pool, slot_path = ready_slot(repo)
    tree = review_tree(repo, slot_path, reviewed, hours=0.1)

    result = result_for(pool.sweep(), tree)

    assert (result.action, result.reason) == (
        "kept",
        "nested in slot-1, but was made within the last hour",
    )
    assert result.group == "in-flight"
    assert tree.exists()


def test_sweep_removes_a_tree_on_the_slots_squash_merged_branch(repo: Path):
    pool = Pool(repo, Config(size=0))
    slot_path = committed_slot(pool, repo, "feat", merged=False)
    tree = review_tree(repo, slot_path, "feat")
    squash_into_main(repo, "feat")

    results = pool.sweep()

    assert result_for(results, tree).reason == (
        "nested in slot-1, untouched since created; "
        "its commit is on feat, which is squash-merged"
    )
    assert not tree.exists()
    assert [r.action for r in results if r.name == "slot-1"] == ["released"]


def test_sweep_still_waits_on_a_tree_reviewing_unfinished_work(repo: Path):
    pool = Pool(repo, Config(size=0))
    slot_path = committed_slot(pool, repo, "feat", merged=False)
    tree = review_tree(repo, slot_path, "feat")

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        "nested in slot-1, which stays taken; "
        f"it goes after {DETACHED_IDLE_DAYS} idle days"
    )
    assert tree.exists()


def test_a_finished_tree_with_uncommitted_changes_still_stays(repo: Path):
    # Reviewed, then base moved on before the slot was parked.
    reviewed = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    pool, slot_path = ready_slot(repo)
    tree = review_tree(repo, slot_path, reviewed)
    (tree / "notes.txt").write_text("notes\n")

    result = result_for(pool.sweep(), tree)

    assert result.reason == "nested in slot-1, but has uncommitted changes"
    assert (tree / "notes.txt").exists()


# Finished on GitHub


def test_sweep_removes_a_tree_whose_commit_is_in_a_merged_pr(repo: Path, gh: FakeGh):
    # A review of PR #950, whose branch was deleted after its squash merge.
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-950")
    tree = review_tree(repo, slot_path, sha)
    gh.commits({sha: [api_pr(950, "MERGED")]})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert (result.action, result.reason) == (
        "removed",
        "nested in slot-1, untouched since created; "
        "its commit is in PR #950, merged on GitHub",
    )
    assert not tree.exists()


def test_sweep_removes_an_old_tree_whose_history_gc_expired_once_its_pr_merged(
    repo: Path, gh: FakeGh
):
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-925")
    tree = review_tree(repo, slot_path, sha)
    made_days_ago(tree, 40)
    gc_expires_reflogs(repo)
    gh.commits({sha: [api_pr(925, "MERGED")]})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.action == "removed"
    assert not tree.exists()


def test_without_github_a_tree_at_a_commit_no_ref_holds_is_kept(repo: Path):
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-925")
    tree = review_tree(repo, slot_path, sha)
    made_days_ago(tree, 40)
    gc_expires_reflogs(repo)

    result = result_for(pool.sweep(), tree)

    assert result.reason == "nested in slot-1, but has commits no branch or tag holds"
    assert tree.exists()


def test_sweep_keeps_a_tree_whose_commit_is_also_in_an_open_pr(repo: Path, gh: FakeGh):
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-1424")
    tree = review_tree(repo, slot_path, sha)
    gh.commits({sha: [api_pr(1300, "MERGED"), api_pr(1424, "OPEN")]})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.action == "kept"
    assert result.reason.endswith(f"within the last {DETACHED_IDLE_DAYS} days")
    assert tree.exists()


def test_sweep_keeps_a_tree_whose_commit_github_never_saw(repo: Path, gh: FakeGh):
    # Made here and never pushed: removing the tree would lose it.
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "local-only")
    tree = review_tree(repo, slot_path, sha)
    made_days_ago(tree, 40)
    gc_expires_reflogs(repo)
    gh.commits({})
    client = github.GitHub(repo)

    result = result_for(pool.sweep(github=client), tree)

    assert result.reason == "nested in slot-1, but has commits no branch or tag holds"
    assert tree.exists()
    assert client.skipped is None  # "never seen" is an answer, not a failure


def test_sweep_does_not_ask_github_about_a_tree_git_already_lets_go(
    repo: Path, gh: FakeGh
):
    pool, slot_path = ready_slot(repo)
    tree = review_tree(repo, slot_path, "main", hours=24 * 30)

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.action == "removed"
    assert gh.calls() == []


def test_dry_run_predicts_a_finished_tree_and_changes_nothing(repo: Path, gh: FakeGh):
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-950")
    tree = review_tree(repo, slot_path, sha)
    gh.commits({sha: [api_pr(950, "MERGED")]})

    planned = result_for(pool.sweep(dry_run=True, github=github.GitHub(repo)), tree)

    assert planned.action == "removed"
    assert tree.exists()


# --fetch brings in a PR head GitHub names but this clone never fetched


def pr_head_on_origin(repo: Path, path: Path, number: int) -> str:
    """Push one more commit than the slot has as refs/pull/<n>/head on
    origin, the way GitHub keeps a PR's head, without it reaching here."""
    origin = repo.parent / "origin.git"
    elsewhere = repo.parent / "elsewhere"
    run_git("clone", "-q", str(origin), str(elsewhere), cwd=repo.parent)
    run_git("checkout", "-q", "feat/x", cwd=elsewhere)
    (elsewhere / "review-fix.txt").write_text("fix\n")
    run_git("add", ".", cwd=elsewhere)
    run_git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "-m",
        "review fix",
        cwd=elsewhere,
    )
    head = run_git("rev-parse", "HEAD", cwd=elsewhere)
    run_git("push", "-q", "origin", f"HEAD:refs/pull/{number}/head", cwd=elsewhere)
    return head


def test_sweep_fetch_brings_in_a_merged_pr_head_it_lacked(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    pushed(repo, "feat/x")
    head = pr_head_on_origin(repo, path, 1604)
    gh.answer({"feat/x": [pr(1604, "MERGED", head)]})

    [without] = pool.sweep(dry_run=True, github=github.GitHub(repo))
    [result] = pool.sweep(fetch=True, github=github.GitHub(repo))

    assert (without.action, without.reason) == ("kept", "not merged")
    assert (result.action, result.reason) == (
        "released",
        "PR #1604 merged on GitHub; branch kept",
    )
    assert run_git("branch", "--list", "feat/x", cwd=repo) != ""


# Review round 1: what finished work does not look like


def test_a_tree_on_its_own_new_branch_from_base_still_waits(repo: Path):
    # A sub-agent's workspace, cut from main and not yet edited, is not a
    # review of finished work.
    pool = Pool(repo, Config(size=0))
    slot_path = committed_slot(pool, repo, "feat", merged=False)
    cut_from = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    tree = slot_path / ".claude" / "worktrees" / "agent-a"
    run_git("worktree", "add", "-q", "-b", "agent-a", str(tree), cut_from, cwd=repo)
    tree = tree.resolve()
    git_dir = git.git_dir(tree)
    then = time.time() - 2 * 3600
    for file_name in ("HEAD", "commondir", "gitdir", "logs/HEAD"):
        os.utime(git_dir / file_name, (then, then))

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        f"nested in slot-1, but was used within the last {DETACHED_IDLE_DAYS} days"
    )
    assert tree.exists()


def test_a_detached_tree_at_the_tip_of_base_still_waits(repo: Path):
    # The newest base is where new work starts, not finished work.
    pool, slot_path = ready_slot(repo)
    tree = review_tree(repo, slot_path, "main", hours=2)

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        f"nested in slot-1, but was used within the last {DETACHED_IDLE_DAYS} days"
    )
    assert tree.exists()


def test_a_tree_on_a_closed_pr_branch_taken_again_after_the_close_stays(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)  # taken a day ago
    pushed(repo, "feat/x")
    tree = review_tree(repo, path, "feat/x", hours=2)
    gh.answer({"feat/x": [pr(1605, "CLOSED", tip(path), closed_at=hours_ago(72))]})
    gh.commits({tip(path): [api_pr(1605, "CLOSED")]})  # GitHub knows the commit

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_off_the_branch_of_a_slot_whose_pr_closed_still_waits(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    pushed(repo, "feat/x")
    tree = review_tree(repo, path, unfinished_commit(repo))
    gh.answer({"feat/x": [pr(1605, "CLOSED", tip(path), closed_at=hours_ago(2))]})
    gh.commits({})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.reason == (
        "nested in slot-1, which stays taken; "
        f"it goes after {DETACHED_IDLE_DAYS} idle days"
    )
    assert tree.exists()


# Review round 2: a live slot's trees keep the 14-day wait


def test_a_tree_at_a_freshly_taken_branch_tip_still_waits(repo: Path):
    # take cuts the branch at base's tip; nothing is finished yet.
    pool = Pool(repo, Config(size=0))
    slot, _ = pool.take("feat/new")
    head = run_git("rev-parse", "HEAD", cwd=Path(slot.path))
    tree = review_tree(repo, Path(slot.path), head, hours=2)

    result = result_for(pool.sweep(dry_run=True), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_at_local_base_stays_after_origin_moves_on(repo: Path):
    pool, slot_path = ready_slot(repo)
    origin = repo.parent / "origin.git"
    run_git("init", "-q", "--bare", str(origin), cwd=repo)
    run_git("remote", "add", "origin", str(origin), cwd=repo)
    run_git("push", "-q", "origin", "main", cwd=repo)
    tree = review_tree(repo, slot_path, "main", hours=2)
    elsewhere = repo.parent / "elsewhere"
    run_git("clone", "-q", "-b", "main", str(origin), str(elsewhere), cwd=repo.parent)
    run_git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a teammate merged",
        cwd=elsewhere,
    )
    run_git("push", "-q", "origin", "HEAD:main", cwd=elsewhere)

    result = result_for(pool.sweep(fetch=True), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_in_a_slot_with_uncommitted_work_still_waits(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    pushed(repo, "feat/x")
    tree = review_tree(repo, path, "feat/x", hours=2)
    (path / "work.txt").write_text("still reworking\n")
    gh.answer({"feat/x": [pr(1605, "CLOSED", tip(path), closed_at=hours_ago(3))]})
    gh.commits({tip(path): [api_pr(1605, "CLOSED")]})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_on_a_branch_at_a_merged_pr_commit_still_waits(repo: Path, gh: FakeGh):
    # Someone cut a branch from a merged PR's commit to build on it.
    pool, slot_path = ready_slot(repo)
    sha = pr_commit(repo, "pr-950")
    tree = slot_path / ".loop" / "follow-up"
    run_git("worktree", "add", "-q", "-b", "follow-up", str(tree), sha, cwd=repo)
    tree = tree.resolve()
    git_dir = git.git_dir(tree)
    then = time.time() - 3 * 86400
    for file_name in ("HEAD", "commondir", "gitdir", "logs/HEAD"):
        os.utime(git_dir / file_name, (then, then))
    gh.commits({sha: [api_pr(950, "MERGED")]})

    result = result_for(pool.sweep(github=github.GitHub(repo)), tree)

    assert result.reason == (
        f"nested in slot-1, but was used within the last {DETACHED_IDLE_DAYS} days"
    )
    assert tree.exists()


def aged(tree: Path, hours: float) -> Path:
    git_dir = git.git_dir(tree)
    then = time.time() - hours * 3600
    for file_name in ("HEAD", "commondir", "gitdir", "logs/HEAD"):
        os.utime(git_dir / file_name, (then, then))
    return tree


def test_a_tree_at_an_old_base_commit_in_a_live_slot_still_waits(repo: Path):
    reviewed = run_git("rev-parse", "HEAD", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    pool = Pool(repo, Config(size=0))
    slot_path = committed_slot(pool, repo, "feat", merged=False)
    tree = review_tree(repo, slot_path, reviewed)

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        "nested in slot-1, which stays taken; "
        f"it goes after {DETACHED_IDLE_DAYS} idle days"
    )
    assert result.group == "in-flight"
    assert tree.exists()


def test_a_tree_at_the_commit_the_slot_was_parked_on_still_waits(repo: Path):
    pool, slot_path = ready_slot(repo)
    parked = run_git("rev-parse", "HEAD", cwd=slot_path)
    run_git("commit", "-q", "--allow-empty", "-m", "base moved on", cwd=repo)
    tree = review_tree(repo, slot_path, parked, hours=2)

    result = result_for(pool.sweep(), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_at_local_base_ahead_of_the_parked_commit_still_waits(repo: Path):
    pool, slot_path = ready_slot(repo)
    run_git("commit", "-q", "--allow-empty", "-m", "local base moved", cwd=repo)
    origin = repo.parent / "origin.git"
    run_git("init", "-q", "--bare", str(origin), cwd=repo)
    run_git("remote", "add", "origin", str(origin), cwd=repo)
    run_git("push", "-q", "origin", "main", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "origin moves on", cwd=repo)
    run_git("push", "-q", "origin", "main", cwd=repo)
    run_git("reset", "-q", "--hard", "HEAD~1", cwd=repo)  # local main behind origin
    run_git("fetch", "-q", "origin", cwd=repo)
    tree = review_tree(repo, slot_path, "main", hours=2)

    result = result_for(pool.sweep(), tree)

    assert result.action == "kept"
    assert tree.exists()


def test_a_tree_in_a_merged_slot_with_uncommitted_work_still_waits(repo: Path):
    pool = Pool(repo, Config(size=0))
    slot_path = committed_slot(pool, repo, "feat", merged=False)
    tree = review_tree(repo, slot_path, "feat")
    squash_into_main(repo, "feat")
    (slot_path / "feat.txt").write_text("more work\n")

    result = result_for(pool.sweep(), tree)

    assert result.reason == (
        "nested in slot-1, which stays taken; "
        f"it goes after {DETACHED_IDLE_DAYS} idle days"
    )
    assert result.group == "in-flight"
    assert tree.exists()
