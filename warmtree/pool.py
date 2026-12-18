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
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from warmtree import git, warm
from warmtree.config import Config, pool_dir
from warmtree.config import interval_seconds as config_interval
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
    # and adopt to their parent process, cleared by release. While a slot is
    # warming it is the fill or refresh process doing the warm, so a slot
    # whose warm died can be told from one still in progress. Optional with
    # defaults so state files from older versions load unchanged.
    lease_pid: int | None = None
    lease_since: str | None = None
    # When the slot last went back to ready. The idle clock for shrinking;
    # a fill-created slot that was never taken idles from `created`.
    released: str | None = None

    @property
    def number(self) -> int:
        return int(self.name.rsplit("-", 1)[1])

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Slot":
        return cls(**data)


@dataclass
class Refreshed:
    slot: Slot
    moved: bool  # HEAD moved to a newer base commit
    rewarmed: bool  # the run commands executed again


@dataclass
class Swept:
    """One sweep decision: what was looked at and what happened to it."""

    name: str  # slot name, or a worktree path
    branch: str | None
    action: str  # released | folded | kept | skipped
    reason: str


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
                if (
                    self.config.max_slots is not None
                    and len(slots) >= self.config.max_slots
                ):
                    return created
                name = _next_name(slots)
                path = self.dir / name
                slot = Slot(
                    name=name,
                    path=str(path),
                    state="warming",
                    created=_now(),
                    lease_pid=os.getpid(),
                    lease_since=_now(),
                )
                slots.append(slot)
                self.save_state(slots)
            # Checkout and warming can take minutes. The lock is released
            # so take() and status() keep working while they run.
            try:
                git.worktree_add_detached(self.repo_root, path, self.base())
            except BaseException:
                with self.locked():
                    slots = self.load_state()
                    try:
                        slots.remove(_find(slots, name))
                    except PoolError:
                        pass
                    else:
                        self.save_state(slots)
                raise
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
                cpath = Path(candidate.path)
                if not git.owns_worktree(self.repo_root, cpath):
                    # Not our worktree any more; never claim it, never
                    # record its branch. Doctor reports it.
                    self.log(
                        f"{candidate.name} is not a working tree of this "
                        "repository; skipping it"
                    )
                    continue
                head = git.head_branch(cpath)
                if head is None:
                    claimed = candidate
                    break
                candidate.state = "taken"
                candidate.branch = head
                saw_hijack = True
                self.log(
                    f"{candidate.name} was marked ready but has {head} "
                    "checked out; marked taken instead"
                )
            if saw_hijack:
                # Persist the observation now: a failure in the checkout
                # below must not lose what git told us about these slots.
                self.save_state(slots)
            if claimed:
                slot = claimed
                _checkout(self.repo_root, Path(slot.path), branch, from_ref, self.log)
                cold = False
            else:
                if (
                    self.config.max_slots is not None
                    and len(slots) >= self.config.max_slots
                ):
                    raise PoolError("pool has reached max_slots")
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
        self,
        branch: str,
        keep_branch: bool = False,
        force: bool = False,
        *,
        confirm_discard: Callable[[Path, str, str], bool] | None = None,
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
            if (
                not force
                and slot.lease_pid is not None
                and slot.lease_pid != os.getppid()
                and _pid_alive(slot.lease_pid)
            ):
                raise PoolError(
                    f"{slot.name} is held by process {slot.lease_pid} "
                    f"(since {slot.lease_since}); release from that session, "
                    "wait for it to exit, or use --force"
                )
            original_state = slot.state
            original_branch = slot.branch
            original_lease_pid = slot.lease_pid
            original_lease_since = slot.lease_since
            # Claim the slot while the slow git work runs without the lock.
            # Warming keeps take and refresh away; if this process dies, the
            # next refresh recovers the slot the same as a dead warm.
            slot.state = "warming"
            slot.branch = None
            slot.lease_pid = os.getpid()
            slot.lease_since = _now()
            self.save_state(slots)
        try:
            if not git.owns_worktree(self.repo_root, path):
                raise PoolError(
                    f"{slot.name} is no longer a working tree of this "
                    "repository; run `warmtree doctor`"
                )
            if not force and git.is_dirty(path):
                if confirm_discard is None:
                    raise PoolError(
                        f"{slot.name} has uncommitted changes; commit or stash them, "
                        "or use --force to discard them"
                    )
                changes = git.uncommitted_files(path)
                if not confirm_discard(path, branch, changes):
                    raise PoolError("uncommitted changes kept; discard declined")
            git.reset_to_detached(path, self.base())
            branch_deleted = False
            if not keep_branch:
                branch_deleted = git.branch_delete(self.repo_root, branch)
            # An adopted slot graduates into the pool directory now, not at
            # adoption: with the branch done, the tree reset, and the lease
            # surrendered, nothing legitimate is watching the old path.
            home = self.dir / slot.name
            new_path = slot.path
            if path.resolve() != home.resolve():
                try:
                    # git worktree move into an existing directory NESTS the
                    # tree inside it and still exits zero; guard explicitly.
                    if home.exists():
                        raise git.GitError(f"{home} already exists")
                    self.dir.mkdir(parents=True, exist_ok=True)
                    git.worktree_move(self.repo_root, path, home)
                    new_path = str(home)
                    self.log(f"{slot.name} moved into the pool at {home}")
                except git.GitError as exc:
                    # Still a working slot at its old address; doctor and
                    # status show where it lives.
                    self.log(f"{slot.name} stays at {path}: the move failed ({exc})")
            with self.locked():
                slots = self.load_state()
                current = _find(slots, slot.name)
                current.path = new_path
                current.state = "ready"
                current.branch = None
                current.lease_pid = None
                current.lease_since = None
                current.released = _now()
                self.save_state(slots)
                return current, branch_deleted
        except BaseException:
            with self.locked():
                slots = self.load_state()
                try:
                    current = _find(slots, slot.name)
                except PoolError:
                    pass
                else:
                    if (
                        current.state == "warming"
                        and current.lease_pid == os.getpid()
                    ):
                        current.state = original_state
                        current.branch = original_branch
                        current.lease_pid = original_lease_pid
                        current.lease_since = original_lease_since
                        self.save_state(slots)
            raise

    def adopt(self, path: Path) -> Slot:
        """Register an existing worktree as a taken slot, in place.

        Nothing on disk changes: the folder keeps its path and name, so
        editors, shells, and running processes pointed at it keep working.
        The pool collects the folder later, at release, when the branch is
        done and nothing legitimate is still inside. The tree may be dirty;
        adoption records it, nothing more. Adoption assumes the tree is
        warm: its lockfile hashes are recorded as the warm state.
        """
        source = path.resolve()
        if source == self.repo_root.resolve():
            raise PoolError("cannot adopt the main worktree")
        for slot in self.status():
            if Path(slot.path).resolve() == source:
                raise PoolError(f"{source} is already {slot.name}")
        if not git.owns_worktree(self.repo_root, source):
            raise PoolError(f"{source} is not a worktree of this repository")
        branch = git.head_branch(source)
        if branch is None:
            raise PoolError(f"{source} has a detached HEAD; check out a branch first")
        lockfiles = warm.hash_lockfiles(source, self.config.lockfiles)
        with self.locked():
            slots = self.load_state()
            for slot in slots:
                if Path(slot.path).resolve() == source:
                    raise PoolError(f"{source} is already {slot.name}")
            if (
                self.config.max_slots is not None
                and len(slots) >= self.config.max_slots
            ):
                raise PoolError("pool has reached max_slots")
            name = _next_name(slots)
            slot = Slot(
                name=name,
                path=str(source),
                state="taken",
                branch=branch,
                created=_now(),
                warmed=_now(),
                lockfiles=lockfiles,
                lease_pid=os.getppid(),
                lease_since=_now(),
            )
            slots.append(slot)
            self.save_state(slots)
            return slot

    def sweep(
        self,
        fetch: bool = False,
        older_than: str | None = None,
        *,
        confirm_discard: Callable[[Path, str, str], bool] | None = None,
        keep_fresh: bool = False,
    ) -> list["Swept"]:
        """Fold finished work back into the pool.

        Two passes with one test: a branch git certifies as merged into
        base. Taken slots on merged branches are released; hand-made
        worktrees on merged branches are adopted and released in one
        motion, so their folders and dependencies join the pool. Dirty
        trees, unmerged branches, slots other live sessions hold, and
        anything that is not ours are skipped with a reason. Squash merges
        are detected by matching the full branch patch to a base commit,
        or by the branch's upstream having been deleted (as hosts do when a
        pull request merges); those slots are released with the local
        branch preserved.
        confirm_discard can approve discarding dirty files, but never
        overrides a live session's lease. Without it, dirty trees are skipped.
        keep_fresh keeps branches with no commits yet, which otherwise count
        as merged because they sit on a base commit.
        """
        if fetch:
            git.fetch(self.repo_root)
        base_ref = self.base()
        remote_ref = f"origin/{base_ref}"
        if git.ref_exists(self.repo_root, remote_ref):
            base_ref = remote_ref
        results: list[Swept] = []
        window = config_interval(older_than, "older_than") if older_than else 0
        cutoff = datetime.now(UTC).timestamp() - window

        history: dict[str, set[str]] = {}
        approved: dict[Path, str] = {}

        def confirm(path: Path, branch: str, changes: str) -> bool:
            # Hand-made worktrees ask before adoption; release checks again
            # under its lock. Reuse approval only for the same file list.
            if approved.get(path) == changes:
                return True
            if confirm_discard is not None and confirm_discard(path, branch, changes):
                approved[path] = changes
                return True
            return False

        def merged(branch: str) -> str | None:
            if keep_fresh and git.never_moved(self.repo_root, branch):
                return None
            if git.is_ancestor(self.repo_root, branch, base_ref):
                return "merged"
            if git.is_squash_merged(self.repo_root, branch, base_ref, history):
                return "squash merged; branch kept"
            if git.upstream_gone(self.repo_root, branch):
                return "upstream gone; branch kept"
            return None

        def unfinished(branch: str) -> str:
            if keep_fresh and git.never_moved(self.repo_root, branch):
                return "no commits yet"
            return "not merged"

        self._sync_branches()
        for slot in self.status():
            if slot.state != "taken" or slot.branch is None:
                continue
            reason = merged(slot.branch)
            old = bool(
                window
                and slot.lease_since
                and datetime.fromisoformat(slot.lease_since).timestamp() <= cutoff
            )
            if not reason and old:
                try:
                    self.release(slot.branch, keep_branch=True)
                    results.append(Swept(slot.name, slot.branch, "released", "expired"))
                except PoolError as exc:
                    results.append(Swept(slot.name, slot.branch, "skipped", str(exc)))
                continue
            if not reason:
                results.append(
                    Swept(slot.name, slot.branch, "kept", unfinished(slot.branch))
                )
                continue
            try:
                self.release(
                    slot.branch,
                    keep_branch=reason != "merged",
                    confirm_discard=confirm if confirm_discard else None,
                )
                if reason == "merged":
                    self._certified_delete(slot.branch)
                results.append(Swept(slot.name, slot.branch, "released", reason))
            except PoolError as exc:
                results.append(Swept(slot.name, slot.branch, "skipped", str(exc)))

        known = {Path(s.path).resolve() for s in self.status()}
        known.add(self.repo_root.resolve())
        for path in git.worktree_list(self.repo_root):
            if path in known:
                continue
            label = str(path)
            if not git.owns_worktree(self.repo_root, path):
                continue  # not ours to reason about
            branch = git.head_branch(path)
            if branch is None:
                results.append(Swept(label, None, "kept", "detached HEAD"))
                continue
            reason = merged(branch)
            if not reason:
                results.append(Swept(label, branch, "kept", unfinished(branch)))
                continue
            if git.is_dirty(path) and not confirm(
                path, branch, git.uncommitted_files(path)
            ):
                results.append(Swept(label, branch, "skipped", "uncommitted changes"))
                continue
            try:
                self.adopt(path)
                self.release(
                    branch,
                    keep_branch=reason != "merged",
                    confirm_discard=confirm if confirm_discard else None,
                )
                if reason == "merged":
                    self._certified_delete(branch)
                results.append(Swept(label, branch, "folded", reason))
            except (PoolError, git.GitError) as exc:
                results.append(Swept(label, branch, "skipped", str(exc)))
        return results

    def _sync_branches(self) -> None:
        """Record the branch each taken slot actually has checked out.

        A branch renamed inside a slot (`git branch -m`) or switched with a
        plain `git checkout` leaves state naming a branch the slot no longer
        holds, and sweep would judge, and fail to release, the wrong one.
        """
        with self.locked():
            snapshot = [
                (slot.name, slot.branch, Path(slot.path))
                for slot in self.load_state()
                if slot.state == "taken"
            ]
        changes: list[tuple[str, str | None, str]] = []
        for name, branch, path in snapshot:
            if not path.is_dir():
                continue
            if not git.owns_worktree(self.repo_root, path):
                continue
            head = git.head_branch(path)
            if head is None or head == branch:
                continue
            changes.append((name, branch, head))
        if not changes:
            return
        with self.locked():
            slots = self.load_state()
            changed = False
            for name, branch, head in changes:
                try:
                    slot = _find(slots, name)
                except PoolError:
                    continue
                if slot.state != "taken" or slot.branch != branch:
                    continue
                self.log(f"{slot.name}: recorded {slot.branch}, has {head} checked out")
                slot.branch = head
                changed = True
            if changed:
                self.save_state(slots)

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
        hash changed or the slot's last warm failed. A slot that fails to
        warm is marked stale and the others are still refreshed; the failures
        are raised together as one WarmError at the end.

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

        if self.config.auto_sweep:
            self._auto_sweep()

        # Shrink first: a surplus slot due for trimming must not have its
        # lockfiles re-warmed moments before deletion, and a warm failure
        # below must not cancel reclamation. Slots recovered from stale in
        # this pass get their shrink consideration on the next one.
        self._shrink()
        with self.locked():
            candidates = [s.name for s in self.load_state() if _refreshable(s)]

        results = []
        failures = []
        for name in candidates:
            with self.locked():
                slots = self.load_state()
                slot = _find(slots, name)
                if not _refreshable(slot):
                    continue  # taken since we looked
                if slot.state == "warming":
                    self.log(
                        f"{name}: the warm by process {slot.lease_pid} died "
                        "part way; warming it again"
                    )
                # A slot whose warm died part way may be half installed, so
                # it is re-warmed like a stale one.
                was_stale = slot.state != "ready"
                slot.state = "warming"
                slot.lease_pid = os.getpid()
                slot.lease_since = _now()
                self.save_state(slots)

            path = Path(slot.path)
            # Whatever stops this slot's refresh must not leave it warming:
            # nothing would ever finish it. A git failure is reported with
            # the warm failures and the rest of the pool is still refreshed.
            try:
                base_commit = git.rev_parse(self.repo_root, base_ref)
                moved = git.rev_parse(path, "HEAD") != base_commit
                git.reset_to_detached(path, base_commit)
                lockfiles_changed = (
                    warm.hash_lockfiles(path, self.config.lockfiles) != slot.lockfiles
                )
            except git.GitError as error:
                self._mark_stale(name)
                failures.append(f"{name}: {error}")
                continue
            except BaseException:
                self._mark_stale(name)
                raise
            rewarm = was_stale or lockfiles_changed
            # One slot that fails to warm must not keep the rest of the
            # pool on an old base. _warm has marked it stale, so the next
            # refresh tries it again.
            try:
                slot = self._warm(slot, run=rewarm)
            except warm.WarmError as error:
                failures.append(f"{name}: {error}")
                continue
            results.append(Refreshed(slot, moved, rewarm))
        if failures:
            # Raised before the stamp is touched: a refresh that left slots
            # stale is not recorded as finished.
            raise warm.WarmError("refresh left slots stale: " + "; ".join(failures))
        if fetch or results:
            # A no-op pass over an empty pool must not mark it fresh, or
            # slots created just after would sit stale for a full interval.
            # A fetch counts even with nothing to move: currency changed.
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / REFRESH_STAMP).touch()
        return results

    def _auto_sweep(self) -> None:
        """Sweep as part of refresh, so finished work rejoins the pool.

        It runs before the slots are refreshed, so a slot released here is
        brought up to date in the same pass. The fetch, if any, has already
        happened. A sweep that fails is reported and the refresh goes on.
        """
        try:
            # A fresh branch is most likely an agent that took its slot
            # moments ago; with nobody watching, never take it back.
            results = self.sweep(keep_fresh=True)
        except (PoolError, git.GitError) as exc:
            self.log(f"auto sweep failed: {exc}")
            return
        for item in results:
            if item.action in ("released", "folded"):
                self.log(
                    f"auto sweep {item.action} {item.name} "
                    f"({item.branch}): {item.reason}"
                )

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
            all_ready = [slot for slot in slots if slot.state == "ready"]
            removable = [slot for slot in all_ready if self._at_home(slot)]
            # The floor guards READY slots specifically: warming and stale
            # slots may never make it back, so they earn no credit toward
            # size, or trimming could leave fewer ready than configured.
            surplus = len(all_ready) - self.config.size
            if surplus <= 0:
                return
            # The idle clock is released, or created for a slot never
            # taken. warmed is deliberately not consulted: a rewarm after
            # a lockfile change would reset the clock of an unused slot.
            idle_first = sorted(removable, key=lambda s: s.released or s.created)
            targets: list[Slot] = []
            for slot in idle_first:
                if len(targets) >= surplus:
                    break
                stamp = slot.released or slot.created
                if datetime.fromisoformat(stamp).timestamp() > cutoff:
                    break  # everything after this is younger still
                targets.append(slot)
            if not targets:
                return
            gone = {slot.name for slot in targets}
            self.save_state([slot for slot in slots if slot.name not in gone])
        stamps = {slot.name: slot.released or slot.created for slot in targets}
        self._delete_worktrees(
            targets,
            on_removed=lambda slot: self.log(
                f"trimmed {slot.name}: unused since {stamps[slot.name]}, "
                f"pool heading back to {self.config.size} ready"
            ),
        )

    def _delete_worktrees(
        self,
        targets: list[Slot],
        on_removed: Callable[[Slot], None] | None = None,
    ) -> None:
        """Delete worktrees the caller already dropped from state.

        Runs with the lock released: a warm slot can carry a whole
        dependency tree, and removing it takes far too long to hold the
        pool lock. If git fails part way, slots not yet deleted go back
        into state so doctor still sees them.
        """
        deleted: set[str] = set()
        try:
            for slot in targets:
                git.worktree_remove(self.repo_root, Path(slot.path))
                deleted.add(slot.name)
                if on_removed is not None:
                    on_removed(slot)
        except BaseException:
            restore = [slot for slot in targets if slot.name not in deleted]
            if restore:
                with self.locked():
                    slots = self.load_state()
                    known = {slot.name for slot in slots}
                    slots.extend(slot for slot in restore if slot.name not in known)
                    self.save_state(slots)
            raise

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
            surplus = _waiting(slots) - self.config.size
            candidates = sorted(
                (
                    slot
                    for slot in slots
                    if slot.state in REFRESHABLE and self._at_home(slot)
                ),
                key=lambda slot: slot.number,
                reverse=True,
            )
            removed = candidates[: max(surplus, 0)]
            if not removed:
                return removed
            gone = {slot.name for slot in removed}
            self.save_state([slot for slot in slots if slot.name not in gone])
        self._delete_worktrees(removed)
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
            taken = [slot.name for slot in targets if slot.state == "taken"]
            if taken and not force:
                raise PoolError(
                    f"{', '.join(taken)} taken; release first or use --force"
                )
            away = [slot.name for slot in targets if not self._at_home(slot)]
            if away and not force:
                raise PoolError(
                    f"{', '.join(away)} lives outside the pool directory; "
                    "deleting it would remove your own folder, use --force"
                )
            gone = {slot.name for slot in targets}
            self.save_state([slot for slot in slots if slot.name not in gone])
        self._delete_worktrees(targets)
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
                    # that worker fail when it writes its result. One whose
                    # process is gone has no worker, and is handled below.
                    if slot.state == "warming" and not _orphaned(slot):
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
                if _orphaned(slot):
                    # Its warm can never finish. Stale is the state refresh
                    # already knows how to recover: it re-warms the slot.
                    if fix:
                        slot.state = "stale"
                        slot.lease_pid = None
                        slot.lease_since = None
                        changed = True
                    findings.append(
                        Finding(
                            slot.name,
                            "marked warming, but the process warming it is gone",
                            fixed=fix,
                            hint=""
                            if fix
                            else "--fix marks it stale for refresh to re-warm",
                        )
                    )
                elif slot.state == "warming":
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
                if slot.state == "ready" and not git.owns_worktree(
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
                elif slot.state == "ready":
                    head = git.head_branch(path)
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
                                f"marked ready but has {head} checked out",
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
        # Any failure, not just a failed command, marks the slot stale: an
        # interrupt or a closed output stream would otherwise leave it
        # warming with no process left to finish it.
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
            hashes = warm.hash_lockfiles(path, self.config.lockfiles)
        except BaseException:
            self._mark_stale(slot.name)
            raise
        warmed = _now() if run else slot.warmed
        return self._update_slot(
            slot.name,
            state="ready",
            warmed=warmed,
            lockfiles=hashes,
            lease_pid=None,
            lease_since=None,
        )

    def _mark_stale(self, name: str) -> None:
        """End a warm that did not finish; the next refresh tries it again."""
        self._update_slot(name, state="stale", lease_pid=None, lease_since=None)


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


def _find_taken(slots: list[Slot], branch: str) -> Slot:
    for slot in slots:
        if slot.state == "taken" and slot.branch == branch:
            return slot
    raise PoolError(f"no taken slot has branch {branch!r}")


def _orphaned(slot: Slot) -> bool:
    """A warming slot whose warming process is gone, so nothing will finish it.

    Slots warmed by versions that did not record the process are left alone:
    there is no way to tell whether their warm is still running.
    """
    return (
        slot.state == "warming"
        and slot.lease_pid is not None
        and slot.lease_pid != os.getpid()
        and not _pid_alive(slot.lease_pid)
    )


def _refreshable(slot: Slot) -> bool:
    return slot.state in REFRESHABLE or _orphaned(slot)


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


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
