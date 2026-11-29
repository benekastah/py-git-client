import functools
import os
import re
from collections.abc import Callable, Generator, Iterable
from pathlib import Path
from typing import cast

import pytest
from oracle import git_output

from git_client import (
    CatFile,
    Git,
    PushUpdate,
    ReadOnlyGit,
    add,
    commit,
    config_get,
    decode,
    find_git,
    init,
    parse_revision,
    push,
    repack,
    rev_parse,
    verify_pack,
)
from git_client.testing import RepoTemplates, real_git

# These tests run git itself, rather than a wrapper on PATH, as a project's tests run its tool
# on real_git(): first on PATH, before anything but real_git asks find_git.
os.environ["PATH"] = os.pathsep.join([str(Path(real_git()).parent), os.environ.get("PATH", "")])
find_git.cache_clear()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "needs_git(major, minor, patch=0, reason=...): skip the test with an older git",
    )


def utf8_encodable(value: object) -> object:
    """`value` (a test report, as pytest_report_to_serializable makes it) with each string's
    characters UTF-8 can't encode (e.g. a lone surrogate, from os.fsdecode of a byte that
    isn't UTF-8) escaped: xdist can't send a worker's report with one, and reports its
    INTERNALERROR in place of the test's failure."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        items = cast(dict[object, object], value).items()
        return {key: utf8_encodable(item) for key, item in items}
    if isinstance(value, list):
        return [utf8_encodable(item) for item in cast(list[object], value)]
    if isinstance(value, tuple):
        return tuple(utf8_encodable(item) for item in cast(tuple[object, ...], value))
    return value


@pytest.hookimpl(wrapper=True)
def pytest_report_to_serializable(
    report: pytest.TestReport | pytest.CollectReport,
) -> Generator[None, object, object]:
    return utf8_encodable((yield))


@functools.cache
def _git_version() -> tuple[int, int, int]:
    """The tests' git's version, e.g. (2, 56, 0): "git version 2.56.0.windows.4" too."""
    found = re.match(r"git version (\d+)\.(\d+)\.(\d+)", git_output(".", "version"))
    assert found, "git's version isn't one"
    return int(found[1]), int(found[2]), int(found[3])


@pytest.fixture
def git_version() -> tuple[int, int, int]:
    """The tests' git's version, e.g. (2, 56, 0)."""
    return _git_version()


def pytest_runtest_setup(item: pytest.Item) -> None:
    for mark in item.iter_markers("needs_git"):
        needed: tuple[int, ...] = mark.args
        if _git_version() < needed:
            reason = mark.kwargs.get("reason", "")
            version = ".".join(map(str, needed))
            pytest.skip(f"needs git {version} or newer" + (f": {reason}" if reason else ""))


ALLOW_FILE_PROTOCOL = {"protocol.file.allow": "always"}
"""A client's config for adding a submodule from a file:// URL, which git doesn't let submodules
use by default."""


Changes = Callable[[Git], None]
"""Changes to make_repo's repository, for repo_from: they may add repositories beside it."""


def make_repo(directory: Path) -> None:
    """A repository, `repo`, on main with one commit (a file, `a`)."""
    path = directory / "repo"
    init(Git(directory), str(path))
    (path / "a").write_bytes(b"a\n")
    add(Git(path), ["a"])
    commit(Git(path), "first", quiet=True)


@pytest.fixture
def repo(repo_templates: RepoTemplates, tmp_path: Path) -> Git:
    """A copy of make_repo's repository, for one test, and a client for it."""
    repo_templates.build("repo", make_repo)
    return Git(repo_templates.copy("repo", tmp_path / "copy") / "repo")


@pytest.fixture
def repo_from(repo_templates: RepoTemplates, tmp_path: Path) -> Callable[[str, Changes], Git]:
    """Gives a copy, for one test, of make_repo's repository with `changes` made to it (each
    a template, `name`, built once per session), and a client for it."""

    def copy(name: str, changes: Changes) -> Git:
        def make(directory: Path) -> None:
            make_repo(directory)
            changes(Git(directory / "repo"))

        repo_templates.build(name, make)
        return Git(repo_templates.copy(name, tmp_path / "copy") / "repo")

    return copy


def corrupt_loose_commit(git: Git) -> None:
    """Make the commit at HEAD, a loose object, garbage, as a disk's damage could."""
    commit = rev(git, "HEAD")
    path = Path(git.directory) / ".git" / "objects" / commit[:2] / commit[2:]
    path.chmod(0o644)  # git makes it read-only
    path.write_bytes(b"garbage")


def corrupt_packed_commit(git: Git) -> None:
    """Pack every object, then make the commit at HEAD's data in the pack garbage, past the
    header that says its type and size."""
    commit = rev(git, "HEAD")
    repack(git, all=True, delete=True)
    pack_dir = Path(git.directory) / ".git" / "objects" / "pack"
    (index,) = pack_dir.glob("*.idx")
    [packed] = verify_pack(git, [index])
    (offset,) = (found.offset for found in packed if found.id == commit)
    pack = index.with_suffix(".pack")
    data = bytearray(pack.read_bytes())
    for i in range(offset + 3, offset + 12):
        data[i] ^= 0xFF
    pack.chmod(0o644)
    pack.write_bytes(bytes(data))


@pytest.fixture(params=[corrupt_loose_commit, corrupt_packed_commit])
def damaged_repo(request: pytest.FixtureRequest, repo_from: Callable[[str, Changes], Git]) -> Git:
    """make_repo's repository with its commit's object corrupt: loose, or in a pack."""
    corrupt: Changes = request.param
    return repo_from(corrupt.__name__, corrupt)


def rev(git: ReadOnlyGit, name: str) -> str:
    """The id of the object `name` (git's syntax, e.g. "main~1") names, as `rev_parse` finds
    `parse_revision`'s object: fails the test if none."""
    [found] = rev_parse(git, parse_revision(name))
    assert found is not None, f"{name} names nothing"
    return found


def config_value(git: ReadOnlyGit, key: str) -> str:
    """`key`'s value (its last, as git reads one), from `config_get`: fails the test if it
    isn't set."""
    value = config_get(git, key)[key]
    assert value is not None, f"{key} isn't set"
    return value


def read_blob(git: ReadOnlyGit, object_id: str) -> bytes:
    """The content of the blob `object_id` names, from a CatFile."""
    with CatFile(git) as cat_file:
        return cat_file.read(object_id, "blob")[1]


def blob_text(git: ReadOnlyGit, name: str) -> str:
    """The text of the blob `name` names (e.g. "HEAD:a"), decoded as `decode` does."""
    return decode(read_blob(git, rev(git, name)))


def pushed(
    git: Git, remote: str, updates: Iterable[PushUpdate], *, set_upstream: bool = False
) -> None:
    """`push`, for setting up a test: fails the test unless git made every update (`push`
    raises for a rejection, but reports a failure such as a hook's refusal)."""
    result = push(git, remote, updates, set_upstream=set_upstream)
    assert result.returncode == 0, result.stderr


def object_type(git: ReadOnlyGit, name: str) -> str:
    """The type of the object `name` names (e.g. "tag"), from a CatFile: fails the test if none."""
    with CatFile(git) as cat_file:
        info = cat_file.info(name)
    assert info is not None, f"{name} names nothing"
    return info.type
