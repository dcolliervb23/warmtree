"""Ask GitHub about a branch's pull requests, through `gh` when it is there.

Optional by design: warmtree needs nothing but Python and git. When `gh` is
missing, not logged in, the remote is not on GitHub, or the call fails or
times out, every question answers None and `skipped` says why, once. A
caller treats None as "GitHub does not know", never as "nothing there".
"""

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from warmtree import git

GH = "gh"  # the command; tests point this at a fake
TIMEOUT_SECONDS = 20
PR_LIMIT = 20  # gh lists newest first; one branch rarely has more
AUTH_REQUIRED = 4  # gh's exit code when it has no login

NOT_INSTALLED = "gh is not installed"
NOT_LOGGED_IN = "gh is not logged in"
# For the reasons a person can fix, what turns the lookup on. Shown only
# when a remote is on GitHub: gh asks for a login before it reads the remote.
HOW_TO_ENABLE = {
    NOT_INSTALLED: (
        "Install the GitHub CLI (https://cli.github.com/) and run `gh auth login`"
    ),
    NOT_LOGGED_IN: "Run `gh auth login`",
}


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str  # OPEN | CLOSED | MERGED
    head: str  # the commit the PR last pointed at
    from_fork: bool
    closed_at: str | None  # ISO 8601, None while open


class GitHub:
    """One sweep's conversation with `gh`. The first failure ends it."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.skipped: str | None = None  # why GitHub was not checked

    def pull_requests(self, branch: str) -> list[PullRequest] | None:
        """Every PR whose head is `branch`, or None if GitHub cannot say."""
        if self.skipped is not None:
            return None
        command = shutil.which(GH)
        if command is None:
            self.skipped = NOT_INSTALLED
            return None
        args = [
            command,
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "all",
            "--limit",
            str(PR_LIMIT),
            "--json",
            "number,state,headRefOid,isCrossRepository,closedAt",
        ]
        try:
            result = subprocess.run(
                args,
                cwd=self.repo,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=TIMEOUT_SECONDS,
                env=_quiet_env(),
            )
        except subprocess.TimeoutExpired:
            self.skipped = f"gh did not answer within {TIMEOUT_SECONDS}s"
            return None
        except OSError as exc:
            self.skipped = f"gh could not run: {exc}"
            return None
        if result.returncode == AUTH_REQUIRED:
            self.skipped = NOT_LOGGED_IN
            return None
        if result.returncode != 0:
            lines = result.stderr.strip().splitlines() or [
                f"exit code {result.returncode}"
            ]
            self.skipped = f"gh failed: {lines[0]}"
            return None
        try:
            return [
                PullRequest(
                    number=int(item["number"]),
                    state=str(item["state"]),
                    head=str(item["headRefOid"]),
                    from_fork=bool(item["isCrossRepository"]),
                    closed_at=item.get("closedAt") or None,
                )
                for item in json.loads(result.stdout)
            ]
        except (ValueError, KeyError, TypeError):
            self.skipped = "gh answered with something warmtree cannot read"
            return None


# The host of a remote URL: scheme://[user@]host[:port]/... or [user@]host:path
_URL_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)", re.IGNORECASE)
_SCP_HOST = re.compile(r"^(?:[^@/]*@)?([^/:]+):")


def on_github(repo: Path) -> bool:
    """Whether any remote of `repo` is hosted on github.com."""
    try:
        listing = git.run(["config", "--get-regexp", r"^remote\..*\.url$"], cwd=repo)
    except git.GitError:
        return False  # no remotes at all
    for line in listing.splitlines():
        url = line.partition(" ")[2]
        match = _URL_HOST.match(url) or _SCP_HOST.match(url)
        if match is None:
            continue
        host = match.group(1).lower()
        if host == "github.com" or host.endswith(".github.com"):
            return True
    return False


def _quiet_env() -> dict[str, str]:
    """The environment with gh's prompts and pager turned off."""
    env = dict(os.environ)
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_PAGER"] = ""
    env["NO_COLOR"] = "1"
    return env
