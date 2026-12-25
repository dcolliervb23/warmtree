"""Slot lifecycle and state persistence.

A slot is a detached git worktree parked on the base branch. The pool
remembers its slots in one `state.json` inside the pool directory, rewritten
atomically so a crash mid-write never leaves a half file.

Every change to state happens under the pool lock, but warming does not: a
slot is marked `warming` under the lock, the slow commands run with the lock
released so `take` keeps working, and the result is written under the lock
again. Never call one locked method from inside another.
"""

import json
import os
import secrets
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from warmtree import git, warm
from warmtree.config import Config, pool_dir
from warmtree.config import interval_seconds as config_interval
from warmtree.github import GitHub, PullRequest
from warmtree.lock import FileLock

STATE_FILE = "state.json"
LOCK_FILE = "lock"
REFRESH_STAMP = "last-refresh"  # mtime = when a refresh last finished
STATE_VERSION = 1

# ready:   parked on base, warmed, free to take
# taken:   a branch is checked out and somebody is working in it
# warming: `run` commands are executing right now
# stale:   the last warm failed; `refresh` will try again
STATES = ("ready", "taken", "warming", "stale")

# States refresh works on. Warming slots belong to another process.
REFRESHABLE = ("ready", "stale")

# The base branch is always merged into itself; sweep must never fold it.
BASE_REASON = "is the base branch"

# sweep --detached leaves a worktree alone if HEAD moved this recently.
DETACHED_IDLE_DAYS = 14

# A nested tree whose commit is finished work goes once it is this old: long
# enough for a review tool still running in it to be done with it.
FINISHED_IDLE_SECONDS = 3600
FINISHED_TOO_NEW = "was made within the last hour"
RECENTLY_USED = f"was used within the last {DETACHED_IDLE_DAYS} days"
# Why a detached tree in a slot that stays taken waits, though it could
# be finished work: the slot's owner may still want it.
IDLE_WAIT = f"it goes after {DETACHED_IDLE_DAYS} idle days"

# Ignored folders sweep --detached may delete: installed dependencies,
# caches and build output, all rebuilt by an install or a build. Any other
# ignored file, such as an .env, keeps the worktree.
REBUILDABLE_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "dist",
        "build",
        "target",
        "bin",
        "obj",
        "vendor",
        ".gradle",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".parcel-cache",
        "coverage",
    }
)


def _rebuildable(ignored: str) -> bool:
    """True for an ignored folder git reported whole, named like build output.

    Only the folder itself counts: build/.env is a file the user made, even
    though it sits in a folder named build.
    """
    if not ignored.endswith("/"):
        return False
    name = ignored.rstrip("/").rsplit("/", 1)[-1]
    return name in REBUILDABLE_DIRS or name.endswith(".egg-info")


def _nested_repo(path: Path, folders: list[str]) -> str | None:
    """The first folder under these that holds its own git repository.

    A submodule or a clone inside vendor/ keeps its own uncommitted work and
    local commits, which the parent worktree's checks cannot see.
    """
    for folder in folders:
        for root, dirs, files in os.walk(path / folder):
            if ".git" in dirs or ".git" in files:
                return Path(root).relative_to(path).as_posix()
    return None


def _detached_blocker(
    repo: Path, path: Path, check_stranded: bool = True, check_idle: bool = True
) -> str | None:
    """Why a merged, detached worktree must not be removed, or None.

    Each check guards something removal would destroy beyond the commit
    itself, which base already holds. check_stranded=False skips the
    stranded-commit check, for callers whose tree's intact HEAD history
    already proves nothing was committed in it. check_idle=False skips the
    14-day wait, for callers that weigh it themselves.
    """
    if git.is_dirty(path):
        return "has uncommitted changes"
    if git.is_locked(path):
        return "is locked"
    operation = git.operation_in_progress(path)
    if operation is not None:
        return f"a {operation} is in progress"
    if check_stranded and git.has_stranded_commits(repo, path):
        return "has commits no branch or tag holds"
    ignored = git.ignored_paths(path)
    nested = _nested_repo(
        path, git.gitlinks(path) + [p for p in ignored if _rebuildable(p)]
    )
    if nested is not None:
        return f"contains a nested git repository: {nested}"
    precious = [p for p in ignored if not _rebuildable(p)]
    if precious:
        named = ", ".join(precious[:3])
        if len(precious) > 3:
            named += f" and {len(precious) - 3} more"
        return f"holds ignored files sweep cannot rebuild: {named}"
    if check_idle and _idle_seconds(path) < DETACHED_IDLE_DAYS * 86400:
        return RECENTLY_USED
    return None


def _idle_seconds(path: Path) -> float:
    return datetime.now(UTC).timestamp() - git.head_moved_at(path)


def _nested_verdict(
    repo: Path,
    path: Path,
    finished_here: Callable[[str], str | None],
    finished_on_github: Callable[[str], str | None],
) -> tuple[str | None, str | None]:
    """Whether a worktree nested in a slot may go: (blocker, finished).

    blocker says why the tree stays, or is None. finished, when the tree
    goes, says why its commit is finished work.

    Nested trees need not be merged: a review tool makes them to read a
    commit, not to write one. So the bar is that nothing at all happened in
    the tree since it was made, on top of every check a detached tree gets.
    The commit it was made at may be held by no ref (a review of a branch
    since squashed and deleted); that commit is someone else's, not work
    made here, so it does not keep the tree.

    Once a detached tree's commit is finished work (on base behind its tip,
    on the slot's own finished branch, or in a PR GitHub calls merged or
    closed, whose head GitHub keeps), removing the tree loses nothing: the
    14-day wait and the held-by-a-ref check are both answered, and the tree
    goes once it is an hour old. GitHub is asked only about a tree git alone would keep.
    """
    if not git.untouched_since_created(path):
        return "may hold work made inside it", None
    hard = _detached_blocker(repo, path, check_stranded=False, check_idle=False)
    if hard is not None:
        return hard, None
    # Only a detached tree checks out someone else's commit to read it. A
    # tree on a branch of its own is a workspace, even before its first edit.
    detached = git.head_branch(path) is None
    commit = git.rev_parse(path, "HEAD")
    finished = finished_here(commit) if detached else None
    if finished is None:
        # A HEAD history that starts at creation, with HEAD still at the
        # commit the tree was made at, proves no commit was made here. Once
        # gc has expired it, the HEAD file only shows HEAD never moved
        # after the tree was made, which a commit straight after creation
        # (or a copy that reset file times) also looks like; then the
        # commit must be held by a surviving ref too.
        waiting = None
        if not git.creation_logged(path) and git.has_stranded_commits(repo, path):
            waiting = "has commits no branch or tag holds"
        elif _idle_seconds(path) < DETACHED_IDLE_DAYS * 86400:
            waiting = RECENTLY_USED
        if waiting is None:
            return None, None
        finished = finished_on_github(commit) if detached else None
        if finished is None:
            return waiting, None
    if _idle_seconds(path) < FINISHED_IDLE_SECONDS:
        return FINISHED_TOO_NEW, None
    return None, finished


class PoolError(Exception):
    """A pool operation cannot proceed. The message is written for the user."""


