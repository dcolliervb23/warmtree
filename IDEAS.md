# Ideas

Things that came up while building warmtree and are out of scope for v1.
Append here instead of expanding DESIGN.md.

- **Stream warm output.** `run` output is captured and shown only on failure
  so `take` keeps stdout clean. A `--verbose` flag on `fill` and `refresh`
  could stream it to stderr for a first-time `npm ci` that takes minutes.
- **A real docs site.** The README is the documentation for now, on
  purpose. If warmtree grows an audience, split command reference and
  workflows into docs/ and keep the README as the pitch plus quick start.
- **Warn when `fill` warms nothing.** With the init default `run = []`, slots
  come up without dependencies and a sub-second `take` buys little. `init`
  guessing `run` from lockfiles is decided against (it never guesses), but
  `fill` could print a one-line hint when `run` is empty and a known lockfile
  is present. From dogfooding, 2026-09-07.
- **Hint at session reload after skill install.** Skills are scanned at
  agent session start (Claude Code: `/reload-plugins`; Copilot CLI:
  `/skills reload`; Codex: restart only). `init` and `skill` could print one
  line telling the user a running session needs a restart or skill reload to
  see the new skill. Keep it vague enough not to go stale with tool renames.
- **Relative size: `warmtree size +2` / `size -1`.** Agents and humans both
  have to read the current size and do arithmetic before growing the pool for
  a fan-out; relative syntax removes the round trip.
- **Autogrow on cold take, with a cap.** A config like `autogrow = 2` bumping
  size whenever take falls back cold only ever ratchets up, each step costing
  a full node_modules on disk. Needs `max_slots` (PR #23's name for the cap
  on total managed slots — better than `max_size`, which reads as a cap on
  the `size` setting), and shrinking back toward
  the configured size edges into daemon territory. Cold fallback plus the
  skill telling agents to grow before fanning out covers most of it today.
- **Reflink spike results (2026-09-13, spike/reflink branch).** Measured on
  real btrfs, xfs, and apfs via CI loop mounts: cloning a 529 MB, 45,000-file
  synthetic node_modules took 2.4s / 4.0s / 10.6s — only 1-3x faster than a
  plain copy, because many-small-files trees are metadata-bound and reflink
  only skips data blocks. Never milliseconds. Disk sharing and independence
  both held (clones cost 12-48 MB). Conclusion: cloning cannot replace the
  pool (a pool take is 0.15s because nothing is copied), but it is a strong
  COLD-PATH fallback: a drained pool could clone from a warm template in
  seconds instead of reinstalling for minutes. Revised shape: pool first,
  template clone second, full install last; probe support per pool dir and
  skip silently where unsupported (ecryptfs/ext4, i.e. most defaults).
- **Reflink template slots (v0.4+ direction).** One warm template worktree
  instead of N pre-made slots: `take` registers a fresh worktree the normal
  cheap way, then clones the template's warm payload (node_modules, .venv,
  whatever `git clean -ndX` would list) with copy-on-write, and `release`
  simply deletes the clone. Effectively an infinite pool at roughly one
  slot's disk cost, and refresh only ever has one template to keep warm.
  Mechanics: `cp --reflink=always` on XFS/btrfs/ZFS, `cp -c` (clonefile) on
  APFS; detect support once per pool dir by cloning a probe file and cache
  the answer in state.json; anywhere unsupported (NTFS), fall back to the
  classic pool unchanged. Never reflink the whole slot dir: the `.git` file
  and gitdir links must come from a real `git worktree add`, only the
  ignored payload is cloned. Open questions: enumerating the payload
  (config key vs `git clean -ndX`), Windows story (ReFS block cloning is
  rare on dev machines), and whether release-deletes-clone should retire
  reset-on-release entirely once the template path exists.
- **Fold detached checkouts instead of removing them.** `sweep --detached`
  (2026-11) removes clean detached worktrees whose HEAD is an ancestor of
  base. A fold variant could register such a tree directly as a ready slot:
  next slot name, move the folder into the pool dir, `reset_to_detached` on
  base, record no lockfile hashes so the next refresh re-warms it. Decided
  against for now: validation checkouts are stale, so the recycled state
  needs a full re-warm anyway and remove-plus-fill lands in the same place.
  Do not teach `adopt` a branchless path; taken slots keep their branch
  invariant. Revisit only on real demand.
