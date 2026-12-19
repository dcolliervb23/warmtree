"""`sweep` asks GitHub, through `gh`, about slots git cannot judge.

A PR closed without merging never merges, and a PR merged with edits git
cannot prove; both would hold their slot forever. When `gh` answers, sweep
frees those slots and always keeps the branch. When it cannot answer, sweep
does what it did before. GitHub never decides that anything is deleted.
"""

import json
import os
import sys
from pathlib import Path

import pytest

from tests.conftest import git as run_git
from warmtree import github
from warmtree.cli import main
from warmtree.config import Config
from warmtree.pool import Pool

FAKE_GH = """\
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.environ["FAKE_GH_DATA"]) as f:
    data = json.load(f)
if "fail" in data:
    print(data["fail"], file=sys.stderr)
    sys.exit(1)
if "raw" in data:
    print(data["raw"])
    sys.exit(0)
args = sys.argv[1:]
print(json.dumps(data["prs"].get(args[args.index("--head") + 1], [])))
"""


class FakeGh:
    def __init__(self, folder: Path):
        self.data = folder / "data.json"
        self.log = folder / "log.jsonl"
        self.log.write_text("")
        self.answer({})

    def answer(self, prs: dict) -> None:
        self.data.write_text(json.dumps({"prs": prs}))

    def fail(self, message: str) -> None:
        self.data.write_text(json.dumps({"fail": message}))

    def raw(self, text: str) -> None:
        self.data.write_text(json.dumps({"raw": text}))

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    folder = tmp_path / "fake-gh"
    folder.mkdir()
    script = folder / "gh.py"
    script.write_text(FAKE_GH)
    if os.name == "nt":
        command = folder / "gh.cmd"
        command.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        command = folder / "gh"
        command.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        command.chmod(0o755)
    monkeypatch.setattr(github, "GH", str(command))
    fake = FakeGh(folder)
    monkeypatch.setenv("FAKE_GH_DATA", str(fake.data))
    monkeypatch.setenv("FAKE_GH_LOG", str(fake.log))
    return fake


def pr(number: int, state: str, head: str, cross: bool = False) -> dict:
    return {
        "number": number,
        "state": state,
        "headRefOid": head,
        "isCrossRepository": cross,
    }


def worked_slot(pool: Pool, branch: str = "feat/x") -> Path:
    """A slot taken for `branch` with one commit on it, never merged."""
    slot, _ = pool.take(branch)
    path = Path(slot.path)
    (path / "work.txt").write_text(f"{branch}\n")
    run_git("add", ".", cwd=path)
    run_git("commit", "-q", "-m", f"work on {branch}", cwd=path)
    return path


def tip(path: Path) -> str:
    return run_git("rev-parse", "HEAD", cwd=path)


def test_sweep_frees_a_slot_whose_pr_was_closed_and_keeps_the_branch(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.branch, result.action, result.reason) == (
        "feat/x",
        "released",
        "PR #12 closed without merging; branch kept",
    )
    [slot] = pool.status()
    assert (slot.state, slot.branch) == ("ready", None)
    assert run_git("branch", "--list", "feat/x", cwd=repo) != ""


def test_sweep_frees_a_slot_github_merged_that_git_cannot_prove(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "MERGED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == (
        "released",
        "PR #12 merged on GitHub; branch kept",
    )
    assert run_git("branch", "--list", "feat/x", cwd=repo) != ""


