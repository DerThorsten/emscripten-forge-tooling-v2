"""Pull requests on GitHub, with `git` and the `gh` command line tool.

`gh` uses its own login, or the token in `GH_TOKEN` (in a workflow).
"""

import json
import subprocess
import time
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


def open_bumps(runner: Runner, root: Path, base: str) -> list[dict]:
    """The open pull requests into `base` from a branch bump/... or migrate/..., oldest first, as `gh` describes them."""
    fields = "number,title,url,author,headRefName,headRefOid,isDraft,mergeable,body,files,statusCheckRollup"
    cmd = ["gh", "pr", "list", "--state", "open", "--base", base, "--limit", "1000", "--json", fields]
    for attempt in range(6):
        if attempt:
            time.sleep(5)
        found = [p for p in json.loads(_read(runner, root, cmd)) if p["headRefName"].startswith(("bump/", "migrate/"))]
        # (GitHub only finds out whether there is a conflict when asked, and says UNKNOWN until then)
        if all(p["mergeable"] != "UNKNOWN" for p in found):
            break
    return sorted(found, key=lambda p: p["number"])


def committers(runner: Runner, root: Path, number: int) -> set[str]:
    """The logins of all authors and committers of a pull request's commits; "unknown" for one without an account."""
    pages = _read(runner, root, ["gh", "api", "--paginate", "--slurp", f"repos/{{owner}}/{{repo}}/pulls/{number}/commits?per_page=100"])
    commits = [commit for page in json.loads(pages) for commit in page]
    return {(commit[role] or {}).get("login", "unknown") for commit in commits for role in ("author", "committer")}


def file_at(runner: Runner, root: Path, path: str, commit: str) -> str:
    """The text of the file `path` in `commit`."""
    return _read(runner, root, ["gh", "api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{{owner}}/{{repo}}/contents/{path}?ref={commit}"])


def merge(runner: Runner, root: Path, pull_request: dict) -> None:
    """Merge by rebase, only if the branch is still at the commit that was looked at."""
    for attempt in range(3):
        try:
            return runner.run(["gh", "pr", "merge", pull_request["number"], "--rebase", "--match-head-commit", pull_request["headRefOid"]], cwd=root)
        except Error:  # (right after another merge GitHub may answer "Base branch was modified")
            if attempt == 2:
                raise
            time.sleep(10)


def close(runner: Runner, root: Path, number: int, comment: str) -> None:
    """Close a pull request; its branch stays."""
    runner.run(["gh", "pr", "close", str(number), "--comment", comment], cwd=root)


def open_pull_request(runner: Runner, root: Path, base: str, branch: str, files: list[Path], title: str, body: str, label: str | None = None) -> None:
    """Move the changes of `files` from the checked out `base` to a new branch and open a pull request for it.

    `base` is checked out again at the end, also after an error. A `branch`
    that exists without a pull request (left by a run that failed) is replaced.
    """
    try:
        runner.run(["git", "checkout", "--quiet", "-B", branch], cwd=root)
        runner.run(["git", "commit", "--quiet", "-m", title, "--", *files], cwd=root)
        runner.run(["git", "push", "--quiet", "--force", "origin", branch], cwd=root)
        runner.run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body] + (["--label", label] if label else []), cwd=root)
    finally:
        runner.run(["git", "checkout", "--quiet", "--force", base], cwd=root)
