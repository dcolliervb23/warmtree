"""`sweep` asks GitHub, through `gh`, about slots git cannot judge.

A PR closed without merging never merges, and a PR merged with edits git
cannot prove; both would hold their slot forever. When `gh` answers, sweep
frees those slots and always keeps the branch. When it cannot answer, sweep
does what it did before. GitHub never decides that anything is deleted.
"""

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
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
    sys.exit(data.get("code", 1))
if "raw" in data:
    print(data["raw"])
    sys.exit(0)
args = sys.argv[1:]
if args[0] == "api":
    sha = args[1].split("/")[-2]
    found = data.get("commits", {}).get(sha)
    if found is None:
        print(f"gh: No commit found for SHA: {sha} (HTTP 422)", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(found))
    sys.exit(0)
print(json.dumps(data["prs"].get(args[args.index("--head") + 1], [])))
"""


class FakeGh:
    def __init__(self, folder: Path):
        self.data = folder / "data.json"
        self.log = folder / "log.jsonl"
        self.log.write_text("")
        self.state: dict = {"prs": {}}
        self._write()

    def _write(self) -> None:
        self.data.write_text(json.dumps(self.state))

    def answer(self, prs: dict) -> None:
        """What `gh pr list --head <branch>` returns, by branch."""
        self.state["prs"] = prs
        self._write()

    def commits(self, prs: dict) -> None:
        """What GitHub's PRs-for-a-commit API returns, by commit; a commit
        left out is one GitHub has never seen."""
        self.state["commits"] = prs
        self._write()

    def fail(self, message: str, code: int = 1) -> None:
        self.state = {"fail": message, "code": code}
        self._write()

    def raw(self, text: str) -> None:
        self.state = {"raw": text}
        self._write()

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


def hours_ago(hours: float) -> str:
    then = datetime.now(UTC) - timedelta(hours=hours)
    return then.isoformat(timespec="seconds").replace("+00:00", "Z")


def pr(
    number: int,
    state: str,
    head: str,
    cross: bool = False,
    closed_at: str | None = None,
) -> dict:
    if closed_at is None and state != "OPEN":
        closed_at = hours_ago(1)
    return {
        "number": number,
        "state": state,
        "headRefOid": head,
        "isCrossRepository": cross,
        "closedAt": closed_at,
    }


def worked_slot(pool: Pool, branch: str = "feat/x") -> Path:
    """A slot taken for `branch` a day ago, with one commit, never merged."""
    slot, _ = pool.take(branch)
    path = Path(slot.path)
    (path / "work.txt").write_text(f"{branch}\n")
    run_git("add", ".", cwd=path)
    run_git("commit", "-q", "-m", f"work on {branch}", cwd=path)
    taken_at(pool, slot.name, path, hours=24)
    return path


def taken_at(pool: Pool, name: str, path: Path, hours: float) -> None:
    """Make the slot look taken, and its HEAD last moved, `hours` ago."""
    then = time.time() - hours * 3600
    head = Path(run_git("rev-parse", "--absolute-git-dir", cwd=path)) / "HEAD"
    os.utime(head, (then, then))
    since = datetime.fromtimestamp(then, UTC).isoformat(timespec="seconds")
    pool._update_slot(name, lease_since=since)


def pushed(repo: Path, branch: str) -> None:
    """Push `branch` to a bare origin with an upstream, as a real PR's is."""
    origin = repo.parent / "origin.git"
    if not origin.exists():
        run_git("init", "-q", "--bare", str(origin), cwd=repo)
        run_git("remote", "add", "origin", str(origin), cwd=repo)
    run_git("push", "-q", "-u", "origin", branch, cwd=repo)


def tip(path: Path) -> str:
    return run_git("rev-parse", "HEAD", cwd=path)


