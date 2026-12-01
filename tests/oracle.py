"""Real git as the oracle: what git itself prints, to check a typed function's answer against.

It runs git with subprocess, not through the library, so a test of a typed function doesn't
check the function against itself. For setting up a repository, use the typed functions."""

import os
import subprocess
from collections.abc import Mapping

from git_client import EnvValue
from git_client.testing import real_git


def git_result(
    directory: str | os.PathLike[str],
    *args: str,
    env: Mapping[str, EnvValue] | None = None,
    input: bytes = b"",
) -> subprocess.CompletedProcess[bytes]:
    """`git -C <directory> <args>`, finished, whatever its exit status, with its stdout and
    stderr: in English, as the library reads git, with `env` (e.g. a client's `env`) added to
    the environment, and `input` on its stdin."""
    added = {name: os.fsdecode(value) for name, value in (env or {}).items()}
    return subprocess.run(
        [real_git(), "-C", os.fspath(directory), *args],
        input=input,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_TEXTDOMAINDIR": os.devnull, **added},
    )


def git_bytes(
    directory: str | os.PathLike[str],
    *args: str,
    env: Mapping[str, EnvValue] | None = None,
    no_is_an_answer: bool = False,
    input: bytes = b"",
) -> bytes:
    """What `git -C <directory> <args>` prints to stdout, as it is; fails the test if git
    fails, unless `no_is_an_answer` and it exits 1, git's no (e.g. `rev-parse --verify
    --quiet` of a name that names nothing). Run as `git_result` runs it."""
    result = git_result(directory, *args, env=env, input=input)
    answers = (0, 1) if no_is_an_answer else (0,)
    assert result.returncode in answers, result.stderr.decode(errors="replace")
    return result.stdout


def git_output(
    directory: str | os.PathLike[str], *args: str, env: Mapping[str, EnvValue] | None = None
) -> str:
    """What `git_bytes` gives, as text, stripped of the space and newlines at its ends."""
    return git_bytes(directory, *args, env=env).decode("utf-8", "surrogateescape").strip(" \t\r\n")