def test_sweep_keeps_a_slot_when_another_pr_for_the_branch_is_open(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path)), pr(15, "OPEN", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == ("kept", "not merged")
    assert pool.status()[0].state == "taken"


def test_sweep_judges_the_newest_pr_when_an_older_one_merged(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(15, "CLOSED", tip(path)), pr(12, "MERGED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.reason == "PR #15 closed without merging; branch kept"


def test_sweep_keeps_a_slot_with_commits_made_after_the_pr_closed(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    closed_at = tip(path)
    run_git("commit", "-q", "--allow-empty", "-m", "after close", cwd=path)
    gh.answer({"feat/x": [pr(12, "CLOSED", closed_at)]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == ("kept", "not merged")
    assert pool.status()[0].state == "taken"


def test_sweep_frees_a_slot_behind_the_pr_head(repo: Path, gh: FakeGh):
    # Someone pushed more to the PR from another machine; nothing here is
    # missing from what GitHub holds.
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    behind = tip(path)
    run_git("commit", "-q", "--allow-empty", "-m", "pushed elsewhere", cwd=path)
    ahead = tip(path)
    run_git("reset", "-q", "--hard", behind, cwd=path)
    gh.answer({"feat/x": [pr(12, "CLOSED", ahead)]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "released"


def test_sweep_keeps_a_slot_whose_pr_head_is_unknown_here(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", "a" * 40)]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == ("kept", "not merged")


def test_sweep_ignores_prs_from_forks_with_the_same_branch_name(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path), cross=True)]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == ("kept", "not merged")


def test_sweep_keeps_a_slot_with_no_pr(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    worked_slot(pool)

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.action, result.reason) == ("kept", "not merged")


def test_sweep_skips_a_dirty_slot_whose_pr_was_closed(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})
    (path / "work.txt").write_text("unsaved\n")

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "skipped"
    assert "uncommitted changes" in result.reason
    assert (path / "work.txt").read_text() == "unsaved\n"
    assert pool.status()[0].state == "taken"


def test_sweep_skips_a_closed_pr_slot_a_live_session_holds(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})
    pool._update_slot("slot-1", lease_pid=os.getpid())  # alive, not our parent

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "skipped"
    assert "is held by process" in result.reason


def test_sweep_follows_a_placeholder_to_the_real_branch_on_github(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    slot, _ = pool.take("tmp-1")
    path = Path(slot.path)
    run_git("branch", "-q", "-m", "feat/real", cwd=path)
    run_git("commit", "-q", "--allow-empty", "-m", "real work", cwd=path)
    gh.answer({"feat/real": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert (result.branch, result.taken_as, result.action) == (
        "feat/real",
        "tmp-1",
        "released",
    )
    assert run_git("branch", "--list", "feat/real", cwd=repo) != ""


def test_dry_run_with_github_predicts_the_release_and_changes_nothing(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    planned = pool.sweep(dry_run=True, github=github.GitHub(repo))
    assert pool.status()[0].state == "taken"
    done = pool.sweep(github=github.GitHub(repo))

    assert [(r.action, r.reason) for r in planned] == [
        (r.action, r.reason) for r in done
    ]


def test_sweep_without_github_never_runs_gh(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep()

    assert (result.action, result.reason) == ("kept", "not merged")
    assert gh.calls() == []


def test_sweep_asks_github_only_about_branches_git_cannot_judge(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    worked_slot(pool, "feat/merged")
    run_git("merge", "-q", "--no-ff", "-m", "merge", "feat/merged", cwd=repo)
    worked_slot(pool, "feat/open")

    pool.sweep(github=github.GitHub(repo))

    assert [call[call.index("--head") + 1] for call in gh.calls()] == ["feat/open"]


def test_a_failing_gh_is_asked_once_and_sweep_goes_on(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    worked_slot(pool, "feat/a")
    worked_slot(pool, "feat/b")
    gh.fail("gh: To get started with GitHub CLI, please run:  gh auth login")
    client = github.GitHub(repo)

    results = pool.sweep(github=client)

    assert [(r.action, r.reason) for r in results] == [("kept", "not merged")] * 2
    assert len(gh.calls()) == 1
    assert client.skipped == (
        "gh failed: gh: To get started with GitHub CLI, please run:  gh auth login"
    )


def test_unreadable_gh_output_is_treated_as_no_answer(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    worked_slot(pool)
    gh.raw("not json")
    client = github.GitHub(repo)

    [result] = pool.sweep(github=client)

    assert result.action == "kept"
    assert client.skipped == "gh answered with something warmtree cannot read"


def test_a_missing_gh_is_skipped(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(github, "GH", "warmtree-test-no-such-gh")
    pool = Pool(repo, Config(size=0))
    worked_slot(pool)
    client = github.GitHub(repo)

    [result] = pool.sweep(github=client)

    assert result.action == "kept"
    assert client.skipped == "gh is not installed"


def test_cli_sweep_asks_github_and_names_the_pr(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "release slot-1 (feat/x): PR #12 closed without merging; branch kept\n" in (
        out
    )


def test_cli_sweep_no_github_never_runs_gh(repo: Path, gh: FakeGh, monkeypatch):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})
    monkeypatch.chdir(repo)

    assert main(["sweep", "--no-github"]) == 0

    assert gh.calls() == []
    assert pool.status()[0].state == "taken"


def test_cli_sweep_honours_github_off_in_config(repo: Path, gh: FakeGh, monkeypatch):
    (repo / ".warmtree.toml").write_text(
        "[pool]\nsize = 0\n\n[sweep]\ngithub = false\n"
    )
    pool = Pool(repo, Config(size=0))
    worked_slot(pool)
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    assert gh.calls() == []


def test_cli_sweep_says_when_github_was_not_checked(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    worked_slot(Pool(repo, Config(size=0)))
    gh.fail("no GitHub remote")
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert "GitHub not checked (gh failed: no GitHub remote); " in err
    assert "--no-github" in err


def test_cli_sweep_says_nothing_about_github_when_no_slot_needed_it(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    gh.fail("no GitHub remote")
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    assert "GitHub" not in capsys.readouterr().err