def test_sweep_frees_a_slot_whose_pr_was_closed_and_keeps_the_branch(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    pushed(repo, "feat/x")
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
    pushed(repo, "feat/x")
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
    gh.answer({"feat/x": [pr(15, "CLOSED", tip(path)), pr(12, "OPEN", tip(path))]})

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
    taken_at(pool, slot.name, path, hours=24)
    pushed(repo, "feat/real")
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


def test_a_logged_out_gh_is_named_as_such(repo: Path, gh: FakeGh):
    # gh exits 4 when it has no login, whatever its message says.
    worked_slot(Pool(repo, Config(size=0)))
    gh.fail("To get started with GitHub CLI, please run:  gh auth login", code=4)
    client = github.GitHub(repo)

    Pool(repo, Config(size=0)).sweep(github=client)

    assert client.skipped == "gh is not logged in"


def test_cli_sweep_tells_a_logged_out_user_how_to_turn_github_on(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    run_git("remote", "add", "origin", "https://github.com/example/app.git", cwd=repo)
    worked_slot(Pool(repo, Config(size=0)))
    gh.fail("To get started with GitHub CLI, please run:  gh auth login", code=4)
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert (
        "GitHub not checked: gh is not logged in. Run `gh auth login` so sweep "
        "can also free slots whose PR was closed or merged on GitHub. "
        "To stop asking: --no-github"
    ) in err


def test_cli_sweep_tells_a_user_without_gh_where_to_get_it(
    repo: Path, capsys, monkeypatch
):
    monkeypatch.setattr(github, "GH", "warmtree-test-no-such-gh")
    run_git("remote", "add", "origin", "git@github.com:example/app.git", cwd=repo)
    worked_slot(Pool(repo, Config(size=0)))
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert (
        "GitHub not checked: gh is not installed. Install the GitHub CLI "
        "(https://cli.github.com/) and run `gh auth login` so sweep can also "
        "free slots whose PR was closed or merged on GitHub. "
        "To stop asking: --no-github"
    ) in err


def test_cli_sweep_does_not_send_a_repo_hosted_elsewhere_to_github(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    # gh asks for a login before it looks at the remote; logging in would
    # free nothing here.
    run_git("remote", "add", "origin", "https://gitlab.com/example/app.git", cwd=repo)
    worked_slot(Pool(repo, Config(size=0)))
    gh.fail("To get started with GitHub CLI, please run:  gh auth login", code=4)
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert "GitHub not checked (gh is not logged in); " in err
    assert "gh auth login" not in err
    assert "cli.github.com" not in err


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/example/app.git", True),
        ("git@github.com:example/app.git", True),
        ("ssh://git@ssh.github.com:443/example/app.git", True),
        ("https://gitlab.com/example/app.git", False),
        ("https://notgithub.com/example/app.git", False),
        ("https://example.com/github.com/app.git", False),
    ],
)
def test_on_github_reads_the_remote_host(repo: Path, url: str, expected: bool):
    run_git("remote", "add", "origin", url, cwd=repo)

    assert github.on_github(repo) is expected


def test_on_github_is_false_without_a_remote(repo: Path):
    assert github.on_github(repo) is False


def test_cli_sweep_says_nothing_about_github_when_no_slot_needed_it(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    gh.fail("no GitHub remote")
    monkeypatch.chdir(repo)

    assert main(["sweep", "--dry-run"]) == 0

    assert "GitHub" not in capsys.readouterr().err


def test_sweep_keeps_a_slot_taken_again_after_its_pr_closed(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path), closed_at=hours_ago(48))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason == (
        "PR #12 closed without merging; branch kept, "
        "but the slot was taken or used after the PR closed"
    )
    assert result.group == "in-flight"
    assert pool.status()[0].state == "taken"


def test_sweep_keeps_a_slot_whose_head_moved_after_its_pr_closed(
    repo: Path, gh: FakeGh
):
    # Taken before the close, then checked out again to redo the work.
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path), closed_at=hours_ago(2))]})
    run_git("checkout", "-q", "--detach", cwd=path)
    run_git("checkout", "-q", "feat/x", cwd=path)

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert pool.status()[0].state == "taken"


def test_sweep_keeps_a_slot_holding_ignored_files_it_cannot_rebuild(
    repo: Path, gh: FakeGh
):
    (repo / ".gitignore").write_text("notes.md\n")
    run_git("add", ".gitignore", cwd=repo)
    run_git("commit", "-q", "-m", "ignore notes", cwd=repo)
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    (path / "notes.md").write_text("mine\n")
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason == (
        "PR #12 closed without merging; branch kept, "
        "but holds ignored files sweep cannot rebuild: notes.md"
    )
    assert result.group == "needs-you"
    assert pool.status()[0].state == "taken"


def env_repo(repo: Path) -> Config:
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env").write_text("DB=main\n")
    run_git("add", ".gitignore", cwd=repo)
    run_git("commit", "-q", "-m", "ignore env", cwd=repo)
    return Config(size=1, copy=(".env",))


def test_sweep_frees_a_slot_whose_copied_env_is_as_warming_wrote_it(
    repo: Path, gh: FakeGh
):
    pool = Pool(repo, env_repo(repo))
    pool.fill()
    path = worked_slot(pool)
    assert (path / ".env").exists()
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "released"


def test_sweep_keeps_a_slot_whose_copied_env_was_edited(repo: Path, gh: FakeGh):
    pool = Pool(repo, env_repo(repo))
    pool.fill()
    path = worked_slot(pool)
    (path / ".env").write_text("DB=feature\n")
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason.endswith("holds ignored files sweep cannot rebuild: .env")