@dataclass
class Slot:
    name: str
    path: str
    state: str
    branch: str | None = None
    created: str = ""
    warmed: str | None = None
    lockfiles: dict[str, str] = field(default_factory=dict)
    # Lease: the session (shell or agent) that took the slot. Set by take
    # and adopt to their parent process, cleared by release. Optional with
    # defaults so state files from older versions load unchanged.
    lease_pid: int | None = None
    lease_since: str | None = None
    # When the slot last went back to ready. The idle clock for shrinking;
    # a fill-created slot that was never taken idles from `created`.
    released: str | None = None
    # The commit the slot was last parked on, by fill, refresh, or release.
    # Commits on a detached HEAD count as someone's work only past this
    # point: the parked commit itself may later be rewritten off base.
    parked: str | None = None
    # Fields this version does not know, written by a newer version or a
    # fork. Kept as read and written back unchanged, so loading never
    # fails on them and saving never drops them. This version never
    # updates them, so whoever adds a field must treat it as possibly
    # stale: an older version may have taken, released, or refreshed the
    # slot since it was written.
    extra: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def number(self) -> int:
        return int(self.name.rsplit("-", 1)[1])

    def to_dict(self) -> dict:
        data = asdict(self)
        extra = data.pop("extra")
        # Known fields come first and always win over an extra of the
        # same name.
        return {**data, **{k: v for k, v in extra.items() if k not in data}}

    def known_dict(self) -> dict:
        """Only the fields this version defines, without any extras."""
        data = asdict(self)
        del data["extra"]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Slot":
        known = {f.name for f in fields(cls)} - {"extra"}
        return cls(
            **{key: value for key, value in data.items() if key in known},
            extra={key: value for key, value in data.items() if key not in known},
        )


@dataclass
class Refreshed:
    slot: Slot
    moved: bool  # HEAD moved to a newer base commit
    rewarmed: bool  # the run commands executed again
    error: str | None = None  # why this slot failed; it is now stale


@dataclass
class Swept:
    """One sweep decision: what was looked at and what happened to it."""

    name: str  # slot name, or a worktree path
    branch: str | None
    action: str  # released | folded | removed | kept | skipped
    reason: str
    taken_as: str | None = None  # the name a renamed slot was taken under

    @property
    def held(self) -> str:
        """What the worktree holds, for printing: its branch, or detached."""
        held = self.branch if self.branch is not None else "detached"
        if self.taken_as is not None:
            held += f", taken as {self.taken_as}"
        return held

    @property
    def group(self) -> str:
        """What this decision asks of the user.

        clean: sweep does (or did) the cleanup. needs-you: sweep leaves it
        because it holds work only the user can settle. with-detached: a
        detached tree only `sweep --detached` removes. in-flight: normal
        work in progress, nothing to do.
        """
        if self.action in ("released", "folded", "removed"):
            return "clean"
        if self.action == "skipped":
            if " is held by process " in self.reason:
                return "in-flight"
            return "needs-you"
        if self.reason.startswith("nested in ") or ", but nested worktree " in (
            self.reason
        ):
            if self.reason.endswith(
                (
                    f"within the last {DETACHED_IDLE_DAYS} days",
                    FINISHED_TOO_NEW,
                    IDLE_WAIT,
                )
            ):
                return "in-flight"
            return "needs-you"
        if self.reason.startswith("PR #") and (
            ", but holds ignored files " in self.reason
            or ", but it is an adopted worktree" in self.reason
            or ", but could not be inspected: " in self.reason
            or ", but its branch changes .gitignore" in self.reason
        ):
            return "needs-you"
        if "(sweep --detached removes it)" in self.reason:
            return "with-detached"
        if self.reason.startswith("detached HEAD, merged, but "):
            if self.reason.endswith(f"within the last {DETACHED_IDLE_DAYS} days"):
                return "in-flight"
            return "needs-you"
        return "in-flight"


@dataclass
class Finding:
    """One problem `doctor` found, and what it did or suggests."""

    slot: str | None  # None for problems not tied to a state entry
    problem: str
    fixed: bool = False
    hint: str = ""


