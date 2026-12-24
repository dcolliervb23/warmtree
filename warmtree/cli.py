"""Command line entry point. One function per command.

`take` prints only the slot path on stdout so `cd "$(warmtree take x)"` works.
Everything a human reads goes to stderr.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from warmtree import __version__, config, git, skill
from warmtree.config import CONFIG_NAME, ConfigError
from warmtree.git import GitError
from warmtree.github import HOW_TO_ENABLE, GitHub, on_github
from warmtree.pool import REFRESH_STAMP, Pool, PoolError, Slot
from warmtree.warm import WarmError

# Suggested install commands per lockfile. warmtree never guesses `run` —
# nothing is written to the config — but it does suggest, in init's output
# and in fill's warning when `run` is empty.
INSTALL_HINTS = {
    "package-lock.json": "npm ci",
    "pnpm-lock.yaml": "pnpm install --frozen-lockfile",
    "yarn.lock": "yarn install --frozen-lockfile",
    "bun.lockb": "bun install --frozen-lockfile",
    "bun.lock": "bun install --frozen-lockfile",
    "uv.lock": "uv sync",
    "poetry.lock": "poetry install",
    "Pipfile.lock": "pipenv install --deploy",
    "requirements.txt": "pip install -r requirements.txt",
    "Cargo.lock": "cargo fetch",
    "go.sum": "go mod download",
    "packages.lock.json": "dotnet restore --locked-mode",
    "Gemfile.lock": "bundle install",
    "composer.lock": "composer install",
}

# Lockfiles `init` looks for to pre-fill `lockfiles`. It never guesses `run`.
KNOWN_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "bun.lock",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "requirements.txt",
    "Cargo.lock",
    "go.sum",
    "packages.lock.json",
    "Gemfile.lock",
    "composer.lock",
)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    if not (sys.argv[1:] if argv is None else argv):
        parser.print_help()
        return 2
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (GitError, ConfigError, PoolError, WarmError) as exc:
        fail(str(exc))
        return 1


def fail(message: str) -> None:
    print(f"warmtree: {message}", file=sys.stderr)


def note(message: str) -> None:
    print(message, file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="warmtree",
        description="A pool of pre-warmed git worktrees: take one for a branch "
        "in under a second, release it when the branch is done.",
        epilog="start a repo with warmtree init, then warmtree fill. Agents: "
        "begin branch work with warmtree which. Run warmtree <command> -h for "
        "details. Set WARMTREE_AUTO_REFRESH=off to stop background refreshes.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser(
        "init",
        help=f"write a starter {CONFIG_NAME}",
        description=f"Write a starter {CONFIG_NAME} at the repo root, with "
        "lockfiles pre-filled from what the repo has. It suggests an install "
        "command but never writes one. Also installs the agent skill for each "
        "coding agent it detects in the repo, and adds the prefer-warmtree "
        "block to your user-level agent instructions.",
        epilog="next: edit [warm] run to add your install command, then warmtree fill",
    )
    init.add_argument(
        "--force", action="store_true", help=f"overwrite an existing {CONFIG_NAME}"
    )
    init_skill = init.add_mutually_exclusive_group()
    init_skill.add_argument(
        "--no-skill", action="store_true", help="do not install the agent skill"
    )
    init_skill.add_argument(
        "--user-skill",
        action="store_true",
        help="install the agent skill into your home directory instead of "
        "the repo, so the repo never contains it",
    )
    init.add_argument(
        "--no-instructions",
        action="store_true",
        help="do not add the prefer-warmtree block to your user-level "
        "agent instructions",
    )
    init.set_defaults(func=cmd_init)

    skill_cmd = commands.add_parser(
        "skill",
        help="install the agent skill where this repo's coding agents look",
        description="Install or refresh the warmtree skill (SKILL.md) where "
        "each coding agent this repo uses reads skills: .claude/skills, "
        ".github/skills, .agents/skills, or .cursor/skills. With --user, "
        "install into each tool's personal skills folder in your home "
        "directory instead; that works outside any repo. A copy you edited "
        "is kept unless --force.",
    )
    skill_cmd.add_argument(
        "--tool",
        action="append",
        choices=skill.TOOL_KEYS,
        help="install for this tool even if it was not detected; repeatable",
    )
    skill_cmd.add_argument(
        "--force", action="store_true", help="overwrite a copy that was edited"
    )
    skill_cmd.add_argument(
        "--user",
        action="store_true",
        help="install into the tools' personal skills folders in your home "
        "directory instead of the repo, so no repo ever contains the file",
    )
    skill_cmd.set_defaults(func=cmd_skill)

    instructions = commands.add_parser(
        "instructions",
        help="add a prefer-warmtree block to agent instruction files",
        description="Add or refresh a marked block telling agents to prefer "
        "warmtree over git worktree add. It goes in your user-level "
        "instruction files by default (~/.claude/CLAUDE.md, "
        "~/.copilot/copilot-instructions.md, ~/.codex/AGENTS.md), or in this "
        "repo's with --repo. Only the marked block is ever changed.",
    )
    instructions.add_argument(
        "--repo",
        action="store_true",
        help="write into this repo's instruction files (CLAUDE.md, "
        "AGENTS.md, .github/copilot-instructions.md) instead of your "
        "user-level ones",
    )
    instructions.add_argument(
        "--tool",
        action="append",
        choices=skill.TOOL_KEYS,
        help="write for this tool even if it was not detected; repeatable",
    )
    instructions.set_defaults(func=cmd_instructions)

    fill = commands.add_parser(
        "fill",
        help="create and warm slots until size are waiting",
        description="Create slots until [pool] size are waiting (ready, "
        "warming, or stale; taken slots do not count). Each is a "
        "worktree on a detached HEAD at base, with [warm] copy files copied "
        "in and [warm] run commands executed. A copy replaces any link at its "
        "path in the slot and never writes outside it. Warns when run is empty but "
        "the repo has a lockfile warmtree recognizes.",
    )
    fill.set_defaults(func=cmd_fill)

    take = commands.add_parser(
        "take",
        help="claim a ready slot for a branch",
        description="Claim the most recently used ready slot and check out "
        "BRANCH in it: the local branch if it exists; else, without --from, "
        "origin's (created to track it); else a new branch from --from or base. "
        "--from wins over origin: the new branch starts at REF and tracks "
        "nothing. Prints only the "
        "slot's path on stdout; notes go to stderr. With no ready slot it "
        "falls back to a normal git worktree add and says so. Taking a branch "
        "that is already in a taken slot prints that slot's path again. "
        "Refills the pool afterwards.",
        epilog='bash/zsh: cd "$(warmtree take BRANCH)". Agents: keep the path, '
        "or print it again later with warmtree path BRANCH.",
    )
    take.add_argument(
        "branch", nargs="?", help="branch to create or check out in the slot"
    )
    take.add_argument(
        "--scratch",
        action="store_true",
        help="claim a slot on a generated scratch/<id> branch, for throwaway "
        "work that does not deserve a name",
    )
    take.add_argument(
        "--from",
        dest="from_ref",
        metavar="REF",
        help="start a new branch at REF instead of base; ignored when the "
        "branch already exists locally, and used instead of origin's branch "
        "of the same name",
    )
    take.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object (path, slot, branch, cold) instead of the path",
    )
    refill = take.add_mutually_exclusive_group()
    refill.add_argument(
        "--no-refill",
        action="store_true",
        help="do not refill the pool afterwards; refill once later with warmtree fill",
    )
    refill.add_argument(
        "--refill-background",
        action="store_true",
        help="refill in a detached process and return at once",
    )
    take.set_defaults(func=cmd_take)

    release = commands.add_parser(
        "release",
        help="return a slot to the pool",
        description="Park the slot holding BRANCH back on base with a "
        "detached HEAD and mark it ready, keeping its installed dependencies. "
        "Refuses a dirty tree, a paused bisect, rebase, or merge, a slot "
        "switched to another branch or holding commits on a detached HEAD "
        "that no branch holds, and a slot another still-running session "
        "took, unless --force. Deletes the branch only if it is "
        "merged; an unmerged branch, and the base branch, are always kept. "
        "An adopted worktree's folder moves into the pool now.",
    )
    release.add_argument("branch", help="branch currently checked out in the slot")
    release.add_argument(
        "--keep-branch",
        action="store_true",
        help="keep the branch even if it is merged",
    )
    release.add_argument(
        "--force",
        action="store_true",
        help="discard uncommitted changes and override another live "
        "session's claim on the slot",
    )
    release.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object (slot, branch, branch_deleted)",
    )
    release.set_defaults(func=cmd_release)

    adopt = commands.add_parser(
        "adopt",
        help="register an existing worktree as a taken slot, in place",
        description="Register a hand-made worktree of this repo as a taken "
        "slot. Nothing on disk moves or changes, so open editors, servers, "
        "and shells keep working. The folder moves into the pool at release, "
        "once the branch is done. Refuses the main worktree, a worktree on a "
        "detached HEAD, one that is already a slot, and worktrees of other "
        "repos. Prints the slot's path.",
        epilog="many old worktrees at once: warmtree sweep --dry-run",
    )
    adopt.add_argument("path", help="path of the worktree to adopt")
    adopt.set_defaults(func=cmd_adopt)

    sweep = commands.add_parser(
        "sweep",
        help="fold finished work back into the pool",
        description="Release taken slots whose branch is merged into base, "
        "and adopt-then-release hand-made worktrees whose branch is merged, "
        "folding their folders and dependencies into the pool. Dirty trees, "
        "unmerged branches, and slots other sessions hold are skipped with "
        "a reason. A taken slot whose branch was squash-merged (its whole "
        "change is one commit on base) is released too, and the branch "
        "kept. A slot taken under a placeholder branch that no longer "
        "exists is judged by the branch it has checked out, if commits were "
        "made on that branch. Worktrees a tool made inside a slot are "
        "removed when nothing was done in them since they were made and they "
        "pass the checks below; the rest are listed, and a merged slot "
        "still holding one is not released. A detached one in a slot nobody "
        "works in (waiting, or released by this sweep) whose commit is "
        "finished work (on base but not its newest commit, on the slot's "
        "merged or squash-merged branch, or in a PR GitHub shows merged or "
        "closed, whose head GitHub keeps) goes once it is an hour old, "
        "without the 14-day wait. With --detached, "
        "clean hand-made "
        "worktrees parked on a detached HEAD whose commit is an ancestor "
        "of base are removed, unless they are locked, mid-operation, hold "
        "commits or nested repositories only they have, hold ignored files "
        "that are not dependency or build folders, or moved in the last 14 days. "
        "When gh is installed and logged in, sweep also asks GitHub about "
        "taken slots git cannot judge: a slot whose branch's newest PR was "
        "closed without merging, or merged in a way git cannot prove, is "
        "released if no PR for the branch is open and the branch has no "
        "commits that PR lacks. The branch is always kept. Such a slot "
        "stays taken if it holds ignored files sweep cannot rebuild, was "
        "taken or used after the PR closed, or was adopted. PRs opened from "
        "a fork are not looked up. Without gh, or when it fails, sweep says "
        "so once and judges by git alone; when gh is missing or not logged "
        "in and a remote is on github.com, that note says how to turn the "
        "lookup on. "
        "With --dry-run nothing changes: sweep lists what it would clean up, "
        "what needs you, and what is still in flight.",
        epilog="onboarding a repo with a pile of old worktrees: warmtree init, "
        "then warmtree sweep --fetch --dry-run to see the plan, then "
        "warmtree sweep --fetch",
    )
    sweep.add_argument(
        "--fetch",
        action="store_true",
        help="fetch origin first, so branches merged only upstream count; "
        "also fetches a closed PR's head that this clone never received",
    )
    sweep.add_argument(
        "--detached",
        action="store_true",
        help="also remove idle, clean detached worktrees whose commit is merged "
        "into base and that hold no work of their own",
    )
    sweep.add_argument(
        "--dry-run",
        action="store_true",
        help="change nothing; list what sweep would clean up, what needs you, "
        "and what is still in flight",
    )
    sweep.add_argument(
        "--no-github",
        action="store_true",
        help="do not ask GitHub about PRs; judge by git alone (or set "
        "github = false under [sweep] in .warmtree.toml)",
    )
    sweep.set_defaults(func=cmd_sweep)

    exec_cmd = commands.add_parser(
        "exec",
        help="run a command inside the slot holding a branch",
        description="Run COMMAND inside the taken slot holding BRANCH, with "
        "WARMTREE_SLOT set to the slot number. Output streams through and "
        "the exit code is the command's (127 when it is not found, 126 when "
        "it is not executable). The command does not pin the slot: do not "
        "release the branch while it is still running.",
        epilog="example: warmtree exec fix/tests -- npm test",
    )
    exec_cmd.add_argument("branch", help="branch whose slot to run in")
    exec_cmd.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="command to run, after `--`",
    )
    exec_cmd.set_defaults(func=cmd_exec)

    remove = commands.add_parser(
        "remove",
        help="delete slots",
        description="Delete the named slots, or every slot with --all, with "
        "their worktree registrations and installed dependencies. Taken "
        "slots, and adopted slots whose folder still lives outside the pool "
        "directory, are refused without --force. So is a waiting slot "
        "holding someone's work: a branch checked out by hand (it is marked "
        "taken), a paused rebase or bisect, or commits on its detached HEAD. "
        "So is a slot in a state this version does not know, written by a "
        "newer warmtree or a fork.",
    )
    remove.add_argument(
        "names", nargs="*", metavar="SLOT", help="slots to delete, e.g. slot-3"
    )
    remove.add_argument("--all", action="store_true", help="delete every slot")
    remove.add_argument(
        "--force",
        action="store_true",
        help="also delete taken slots, waiting slots holding work, slots in a "
        "state this version does not know, and adopted folders outside the "
        "pool directory; their work is lost",
    )
    remove.set_defaults(func=cmd_remove)

    refresh = commands.add_parser(
        "refresh",
        help="move waiting slots to base, re-warm if lockfiles changed, "
        "and trim long-idle surplus",
        description="Bring waiting slots to the current base commit, "
        "re-copy files (never writing outside the slot), and re-run the warm "
        "commands where a lockfile "
        "hash changed. Also trims surplus ready slots that have sat "
        "unused longer than [pool] shrink_after (14d by default) back "
        "down to size. Runs automatically in the background per "
        '[pool] refresh_every; both accept 30m/24h/7d forms or "off". '
        "Never resets or trims a waiting slot holding someone's work: one "
        "with a branch checked out by hand is marked taken on that branch, "
        "and one with a paused rebase or bisect, or commits on its detached "
        "HEAD, is left alone. So is a slot folder that is no longer this "
        "repo's worktree, and a missing one is skipped for doctor. A slot "
        "that fails to reset or warm is marked stale and reported, and the "
        "rest are still refreshed; the exit code is 1 if any slot failed. "
        "Refuses, changing nothing, when the base branch does not exist.",
        epilog="example: a pool that tracks origin nightly, keeps 3 ready, "
        "and forgets burst slots after a week -- .warmtree.toml: "
        '[pool] size = 3, refresh_every = "24h", shrink_after = "7d"',
    )
    refresh.add_argument(
        "--fetch",
        action="store_true",
        help="fetch first and park slots on origin/<base>, so they track "
        "the remote even when the local base branch is behind",
    )
    refresh.set_defaults(func=cmd_refresh)

    size = commands.add_parser(
        "size",
        help="show or change how many slots to keep",
        description="With no argument, print the configured size and a count "
        f"of slots by state. With N, write size = N into {CONFIG_NAME} "
        "(comments and other keys are kept) and grow or shrink the pool to "
        "match. Growing warms the new slots before returning. Shrinking "
        "removes only waiting (ready or stale) slots; taken slots never count "
        "against size, and a waiting slot holding someone's work is kept, as "
        "refresh keeps it.",
    )
    size.add_argument(
        "size",
        nargs="?",
        type=int,
        metavar="N",
        help="new size; grows or shrinks the pool to match",
    )
    size.set_defaults(func=cmd_size)

    which = commands.add_parser(
        "which",
        help="name the slot the current directory is in",
        description="If the current directory is inside a slot, print "
        "'slot-N <state> <branch>' and exit 0. Otherwise print 'not inside a "
        "warmtree slot' on stderr and exit 1.",
    )
    which.set_defaults(func=cmd_which)

    path_cmd = commands.add_parser(
        "path",
        help="print the path of the slot holding a taken branch",
        description=(
            "Print the absolute path of the taken slot holding BRANCH. "
            "Agent harnesses reset the working directory between commands, "
            "so re-derive the slot path with this instead of relying on an "
            'earlier cd, for example: git -C "$(warmtree path BRANCH)" status'
        ),
    )
    path_cmd.add_argument("branch", help="branch to look up")
    path_cmd.set_defaults(func=cmd_path)

    status = commands.add_parser(
        "status",
        help="show every slot",
        description="Print a table of every slot: name, state, branch, age, "
        "last warm, and path. States: ready (warm, free to take), taken (a "
        "branch is checked out), warming (run commands executing), stale "
        "(the last warm or reset failed; refresh retries it).",
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="print a JSON list of slots for scripts and agents (name, path, "
        "state, branch, created, warmed, lockfiles, lease_pid, lease_since, "
        "released, parked)",
    )
    status.add_argument(
        "--du",
        action="store_true",
        help="measure disk usage per slot and in total; adds du_bytes to --json",
    )
    status.set_defaults(func=cmd_status)

    doctor = commands.add_parser(
        "doctor",
        help="check the pool for drift between state, git, and disk",
        description="Report drift between the pool's state.json, git, and "
        "the filesystem: slot directories that are gone or replaced, lost "
        "worktree registrations, slots stuck warming, waiting (ready or "
        "stale) slots with a branch checked out, and stray directories in "
        "the pool. Exits 1 while any finding is left unfixed.",
    )
    doctor.add_argument(
        "--fix", action="store_true", help="apply the safe repairs and say which"
    )
    doctor.set_defaults(func=cmd_doctor)

    return parser


def cmd_init(args: argparse.Namespace) -> int:
    root = git.repo_root(Path.cwd())
    target = root / CONFIG_NAME
    if target.exists() and not args.force:
        fail(f"{target} already exists (use --force)")
        return 1
    lockfiles = [name for name in KNOWN_LOCKFILES if (root / name).exists()]
    target.write_text(config.starter_toml(lockfiles), encoding="utf-8")
    print(f"wrote {target}")
    if lockfiles:
        print(f"lockfiles: {', '.join(lockfiles)}")
    hint = next((INSTALL_HINTS[n] for n in INSTALL_HINTS if (root / n).exists()), None)
    if hint:
        print(
            "edit [warm] run to add your install command; warmtree never "
            f'guesses it, but this repo suggests run = ["{hint}"]'
        )
    else:
        print("edit [warm] run to add your install command; warmtree never guesses it")
    if args.user_skill:
        home = Path.home()
        targets = skill.detect_user(home)
        if targets:
            _report_skill(home, skill.install(home, targets, user=True), user=True)
        else:
            print(
                "no agent folder found in your home directory; install later "
                "with e.g. `warmtree skill --user --tool claude` "
                f"(tools: {', '.join(skill.TOOL_KEYS)})"
            )
    elif not args.no_skill:
        targets = skill.detect(root)
        if targets:
            _report_skill(root, skill.install(root, targets))
        else:
            print(
                "no agent config detected; install the skill later with "
                "e.g. `warmtree skill --tool claude` "
                f"(tools: {', '.join(skill.TOOL_KEYS)})"
            )
    if not args.no_instructions:
        # Skills teach the workflow; instructions change the default.
        # Without this block agents keep reaching for `git worktree add`.
        home = Path.home()
        user_targets = skill.detect_user(home)
        if user_targets:
            _report_instructions(
                home,
                skill.install_instructions(home, user_targets, user=True),
                user=True,
            )
    return 0


def cmd_instructions(args: argparse.Namespace) -> int:
    if args.repo:
        root = git.repo_root(Path.cwd())
        targets = (
            [skill.by_tool(key) for key in args.tool]
            if args.tool
            else skill.detect(root)
        )
    else:
        root = Path.home()
        targets = (
            [skill.by_tool(key) for key in args.tool]
            if args.tool
            else skill.detect_user(root)
        )
    if not targets:
        where = "this repo" if args.repo else "your home directory"
        fail(
            f"no agent config detected in {where}; pick one with e.g. "
            f"`warmtree instructions --tool claude` "
            f"(tools: {', '.join(skill.TOOL_KEYS)})"
        )
        return 1
    _report_instructions(
        root,
        skill.install_instructions(root, targets, user=not args.repo),
        user=not args.repo,
    )
    return 0


def _report_instructions(
    root: Path, results: list[skill.InstructionsResult], user: bool = False
) -> None:
    prefix = "~/" if user else ""
    for result in results:
        if result.action == "skipped":
            if user:
                note(
                    f"{result.target.tool} keeps user-level rules in app "
                    "settings; skipped"
                )
            else:
                note(
                    f"{result.target.tool} uses .cursor/rules (.mdc files), "
                    "which warmtree does not manage; skipped"
                )
            continue
        where = result.path.relative_to(root).as_posix()
        print(f"{result.action}: {result.target.tool} instructions at {prefix}{where}")


def cmd_skill(args: argparse.Namespace) -> int:
    # A user-level install touches only the home directory, so it works
    # outside any repo and never risks a skill file being committed.
    root = Path.home() if args.user else git.repo_root(Path.cwd())
    if args.tool:
        targets = [skill.by_tool(key) for key in args.tool]
    elif args.user:
        targets = skill.detect_user(root)
    else:
        targets = skill.detect(root)
    if not targets:
        if args.user:
            fail(
                "no agent folder found in your home directory "
                "(.claude, .copilot, .codex, .cursor); pick one with e.g. "
                "`warmtree skill --user --tool claude` "
                f"(tools: {', '.join(skill.TOOL_KEYS)})"
            )
        else:
            fail(
                "no agent config detected (CLAUDE.md, AGENTS.md, .cursor, "
                "copilot-instructions.md); pick one with e.g. "
                "`warmtree skill --tool claude` "
                f"(tools: {', '.join(skill.TOOL_KEYS)})"
            )
        return 1
    results = skill.install(root, targets, force=args.force, user=args.user)
    _report_skill(root, results, user=args.user)
    return 0


def _warn_if_unwarmed(pool: Pool) -> None:
    """Say plainly when slots are bare checkouts, and how to fix it.

    The pool's pitch is dependencies installed; with `run` empty that is
    not what fill produces, and the gap has real costs downstream (#17).
    """
    if pool.config.run:
        return
    for name, hint in INSTALL_HINTS.items():
        if (pool.repo_root / name).exists():
            note(
                f"warm.run is empty, so slots have no dependencies "
                f"installed; this repo has {name}, consider "
                f'run = ["{hint}"] in {CONFIG_NAME}'
            )
            return


def _report_skill(
    root: Path, results: list[skill.Installed], user: bool = False
) -> None:
    prefix = "~/" if user else ""
    for result in results:
        where = result.path.relative_to(root).as_posix()
        print(f"{result.action}: {result.target.tool} skill at {prefix}{where}")
    if any(result.action == "kept" for result in results):
        flags = "--user --force" if user else "--force"
        note(f"a copy you edited was kept; use `warmtree skill {flags}` to replace it")


def cmd_fill(args: argparse.Namespace) -> int:
    pool = _pool()
    created = pool.fill()
    for slot in created:
        print(f"created {slot.name} at {slot.path}")
    if not created:
        ready = sum(1 for slot in pool.status() if slot.state == "ready")
        print(f"pool is full ({ready} ready)")
    _warn_if_unwarmed(pool)
    _maybe_auto_refresh(pool)
    return 0


def cmd_take(args: argparse.Namespace) -> int:
    if args.scratch and args.branch:
        fail("--scratch generates the branch name; do not pass one")
        return 2
    if not args.scratch and not args.branch:
        fail("name a branch, or use --scratch for a generated one")
        return 2
    pool = _pool()
    slot, cold = pool.take(args.branch, from_ref=args.from_ref, scratch=args.scratch)
    branch = slot.branch
    if args.scratch:
        note(f"scratch branch: {branch}; release it with `warmtree release {branch}`")
    if args.json:
        print(
            json.dumps(
                {
                    "path": slot.path,
                    "slot": slot.name,
                    "branch": branch,
                    "cold": cold,
                }
            )
        )
    else:
        print(slot.path)

    if args.refill_background:
        _spawn_background(pool.repo_root, "fill")
        note("refilling in the background")
    elif not args.no_refill:
        for created in pool.fill():
            note(f"refilled {created.name}")
    _maybe_auto_refresh(pool)
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    pool = _pool()
    slot, branch_deleted = pool.release(
        args.branch, keep_branch=args.keep_branch, force=args.force
    )
    if not branch_deleted and not args.keep_branch:
        if args.branch == pool.base():
            note(f"kept branch {args.branch}: it is the base branch")
        else:
            note(f"kept branch {args.branch}: it has commits that are not merged")
    if args.json:
        print(
            json.dumps(
                {
                    "slot": slot.name,
                    "branch": args.branch,
                    "branch_deleted": branch_deleted,
                }
            )
        )
        return 0
    print(f"released {slot.name}")
    if branch_deleted:
        print(f"deleted branch {args.branch}")
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    pool = _pool()
    slot = pool.adopt(Path(args.path))
    note(f"adopted {args.path} as {slot.name} (branch {slot.branch})")
    note("nothing moved; the folder joins the pool when the branch is released")
    print(slot.path)
    return 0


SWEEP_GROUPS = (
    ("clean", "would clean up:"),
    ("needs-you", "needs you:"),
    ("with-detached", "removable with --detached:"),
    ("in-flight", "still in flight:"),
)
SWEEP_VERBS = {"released": "release", "folded": "fold", "removed": "remove"}


def print_sweep_plan(results: list) -> None:
    for group, heading in SWEEP_GROUPS:
        items = [item for item in results if item.group == group]
        if not items:
            continue
        print(heading)
        for item in items:
            held = item.held
            if group == "clean":
                line = f"  {SWEEP_VERBS[item.action]} {item.name} ({held})"
                if item.reason not in ("merged", "detached, merged"):
                    line += f": {item.reason}"  # a squash merge or a nested tree
                print(line)
            else:
                print(f"  {item.name} ({held}): {item.reason}")
        if group == "in-flight" and any(i.reason == "not merged" for i in items):
            print(
                "  (squash-merged branches show here when the squash was "
                "edited while merging, or when the worktree is not a slot, "
                "and so do branches whose PR is still open or GitHub was not "
                "asked about; release those yourself once you confirm)"
            )
    if not results:
        print("nothing to sweep")
    print("dry run: nothing changed")


def cmd_sweep(args: argparse.Namespace) -> int:
    pool = _pool()
    client = None
    if pool.config.github and not args.no_github:
        client = GitHub(pool.repo_root)
    results = pool.sweep(
        fetch=args.fetch, detached=args.detached, dry_run=args.dry_run, github=client
    )
    if client is not None and client.skipped is not None:
        stop = (
            "To stop asking: --no-github, or github = false under [sweep] "
            "in .warmtree.toml"
        )
        how = HOW_TO_ENABLE.get(client.skipped)
        if how is not None and on_github(pool.repo_root):
            note(
                f"GitHub not checked: {client.skipped}. {how} so sweep can "
                f"also free slots whose PR was closed or merged on GitHub. {stop}"
            )
        else:
            note(
                f"GitHub not checked ({client.skipped}); slots from then on "
                f"were judged by git alone. {stop}"
            )
    if args.dry_run:
        print_sweep_plan(results)
        return 0
    folded = 0
    removed = 0
    for item in results:
        if item.action in ("released", "folded"):
            folded += 1
            line = f"{item.action}: {item.name} ({item.held})"
            if item.reason != "merged":
                line += f": {item.reason}"  # a squash merge; the branch stays
            print(line)
        elif item.action == "removed":
            removed += 1
            print(f"removed: {item.name} ({item.reason})")
        elif item.action == "skipped":
            note(f"skipped {item.name} ({item.held}): {item.reason}")
        elif item.action == "kept" and (
            item.reason.startswith("detached HEAD, merged")
            or item.reason.startswith("nested in ")
            or ", but nested worktree " in item.reason
            or item.reason.startswith("PR #")
        ):
            note(f"kept {item.name}: {item.reason}")
    kept = sum(1 for item in results if item.action == "kept")
    skipped = sum(1 for item in results if item.action == "skipped")
    tally = f"swept {folded} into the pool"
    if removed:
        tally += f"; removed {removed}"
    print(f"{tally}; kept {kept} in flight; skipped {skipped}")
    if any(item.group in ("needs-you", "with-detached") for item in results):
        note("to see what sweep left and why: warmtree sweep --dry-run")
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        fail("nothing to run; usage: warmtree exec <branch> -- <command...>")
        return 2
    slot = _pool().taken(args.branch)
    if not Path(slot.path).is_dir():
        fail(f"{slot.name} directory is missing; run `warmtree doctor`")
        return 1
    env = dict(os.environ)
    env["WARMTREE_SLOT"] = str(slot.number)
    # Streams are inherited on purpose: exec is a passthrough, and the
    # child's output and exit code are the whole point. Like any process
    # working inside a slot, the child does not pin it; do not release the
    # branch while a command is still running in its slot.
    try:
        completed = subprocess.run(command, cwd=slot.path, env=env)
    except FileNotFoundError:
        fail(f"command not found: {command[0]}")
        return 127
    except PermissionError:
        fail(f"not executable: {command[0]}")
        return 126
    except OSError as exc:
        fail(f"cannot run {command[0]}: {exc}")
        return 1
    return completed.returncode


def cmd_remove(args: argparse.Namespace) -> int:
    if not args.names and not args.all:
        fail("name a slot or pass --all")
        return 1
    removed = _pool().remove(names=args.names, all_slots=args.all, force=args.force)
    for slot in removed:
        print(f"removed {slot.name}")
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    results = _pool().refresh(fetch=args.fetch)
    if not results:
        print("nothing to refresh")
        return 0
    failed = False
    for result in results:
        if result.error is not None:
            fail(f"{result.slot.name}: {result.error}")
            note(f"{result.slot.name} is marked stale; `warmtree refresh` retries it")
            failed = True
            continue
        base = "moved to base" if result.moved else "at base"
        warmth = "re-warmed" if result.rewarmed else "still warm"
        print(f"{result.slot.name}: {base}, {warmth}")
    return 1 if failed else 0


def cmd_size(args: argparse.Namespace) -> int:
    root = git.repo_root(Path.cwd())
    if args.size is not None:
        config.write_size(root, args.size)
        pool = Pool(root, config.load(root), log=note)
        for slot in pool.trim():
            print(f"removed {slot.name}")
        for slot in pool.fill():
            print(f"created {slot.name} at {slot.path}")
    cfg = config.load(root)
    counts = Counter(slot.state for slot in Pool(root, cfg).status())
    print(f"size: {cfg.size}")
    print(
        f"ready {counts['ready']}, taken {counts['taken']}, "
        f"warming {counts['warming']}, stale {counts['stale']}; "
        f"{counts.total()} slots in total"
    )
    return 0


def cmd_which(args: argparse.Namespace) -> int:
    here = Path.cwd().resolve()
    for slot in _pool().status():
        path = Path(slot.path).resolve()
        if here == path or path in here.parents:
            print(f"{slot.name} {slot.state} {slot.branch or '-'}")
            return 0
    fail("not inside a warmtree slot")
    return 1


def cmd_path(args: argparse.Namespace) -> int:
    pool = _pool()
    slot = pool.taken(args.branch)
    path = Path(slot.path)
    # State alone proves nothing: the directory may be gone, or replaced
    # by something that is not our worktree. An anchor that can point at
    # the wrong workspace is worse than none.
    if not path.is_dir() or not git.owns_worktree(pool.repo_root, path):
        fail(
            f"{slot.name} is no longer a working tree of this repository; "
            "run `warmtree doctor`"
        )
        return 1
    print(slot.path)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    pool = _pool()
    _maybe_auto_refresh(pool)
    slots = pool.status()
    sizes = None
    if args.du:
        sizes = {slot.name: _tree_size(Path(slot.path)) for slot in slots}
    if args.json:
        items = []
        for slot in slots:
            item = slot.known_dict()
            if sizes is not None:
                item["du_bytes"] = sizes[slot.name]
            items.append(item)
        print(json.dumps(items, indent=2))
        return 0
    if not slots:
        print("no slots yet; run `warmtree fill`")
        return 0
    print_table(slots, sizes)
    if sizes is not None:
        print(f"total {_human(sum(sizes.values()))}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    findings = _pool().doctor(fix=args.fix)
    if not findings:
        print("pool is healthy")
        return 0
    for finding in findings:
        where = finding.slot or "pool"
        line = f"{where}: {finding.problem}"
        if finding.fixed:
            line += " (fixed)"
        elif finding.hint:
            line += f" ({finding.hint})"
        print(line)
    return 0 if all(finding.fixed for finding in findings) else 1


def print_table(slots: list[Slot], sizes: dict[str, int] | None = None) -> None:
    rows = [("SLOT", "STATE", "BRANCH", "AGE", "WARMED", "PATH")]
    if sizes is not None:
        rows = [("SLOT", "STATE", "BRANCH", "AGE", "WARMED", "SIZE", "PATH")]
    for slot in slots:
        row = [
            slot.name,
            slot.state,
            slot.branch or "-",
            _age(slot.created),
            _age(slot.warmed) + " ago" if slot.warmed else "-",
            slot.path,
        ]
        if sizes is not None:
            row.insert(5, _human(sizes[slot.name]))
        rows.append(tuple(row))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        cells = [cell.ljust(widths[i]) for i, cell in enumerate(row[:-1])]
        print("  ".join([*cells, row[-1]]))


def _tree_size(path: Path) -> int:
    """Total bytes under `path`. Symlinks are counted, not followed.

    os.walk puts a symlink to a directory in dirnames and does not recurse
    into it, so those links are sized explicitly or they would be missed.
    """
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        links = [n for n in dirnames if os.path.islink(os.path.join(dirpath, n))]
        for name in filenames + links:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass  # deleted or unreadable mid-walk; skip it
    return total


def _human(size: int) -> str:
    value = float(size)
    unit = "B"
    for bigger in ("KB", "MB", "GB", "TB"):
        if value < 1024:
            break
        value /= 1024
        unit = bigger
    if unit == "B":
        return f"{int(value)} B"
    return f"{value:.1f} {unit}"


def _maybe_auto_refresh(pool: Pool) -> None:
    """Spawn a background `refresh --fetch` when the pool is overdue.

    The stamp is touched at spawn time so overlapping commands cannot spawn
    twice; the refresh touches it again with the real time when it finishes.
    """
    if os.environ.get("WARMTREE_AUTO_REFRESH") == "off":
        return  # blanket override, for CI and scripts
    seconds = config.interval_seconds(pool.config.refresh_every)
    if seconds == 0:
        return
    stamp = pool.dir / REFRESH_STAMP
    # Checking and claiming happen under the pool lock, so two overlapping
    # commands cannot both find the stamp overdue and double-spawn.
    with pool.locked():
        before: float | None
        try:
            before = stamp.stat().st_mtime
            if time.time() - before < seconds:
                return
        except FileNotFoundError:
            before = None  # never refreshed: overdue by definition
        stamp.touch()
    try:
        _spawn_background(pool.repo_root, "refresh", "--fetch")
    except OSError:
        # Give the duty back rather than suppressing retries for a
        # whole interval.
        if before is None:
            stamp.unlink(missing_ok=True)
        else:
            os.utime(stamp, (before, before))
        raise
    note("pool refresh overdue; refreshing in the background")


def _pool() -> Pool:
    root = git.repo_root(Path.cwd())
    return Pool(root, config.load(root), log=note)


def _spawn_background(repo_root: Path, *args: str) -> None:
    """Start a warmtree command detached from this process and terminal."""
    command = [sys.executable, "-m", "warmtree", *args]
    options: dict = {
        "cwd": repo_root,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        options["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        options["start_new_session"] = True
    subprocess.Popen(command, **options)


def _age(timestamp: str) -> str:
    """Compact human age like `4m`, `3h`, `2d`."""
    then = datetime.fromisoformat(timestamp)
    seconds = int((datetime.now(UTC) - then).total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"