def test_sweep_keeps_an_adopted_slot_whose_pr_closed(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = repo.parent / "hand-made"
    run_git("worktree", "add", "-q", "-b", "feat/x", str(path), cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", "work", cwd=path)
    slot = pool.adopt(path)
    taken_at(pool, slot.name, path, hours=24)
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason.endswith(
        "but it is an adopted worktree; release it yourself if it is done"
    )
    assert path.exists()


def test_sweep_frees_a_slot_whose_copied_env_has_windows_line_endings(
    repo: Path, gh: FakeGh
):
    # Warming writes text, which Windows saves with CRLF line endings.
    pool = Pool(repo, env_repo(repo))
    pool.fill()
    path = worked_slot(pool)
    (path / ".env").write_bytes(b"DB=main\r\nWARMTREE_SLOT=1\r\n")
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "released"


def test_sweep_goes_on_past_a_slot_whose_folder_is_gone(repo: Path, gh: FakeGh):
    import shutil

    pool = Pool(repo, Config(size=0))
    gone = worked_slot(pool, "feat/gone")
    kept = worked_slot(pool, "feat/kept")
    gh.answer(
        {
            "feat/gone": [pr(12, "CLOSED", tip(gone))],
            "feat/kept": [pr(13, "CLOSED", tip(kept))],
        }
    )
    shutil.rmtree(gone)

    results = {r.branch: r for r in pool.sweep(github=github.GitHub(repo))}

    assert results["feat/gone"].action == "skipped"
    assert "no longer a working tree" in results["feat/gone"].reason
    assert results["feat/kept"].action == "released"


def test_sweep_goes_on_past_a_slot_that_is_no_longer_a_worktree(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    broken = worked_slot(pool, "feat/broken")
    kept = worked_slot(pool, "feat/kept")
    gh.answer(
        {
            "feat/broken": [pr(12, "CLOSED", tip(broken))],
            "feat/kept": [pr(13, "CLOSED", tip(kept))],
        }
    )
    (broken / ".git").unlink()

    results = {r.branch: r for r in pool.sweep(github=github.GitHub(repo))}

    assert results["feat/broken"].action == "skipped"
    assert results["feat/kept"].action == "released"


def test_sweep_keeps_a_slot_taken_after_the_close_though_head_is_older(
    repo: Path, gh: FakeGh
):
    # The lease alone shows the slot was taken again after the close.
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)  # HEAD and lease a day old
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path), closed_at=hours_ago(12))]})
    pool._update_slot("slot-1", lease_since=hours_ago(1).replace("Z", "+00:00"))

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason.endswith("but the slot was taken or used after the PR closed")


def test_cli_sweep_names_a_closed_pr_slot_it_kept(
    repo: Path, gh: FakeGh, capsys, monkeypatch
):
    (repo / ".gitignore").write_text("notes.md\n")
    run_git("add", ".gitignore", cwd=repo)
    run_git("commit", "-q", "-m", "ignore notes", cwd=repo)
    path = worked_slot(Pool(repo, Config(size=0)))
    (path / "notes.md").write_text("mine\n")
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})
    monkeypatch.chdir(repo)

    assert main(["sweep"]) == 0

    assert (
        "kept slot-1: PR #12 closed without merging; branch kept, "
        "but holds ignored files sweep cannot rebuild: notes.md\n"
    ) in capsys.readouterr().err


def test_sweep_keeps_a_slot_whose_branch_ignores_a_folder_base_does_not(
    repo: Path, gh: FakeGh
):
    # Release checks out base and cleans untracked files; a folder only the
    # closed branch ignored would be deleted with everything in it.
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    (path / ".gitignore").write_text("bin/\n")
    run_git("add", ".gitignore", cwd=path)
    run_git("commit", "-q", "-m", "ignore bin", cwd=path)
    taken_at(pool, "slot-1", path, hours=24)
    (path / "bin").mkdir()
    (path / "bin" / "deploy.sh").write_text("echo mine\n")
    gh.answer({"feat/x": [pr(12, "CLOSED", tip(path))]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason.endswith(
        "but its branch changes .gitignore, so release could delete files "
        "only the branch ignores"
    )
    assert result.group == "needs-you"
    assert (path / "bin" / "deploy.sh").exists()


def test_sweep_says_so_when_github_gives_no_close_time(repo: Path, gh: FakeGh):
    pool = Pool(repo, Config(size=0))
    path = worked_slot(pool)
    entry = pr(12, "CLOSED", tip(path))
    entry["closedAt"] = None
    gh.answer({"feat/x": [entry]})

    [result] = pool.sweep(github=github.GitHub(repo))

    assert result.action == "kept"
    assert result.reason.endswith("but GitHub did not say when the PR closed")
