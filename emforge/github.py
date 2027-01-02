"""Pull requests and workflow runs on GitHub, with `git` and the `gh` command line tool.

`gh` uses its own login, or the token in `GH_TOKEN` (in a workflow).
"""

import json
import re
import subprocess
import time
from pathlib import Path

from . import Error
from .runner import Runner

AUTOMERGE = "automerge"  # the label of pull requests that `emforge automerge` may merge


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
    return _open_ones(runner, root, base, lambda p: p["headRefName"].startswith(("bump/", "migrate/")))


def open_automerges(runner: Runner, root: Path, base: str) -> list[dict]:
    """The same for those with the label `AUTOMERGE`."""
    return _open_ones(runner, root, base, lambda p: AUTOMERGE in {label["name"] for label in p["labels"]})


def _open_ones(runner: Runner, root: Path, base: str, wanted) -> list[dict]:
    fields = "number,title,url,author,headRefName,headRefOid,isDraft,isCrossRepository,labels,mergeable,files,statusCheckRollup"
    cmd = ["gh", "pr", "list", "--state", "open", "--base", base, "--limit", "1000", "--json", fields]
    for attempt in range(6):
        if attempt:
            time.sleep(5)
        found = [p for p in json.loads(_read(runner, root, cmd)) if wanted(p)]
        # (GitHub only finds out whether there is a conflict when asked, and says UNKNOWN until then)
        if all(p["mergeable"] != "UNKNOWN" for p in found):
            break
    return sorted(found, key=lambda p: p["number"])


def tested_packages(runner: Runner, root: Path, workflow: str, since: str, folder: Path) -> None:
    """Download the packages that `workflow` built for the pull requests merged since the git ref `since`.

    Per commit: its pull requests that are not from a fork, and of each the
    last finished run of `workflow` (a file name) on its last commit. The
    artifacts `packages-*` of a run end up in `folder/<run>/<artifact>/<platform>/`.
    The run may have failed (a Mac job that got no machine, one platform):
    what counts is the signature of each package (`signed_by`), and a job
    only signs when all it built passed.
    """
    for commit in _read(runner, root, ["git", "rev-list", f"{since}..HEAD"]).split():
        own = "[.[] | select(.head.repo.full_name == .base.repo.full_name) | .head.sha]"
        for head in json.loads(_read(runner, root, ["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{commit}/pulls", "--jq", own])):
            cmd = ["gh", "run", "list", "--commit", head, "--workflow", workflow, "--status", "completed", "--limit", "1", "--json", "databaseId"]
            for run in json.loads(_read(runner, root, cmd)):
                number = str(run["databaseId"])
                try:
                    runner.run(["gh", "run", "download", number, "--pattern", "packages-*", "--dir", folder / number], cwd=root)
                except Error:  # (a run without packages: nothing to take from it)
                    pass


