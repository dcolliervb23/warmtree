"""Sweep options and integrations: --interactive, --older-than, auto_sweep,
deleted upstream branches, and orphaned warming slots."""

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import git as run_git
from tests.test_sweep import hand_made, merge_into_main
from warmtree import git
from warmtree.cli import main
from warmtree.config import Config
from warmtree.pool import Pool


@pytest.mark.parametrize(
    "answer", ["y\n", "yes\n", "YES\n", "n\n", "\n", "", "maybe\n"]
)
def test_interactive_sweep_lists_files_and_requires_explicit_yes(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
):
    (repo / "deleted.txt").write_text("tracked content\n")
    run_git("add", ".", cwd=repo)
    run_git("commit", "-q", "-m", "tracked file", cwd=repo)
    pool = Pool(repo, Config(size=1))
    pool.fill()
    slot, _ = pool.take("done")  # Already reachable from main.
    path = Path(slot.path)
    (repo / ".git/info/exclude").write_text("cache/\n")
    (path / "cache").mkdir()
    (path / "cache/dependency.txt").write_text("keep installed files\n")
    (path / "README.md").write_text("local edit\n")
    (path / "deleted.txt").unlink()
    (path / "staged.txt").write_text("staged work\n")
    run_git("add", "staged.txt", cwd=path)
    (path / "test-data").mkdir()
    (path / "test-data/temporary.json").write_text("{}\n")
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(answer))

    assert main(["sweep", "--interactive"]) == 0

    output = capsys.readouterr()
    assert str(path) in output.err
    assert "done" in output.err
    assert " M README.md" in output.err
    assert "A  staged.txt" in output.err
    assert " D deleted.txt" in output.err
    assert "?? test-data/temporary.json" in output.err
    assert "cache/dependency.txt" not in output.err
    assert "[y/N]" in output.err
    assert (path / "cache/dependency.txt").read_text() == "keep installed files\n"
    if answer.strip().lower() in {"y", "yes"}:
        assert pool.status()[0].state == "ready"
        assert (path / "README.md").read_text() == "hello\n"
        assert (path / "deleted.txt").read_text() == "tracked content\n"
        assert not (path / "staged.txt").exists()
        assert not (path / "test-data").exists()
    else:
        assert pool.taken("done").state == "taken"
        assert (path / "README.md").read_text() == "local edit\n"
        assert not (path / "deleted.txt").exists()
        assert (path / "staged.txt").exists()
        assert (path / "test-data/temporary.json").exists()


