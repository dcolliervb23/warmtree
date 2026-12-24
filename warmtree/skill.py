"""Install the agent skill into the folders a repo's coding agents read.

The skill file ships inside this package. `warmtree init` looks for signs of
each tool in the repo (a CLAUDE.md, an AGENTS.md, a .cursor folder) and
copies the skill where that tool will find it. A copy the user has edited is
never overwritten without --force.
"""

import hashlib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

SKILL_NAME = "warmtree"

# sha256 of every SKILL.md this package has ever shipped, oldest first.
# Append the new hash whenever SKILL.md changes. A copy on disk that matches
# any of these is an unedited install of some past version, so a refresh may
# overwrite it without --force. A copy matching none of them was edited by
# the user and is kept.
SHIPPED_SKILL_HASHES = (
    "854d4ee963af2fc0636a1574d7d615a6d3d4a54fcb21b809076c1b30f5460bc0",  # v0.1.0
    "498d5df8ad3d4e408bafa06598a5114a8711e1a5a0b574309e6da15292c971b6",  # v0.1.1
    "d9570ba9f2a72ff34534e2610f40c2a477a09dc276bcf8d3cad8be6a0e574dfc",  # v0.2.0
    "21c280055a08d49df3817fd89ba1e4836cd956d5980ed582c3e0adeb244583cc",  # v0.4.0
    "8bebc1e0a4a8b80a548cd0377c3b5bcd82cae74ddc82990c56c3cbd029bfad59",  # v0.5.0
    "4bf2b7dbe37cfb6a8cee7f9a9b4964118ba75e29996d0dd5a21e06c155663ff4",  # v0.7.0
    "2bd0bf56511ef74bfac8fb03d6370a8860d19b31ed2807f058d2eae6cc9449db",  # v0.8.0
    "b359e13b7f95826c98c28eb351a0c58d8a6867d0b7809c4bcd1f07e792b45497",  # pre-0.9 main
    "dc1f97f75b77e3966cb427bc0cb5e5ca51d243322728649240001913b9a6b23e",  # v0.9.0
    "05341c54018b1982b25da02b5b504e4967650e89181d505e82c7e8fb45461106",  # pre-0.10 main
    "2f2a4a09d2dfa83924e86d40c8f345e1912cd06ae4a92ef4ca05d93c317cf1c3",  # pre-0.10 main
    "60d831c0e43cffc6fb5529370157b94fac64ad55bb49f150a5f8459beb97b4d2",  # pre-0.10 main
    "3f752aaa2c7029d1f635f3f456aa865eec665339493b549f3dbac7450da7aead",  # v0.10.0
    "49616235fa549d0a54e829ffa9973cbc52b4ad3ef7b42895183fa6ae9c325f05",  # pre-0.10.1
    "d58ed4732c5ccc8b8e1f469c3e49e8f9b5e3023a80d2bfc0589009439436711e",  # pre-0.10.1
    "879b3d4b5a3e18b94c330671d1a98fd1746c6de770b722a6018886552a949f64",  # v0.10.1
    "ddb6c9998808dd7705b4dfc7cdc96d877e1bbf48b2e3a5c56d48ce63f4470d23",  # pre-0.11.0
    "423280269f0f973bb1bdfd3361e0062a576aa2c1675a78f264d8dc992202cb29",  # pre-0.11.0
    "ade51fab9b9c92f609a3b11eb1cf48032538ab57da627ea583544df30f5c0264",  # pre-0.11.0
    "2d3349ddd0d7f84f7e911049c5b16a8c8cb5ebe1075842f5cbcb7e246b35bcce",  # pre-0.11.0
    "a256e4ed68bffbb11901a74d88729dd23c5a9612638127e6f02ec98b315f8ddc",  # v0.11.0
    "862d163594df3d56aae2c7fa1755ededa68afabed4cb5a9dc116bc0b1d9b6263",  # unreleased
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Target:
    key: str  # what --tool accepts
    tool: str  # name shown to the user
    markers: tuple[str, ...]  # files or folders that mean the tool is used here
    skills_dir: str  # where that tool reads project skills from
    user_dir: str  # folder in the home directory the tool keeps its config in
    instructions_file: str | None = None  # repo-level agent instructions
    user_instructions_file: str | None = None  # home-level agent instructions

    @property
    def user_skills_dir(self) -> str:
        """Where the tool reads personal skills from, relative to home."""
        return f"{self.user_dir}/skills"


# A bare .github folder is not a marker: nearly every repo has one for CI.
TARGETS = (
    Target(
        "claude",
        "Claude Code",
        ("CLAUDE.md", ".claude"),
        ".claude/skills",
        ".claude",
        "CLAUDE.md",
        ".claude/CLAUDE.md",
    ),
    Target(
        "copilot",
        "GitHub Copilot",
        (".github/copilot-instructions.md",),
        ".github/skills",
        ".copilot",
        ".github/copilot-instructions.md",
        ".copilot/copilot-instructions.md",
    ),
    Target(
        "codex",
        "Codex",
        ("AGENTS.md", ".agents"),
        ".agents/skills",
        ".codex",
        "AGENTS.md",
        ".codex/AGENTS.md",
    ),
    # Cursor keeps user-level rules in app settings, not a file, and its
    # repo rules use a directory of .mdc files; instructions are skipped.
    Target("cursor", "Cursor", (".cursor",), ".cursor/skills", ".cursor"),
)

TOOL_KEYS = tuple(target.key for target in TARGETS)


@dataclass(frozen=True)
class Installed:
    target: Target
    path: Path
    action: str  # written | updated | current | kept


def skill_text() -> str:
    """The SKILL.md bundled with this version of warmtree."""
    skill_file = resources.files("warmtree").joinpath("skills", SKILL_NAME, "SKILL.md")
    return skill_file.read_text(encoding="utf-8")


def detect(repo_root: Path) -> list[Target]:
    """Tools this repo shows signs of using, in TARGETS order."""
    return [
        target
        for target in TARGETS
        if any((repo_root / marker).exists() for marker in target.markers)
    ]


def detect_user(home: Path) -> list[Target]:
    """Tools installed for this user: their config folder is in home."""
    return [target for target in TARGETS if (home / target.user_dir).is_dir()]


def by_tool(key: str) -> Target:
    for target in TARGETS:
        if target.key == key:
            return target
    raise KeyError(key)


def install(
    root: Path, targets: list[Target], force: bool = False, user: bool = False
) -> list[Installed]:
    """Copy the skill into each target's skills folder.

    `root` is the repo root, or the home directory with user=True, which
    installs into each tool's personal skills folder so nothing is added
    to any repository.

    written: the file did not exist. current: identical copy already there.
    updated: an unedited copy of a past version, or --force, was overwritten.
    kept: a copy the user edited exists and force is off.
    """
    text = skill_text()
    results = []
    for target in targets:
        skills_dir = target.user_skills_dir if user else target.skills_dir
        path = root / skills_dir / SKILL_NAME / "SKILL.md"
        if not path.exists():
            action = "written"
        else:
            existing = path.read_text(encoding="utf-8")
            if existing == text:
                action = "current"
            elif force or _sha256(existing) in SHIPPED_SKILL_HASHES:
                action = "updated"
            else:
                action = "kept"
        if action in ("written", "updated"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        results.append(Installed(target, path, action))
    return results


INSTRUCTIONS_BEGIN = "<!-- warmtree:instructions -->"
INSTRUCTIONS_END = "<!-- /warmtree:instructions -->"

# The paragraph `warmtree instructions` maintains inside agent instruction
# files. Skills describe how to use warmtree; this changes what an agent
# reaches for by default. A strong preference, deliberately not a ban.
INSTRUCTIONS = """\
## Worktrees: prefer warmtree where a repo has it

This block is managed by `warmtree instructions`; edits inside it are
overwritten on refresh.

When a repository contains `.warmtree.toml`, it pools pre-warmed git
worktrees. Prefer the pool over creating checkouts from scratch:

- Begin branch work with `warmtree which`, and check capacity with
  `warmtree size` before fanning out.
- Claim a workspace instead of running `git worktree add` or a fresh
  checkout: `warmtree take <branch>` prints the slot's path. Return it
  with `warmtree release <branch>` once the branch is merged or abandoned.
- Do not count on a `cd` into a slot persisting: agent harnesses reset
  the working directory between commands. Address the slot by its path —
  `git -C "$(warmtree path <branch>)" <args>`, `warmtree exec <branch> --
  <command>`, and absolute paths for file edits.
- The `warmtree` skill documents the full workflow.

This is a strong preference, not a prohibition: use plain git when warmtree
is unavailable, the pool is broken, or the task genuinely calls for it.
"""


@dataclass(frozen=True)
class InstructionsResult:
    target: Target
    path: Path
    action: str  # written | updated | current | skipped


def install_instructions(
    root: Path, targets: list[Target], user: bool = False
) -> list[InstructionsResult]:
    """Put the warmtree preference into each tool's instructions file.

    Only the marked block is ever touched: outside it the file is the
    user's, byte for byte. A missing file is created, a present block is
    replaced when the shipped text changed, and a tool with no known
    instructions file is skipped.
    """
    block = f"{INSTRUCTIONS_BEGIN}\n{INSTRUCTIONS}{INSTRUCTIONS_END}\n"
    results = []
    for target in targets:
        rel = target.user_instructions_file if user else target.instructions_file
        if rel is None:
            results.append(InstructionsResult(target, root, "skipped"))
            continue
        path = root / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(block, encoding="utf-8")
            results.append(InstructionsResult(target, path, "written"))
            continue
        text = path.read_text(encoding="utf-8")
        begin = text.find(INSTRUCTIONS_BEGIN)
        end = text.find(INSTRUCTIONS_END)
        if begin != -1 and end != -1:
            current = text[begin : end + len(INSTRUCTIONS_END)] + "\n"
            if current == block:
                results.append(InstructionsResult(target, path, "current"))
                continue
            tail = text[end + len(INSTRUCTIONS_END) :].lstrip("\n")
            text = text[:begin] + block + tail
        else:
            text = text.rstrip("\n") + "\n\n" + block
        path.write_text(text, encoding="utf-8")
        results.append(InstructionsResult(target, path, "updated"))
    return results
