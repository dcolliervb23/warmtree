"""Load and validate `.warmtree.toml`.

Every key has a default. An empty file, or no file at all, means a pool of
two slots parked on the repo's default branch with nothing to warm.
"""

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

CONFIG_NAME = ".warmtree.toml"


class ConfigError(Exception):
    """The config file is malformed or holds a value we cannot use."""


@dataclass(frozen=True)
class Config:
    size: int = 2
    max_slots: int | None = None  # None means unlimited
    base: str | None = None  # None means "detect the repo's default branch"
    dir: str | None = None  # None means "../.warmtree/<repo name>"
    lockfiles: tuple[str, ...] = ()
    run: tuple[str, ...] = ()
    copy: tuple[str, ...] = ()
    env: bool = True
    # Pool operations skip the repo's git hooks by default: a hook that
    # lingers (telemetry, spawned children) can hang a take mid-claim, and
    # per-slot setup belongs to `run` and `copy`. Set true to run them.
    git_hooks: bool = False
    # How stale the pool may get before an ordinary command spawns a
    # background `refresh --fetch`. "off" disables the self-refresh.
    refresh_every: str = "24h"
    # How long surplus ready slots may sit unused before refresh trims the
    # pool back down to `size`. "off" keeps every slot forever.
    shrink_after: str = "14d"
    # Whether refresh (including the background self-refresh) first sweeps
    # finished work back into the pool, as `warmtree sweep` would.
    auto_sweep: bool = False


# Which keys live in which table, and the TOML type each must have.
# Anything not listed here is a typo, and typos are errors rather than silent
# defaults so a misspelled `run` never quietly skips warming.
_SCHEMA: dict[str, dict[str, type]] = {
    "pool": {
        "size": int,
        "max_slots": int,
        "base": str,
        "dir": str,
        "lockfiles": list,
        "git_hooks": bool,
        "refresh_every": str,
        "shrink_after": str,
        "auto_sweep": bool,
    },
    "warm": {"run": list, "copy": list, "env": bool},
}


def parse(text: str) -> Config:
    """Turn TOML text into a Config, or raise ConfigError."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc

    values: dict[str, object] = {}
    for table_name, table in data.items():
        if table_name not in _SCHEMA or not isinstance(table, dict):
            raise ConfigError(f"unknown table or key {table_name!r}")
        for key, value in table.items():
            expected = _SCHEMA[table_name].get(key)
            if expected is None:
                raise ConfigError(f"unknown key {key!r} in [{table_name}]")
            values[key] = _check(table_name, key, value, expected)

    for entry in values.get("copy", ()):
        _check_copy_entry(entry)  # type: ignore[arg-type]
    size = values.get("size", Config.size)
    if isinstance(size, int) and size < 0:
        raise ConfigError("[pool] size must be zero or more")
    if "max_slots" in values and values["max_slots"] < 0:
        raise ConfigError("[pool] max_slots must be zero or more")
    for key in ("refresh_every", "shrink_after"):
        value = values.get(key, getattr(Config, key))
        if isinstance(value, str):
            interval_seconds(value, key)  # raises ConfigError on a bad format
    return Config(**values)  # type: ignore[arg-type]


def interval_seconds(value: str, setting: str = "refresh_every") -> int:
    """An interval setting as seconds. "off" or "0" disables and returns 0."""
    if value in ("off", "0"):
        return 0
    match = re.fullmatch(r"(\d+)([mhd])", value)
    if match is None:
        raise ConfigError(
            f'[pool] {setting} must look like 30m, 24h, or 7d, or be "off"'
        )
    return int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]


def _check(table: str, key: str, value: object, expected: type) -> object:
    """Validate one value against its expected type. Lists become tuples."""
    # bool is a subclass of int in Python, so `size = true` needs its own check.
    if expected is int and isinstance(value, bool):
        raise ConfigError(f"[{table}] {key} must be an integer")
    if not isinstance(value, expected):
        raise ConfigError(f"[{table}] {key} must be of type {expected.__name__}")
    if expected is list:
        if not all(isinstance(item, str) for item in value):
            raise ConfigError(f"[{table}] {key} must be a list of strings")
        return tuple(value)
    return value


def _check_copy_entry(entry: str) -> None:
    """A `copy` entry is a path inside the repo: never absolute, never `..`.

    Either would make warmtree write outside the slot it is warming.
    """
    for flavour in (PurePosixPath(entry), PureWindowsPath(entry)):
        if flavour.anchor or ".." in flavour.parts:
            raise ConfigError(
                f"[warm] copy entries must be paths inside the repo: {entry!r}"
            )


def load(repo_root: Path) -> Config:
    """Read the config at the repo root. A missing file means defaults."""
    path = repo_root / CONFIG_NAME
    if not path.exists():
        return Config()
    return parse(path.read_text(encoding="utf-8"))


# The `size = N` line in [pool]. Only the digits are replaced so comments
# and spacing on that line survive.
_SIZE_LINE = re.compile(r"^(\s*size\s*=\s*)\d+", re.MULTILINE)


def write_size(repo_root: Path, size: int) -> Path:
    """Set [pool] size in the config file, creating the file if needed.

    Edits one line in place rather than regenerating the file, so the user's
    comments and other keys are untouched. Returns the config path.
    """
    if size < 0:
        raise ConfigError("size must be zero or more")
    path = repo_root / CONFIG_NAME
    text = path.read_text(encoding="utf-8") if path.exists() else starter_toml([])
    if _SIZE_LINE.search(text):
        text = _SIZE_LINE.sub(rf"\g<1>{size}", text, count=1)
    elif "[pool]" in text:
        text = text.replace("[pool]", f"[pool]\nsize = {size}", 1)
    else:
        text = f"[pool]\nsize = {size}\n\n" + text
    parse(text)  # never write a file we cannot read back
    path.write_text(text, encoding="utf-8")
    return path


def pool_dir(repo_root: Path, config: Config) -> Path:
    """Absolute path of the directory that holds the slots.

    The default is a sibling folder named after the repo, so two repos that
    share a parent folder never share a pool or a state file.
    """
    if config.dir is None:
        return (repo_root.parent / ".warmtree" / repo_root.name).resolve()
    return (repo_root / config.dir).resolve()


def starter_toml(lockfiles: list[str]) -> str:
    """The file `warmtree init` writes. Defaults for everything except
    `lockfiles`, which is pre-filled with what init found in the repo.
    `run` is never guessed: warmtree does not know what a project needs.
    """
    # json.dumps of a list of strings is valid TOML for an array of strings.
    lockfiles_toml = json.dumps(lockfiles)
    return f"""\
# warmtree config. Every key has a default; delete a line to use it.

[pool]
size = 2                     # slots to keep ready
# max_slots = 10             # optional cap on total managed slots
# base = "main"              # branch slots park on; default: repo default branch
# dir = "../.warmtree/app"   # where slots live; default is ../.warmtree/<repo name>
lockfiles = {lockfiles_toml}  # re-warm a slot only when one of these changes
# git_hooks = false          # run the repo's git hooks during pool operations
# refresh_every = "24h"      # self-refresh when the pool is staler; "off" disables
# shrink_after = "14d"       # trim unused surplus slots back to size; "off" keeps them
# auto_sweep = false         # sweep merged work back into the pool at each refresh

[warm]
run = []                     # run inside a slot at fill and refresh, e.g. ["npm ci"]
copy = []                    # untracked files copied from the main repo, e.g. [".env"]
env = true                   # write WARMTREE_SLOT=<n> into the copied env files
"""
