"""Pull requests on GitHub, with `git` and the `gh` command line tool.

`gh` uses its own login, or the token in `GH_TOKEN` (in a workflow).
"""

import json
import subprocess
from pathlib import Path

from . import Error
from .runner import Runner


def _read(runner: Runner, root: Path, cmd: list[str]) -> str:
    try:
        return runner.read(cmd, cwd=root)
    except FileNotFoundError:
        raise Error(f"error: {cmd[0]} is not installed; it is needed for pull requests")
    except subprocess.CalledProcessError as error:
        raise Error(f"error: {' '.join(cmd)} failed: {error.stderr.strip()}")


def default_branch(runner: Runner, root: Path) -> str:
    """The default branch of the repo; fails unless it is checked out without changes."""
    default = json.loads(_read(runner, root, ["gh", "repo", "view", "--json", "defaultBranchRef"]))["defaultBranchRef"]["name"]
    current = _read(runner, root, ["git", "branch", "--show-current"]).strip()
    if current != default:
        raise Error(f"error: pull requests are made from {default}, but {current or 'no branch'} is checked out; run `git switch {default}`")
    if _read(runner, root, ["git", "status", "--porcelain", "--untracked-files=no"]):
        raise Error("error: the working tree has changes; commit them or run `git stash`")
    return default


def pull_requests(runner: Runner, root: Path) -> dict[str, str]:
    """Head branch -> "#<number>, <state>" of every pull request (open, merged, closed), without those from forks."""
    cmd = ["gh", "pr", "list", "--state", "all", "--limit", "10000", "--json", "number,state,headRefName,isCrossRepository"]
    found = json.loads(_read(runner, root, cmd))
    return {p["headRefName"]: f"#{p['number']}, {p['state'].lower()}" for p in found if not p["isCrossRepository"]}


def open_pull_request(runner: Runner, root: Path, base: str, branch: str, files: list[Path], title: str, body: str) -> None:
    """Move the changes of `files` from the checked out `base` to a new branch and open a pull request for it.

    `base` is checked out again at the end, also after an error. A `branch`
    that exists without a pull request (left by a run that failed) is replaced.
    """
    try:
        runner.run(["git", "checkout", "--quiet", "-B", branch], cwd=root)
        runner.run(["git", "commit", "--quiet", "-m", title, "--", *files], cwd=root)
        runner.run(["git", "push", "--quiet", "--force", "origin", branch], cwd=root)
        runner.run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body], cwd=root)
    finally:
        runner.run(["git", "checkout", "--quiet", "--force", base], cwd=root)
