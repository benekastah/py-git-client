import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import rev
from oracle import git_output

from git_client import (
    Arg,
    Backend,
    BlameRequest,
    CatFile,
    CommitPatches,
    ConfigSet,
    DiffPatch,
    Git,
    GitCache,
    IndexPath,
    Patch,
    ReadOnlyGit,
    Revisions,
    add,
    blame,
    commit,
    config_get,
    config_list,
    diff_tree,
    for_each_ref,
    format_patch,
    patch_id,
    rev_parse,
)
from git_client import clone as clone_repo
from git_client.testing import FakeGit, GitCall

# What runs a command of the caller's, or writes: a Git's alone.
_GITS_OWN = (
    "run",
    "run_bytes",
    "ok",
    "succeeds",
    "passthrough",
    "process",
    "popen",
    "command",
    "environment",
    "write_configs",
)


def test_a_read_only_client_offers_no_command_of_the_callers(repo: Git) -> None:
    for reader in (ReadOnlyGit(repo.directory), repo.read_only(), FakeGit().read_only()):
        assert not isinstance(reader, Git)
        assert [name for name in _GITS_OWN if hasattr(reader, name)] == []


@pytest.fixture(params=["ReadOnlyGit", "read_only", "Git"])
def client(request: pytest.FixtureRequest, repo: Git) -> ReadOnlyGit:
    """Each client a function that only reads is given: a ReadOnlyGit, a Git's read_only(),
    and a Git."""
    if request.param == "ReadOnlyGit":
        return ReadOnlyGit(repo.directory)
    return repo.read_only() if request.param == "read_only" else Git(repo.directory)


def typed_reads(git: ReadOnlyGit, repo: Git) -> None:
    """Every read a ReadOnlyGit offers, through `git`, each as `repo`'s git answers it."""
    head = rev(repo, "HEAD")
    assert rev_parse(git, "HEAD")[0] == head
    ident = git_output(repo.directory, "var", "GIT_AUTHOR_IDENT").rsplit(" ", 2)[0]  # but its time
    assert (git.var("GIT_AUTHOR_IDENT") or "").rsplit(" ", 2)[0] == ident
    assert (git.prefix(), git.cdup(), git.object_id_length()) == ("", "", 40)
    assert (rev_parse(git, git_dir=True), rev_parse(git, git_common_dir=True)) == (
        rev_parse(repo, git_dir=True),
        rev_parse(repo, git_common_dir=True),
    )
    assert rev_parse(git, git_path=["HEAD"]) == rev_parse(repo, git_path=["HEAD"])
    assert rev_parse(git, "HEAD", symbolic_full_name=True) == ["refs/heads/main"]
    assert for_each_ref(git)["refs/heads/main"].object == head
    assert config_list(git) == config_list(repo)
    with CatFile(git) as cat_file:
        assert cat_file.resolve("HEAD") == head


def test_every_typed_read_takes_any_client(client: ReadOnlyGit, repo: Git) -> None:
    typed_reads(client, repo)


class CountingGit(Git):
    """A tool's own Git, whose `_process` and `_popen` note each command, as one that times
    them would."""

    def __init__(self, directory: str) -> None:
        super().__init__(directory, backend=Backend.GIT)
        self.started: list[list[str]] = []

    def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.started.append([os.fsdecode(arg) for arg in args])
        return super()._process(*args, **kwargs)

    def _popen(self, *args: Arg, **kwargs: Any) -> subprocess.Popen[bytes]:
        self.started.append([os.fsdecode(arg) for arg in args])
        return super()._popen(*args, **kwargs)