class Pool:
    def __init__(
        self,
        repo_root: Path,
        config: Config,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.dir = pool_dir(repo_root, config)
        self.state_path = self.dir / STATE_FILE
        self.log = log or (lambda message: None)
        # Hook policy follows the pool's config wherever the pool is built:
        # the CLI, warmtree size's fresh Pool, or the API directly.
        git.allow_hooks(config.git_hooks)

    def base(self) -> str:
        """Branch slots park on: configured, or detected from the repo."""
        return self.config.base or git.default_branch(self.repo_root)

    # --- state ------------------------------------------------------------

    @contextmanager
    def locked(self) -> Iterator[None]:
        with FileLock(self.dir / LOCK_FILE):
            yield

    def load_state(self) -> list[Slot]:
        if not self.state_path.exists():
            return []
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        return [Slot.from_dict(item) for item in data["slots"]]

    def save_state(self, slots: list[Slot]) -> None:
        """Write state to a temp file, then swap it into place in one step."""
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": STATE_VERSION,
            "slots": [slot.to_dict() for slot in slots],
        }
        temp_path = self.state_path.with_suffix(".json.tmp")
        temp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temp_path, self.state_path)

    def status(self) -> list[Slot]:
        """Read state under the lock.

        Writers already hold the lock. Reading under it too matters on
        Windows, where a file open for reading makes the writer's atomic
        replace fail, and a reader can catch the file mid-replace.
        """
        with self.locked():
            return self.load_state()

    def taken(self, branch: str) -> Slot:
        """The taken slot holding `branch`. Raises PoolError if none does."""
        with self.locked():
            return _find_taken(self.load_state(), branch)

    def _update_slot(self, name: str, **fields: object) -> Slot:
        """Reload state, change one slot's fields, save. Returns the slot."""
        with self.locked():
            slots = self.load_state()
            slot = _find(slots, name)
            for key, value in fields.items():
                setattr(slot, key, value)
            self.save_state(slots)
            return slot

    # --- lifecycle --------------------------------------------------------

    def fill(self) -> list[Slot]:
        """Create and warm slots until `size` are waiting. Returns the new ones.

        `size` counts slots that are ready or on their way to ready; taken
        slots do not count, which is what makes a refill after `take` work.
        """
        created: list[Slot] = []
        while True:
            with self.locked():
                slots = self.load_state()
                if _waiting(slots) >= self.config.size:
                    return created
                name = _next_name(slots)
                path = self.dir / name
                git.worktree_add_detached(self.repo_root, path, self.base())
                slot = Slot(
                    name=name,
                    path=str(path),
                    state="warming",
                    created=_now(),
                    parked=git.rev_parse(path, "HEAD"),
                )
                slots.append(slot)
                self.save_state(slots)
            # Warming can take minutes. The lock is released so take() and
            # status() keep working while it runs.
            created.append(self._warm(slot, run=True))

    def take(
        self,
        branch: str | None,
        from_ref: str | None = None,
        scratch: bool = False,
    ) -> tuple[Slot, bool]:
        """Claim a slot for `branch`. Returns the slot and whether it was cold.

        The most recently used ready slot gets `branch` checked out — hot
        allocation keeps cold surplus idle so shrinking can reclaim it. A
        new branch starts
        at `from_ref` when given, and otherwise where the slot is parked:
        refresh positioned it on the freshest known base, and re-resolving
        the local base here would drag the slot back to a stale commit. Only
        the cold path, which has no parked position, resolves base itself.
        With scratch=True the branch name is generated under the claim lock,
        so two concurrent scratch takes can never pick the same name.

        Taking a branch that is already in a taken slot returns that slot
        again instead of failing: a repeat take is usually an agent that
        lost track of its working directory re-finding the path, so the
        path is the right answer, not git's "already checked out" error.
        """
        with self.locked():
            if scratch:
                branch = _scratch_name(self.repo_root)
            if branch is None:
                raise PoolError("take needs a branch name")
            slots = self.load_state()
            for slot in slots:
                if slot.state == "taken" and slot.branch == branch:
                    cpath = Path(slot.path)
                    if not cpath.is_dir() or not git.owns_worktree(
                        self.repo_root, cpath
                    ):
                        raise PoolError(
                            f"{slot.name} is no longer a working tree of this "
                            "repository; run `warmtree doctor`"
                        )
                    self.log(f"{branch} is already taken in {slot.name}")
                    if (
                        slot.lease_pid is not None
                        and slot.lease_pid != os.getppid()
                        and _pid_alive(slot.lease_pid)
                    ):
                        self.log(
                            f"note: {slot.name} is held by process "
                            f"{slot.lease_pid} (since {slot.lease_since}); "
                            "coordinate with that session before working in it"
                        )
                    else:
                        # The recorded holder is this session, gone, or
                        # absent, so the repeat caller is the occupant now.
                        # The lease must say so, or another session would
                        # see no live holder and could release the slot
                        # out from under it.
                        slot.lease_pid = os.getppid()
                        slot.lease_since = _now()
                        self.save_state(slots)
                    return slot, False
            # Most recently used first: concentrating takes in hot slots
            # lets the surplus go genuinely idle, which is what allows
            # shrinking to reclaim it. Round-robin would reset every
            # slot's idle clock in turn and nothing would ever decay.
            ready = sorted(
                (slot for slot in slots if slot.state == "ready"),
                key=lambda slot: (
                    slot.released or slot.warmed or slot.created,
                    slot.name,
                ),
                reverse=True,
            )
            # A ready slot must be parked detached. One with a branch checked
            # out was hijacked behind warmtree's back (a manual checkout in
            # the slot); claiming it would switch branches under whoever did
            # that. Record what git says and leave it for release to sort out.
            claimed = None
            saw_hijack = False
            for candidate in ready:
                if not Path(candidate.path).is_dir():
                    self.log(
                        f"{candidate.name} folder is missing; skipped "
                        "(run warmtree doctor)"
                    )
                    continue
                if self._leave_alone(candidate):
                    # Hijacked, not ours, or holding work: never claim it.
                    # A hijack was just marked taken; save that below.
                    saw_hijack = True
                    continue
                claimed = candidate
                break
            if saw_hijack:
                # Persist the observation now: a failure in the checkout
                # below must not lose what git told us about these slots.
                self.save_state(slots)
            if claimed:
                slot = claimed
                _checkout(self.repo_root, Path(slot.path), branch, from_ref, self.log)
                cold = False
            else:
                name = _next_name(slots)
                path = self.dir / name
                if (
                    from_ref is None
                    and not git.branch_exists(self.repo_root, branch)
                    and git.ref_exists(self.repo_root, f"origin/{branch}")
                ):
                    git.worktree_add_tracking(self.repo_root, path, branch)
                    self.log(f"created {branch} from origin/{branch}")
                else:
                    start = from_ref or self.base()
                    git.worktree_add_branch(self.repo_root, path, branch, start)
                slot = Slot(name=name, path=str(path), state="taken", created=_now())
                slots.append(slot)
                cold = True
            # State changes only after git succeeded, so a failed checkout
            # leaves the slot ready for the next caller.
            slot.state = "taken"
            slot.branch = branch
            slot.lease_pid = os.getppid()
            slot.lease_since = _now()
            self.save_state(slots)
            if cold:
                self.log(f"no ready slot; created {slot.name} cold for {branch}")
            else:
                self.log(f"took {slot.name} for {branch}")
            return slot, cold

    def release(
        self, branch: str, keep_branch: bool = False, force: bool = False
    ) -> tuple[Slot, bool]:
        """Return the slot holding `branch` to the pool.

        The tree is parked back on base with a detached HEAD. Ignored files
        stay, so the slot is still warm. Returns the slot and whether the
        branch was deleted; a branch with unmerged commits is always kept.

        A slot leased to another session that is still running is refused
        without force: releasing under a live occupant would reset the tree
        out from under it. The lease is the session that took the slot, so
        releasing from that same session always passes, and a lease whose
        process is gone is stale and ignored.
        """
        with self.locked():
            slots = self.load_state()
            slot = _find_taken(slots, branch)
            path = Path(slot.path)
            refusal = self._release_refusal(slot, force)
            if refusal is not None:
                raise PoolError(refusal)
            git.reset_to_detached(path, self.base())
            slot.parked = git.rev_parse(path, "HEAD")
            branch_deleted = False
            # The base branch is never deleted, merged or not: a hand
            # checkout of base in a waiting slot is marked taken on it,
            # and releasing that must not take local base with it.
            if not keep_branch and branch != self.base():
                branch_deleted = git.branch_delete(self.repo_root, branch)
            # An adopted slot graduates into the pool directory now, not at
            # adoption: with the branch done, the tree reset, and the lease
            # surrendered, nothing legitimate is watching the old path.
            home = self.dir / slot.name
            if path.resolve() != home.resolve():
                try:
                    # git worktree move into an existing directory NESTS the
                    # tree inside it and still exits zero; guard explicitly.
                    if home.exists():
                        raise git.GitError(f"{home} already exists")
                    self.dir.mkdir(parents=True, exist_ok=True)
                    git.worktree_move(self.repo_root, path, home)
                    slot.path = str(home)
                    self.log(f"{slot.name} moved into the pool at {home}")
                except git.GitError as exc:
                    # Still a working slot at its old address; doctor and
                    # status show where it lives.
                    self.log(f"{slot.name} stays at {path}: the move failed ({exc})")
            slot.state = "ready"
            slot.branch = None
            slot.lease_pid = None
            slot.lease_since = None
            slot.released = _now()
            self.save_state(slots)
            return slot, branch_deleted

    def _release_refusal(self, slot: Slot, force: bool = False) -> str | None:
        """Why release would refuse this taken slot, or None.

        Shared by release and sweep's dry run, so a dry run predicts exactly
        the refusals a real release raises.
        """
        path = Path(slot.path)
        if not path.is_dir() or not git.owns_worktree(self.repo_root, path):
            return (
                f"{slot.name} is no longer a working tree of this "
                "repository; run `warmtree doctor`"
            )
        if (
            not force
            and slot.lease_pid is not None
            and slot.lease_pid != os.getppid()
            and _pid_alive(slot.lease_pid)
        ):
            return (
                f"{slot.name} is held by process {slot.lease_pid} "
                f"(since {slot.lease_since}); release from that session, "
                "wait for it to exit, or use --force"
            )
        if not force and slot.branch is not None:
            # Parking forces a checkout over whatever HEAD holds now. Another
            # branch means someone moved on to new work in the slot; a
            # detached HEAD matters only when it holds commits no branch,
            # tag, or remote does, which would lose their last ref.
            head = git.head_branch(path)
            if head is not None and head != slot.branch:
                return (
                    f"{slot.name} has {head} checked out, not {slot.branch}; "
                    f"check out {slot.branch} again, or use --force"
                )
            if head is None and git.head_has_unsaved_commits(path, None):
                return (
                    f"{slot.name} has commits on a detached HEAD that no branch "
                    f"holds, not {slot.branch}; put them on a branch, or use "
                    "--force"
                )
        operation = git.operation_in_progress(path)
        if not force and operation is not None:
            return (
                f"{slot.name} has a {operation} in progress; finish or abort "
                "it, or use --force"
            )
        if not force and git.is_dirty(path):
            return (
                f"{slot.name} has uncommitted changes; commit or stash them, "
                "or use --force to discard them"
            )
        return None

    def adopt(self, path: Path) -> Slot:
        """Register an existing worktree as a taken slot, in place.

        Nothing on disk changes: the folder keeps its path and name, so
        editors, shells, and running processes pointed at it keep working.
        The pool collects the folder later, at release, when the branch is
        done and nothing legitimate is still inside. The tree may be dirty;
        adoption records it, nothing more. Adoption assumes the tree is
        warm: its lockfile hashes are recorded as the warm state.
        """
        with self.locked():
            slots = self.load_state()
            source = path.resolve()
            if source == self.repo_root.resolve():
                raise PoolError("cannot adopt the main worktree")
            for slot in slots:
                if Path(slot.path).resolve() == source:
                    raise PoolError(f"{source} is already {slot.name}")
            if not git.owns_worktree(self.repo_root, source):
                raise PoolError(f"{source} is not a worktree of this repository")
            branch = git.head_branch(source)
            if branch is None:
                raise PoolError(
                    f"{source} has a detached HEAD; check out a branch first"
                )
            name = _next_name(slots)
            slot = Slot(
                name=name,
                path=str(source),
                state="taken",
                branch=branch,
                created=_now(),
                warmed=_now(),
                lockfiles=warm.hash_lockfiles(source, self.config.lockfiles),
                lease_pid=os.getppid(),
                lease_since=_now(),
            )
            slots.append(slot)
            self.save_state(slots)
            return slot

    def sweep(
        self,
        fetch: bool = False,
        detached: bool = False,
        dry_run: bool = False,
        github: GitHub | None = None,
    ) -> list["Swept"]:
        """Fold finished work back into the pool.

        Two passes with one test: a branch git certifies as merged into
        base. Taken slots on merged branches are released; hand-made
        worktrees on merged branches are adopted and released in one
        motion, so their folders and dependencies join the pool. Dirty
        trees, unmerged branches, slots other live sessions hold, and
        anything that is not ours are skipped with a reason. A taken slot
        whose branch landed through a squash merge (its whole change is one
        commit on base) is released too, and its branch kept; hand-made
        worktrees still need git's merged certificate. A hand-made worktree
        parked on a detached HEAD that is an ancestor of base is reported
        with a hint; with detached=True the clean ones are removed
        outright — there is no branch to lose.

        With dry_run=True nothing in the pool or any worktree changes (fetch
        still updates origin's refs); the results say what a real sweep
        would do, from the same checks.

        With a GitHub client, a taken slot git cannot judge is also freed
        when its branch's newest PR was closed or merged on GitHub and the
        branch holds nothing that PR did not. The branch is always kept.
        GitHub's answer may also remove an untouched review tree whose commit
        sits in a finished PR; it never decides that a branch, or a commit
        only this clone has, is deleted.
        """
        if fetch:
            git.fetch(self.repo_root)
        base_ref = self.base()
        remote_ref = f"origin/{base_ref}"
        if git.ref_exists(self.repo_root, remote_ref):
            base_ref = remote_ref
        results: list[Swept] = []
        base_branch = self.base()

        def merged(branch: str) -> bool:
            return git.is_ancestor(self.repo_root, branch, base_ref)

        def landed(branch: str) -> str | None:
            """Why a slot's branch is done, or None. Squash-landed branches
            are kept: their own commits are not on base."""
            if merged(branch):
                return "merged"
            try:
                sha = git.squash_landed(self.repo_root, branch, base_ref)
            except (git.GitError, OSError):
                # A deleted branch, or a check the system cannot run:
                # not proven landed, and the other slots still get swept.
                return None
            if sha is not None:
                return f"squash-merged as {sha}; branch kept"
            return None

        def slots() -> list[Slot]:
            # status() takes the pool lock, which creates the pool directory;
            # with no state file there are no slots, and a dry run must not
            # leave a directory behind.
            return self.status() if self.state_path.exists() else []

        worktrees = git.worktree_list(self.repo_root)
        claimed: set[Path] = set()  # nested trees, kept out of the hand-made pass
        homes = {Path(s.path).resolve(): s.name for s in slots()}
        for slot in slots():
            home = Path(slot.path).resolve()
            # A tree that is itself a slot is that slot's business, but it
            # still keeps this slot: releasing would reset or move it.
            trees = [p for p in worktrees if p not in homes and p.is_relative_to(home)]
            inner = [
                name
                for path, name in homes.items()
                if path != home and path.is_relative_to(home)
            ]
            claimed.update(trees)
            # Agents often take a slot under a placeholder and start the real
            # branch once they know what the work is. The recorded name then
            # never merges, so judge the branch the slot has checked out --
            # but only once the recorded branch is gone, and only if work
            # was committed on the new one. Otherwise a different checkout
            # means someone moved on to new work here.
            branch: str | None = None
            taken_as = None
            if slot.state == "taken" and slot.branch is not None:
                branch = slot.branch
                head = self._renamed_to(slot)
                if head is not None:
                    branch, taken_as = head, slot.branch
            verdicts = _SlotVerdicts(
                self,
                slot,
                branch if branch != base_branch else None,
                base_ref,
                landed,
                github,
                fetch,
            )
            found, stays = self._sweep_nested(
                slot, trees, dry_run, base_ref, verdicts, github
            )
            results.extend(found)
            if inner:
                stays = f"holds {', '.join(inner)}"
            if branch is None:
                continue
            if branch == base_branch:
                results.append(Swept(slot.name, branch, "kept", BASE_REASON, taken_as))
                continue
            why = verdicts.landed()
            if why is None and github is not None:
                done = verdicts.on_github()
                if done is not None:
                    why, closed_at = done[0], done[1].closed_at
                    try:
                        blocker = self._github_blocker(
                            slot, branch, base_ref, closed_at
                        )
                    except (git.GitError, OSError) as exc:
                        blocker = f"could not be inspected: {exc}"
                    if blocker is not None:
                        reason = f"{why}, but {blocker}"
                        results.append(
                            Swept(slot.name, branch, "kept", reason, taken_as)
                        )
                        continue
            if why is None:
                results.append(Swept(slot.name, branch, "kept", "not merged", taken_as))
                continue
            if stays is not None:
                # Releasing would hand the slot to new work with a tree
                # still inside it; an adopted slot would even move it.
                results.append(
                    Swept(slot.name, branch, "kept", f"{why}, but {stays}", taken_as)
                )
                continue
            if taken_as is not None:
                twin = _recorded_elsewhere(slots(), slot.name, branch)
                if twin is not None:
                    # Two slots recorded under one branch would make release
                    # pick whichever comes first, perhaps the wrong one.
                    results.append(
                        Swept(
                            slot.name,
                            branch,
                            "skipped",
                            f"{why}, but {twin} is also taken for {branch}",
                            taken_as,
                        )
                    )
                    continue
            if dry_run:
                refusal = self._release_refusal(replace(slot, branch=branch))
                if refusal is None:
                    results.append(Swept(slot.name, branch, "released", why, taken_as))
                else:
                    results.append(
                        Swept(slot.name, branch, "skipped", refusal, taken_as)
                    )
                continue
            try:
                if taken_as is not None:
                    self._follow_rename(slot.name, taken_as, branch)
                if why == "merged":
                    self.release(branch)
                    self._certified_delete(branch)
                else:
                    self.release(branch, keep_branch=True)
                results.append(Swept(slot.name, branch, "released", why, taken_as))
            except (PoolError, git.GitError) as exc:
                results.append(Swept(slot.name, branch, "skipped", str(exc), taken_as))

        known = {Path(s.path).resolve() for s in slots()}
        known.add(self.repo_root.resolve())
        pool_root = self.dir.resolve()
        for path in worktrees:
            if path in known or path in claimed:
                continue
            if path == pool_root or path.is_relative_to(pool_root):
                # A slot state.json forgot is still a slot, not a hand-made
                # worktree; doctor owns that drift, sweep must not delete it.
                continue
            label = str(path)
            if not path.is_dir():
                continue  # registration outlived the directory
            if not git.owns_worktree(self.repo_root, path):
                continue  # not ours to reason about
            branch = git.head_branch(path)
            if branch is None:
                head = git.rev_parse(path, "HEAD")
                if not git.is_ancestor(self.repo_root, head, base_ref):
                    results.append(Swept(label, None, "kept", "detached HEAD"))
                    continue
                try:
                    blocker = _detached_blocker(self.repo_root, path)
                except git.GitError as exc:
                    blocker = f"could not be inspected: {exc}"
                if blocker is not None:
                    reason = f"detached HEAD, merged, but {blocker}"
                    results.append(Swept(label, None, "kept", reason))
                elif not detached:
                    results.append(
                        Swept(
                            label,
                            None,
                            "kept",
                            "detached HEAD, merged into base "
                            "(sweep --detached removes it)",
                        )
                    )
                elif dry_run:
                    results.append(Swept(label, None, "removed", "detached, merged"))
                else:
                    try:
                        git.worktree_remove(self.repo_root, path)
                        results.append(
                            Swept(label, None, "removed", "detached, merged")
                        )
                    except git.GitError as exc:
                        results.append(Swept(label, None, "skipped", str(exc)))
                continue
            if branch == base_branch:
                results.append(Swept(label, branch, "kept", BASE_REASON))
                continue
            if not merged(branch):
                results.append(Swept(label, branch, "kept", "not merged"))
                continue
            if git.is_dirty(path):
                results.append(Swept(label, branch, "skipped", "uncommitted changes"))
                continue
            if dry_run:
                results.append(Swept(label, branch, "folded", "merged"))
                continue
            try:
                self.adopt(path)
                self.release(branch)
                self._certified_delete(branch)
                results.append(Swept(label, branch, "folded", "merged"))
            except (PoolError, git.GitError) as exc:
                results.append(Swept(label, branch, "skipped", str(exc)))
        return results

    def _sweep_nested(
        self,
        slot: Slot,
        trees: list[Path],
        dry_run: bool,
        base_ref: str,
        verdicts: "_SlotVerdicts",
        github: GitHub | None,
    ) -> tuple[list["Swept"], str | None]:
        """Remove the worktrees nested in a slot that nothing happened in.

        Returns the decisions and, when any tree stays, why the slot must
        stay with it. A tree that is gone or not ours is left to doctor.
        """

        # Where new work starts is not finished work: the newest base, here
        # or upstream, and the commit the slot was parked on.
        starts = {git.rev_parse(self.repo_root, base_ref), slot.parked}
        if git.ref_exists(self.repo_root, self.base()):
            starts.add(git.rev_parse(self.repo_root, self.base()))

        def finished_here(commit: str) -> str | None:
            if commit in starts or not verdicts.settled():
                return None
            if git.is_ancestor(self.repo_root, commit, base_ref):
                return "its commit is on base"
            branch = verdicts.branch
            if branch is None or not git.is_ancestor(self.repo_root, commit, branch):
                return None
            why = verdicts.landed()
            if why == "merged":
                return f"its commit is on {branch}, which is merged"
            if why is not None:
                return f"its commit is on {branch}, which is squash-merged"
            return None

        def finished_on_github(commit: str) -> str | None:
            if github is None or commit in starts or not verdicts.settled():
                return None
            prs = github.pull_requests_with_commit(commit)
            if not prs or any(pr.state == "OPEN" for pr in prs):
                return None
            newest = max(prs, key=lambda pr: pr.number)
            return (
                f"its commit is in PR #{newest.number}, "
                f"{_closed_as(newest.state)} on GitHub"
            )

        results: list[Swept] = []
        stays: str | None = None
        for path in trees:
            if not path.is_dir() or not git.owns_worktree(self.repo_root, path):
                continue
            label = str(path)
            branch = git.head_branch(path)
            finished = None
            try:
                blocker, finished = _nested_verdict(
                    self.repo_root, path, finished_here, finished_on_github
                )
            except git.GitError as exc:
                blocker = f"could not be inspected: {exc}"
            if blocker is not None:
                reason = f"nested in {slot.name}, but {blocker}"
                if (
                    blocker == RECENTLY_USED
                    and branch is None
                    and not verdicts.settled()
                ):
                    # Not its age: the slot is still taken.
                    reason = f"nested in {slot.name}, which stays taken; {IDLE_WAIT}"
                results.append(Swept(label, branch, "kept", reason))
                stays = stays or f"nested worktree {path} {blocker}"
                continue
            if not dry_run:
                try:
                    git.worktree_remove(self.repo_root, path)
                except git.GitError as exc:
                    results.append(Swept(label, branch, "skipped", str(exc)))
                    stays = stays or f"nested worktree {path} could not be removed"
                    continue
            reason = f"nested in {slot.name}, untouched since created"
            if finished is not None:
                reason += f"; {finished}"
            results.append(Swept(label, branch, "removed", reason))
        return results, stays

    def _done_on_github(
        self, github: GitHub, branch: str, fetch: bool = False
    ) -> tuple[str, PullRequest] | None:
        """Why GitHub says `branch` is done, and the PR that says so; or None.

        Done means the newest PR for the branch from this repository (not a
        fork that happens to use the same name) is closed or merged, no PR
        for it is open, and the local branch holds no commit that PR head
        lacks: whatever was here is on GitHub under the PR. With fetch, a
        PR head this clone never received is fetched first, so that last
        check can be made at all.
        """
        prs = github.pull_requests(branch)
        if not prs:
            return None
        ours = [pr for pr in prs if not pr.from_fork]
        if not ours or any(pr.state == "OPEN" for pr in ours):
            return None
        newest = max(ours, key=lambda pr: pr.number)
        if fetch and not git.has_commit(self.repo_root, newest.head):
            try:
                git.fetch_pull_head(self.repo_root, newest.number)
            except git.GitError:
                return None  # not proven: the slot stays, sweep goes on
        if not git.is_ancestor(self.repo_root, branch, newest.head):
            return None  # commits made here after the PR, or a head we lack
        if newest.state == "MERGED":
            why = f"PR #{newest.number} merged on GitHub; branch kept"
        elif newest.state == "CLOSED":
            why = f"PR #{newest.number} closed without merging; branch kept"
        else:
            return None
        return why, newest

    def _github_blocker(
        self, slot: Slot, branch: str, base_ref: str, closed_at: str | None
    ) -> str | None:
        """Why a slot GitHub calls done must stay taken anyway, or None.

        Git never proved this branch landed, so the slot may still be
        someone's workspace: one taken again to redo the work, a folder the
        user chose, or files only the slot has. Releasing keeps the branch
        but not those, and refresh overwrites copied files.
        """
        path = Path(slot.path)
        if not path.is_dir() or not git.owns_worktree(self.repo_root, path):
            return None  # release's own refusal names this, and sweep goes on
        if path.resolve() != (self.dir / slot.name).resolve():
            return "it is an adopted worktree; release it yourself if it is done"
        used = self._used_after_close(slot, closed_at)
        if used is not None:
            return used
        # Release checks out base and cleans untracked files. Base already
        # carries a landed branch's ignore rules; a closed one's it may not,
        # so a folder only the branch ignores would be deleted.
        changed = git.changed_since_fork(self.repo_root, base_ref, branch)
        if any(PurePosixPath(name).name == ".gitignore" for name in changed):
            return (
                "its branch changes .gitignore, so release could delete files "
                "only the branch ignores"
            )
        as_warmed = {
            PurePosixPath(name).as_posix()
            for name in self.config.copy
            if warm.copied_as_warmed(
                self.repo_root, path, name, slot.number, self.config.env
            )
        }
        precious = [
            p
            for p in git.ignored_paths(path)
            if not _rebuildable(p) and p not in as_warmed
        ]
        if precious:
            named = ", ".join(precious[:3])
            if len(precious) > 3:
                named += f" and {len(precious) - 3} more"
            return f"holds ignored files sweep cannot rebuild: {named}"
        return None

    def _used_after_close(self, slot: Slot, closed_at: str | None) -> str | None:
        """Why a slot looks in use since its PR closed, or None."""
        closed = _parse_time(closed_at)
        if closed is None:
            return "GitHub did not say when the PR closed"
        taken = _parse_time(slot.lease_since)
        moved = git.head_moved_at(Path(slot.path))
        if moved > closed or (taken is not None and taken > closed):
            return "the slot was taken or used after the PR closed"
        return None

    def _renamed_to(self, slot: Slot) -> str | None:
        """The branch a taken slot now holds, if its recorded branch is gone.

        None when the recorded branch still exists, HEAD is detached, or the
        slot is no longer a working tree of this repository (release's own
        refusal explains that one).
        """
        path = Path(slot.path)
        if slot.branch is None or git.branch_exists(self.repo_root, slot.branch):
            return None
        if not path.is_dir() or not git.owns_worktree(self.repo_root, path):
            return None
        head = git.head_branch(path)
        if head is None or head == slot.branch:
            return None
        return head if git.committed_on(self.repo_root, head) else None

    def _follow_rename(self, name: str, old: str, new: str) -> None:
        """Record that slot `name`, taken as `old`, now holds branch `new`.

        Sweep calls this just before releasing a slot whose branch was
        renamed, so release finds the slot under the branch it really has.
        Everything sweep checked is checked again under the lock, in case the
        slot changed since.
        """
        with self.locked():
            slots = self.load_state()
            slot = _find_taken(slots, old)
            if slot.name != name:
                raise PoolError(f"{name} is no longer taken as {old}")
            twin = _recorded_elsewhere(slots, name, new)
            if twin is not None:
                raise PoolError(f"{twin} is also taken for {new}")
            if self._renamed_to(slot) != new:
                raise PoolError(f"{name} no longer has {new} checked out")
            # Re-key only a slot release will take: a refused release must
            # leave the name its session addresses it by.
            refusal = self._release_refusal(replace(slot, branch=new))
            if refusal is not None:
                raise PoolError(refusal)
            slot.branch = new
            self.save_state(slots)
            self.log(f"{name} was taken as {old}; recorded as {new}")

    def _certified_delete(self, branch: str) -> None:
        """Remove a branch sweep has already certified as merged.

        release's own deletion validates against the LOCAL base, so with a
        stale local base a branch merged only upstream survives it — and
        sweep would report a fold that was not. The is-ancestor check
        against sweep's base ref is the stronger certificate, so the
        deletion is finished under it.
        """
        if git.branch_exists(self.repo_root, branch):
            git.branch_delete(self.repo_root, branch, force=True)

    def refresh(self, fetch: bool = False) -> list[Refreshed]:
        """Bring every waiting slot up to date, one at a time.

        Each slot is moved to the current base commit and its copied files
        are refreshed. The run commands only execute again when a lockfile
        hash changed or the slot's last warm failed.

        A slot that fails to reset or warm is marked stale, its error is
        recorded on its result, and the rest of the pool is still refreshed.

        With fetch=True the remote is fetched first and slots park on
        `origin/<base>` where it exists, so they track the remote even when
        the local base branch is behind. The local branch itself is never
        moved; the main worktree stays exactly as the user left it.
        """
        base_ref = self.base()
        if fetch:
            git.fetch(self.repo_root)
            remote_ref = f"origin/{base_ref}"
            if git.ref_exists(self.repo_root, remote_ref):
                base_ref = remote_ref
        # Checked before any slot is marked warming: a slot left warming by
        # a failed lookup would never be finished, and every slot would fail
        # the same way.
        if not git.ref_exists(self.repo_root, base_ref):
            raise PoolError(
                f"base branch {base_ref!r} not found; set [pool] base in "
                ".warmtree.toml to the branch slots should park on"
            )

        # Shrink first: a surplus slot due for trimming must not have its
        # lockfiles re-warmed moments before deletion, and a warm failure
        # below must not cancel reclamation. Slots recovered from stale in
        # this pass get their shrink consideration on the next one.
        self._shrink()
        with self.locked():
            candidates = [s.name for s in self.load_state() if s.state in REFRESHABLE]

        results = []
        for name in candidates:
            with self.locked():
                slots = self.load_state()
                slot = _find(slots, name)
                if slot.state not in REFRESHABLE:
                    continue  # taken since we looked
                if not Path(slot.path).is_dir():
                    self.log(
                        f"{slot.name} folder is missing; skipped (run warmtree doctor)"
                    )
                    continue
                if self._leave_alone(slot):
                    self.save_state(slots)
                    continue
                base_commit = git.rev_parse(self.repo_root, base_ref)
                was_stale = slot.state == "stale"
                slot.state = "warming"
                self.save_state(slots)

            path = Path(slot.path)
            try:
                moved = git.rev_parse(path, "HEAD") != base_commit
                git.reset_to_detached(path, base_commit)
            except git.GitError as error:
                # Left warming, nothing would ever finish the slot. Stale is
                # the state the next refresh knows how to recover.
                slot = self._update_slot(slot.name, state="stale")
                results.append(Refreshed(slot, False, False, error=str(error)))
                continue
            slot = self._update_slot(slot.name, parked=base_commit)
            lockfiles_changed = (
                warm.hash_lockfiles(path, self.config.lockfiles) != slot.lockfiles
            )
            rewarm = was_stale or lockfiles_changed
            try:
                slot = self._warm(slot, run=rewarm)
            except warm.WarmError as error:
                # _warm has marked it stale. One slot's broken warm must not
                # keep the rest of the pool from moving to base.
                slot = self._update_slot(slot.name)
                results.append(Refreshed(slot, moved, rewarm, error=str(error)))
                continue
            results.append(Refreshed(slot, moved, rewarm))
        if fetch or results:
            # A no-op pass over an empty pool must not mark it fresh, or
            # slots created just after would sit stale for a full interval.
            # A fetch counts even with nothing to move: currency changed.
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / REFRESH_STAMP).touch()
        return results

    def _shrink(self) -> None:
        """Trim surplus ready slots that idled past `shrink_after`.

        A burst grows the pool; this is how it comes back down. `size` is
        the floor — the pool never trims below its configured ready count —
        and the clock is per slot: released (or created, for a slot never
        taken) older than the window. Oldest idle goes first. Slots living
        outside the pool directory are the user's folders and are left
        alone, as everywhere else.
        """
        window = config_interval(self.config.shrink_after, "shrink_after")
        if window == 0:
            return
        cutoff = datetime.now(UTC).timestamp() - window
        with self.locked():
            slots = self.load_state()
            if sum(slot.state == "ready" for slot in slots) <= self.config.size:
                return
            kept = self._leave_alone_all(slots)
            # The floor guards READY slots specifically: warming and stale
            # slots may never make it back, so they earn no credit toward
            # size, or trimming could leave fewer ready than configured.
            all_ready = [
                slot
                for slot in slots
                if slot.state == "ready" and slot.name not in kept
            ]
            removable = [slot for slot in all_ready if self._at_home(slot)]
            surplus = len(all_ready) - self.config.size
            if surplus <= 0:
                return
            # The idle clock is released, or created for a slot never
            # taken. warmed is deliberately not consulted: a rewarm after
            # a lockfile change would reset the clock of an unused slot.
            idle_first = sorted(removable, key=lambda s: s.released or s.created)
            trimmed = 0
            for slot in idle_first:
                if trimmed >= surplus:
                    break
                stamp = slot.released or slot.created
                if datetime.fromisoformat(stamp).timestamp() > cutoff:
                    break  # everything after this is younger still
                git.worktree_remove(self.repo_root, Path(slot.path))
                slots.remove(slot)
                # Persist immediately: a failure removing the next slot
                # must not leave state listing this already-deleted one.
                self.save_state(slots)
                trimmed += 1
                self.log(
                    f"trimmed {slot.name}: unused since {stamp}, "
                    f"pool heading back to {self.config.size} ready"
                )

    def _leave_alone(self, slot: Slot) -> bool:
        """Whether a waiting slot holds something a reset or delete would lose.

        A branch checked out by hand in a parked slot means someone is
        working there: the slot is marked taken on that branch, as `take`
        does, so release can recycle it later. A paused rebase or bisect,
        or commits on the detached HEAD, keep the slot as it is. A folder
        that is no longer our worktree belongs to someone else, and git run
        inside it can act on whatever repository contains it: it is left
        for doctor to report. A missing folder has nothing to lose. The
        caller holds the lock and saves state.
        """
        path = Path(slot.path)
        if not path.is_dir():
            return False
        if not git.owns_worktree(self.repo_root, path):
            self.log(
                f"{slot.name} is not a working tree of this repository; "
                "left alone (see warmtree doctor)"
            )
            return True
        head = git.head_branch(path)
        if head is not None:
            self.log(
                f"{slot.name} was marked {slot.state} but has {head} checked "
                "out; marked taken instead"
            )
            slot.state = "taken"
            slot.branch = head
            return True
        # A detached HEAD is the parked state, but two things on one are
        # certainly someone's work: a paused operation (a rebase or bisect
        # detaches HEAD) and commits made there that no branch holds.
        operation = git.operation_in_progress(path)
        if operation is not None:
            self.log(f"{slot.name} has a {operation} in progress; left alone")
            return True
        if git.head_has_unsaved_commits(path, slot.parked):
            self.log(
                f"{slot.name} has commits on its detached HEAD that no branch "
                "holds; left alone"
            )
            return True
        return False

    def _leave_alone_all(self, slots: list[Slot]) -> set[str]:
        """Check every waiting slot, save what changed, name the ones kept.

        A slot just marked taken is no longer waiting, so it is not named.
        """
        kept = set()
        changed = False
        for slot in slots:
            if slot.state in REFRESHABLE and self._leave_alone(slot):
                if slot.state == "taken":
                    changed = True
                else:
                    kept.add(slot.name)
        if changed:
            self.save_state(slots)
        return kept

    def _at_home(self, slot: Slot) -> bool:
        """Whether the slot's folder lives in the pool directory."""
        return Path(slot.path).resolve() == (self.dir / slot.name).resolve()

    def trim(self) -> list[Slot]:
        """Remove waiting slots beyond `size`, highest number first.

        Taken slots are never touched, slots another process is warming are
        left alone, and a slot still living outside the pool directory (an
        adoption whose graduation failed) is never auto-deleted: its folder
        is in the user's own space. Returns the slots removed.
        """
        with self.locked():
            slots = self.load_state()
            kept = self._leave_alone_all(slots)
            surplus = _waiting(slots) - len(kept) - self.config.size
            candidates = sorted(
                (
                    slot
                    for slot in slots
                    if slot.state in REFRESHABLE
                    and slot.name not in kept
                    and self._at_home(slot)
                ),
                key=lambda slot: slot.number,
                reverse=True,
            )
            removed = candidates[: max(surplus, 0)]
            for slot in removed:
                git.worktree_remove(self.repo_root, Path(slot.path))
                slots.remove(slot)
            self.save_state(slots)
            return removed

    def remove(
        self,
        names: list[str] | None = None,
        all_slots: bool = False,
        force: bool = False,
    ) -> list[Slot]:
        """Delete slots and their worktree registrations. Returns what went."""
        with self.locked():
            slots = self.load_state()
            if all_slots:
                targets = list(slots)
            else:
                wanted = set(names or [])
                targets = [slot for slot in slots if slot.name in wanted]
                missing = wanted - {slot.name for slot in targets}
                if missing:
                    raise PoolError(f"no such slot: {', '.join(sorted(missing))}")
            held = [
                slot
                for slot in targets
                if slot.state in REFRESHABLE
                and Path(slot.path).is_dir()
                and self._leave_alone(slot)
            ]
            if held:
                self.save_state(slots)  # keep what was learned, even on refusal
            kept = [slot.name for slot in held if slot.state != "taken"]
            if kept and not force:
                raise PoolError(
                    f"{', '.join(kept)} holds work that removing would "
                    "delete; use --force"
                )
            taken = [slot.name for slot in targets if slot.state == "taken"]
            if taken and not force:
                raise PoolError(
                    f"{', '.join(taken)} taken; release first or use --force"
                )
            # A state written by a newer version or a fork may mean the slot
            # holds work; this version cannot tell, so it keeps the slot.
            unknown = [slot for slot in targets if slot.state not in STATES]
            if unknown and not force:
                described = ", ".join(
                    f"{slot.name} is in state {slot.state!r}" for slot in unknown
                )
                raise PoolError(
                    f"{described}, which this version of warmtree does not "
                    "know; use the version that wrote it, or use --force"
                )
            away = [slot.name for slot in targets if not self._at_home(slot)]
            if away and not force:
                raise PoolError(
                    f"{', '.join(away)} lives outside the pool directory; "
                    "deleting it would remove your own folder, use --force"
                )
            for slot in targets:
                git.worktree_remove(self.repo_root, Path(slot.path))
            self.save_state([slot for slot in slots if slot not in targets])
            return targets

    def doctor(self, fix: bool = False) -> list[Finding]:
        """Compare state.json against git and the filesystem, report drift.

        With fix=True the two safe repairs are applied: a state entry whose
        directory is gone is removed from git's registration and, once git
        confirms it is unregistered, dropped from state; and a registered
        ready slot with a branch checked out is marked taken on that branch,
        which preserves whatever work is sitting there. Everything else is
        reported with a hint and left alone: a warming slot may belong to a
        live fill or refresh in another process, so repairing it here could
        start a second warm in the same directory.
        """
        findings: list[Finding] = []
        with self.locked():
            slots = self.load_state()
            registered = set(git.worktree_list(self.repo_root))
            kept: list[Slot] = []
            changed = False
            for slot in slots:
                path = Path(slot.path)
                if not path.is_dir():
                    # A warming slot belongs to a live fill or refresh in
                    # another process; dropping its entry here would make
                    # that worker fail when it writes its result.
                    if slot.state == "warming":
                        kept.append(slot)
                        findings.append(
                            Finding(
                                slot.name,
                                "directory is gone while marked warming",
                                hint="wait for the fill or refresh to fail, "
                                "then run doctor again",
                            )
                        )
                        continue
                    fixed = False
                    if fix:
                        git.worktree_remove(self.repo_root, path)
                        fixed = path.resolve() not in git.worktree_list(self.repo_root)
                    if fixed:
                        changed = True
                    else:
                        kept.append(slot)
                    findings.append(
                        Finding(
                            slot.name,
                            "directory is gone but the slot is still in state",
                            fixed=fixed,
                            hint=""
                            if fixed
                            else "--fix removes the registration and drops the slot",
                        )
                    )
                    continue
                kept.append(slot)
                is_registered = path.resolve() in registered
                if not is_registered:
                    findings.append(
                        Finding(
                            slot.name,
                            "directory exists but git does not list it as a worktree",
                            hint="`git worktree repair` in the main "
                            "worktree may recover it",
                        )
                    )
                if slot.state == "warming":
                    findings.append(
                        Finding(
                            slot.name,
                            "marked warming; fine if a fill or refresh is "
                            "running, stuck if that process died",
                            hint="wait for it to finish; if it is dead, "
                            f"`warmtree remove {slot.name} --force` "
                            "and `warmtree fill`",
                        )
                    )
                # Only for directories that really are our worktrees: a
                # replaced directory might be an unrelated repository, and
                # recording its branch would let release reset it later.
                # Registration is not enough — git keeps listing a replaced
                # path — so ownership is checked through the shared git dir.
                if slot.state in REFRESHABLE and not git.owns_worktree(
                    self.repo_root, path
                ):
                    findings.append(
                        Finding(
                            slot.name,
                            "directory is no longer a working tree of this repository",
                            hint="something replaced it; "
                            f"`warmtree remove {slot.name} --force` "
                            "and `warmtree fill`",
                        )
                    )
                elif slot.state in REFRESHABLE:
                    head = git.head_branch(path)
                    was = slot.state
                    if head is not None:
                        # Someone checked a branch out in a parked slot
                        # behind warmtree's back. Marking it taken keeps
                        # their work; re-detaching would destroy it.
                        if fix:
                            slot.state = "taken"
                            slot.branch = head
                            changed = True
                        findings.append(
                            Finding(
                                slot.name,
                                f"marked {was} but has {head} checked out",
                                fixed=fix,
                                hint=""
                                if fix
                                else "--fix marks it taken so release can recycle it",
                            )
                        )
            known = {Path(slot.path).resolve() for slot in kept}
            if self.dir.is_dir():
                for child in sorted(self.dir.iterdir()):
                    if child.is_dir() and child.resolve() not in known:
                        findings.append(
                            Finding(
                                None,
                                f"{child.name} is in the pool directory but "
                                "not in state",
                                hint="delete it, or adopt it if it is a "
                                "worktree you want",
                            )
                        )
            if changed:
                self.save_state(kept)
        return findings

    # --- warming ----------------------------------------------------------

    def _warm(self, slot: Slot, run: bool) -> Slot:
        """Copy files, optionally run the commands, record hashes, mark ready.

        Called with the lock released. On failure the slot is marked stale
        and the error propagates so the caller can report it.
        """
        path = Path(slot.path)
        try:
            copied = warm.copy_files(
                self.repo_root, path, self.config.copy, slot.number, self.config.env
            )
            for name in copied:
                self.log(f"{slot.name}: copied {name}")
            if run:
                warm.run_commands(
                    path,
                    self.config.run,
                    slot.number,
                    log=lambda message: self.log(f"{slot.name}: {message}"),
                )
        except warm.WarmError:
            self._update_slot(slot.name, state="stale")
            raise
        hashes = warm.hash_lockfiles(path, self.config.lockfiles)
        warmed = _now() if run else slot.warmed
        return self._update_slot(
            slot.name, state="ready", warmed=warmed, lockfiles=hashes
        )