def test_interactive_sweep_does_not_override_live_lease(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    slot, _ = pool.take("done")
    path = Path(slot.path)
    (path / "precious.txt").write_text("still working\n")
    pool._update_slot(slot.name, lease_pid=os.getpid())

    def never_prompt(*args):
        pytest.fail("must check the lease before asking to discard files")

    [item] = pool.sweep(confirm_discard=never_prompt)
    assert item.action == "skipped"
    assert "held by process" in item.reason
    assert (path / "precious.txt").exists()


def test_interactive_sweep_does_not_prompt_for_unmerged_or_clean_work(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    pool.take("clean-done")
    path = hand_made(repo, "unfinished", merged=False)
    (path / "untracked.txt").write_text("keep\n")

    def never_prompt(*args):
        pytest.fail("only prompt for dirty merged work")

    results = {r.branch: r for r in pool.sweep(confirm_discard=never_prompt)}
    assert results["clean-done"].action == "released"
    assert results["unfinished"].action == "kept"
    assert (path / "untracked.txt").exists()


@pytest.mark.parametrize("approve", [False, True])
def test_interactive_sweep_dirty_handmade_worktree(repo: Path, approve: bool):
    path = hand_made(repo, "done", merged=True)
    (path / "untracked.txt").write_text("test data\n")
    pool = Pool(repo, Config(size=0))
    calls = []

    def confirm(path, branch, changes):
        calls.append((path, branch, changes))
        return approve

    [item] = pool.sweep(confirm_discard=confirm)
    assert len(calls) == 1
    assert calls[0][0] == path
    assert "untracked.txt" in calls[0][2]
    if approve:
        assert item.action == "folded"
        assert not path.exists()
        assert pool.status()[0].state == "ready"
    else:
        assert item.action == "skipped"
        assert (path / "untracked.txt").exists()
        assert pool.status() == []


def test_interactive_sweep_prompts_separately_for_each_slot(repo: Path):
    pool = Pool(repo, Config(size=2))
    pool.fill()
    first, _ = pool.take("first")
    second, _ = pool.take("second")
    for slot in (first, second):
        (Path(slot.path) / "temporary.txt").write_text("test data\n")
    answers = iter([False, True])
    calls = []

    def confirm(path, branch, changes):
        calls.append(branch)
        return next(answers)

    results = pool.sweep(confirm_discard=confirm)
    assert len(calls) == 2
    assert [r.action for r in results] == ["skipped", "released"]
    paths = {slot.branch: Path(slot.path) for slot in (first, second)}
    assert (paths[calls[0]] / "temporary.txt").exists()
    assert not (paths[calls[1]] / "temporary.txt").exists()


def test_sweep_old_unmerged_preserves_branch(repo: Path):
    pool = Pool(repo, Config(size=1))
    pool.fill()
    slot, _ = pool.take("old-work")
    path = Path(slot.path)
    (path / "work.txt").write_text("work")
    run_git("add", ".", cwd=path)
    run_git("commit", "-q", "-m", "work", cwd=path)
    pool._update_slot(slot.name, lease_since="2000-01-01T00:00:00+00:00")
    assert pool.sweep()[0].action == "kept"
    assert pool.sweep(older_than="7d")[0].action == "released"
    assert git.branch_exists(repo, "old-work")


def pushed_clone(repo: Path, tmp_path: Path, branch: str) -> tuple[Path, Path]:
    """A clone with a slot whose branch was pushed with an upstream."""
    clone = tmp_path / "clone"
    run_git("clone", "-q", str(repo), str(clone), cwd=tmp_path)
    run_git("config", "user.email", "t@t", cwd=clone)
    run_git("config", "user.name", "t", cwd=clone)
    pool = Pool(clone, Config(size=1))
    pool.fill()
    slot, _ = pool.take(branch)
    path = Path(slot.path)
    (path / "f.txt").write_text("x\n")
    run_git("add", ".", cwd=path)
    run_git("commit", "-q", "-m", "work", cwd=path)
    run_git("push", "-q", "-u", "origin", branch, cwd=path)
    return clone, path


def test_sweep_releases_slot_whose_upstream_was_deleted(repo: Path, tmp_path: Path):
    clone, path = pushed_clone(repo, tmp_path, "shipped")
    tip = git.rev_parse(clone, "shipped")
    # The host merged it some way sweep cannot see, then deleted the branch.
    run_git("branch", "-D", "shipped", cwd=repo)

    [item] = Pool(clone, Config(size=1)).sweep(fetch=True)

    assert item.action == "released"
    assert item.reason == "upstream gone; branch kept"
    assert git.rev_parse(clone, "shipped") == tip
    assert git.head_branch(path) is None


def test_sweep_keeps_slot_whose_upstream_still_exists(repo: Path, tmp_path: Path):
    clone, path = pushed_clone(repo, tmp_path, "in-review")

    [item] = Pool(clone, Config(size=1)).sweep(fetch=True)

    assert item.action == "kept"
    assert git.head_branch(path) == "in-review"


def test_sweep_skips_dirty_slot_whose_upstream_was_deleted(repo: Path, tmp_path: Path):
    clone, path = pushed_clone(repo, tmp_path, "shipped")
    run_git("branch", "-D", "shipped", cwd=repo)
    (path / "notes.txt").write_text("keep me\n")

    [item] = Pool(clone, Config(size=1)).sweep(fetch=True)

    assert item.action == "skipped"
    assert (path / "notes.txt").read_text() == "keep me\n"


@pytest.mark.parametrize("auto_sweep", [True, False])
def test_refresh_sweeps_only_when_auto_sweep_is_on(repo: Path, auto_sweep: bool):
    pool = Pool(repo, Config(size=1, auto_sweep=auto_sweep))
    pool.fill()
    slot, _ = pool.take("done")
    (Path(slot.path) / "f.txt").write_text("x\n")
    run_git("add", ".", cwd=Path(slot.path))
    run_git("commit", "-q", "-m", "done", cwd=Path(slot.path))
    merge_into_main(repo, "done")

    refreshed = pool.refresh()

    if auto_sweep:
        # Released and brought onto the new base in the same pass.
        assert [r.slot.name for r in refreshed] == [slot.name]
        assert pool.status()[0].state == "ready"
    else:
        assert refreshed == []
        assert pool.status()[0].state == "taken"


def test_auto_sweep_keeps_a_slot_with_no_commits_yet(repo: Path):
    pool = Pool(repo, Config(size=1, auto_sweep=True))
    pool.fill()
    pool.take("just-started")  # sits on main, so it looks merged

    pool.refresh()

    assert pool.taken("just-started").state == "taken"
    [item] = pool.sweep(keep_fresh=True)
    assert item.reason == "no commits yet"


def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_refresh_reclaims_an_orphaned_warming_slot(repo: Path):
    pool = Pool(repo, Config(size=1))
    [slot] = pool.fill()
    pool._update_slot(
        slot.name,
        state="warming",
        lease_pid=dead_pid(),
        lease_since="2026-01-01T00:00:00+00:00",
    )

    results = pool.refresh()

    assert results[0].slot.name == slot.name
    assert pool.status()[0].state == "ready"


def test_doctor_fix_marks_an_orphaned_warming_slot_stale(repo: Path):
    pool = Pool(repo, Config(size=1))
    [slot] = pool.fill()
    pool._update_slot(
        slot.name,
        state="warming",
        lease_pid=dead_pid(),
        lease_since="2026-01-01T00:00:00+00:00",
    )

    findings = pool.doctor(fix=True)

    assert any(f.fixed for f in findings)
    assert pool.status()[0].state == "stale"