def test_a_git_subclass_sees_every_process_its_typed_reads_start(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = CountingGit(repo.directory)  # Backend.GIT: every read a process

    rev_parse(git, "HEAD")
    git.var("GIT_AUTHOR_IDENT")
    git.prefix()
    rev_parse(git, git_dir=True)
    rev_parse(git, git_path=["HEAD"])
    rev_parse(git, "HEAD", symbolic_full_name=True)
    for_each_ref(git)
    config_list(git)
    with CatFile(git) as cat_file:
        cat_file.resolve("HEAD")

    assert git.started == git_calls
    assert {args[0] for args in git_calls} == {
        "cat-file",
        "var",
        "rev-parse",
        "for-each-ref",
        "config",
    }


def test_a_subclass_read_only_one_is_a_plain_read_only_git(repo: Git) -> None:
    git = CountingGit(repo.directory)

    reader = git.read_only()
    rev_parse(reader, "HEAD")

    assert type(reader) is ReadOnlyGit
    assert git.started == []  # a client of its own


def test_a_clients_read_only_one_has_its_settings_and_answers(
    repo: Git, git_calls: list[GitCall]
) -> None:
    def stopping() -> bool:
        return False

    git = Git(
        repo.directory,
        timeout=9,
        stopping=stopping,
        config={"x.y": "z"},
        process_groups=False,
        cache=GitCache(),
        object_id_length=64,
    )
    git.prefix()
    started = len(git_calls)

    reader = git.read_only()

    settings = (
        "directory",
        "program",
        "timeout",
        "stopping",
        "process_groups",
        "cache",
    )
    assert [getattr(reader, name) for name in settings] == [getattr(git, name) for name in settings]
    assert (reader.prefix(), reader.cdup(), reader.object_id_length()) == ("", "", 64)
    assert len(git_calls) == started  # the client's answers
    assert reader.read_only() is reader
    assert config_get(reader, "x.y") == {"x.y": "z"}


def files(directory: Path) -> dict[Path, bytes]:
    """Every file under `directory` (the repository's and its worktree's), with its content."""
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def python_command(script: Path, *args: Path) -> str:
    """A command line for git to run through its shell: `script`, with Python."""
    return " ".join(f'"{path.as_posix()}"' for path in (Path(sys.executable), script, *args))


@pytest.fixture
def fsmonitor(repo: Git, tmp_path: Path) -> Path:
    """repo with a core.fsmonitor hook, a program that git runs as it reads the index, to ask
    what changed (which could write anything): it makes the file this returns, and says
    everything may have."""
    ran = tmp_path / "fsmonitor-ran"
    script = tmp_path / "fsmonitor.py"
    script.write_text(
        "import sys\nopen(sys.argv[1], 'w').close()\nsys.stdout.write('\\0/\\0')\n",
        encoding="utf-8",
    )
    repo.write_configs(ConfigSet("core.fsmonitor", python_command(script, ran)))
    return ran


def test_a_read_only_clients_names_from_the_index_run_no_fsmonitor(
    repo: Git, fsmonitor: Path
) -> None:
    reader = ReadOnlyGit(repo.directory)
    blob = rev(repo, ":a")
    fsmonitor.unlink()

    assert rev_parse(reader, IndexPath("a"))[0] == blob
    with CatFile(reader) as cat_file:
        assert cat_file.resolve(IndexPath("a")) == blob
    assert not fsmonitor.exists()

    rev_parse(Git(repo.directory), IndexPath("a"))
    assert fsmonitor.exists()


def test_a_read_only_clients_diffs_and_blame_run_no_textconv(repo: Git, tmp_path: Path) -> None:
    # A textconv the repository's config names, for a file its .gitattributes marks: a
    # program git runs to turn the file into text as it diffs or blames it.
    ran = tmp_path / "textconv-ran"
    script = tmp_path / "textconv.py"
    script.write_text(
        "import sys\nopen(sys.argv[1], 'w').close()\n"
        "sys.stdout.write(open(sys.argv[2], encoding='utf-8').read())\n",
        encoding="utf-8",
    )
    (Path(repo.directory) / ".gitattributes").write_text("a diff=evil\n", encoding="utf-8")
    (Path(repo.directory) / "a").write_bytes(b"b\n")
    add(repo, [".gitattributes", "a"])
    commit(repo, "second", quiet=True)
    repo.write_configs(ConfigSet("diff.evil.textconv", python_command(script, ran)))
    reader = ReadOnlyGit(repo.directory)

    blame(reader, [BlameRequest("a", "HEAD")])
    patch_id(reader, [CommitPatches(Revisions("HEAD")), DiffPatch("HEAD")])
    diff_tree(reader, ["HEAD"], output=Patch())
    format_patch(reader, Revisions("HEAD"))
    assert not ran.exists()

    git_output(repo.directory, "blame", "HEAD", "--", "a")
    assert ran.exists()


# 2.45, or 2.39.4 to 2.44.1: older git ignores GIT_NO_LAZY_FETCH, and fetches.
@pytest.mark.needs_git(2, 45, reason="for GIT_NO_LAZY_FETCH")
def test_in_a_partial_clone_a_read_only_client_fetches_no_missing_object(repo: Git) -> None:
    origin = Path(repo.directory)
    repo.write_configs(ConfigSet("uploadpack.allowFilter", "true"))
    blob = rev(repo, "HEAD:a")
    clone = origin.parent / "clone"
    url = origin.as_uri()
    clone_repo(Git(origin.parent), url, "clone", no_checkout=True, filter="blob:none")
    before = files(clone)

    assert rev_parse(ReadOnlyGit(clone), blob)[0] is None

    assert files(clone) == before
    assert rev_parse(Git(clone), blob)[0] == blob  # which a Git fetches