def _checkout(
    repo_root: Path,
    path: Path,
    branch: str,
    from_ref: str | None,
    log: Callable[[str], None],
) -> None:
    """Put `branch` on the slot the way `git checkout` would.

    A branch that exists only on origin is created from origin and tracks
    it — handing back a fresh branch wearing a remote branch's name invites
    a force-push over someone's open pull request. When both exist and
    disagree, say so: the next command should be an informed one.
    """
    remote = f"origin/{branch}"
    if git.branch_exists(repo_root, branch):
        git.checkout_branch(path, branch)
        if git.ref_exists(repo_root, remote):
            local_tip = git.rev_parse(repo_root, branch)
            remote_tip = git.rev_parse(repo_root, remote)
            if local_tip != remote_tip:
                log(
                    f"note: {branch} ({local_tip[:7]}) and {remote} "
                    f"({remote_tip[:7]}) differ; reconcile before pushing"
                )
    elif from_ref is None and git.ref_exists(repo_root, remote):
        git.checkout_tracking_branch(path, branch)
        log(f"created {branch} from {remote}")
    else:
        git.checkout_new_branch(path, branch, from_ref or "HEAD")


def _find(slots: list[Slot], name: str) -> Slot:
    for slot in slots:
        if slot.name == name:
            return slot
    raise PoolError(f"{name} is no longer in the pool")