def signed_by(runner: Runner, root: Path, file: Path, workflow: str) -> bool:
    """Was `file` built by a run of `workflow` in this repo? (the attestation GitHub keeps for it says so)"""
    repo = _read(runner, root, ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()
    try:
        runner.read(["gh", "attestation", "verify", str(file), "--repo", repo, "--signer-workflow", f"{repo}/.github/workflows/{workflow}"], cwd=root)
    except subprocess.CalledProcessError:
        return False
    return True


def failed_runs(runner: Runner, root: Path, workflow: str, since: str) -> list[dict]:
    """The failed runs of `workflow` (a file name) created since `since` (ISO time), oldest first.

    Each as GitHub's API describes it, plus `stranded`: the names of its
    failed jobs that never got a machine (no runner, no step), `other`: those
    that failed on one, and `current`: is it what a person still waits for
    (the last commit of an open pull request, or of its branch for other events)?
    """
    api = "repos/{owner}/{repo}"
    cmd = ["gh", "api", "--method", "GET", f"{api}/actions/workflows/{workflow}/runs", "-f", "status=failure", "-f", f"created=>={since}", "-f", "per_page=100"]
    open_ones = json.loads(_read(runner, root, ["gh", "pr", "list", "--state", "open", "--limit", "1000", "--json", "headRefName,headRefOid"]))
    heads = {(p["headRefName"], p["headRefOid"]) for p in open_ones}
    found = []
    for run in json.loads(_read(runner, root, cmd))["workflow_runs"]:
        jobs = json.loads(_read(runner, root, ["gh", "api", f"{api}/actions/runs/{run['id']}/jobs?per_page=100"]))["jobs"]
        failed = [j for j in jobs if j["conclusion"] in ("failure", "cancelled", "timed_out")]
        stranded = [j["name"] for j in failed if not j["runner_name"] and not j["steps"]]
        if run["event"] == "pull_request":
            current = (run["head_branch"], run["head_sha"]) in heads
        else:
            try:
                tip = runner.read(["gh", "api", f"{api}/branches/{run['head_branch']}", "--jq", ".commit.sha"], cwd=root).strip()
            except subprocess.CalledProcessError:  # (the branch is gone)
                tip = None
            current = tip == run["head_sha"]
        found.append(run | {"stranded": stranded, "other": [j["name"] for j in failed if j["name"] not in stranded], "current": current})
    return sorted(found, key=lambda run: run["id"])


def rerun_failed(runner: Runner, root: Path, run: int) -> None:
    """Run the failed jobs of a run again."""
    runner.run(["gh", "run", "rerun", str(run), "--failed"], cwd=root)


def waits(runner: Runner, root: Path, number: int, bot: str | None) -> dict[int, bool]:
    """The pull requests that pull request `number` waits for -> must their packages be published too?

    They are named in a line `@<bot> wait for #1 #2` (until they are merged)
    or `@<bot> wait for publish of #1 #2` of its description or of a comment,
    written by somebody with write access to the repo or by the bot.
    Deleting the line ends the wait.
    """
    if not bot:
        return {}
    api = "repos/{owner}/{repo}"
    texts = [json.loads(_read(runner, root, ["gh", "api", f"{api}/pulls/{number}"]))]
    texts += json.loads(_read(runner, root, ["gh", "api", f"{api}/issues/{number}/comments?per_page=100"]))
    found = {}
    for text in texts:
        if text["author_association"] in ("OWNER", "MEMBER", "COLLABORATOR") or text["user"]["login"] == bot:
            for publish, numbers in re.findall(rf"(?i)@{re.escape(bot)} wait for( publish of)?((?:[ ,]*#\d+)+)", text["body"] or ""):
                for n in re.findall(r"\d+", numbers):
                    found[int(n)] = found.get(int(n), False) or bool(publish)
    return dict(sorted(found.items()))


def merge_state(runner: Runner, root: Path, number: int) -> dict:
    """`state` (open, closed or merged) and `files` (the paths it changes) of a pull request."""
    api = f"repos/{{owner}}/{{repo}}/pulls/{number}"
    found = json.loads(_read(runner, root, ["gh", "api", api]))
    files = _read(runner, root, ["gh", "api", "--paginate", f"{api}/files?per_page=100", "--jq", ".[].filename"]).split("\n")
    return {"state": "merged" if found["merged"] else found["state"], "files": [f for f in files if f]}


def waiting_ones(runner: Runner, root: Path, base: str, check: str) -> list[dict]:
    """The open pull requests into `base` whose newest commit has the failed check `check`, each with its `run`."""
    found = []
    for pull_request in _open_ones(runner, root, base, lambda p: True):
        for job in pull_request["statusCheckRollup"]:
            if job.get("name") == check and job.get("conclusion") == "FAILURE":
                run = re.search(r"/runs/(\d+)", job.get("detailsUrl") or "")
                found.append(pull_request | {"run": run and int(run[1])})
                break
    return found


def set_label(runner: Runner, root: Path, number: int, label: str, on: bool) -> None:
    """Put a label on a pull request or take it off. The label has to exist in the repository."""
    runner.run(["gh", "pr", "edit", str(number), "--add-label" if on else "--remove-label", label], cwd=root)


def start_checks(runner: Runner, root: Path, base: str, pull_request: dict) -> None:
    """Start the checks of a pull request again, with `base` (main) as it is now.

    `base` is merged into its branch (a new commit, so the workflows of today
    run). If the branch has all of `base` already, its run is started again:
    `gh pr update-branch` does nothing then, and says so with exit code 0.
    """
    compare = f"repos/{{owner}}/{{repo}}/compare/{base}...{pull_request['headRefName']}"
    if int(_read(runner, root, ["gh", "api", compare, "--jq", ".behind_by"])) or not pull_request["run"]:
        runner.run(["gh", "pr", "update-branch", str(pull_request["number"])], cwd=root)
    else:
        runner.run(["gh", "run", "rerun", str(pull_request["run"])], cwd=root)


def file_at(runner: Runner, root: Path, path: str, commit: str) -> str:
    """The text of the file `path` in `commit`."""
    return _read(runner, root, ["gh", "api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{{owner}}/{{repo}}/contents/{path}?ref={commit}"])


def merge(runner: Runner, root: Path, pull_request: dict) -> None:
    """Merge as one commit, only if the branch is still at the commit that was looked at."""
    for attempt in range(3):
        try:
            return runner.run(["gh", "pr", "merge", pull_request["number"], "--squash", "--match-head-commit", pull_request["headRefOid"]], cwd=root)
        except Error:  # (right after another merge GitHub may answer "Base branch was modified")
            if attempt == 2:
                raise
            time.sleep(10)


def close(runner: Runner, root: Path, number: int, comment: str) -> None:
    """Close a pull request; its branch stays."""
    runner.run(["gh", "pr", "close", str(number), "--comment", comment], cwd=root)


def open_pull_request(runner: Runner, root: Path, base: str, branch: str, files: list[Path], title: str, body: str, labels: tuple[str, ...] = ()) -> None:
    """Move the changes of `files` from the checked out `base` to a new branch and open a pull request for it.

    `base` is checked out again at the end, also after an error. A `branch`
    that exists without a pull request (left by a run that failed) is replaced.
    """
    try:
        runner.run(["git", "checkout", "--quiet", "-B", branch], cwd=root)
        runner.run(["git", "add", "--", *files], cwd=root)  # (a new file)
        runner.run(["git", "commit", "--quiet", "-m", title, "--", *files], cwd=root)
        runner.run(["git", "push", "--quiet", "--force", "origin", branch], cwd=root)
        runner.run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body] + (["--label", ",".join(labels)] if labels else []), cwd=root)
    finally:
        runner.run(["git", "checkout", "--quiet", "--force", base], cwd=root)
