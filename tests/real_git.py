"""Real git as the oracle: what git itself prints, to check a typed function's answer against.

It runs git with subprocess, not through the library, so a test of a typed function doesn't
check the function against itself. For setting up a repository, use the typed functions."""

import os
import subprocess
from pathlib import Path

from git_client.testing import real_git


def git_output(directory: str | os.PathLike[str], *args: str) -> str:
    """What `git -C <directory> <args>` prints to stdout, stripped of the space and newlines at
    its ends; fails the test if git fails. In English, as the library reads git."""
    result = subprocess.run(
        [real_git(), "-C", os.fspath(Path(directory)), *args],
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_TEXTDOMAINDIR": os.devnull},
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout.decode("utf-8", "surrogateescape").strip(" \t\r\n")
