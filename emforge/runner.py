"""The one place where emforge touches the outside world.

Everything with an effect (build, upload, git commit/push, pull requests) goes
through `Runner.run`. With `dry_run` the command is recorded and printed
instead of executed, so all logic before it still runs for real. Tests use the
same recorder.
"""

import shlex
import subprocess
import sys


class Runner:
    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self.recorded: list[list[str]] = []

    def read(self, cmd: list[str], cwd=None) -> str:
        """Run a command that only reads. Always executed, returns stdout."""
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout

    def run(self, cmd: list[str], cwd=None) -> None:
        """Run a command that changes something. Skipped in dry-run."""
        cmd = [str(c) for c in cmd]
        self.recorded.append(cmd)
        if self.dry_run:
            print("dry-run:", shlex.join(cmd), file=sys.stderr)
            return
        code = subprocess.run(cmd, cwd=cwd).returncode
        if code != 0:
            raise SystemExit(f"error: command failed with exit code {code}: {shlex.join(cmd)}")