def _recorded_elsewhere(slots: list[Slot], name: str, branch: str) -> str | None:
    """Another taken slot recorded under `branch`, by name, or None."""
    for slot in slots:
        if slot.name != name and slot.state == "taken" and slot.branch == branch:
            return slot.name
    return None


def _find_taken(slots: list[Slot], branch: str) -> Slot:
    for slot in slots:
        if slot.state == "taken" and slot.branch == branch:
            return slot
    raise PoolError(f"no taken slot has branch {branch!r}")


def _waiting(slots: list[Slot]) -> int:
    """Slots that are, or will be, available to take."""
    return sum(1 for slot in slots if slot.state != "taken")


def _next_name(slots: list[Slot]) -> str:
    """Lowest slot number not in use, so names stay short and stable."""
    used = {slot.name for slot in slots}
    number = 1
    while f"slot-{number}" in used:
        number += 1
    return f"slot-{number}"


def _pid_alive(pid: int) -> bool:
    """Whether a process with this id is running. Says alive when unsure.

    Windows has no signal 0 (os.kill there terminates), so it asks the
    kernel for a query-only process handle instead.
    """
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _scratch_name(repo_root: Path) -> str:
    """A scratch/<id> branch name no existing ref uses.

    Called under the pool lock, so concurrent takes cannot both pick the
    same free name.
    """
    for _ in range(32):
        candidate = f"scratch/{secrets.token_hex(4)}"
        if not git.branch_exists(repo_root, candidate):
            return candidate
    raise PoolError("could not find a free scratch branch name")


