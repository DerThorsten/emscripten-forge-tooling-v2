"""The one place where emforge touches the outside world.

Everything with an effect (build, upload, git commit/push, pull requests,
downloads, deleting local files) goes through a `Runner`. With `dry_run` the
command is recorded and printed
instead of executed, so all logic before it still runs for real. Tests use the
same recorder.
"""

import os
import shlex
import subprocess
import sys
import urllib.request

from . import Error


def open_url(url: str, timeout: float | None = None):
    # (prefix.dev answers 403 to Python's default User-Agent)
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "emforge"}), timeout=timeout)


class Runner:
    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self.recorded: list[list[str]] = []

    def read(self, cmd: list[str], cwd=None) -> str:
        """Run a command that only reads. Always executed, returns stdout."""
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout

    def download(self, url: str, path) -> None:
        """Save `url` as the file `path`. Skipped in dry-run."""
        self.recorded.append(["download", url, str(path)])
        if self.dry_run:
            print("dry-run: download", url, file=sys.stderr)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open_url(url) as response:
            path.write_bytes(response.read())

    def remove(self, path) -> None:
        """Delete the local file `path`. Skipped in dry-run."""
        self.recorded.append(["remove", str(path)])
        if self.dry_run:
            print("dry-run: remove", path, file=sys.stderr)
            return
        path.unlink()

    def run(self, cmd: list[str], cwd=None, log=None) -> None:
        """Run a command that changes something. Skipped in dry-run.

        With `log` (a path) all the command prints is also written to that
        file, and shown on stderr.
        """
        cmd = [str(c) for c in cmd]
        self.recorded.append(cmd)
        if self.dry_run:
            print("dry-run:", shlex.join(cmd), file=sys.stderr)
            return
        # rattler-build: log lines without boxes and colours, easy to grep and
        # short for an agent to read (set the variable yourself for another style)
        env = {"RATTLER_BUILD_LOG_STYLE": "plain"} | os.environ
        if log is None:
            # (its output goes to stderr: stdout is for our result, `--json`)
            code = subprocess.run(cmd, cwd=cwd, env=env, stdout=2).returncode
        else:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "w") as file, subprocess.Popen(
                cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
            ) as process:
                for line in process.stdout:
                    sys.stderr.write(line)
                    file.write(line)
            code = process.returncode
        if code != 0:
            raise Error(f"error: command failed with exit code {code}: {shlex.join(cmd)}")
