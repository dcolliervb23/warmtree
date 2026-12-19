"""Make a slot warm.

Copy the untracked files git does not carry, run the project's own install
commands, and hash the lockfiles so `refresh` knows when to do it again.
warmtree has no idea what those commands are; the project declares them.
"""

import hashlib
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

ENV_VAR = "WARMTREE_SLOT"


class WarmError(Exception):
    """Warming a slot failed: a copy, or a command (named with its exit code)."""


def hash_lockfiles(root: Path, names: tuple[str, ...]) -> dict[str, str]:
    """SHA-256 of each lockfile that exists under `root`. Missing ones are
    left out, so a lockfile appearing or disappearing also counts as a change."""
    hashes = {}
    for name in names:
        path = root / name
        if path.is_file():
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def copy_files(
    source_root: Path,
    slot_path: Path,
    names: tuple[str, ...],
    slot_number: int,
    env: bool,
) -> list[str]:
    """Copy each named file from the main worktree into the slot.

    Files that do not exist in the main worktree are skipped. When `env` is
    on, copied env files get a `WARMTREE_SLOT=<n>` line so a project can
    derive per-slot ports or database names. Returns the names copied.
    Nothing outside the slot is ever written or removed; any failure is a
    WarmError, so the slot is marked stale.
    """
    copied = []
    for name in names:
        source = source_root / name
        if not source.is_file():
            continue
        target = slot_path / name
        try:
            _replace_in_slot(source, target, slot_path, name)
            if env and is_env_file(name):
                set_slot_variable(target, slot_number)
        except (OSError, UnicodeError) as error:
            raise WarmError(f"could not copy {name} into the slot: {error}") from error
        copied.append(name)
    return copied


def _replace_in_slot(source: Path, target: Path, slot_path: Path, name: str) -> None:
    """Put a fresh copy of `source` at `target`, inside the slot only.

    A folder on the way that resolves outside the slot (a symlinked
    `config/`) is refused before anything is created. The copy is written
    to a new file beside the target and renamed over it: a rename replaces
    a symlink or hard link itself, so the file it led to is never written.
    """
    slot_root = slot_path.resolve()
    existing = target.parent
    while not existing.exists() and existing != slot_path:
        existing = existing.parent
    if not existing.resolve().is_relative_to(slot_root):
        raise WarmError(
            f"could not copy {name} into the slot: its folder leads outside it"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".{target.name}.warmtree-copy"
    temporary.unlink(missing_ok=True)
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def is_env_file(name: str) -> bool:
    """`.env`, `.env.local`, `app.env`: dotenv-style files we can safely append to."""
    base = Path(name).name
    return base.startswith(".env") or base.endswith(".env")


def set_slot_variable(path: Path, slot_number: int) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text(_with_slot_variable(text, slot_number), encoding="utf-8")


def _with_slot_variable(text: str, slot_number: int) -> str:
    lines = [line for line in text.splitlines() if not line.startswith(f"{ENV_VAR}=")]
    lines.append(f"{ENV_VAR}={slot_number}")
    return "\n".join(lines) + "\n"


def copied_as_warmed(
    source_root: Path, slot_path: Path, name: str, slot_number: int, env: bool
) -> bool:
    """Whether the slot's copy of `name` is exactly what warming would write.

    Anything else (an edit in the slot, or a source changed since) means the
    slot's copy may be the only one of its kind, and refresh would replace it.
    """
    source = source_root / name
    target = slot_path / name
    if not source.is_file() or target.is_symlink() or not target.is_file():
        return False
    try:
        if env and is_env_file(name):
            # Written as text, so line endings follow the platform: compare
            # as text, as Python reads it back.
            expected = _with_slot_variable(
                source.read_text(encoding="utf-8"), slot_number
            )
            return target.read_text(encoding="utf-8") == expected
        return target.read_bytes() == source.read_bytes()
    except (OSError, UnicodeError):
        return False


def run_commands(
    slot_path: Path,
    commands: tuple[str, ...],
    slot_number: int,
    log: Callable[[str], None] | None = None,
) -> None:
    """Run each command through the shell inside the slot, in order.

    Output is captured and only shown when a command fails, so `take` can
    keep stdout clean for the slot path. WARMTREE_SLOT is in the environment.
    """
    env = {**os.environ, ENV_VAR: str(slot_number)}
    for command in commands:
        if log is not None:
            log(f"running: {command}")
        result = subprocess.run(
            command,
            shell=True,
            cwd=slot_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            output = (result.stdout + result.stderr).strip()
            tail = "\n".join(output.splitlines()[-20:])
            raise WarmError(
                f"`{command}` exited with code {result.returncode} in {slot_path}"
                + (f"\n{tail}" if tail else "")
            )