def _closed_as(state: str) -> str:
    return "merged" if state == "MERGED" else "closed"


class _SlotVerdicts:
    """Whether one slot's branch is done, asked at most once each way.

    Sweep needs the answer for the slot and again for each tree nested in
    it; git's squash check and GitHub's lookup are each paid for once.
    """

    def __init__(
        self,
        pool: "Pool",
        slot: Slot,
        branch: str | None,
        base_ref: str,
        landed: Callable[[str], str | None],
        github: GitHub | None,
        fetch: bool,
    ) -> None:
        self.pool = pool
        self.slot = slot
        self.branch = branch  # None for a ready slot or one on base
        self._base_ref = base_ref
        self._landed = landed
        self._github = github
        self._fetch = fetch
        self._asked_git = False
        self._git_answer: str | None = None
        self._asked_github = False
        self._github_answer: tuple[str, PullRequest] | None = None
        self._settled: bool | None = None

    def settled(self) -> bool:
        """Whether nobody is working in the slot: it waits in the pool, or
        this sweep would release it. Only then may the trees inside it go
        early; a live slot's trees may be its workspace, so they wait."""
        if self._settled is None:
            try:
                self._settled = self._judge_settled()
            except (git.GitError, OSError):
                self._settled = False
        return self._settled

    def _judge_settled(self) -> bool:
        if self.slot.state in REFRESHABLE:
            return True
        if self.slot.state != "taken" or self.branch is None:
            return False
        if self.landed() is None:
            done = self.on_github()
            if done is None:
                return False
            blocker = self.pool._github_blocker(
                self.slot, self.branch, self._base_ref, done[1].closed_at
            )
            if blocker is not None:
                return False
        # Release's own refusal covers a dirty slot and one a live session
        # holds.
        refusal = self.pool._release_refusal(replace(self.slot, branch=self.branch))
        return refusal is None

    def landed(self) -> str | None:
        """Why git says the branch landed, or None."""
        if self.branch is None:
            return None
        if not self._asked_git:
            self._git_answer = self._landed(self.branch)
            self._asked_git = True
        return self._git_answer

    def on_github(self) -> tuple[str, PullRequest] | None:
        """Why GitHub says the branch is done, and the PR; or None."""
        if self.branch is None or self._github is None:
            return None
        if not self._asked_github:
            self._github_answer = self.pool._done_on_github(
                self._github, self.branch, self._fetch
            )
            self._asked_github = True
        return self._github_answer


def _parse_time(value: str | None) -> float | None:
    """An ISO 8601 time as a Unix timestamp, or None if absent or unreadable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