- **Hidden edits are invisible to `sweep --detached` (known gap, left alone).**
  An edit to a tracked file hidden with `git update-index --skip-worktree`
  or `--assume-unchanged` does not show in `git status`, so a merged, idle
  detached worktree holding one looks clean and is removed with the edit.
  Found by the adversarial review of #24 (2026-11). Not guarded: hiding a
  change from git is deliberate, and the obvious check (any `S` or
  lowercase entry in `git ls-files -v`) would keep every sparse checkout,
  since sparse checkout marks its excluded files skip-worktree. A real fix
  would have to tell sparse-checkout's marks from hand-set ones. Revisit
  only on real demand.
- **Uncommitted edits in a detached waiting slot are still reset (known gap,
  left alone).** `refresh`, shrinking, and `remove` keep a waiting slot with
  a branch checked out by hand, a paused rebase or bisect, or commits on its
  detached HEAD. A slot edited while still detached, with nothing committed
  and no operation paused, is reset or removed as before. Found by the
  reviews of #26 and #27 (2026-11). Not guarded:
  warm commands can leave tracked files modified (an install rewriting its
  lockfile), so a dirty detached slot does not prove someone worked there,
  and keeping every one would stop the pool recycling. A real fix would
  record the tree's state after warming and compare. Revisit on real demand.
- **A slot replaced by another folder cannot be dropped from state (known
  gap).** When a slot's folder is replaced by something that is not our
  worktree, `remove --force` fails because git refuses to remove it, and
  `doctor` only reports it. The entry stays in state, counts toward `size`,
  and keeps the pool one short. Found by the review of #27 (2026-11). The
  folder itself is never harmed. A fix would let `doctor --fix` drop such an
  entry without touching the folder. Revisit on real demand.
- **Downgrading after an upgrade crashes on state (known gap).** v0.9.0's
  `Slot.from_dict` passes every key to the dataclass, so once a newer
  version writes a field it lacks (`parked`), v0.9.0 fails with TypeError on
  every command that reads state. This bites anyone running two installed
  versions against one pool. Found by the third review of #27 (2026-11).
  Fixed going forward: `from_dict` now keeps unknown keys aside and
  `to_dict` writes them back, so later versions load state from newer
  versions and forks without losing their fields. Nothing can repair the
  versions already released. Still not handled: unknown top-level keys
  are dropped and a newer `version` is written back as 1; and an unknown
  slot `state` counts as waiting, so `fill` may build one slot too few and
  `trim` may count one more surplus (`remove` refuses such a slot without
  `--force`). Kept fields are never updated by an older version, so any
  field a newer version adds must be safe to read stale. Found by the
  review of #32 (2026-11).
- **Refresh and fill failures left alone after #33 (known gaps).** #33 made
  `refresh` mark a slot stale and go on when its reset or warm fails. Still
  not handled: an `OSError` in that stretch (an unreadable lockfile, the
  slot folder deleted between the check and the reset) aborts the pass and
  leaves the slot `warming`, as an interrupt does; the reclaim change for
  slots whose warm died covers both. And `fill` (with `size N` growing)
  still stops at the first slot whose warm fails, so the rest are created
  by the next `fill`. Found by the review of #33 (2026-12).
- **Sweep gaps found reviewing PR #30 (left alone, all keep rather than
  delete, except the first).**
  - A hand-made file inside a wholly ignored rebuildable folder (`build/.env`
    with `build/` ignored) shows only as `!! build/`, so the `--detached` and
    nested-tree checks treat it as rebuildable and remove it. Older than #30;
    #30 applies the check in default sweep for nested trees. Fix by walking
    rebuildable folders for files that are not build output, or narrow the
    README's "an `.env`, even inside `build/`" promise.
  - The dry run predicts "skipped: uncommitted changes" for a merged slot
    whose removable nested tree sits in a folder the repo does not ignore;
    the real run removes the tree first and then releases the slot.
  - Squash detection misses a branch named like a top-level path (`docs`:
    "ambiguous argument") and single-file branches under `log.follow=true`.
    Pass `refs/heads/<branch>` and `-c log.follow=false`.
  - Three squash tests pass without the flag they name (`-U0`,
    `--full-index`, `--no-ext-diff`/`--no-textconv`), and `--no-renames` has
    no test.
  - Round 2 leftovers, all keeping rather than deleting:
    - After `git branch -m` in a slot, release's "check out <old> again"
      advice names a branch that no longer exists; only `--force` gets out.
      Doctor could re-point a taken slot to its checked-out branch.
    - A tree nested in slot B, itself inside slot A, is reported by both
      passes and keeps both slots. Give each tree to its deepest slot.
    - A `logs/HEAD` line with fewer than two fields raises ValueError and
      aborts sweep. Git never writes one; treat it as touched.
    - In reftable repositories (git 2.45+) there is no `logs/HEAD`, so
      nested trees never qualify for removal.
    - `sweep --dry-run` can write unreachable tree objects through
      `merge-tree --write-tree`; gc removes them.
    - `test_a_commit_whose_creation_entry_expired_is_not_untouched` passes
      through the moved-HEAD check, not the first-entry check it names.

## sweep's GitHub lookup: slots it keeps that it could free (from PR #36 review)

- A `copy` file inside a folder git ignores whole (`secrets/` holding
  `secrets/dev.json`) is reported as the folder, which never matches an
  as-warmed copy, so such slots always stay. Treat the folder as warmed
  when every file in it is an as-warmed copy.
- Ordinary tool leftovers (`.coverage`, `.idea/`, `.eslintcache`,
  `*.tsbuildinfo`, a global gitignore's `.DS_Store`) keep a slot under
  "needs you". Safe, but in many repos the lookup will rarely free a slot.
- A hand-made file inside a whole-ignored build folder (`build/.env`) is
  not seen, as with `--detached`; it is not deleted, but stays for the
  next taker.

## sweep's PR lookup on hosts other than GitHub

Today only GitHub is asked, through `gh`. On other hosts sweep goes by git
alone. Git already catches merges, fast-forwards, and squash merges whose
exact change is on base. What these users miss is a PR closed without
merging, and a merge whose change was edited while merging; they release
those slots by hand.

- GitLab, through `glab`, is the first candidate. `glab` can list a
  branch's merge requests as JSON. Its field names, states, fork marker,
  and the exit code it gives without a login all differ from `gh`, and
  each must be checked against the real tool, as `gh`'s exit code 4 was.
  Build it only when someone with a GitLab project asks for it and can
  try it on that project.
- The seam is `warmtree/github.py`: a class whose `pull_requests(branch)`
  returns a list of `PullRequest` or None, plus `on_github` to decide when
  the login advice applies. A second host would provide the same two
  things, and sweep would pick one by the remote's host.
- Bitbucket is out. It has no official CLI, so warmtree would have to call
  its REST API with the user's credentials. That breaks two rules: outside
  tools may only add answers, and warmtree holds no secrets.
- Azure DevOps (`az repos pr list`) and others: the same bar as GitLab.

## sweep: review trees and the slots that hold them (from the finished-reviews PR)

- `release` does not look for worktrees nested in the slot, so a slot
  released by hand goes back to ready with a review tool's trees still
  inside, and the next `take` hands them over. Sweep now removes the
  finished ones, but release could refuse, or name them, the way sweep
  keeps a merged slot that holds one.
- A review tool's own folder (`.loop/` with logs, review notes and a PR
  body) keeps a slot whose PR closed under "needs you", because sweep
  cannot know those files are disposable. An opt-in `[sweep] scratch =
  [".loop/"]` naming folders sweep may discard would let it go.
- A slot whose branch holds one commit its merged PR lacks, where that
  commit is a merge of base that changes nothing (`git show
  --remerge-diff` is empty), is kept as "not merged". Such a merge is not
  new work; sweep could look past it.
- A slot whose branch was just taken and has no commits yet sits at
  base's tip, so git calls it merged, and sweep releases it (found in the
  finished-reviews PR's review, older than it). A just-taken slot should
  need a commit of its own, or an older lease, before "merged" frees it.
- A slot whose PR closed without merging, holding a review tool's trees
  in an ignored folder, is never "settled", so its trees wait the full
  14 days even once the PR is closed; the `scratch` setting above would
  settle it.
