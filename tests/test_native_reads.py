"""The client's backend (Backend): which reads libgit2 answers in-process, where it detects
that git must answer instead, and what each backend does then."""

import os
from collections.abc import Iterator, Mapping
from pathlib import Path

import pygit2
import pytest
from conftest import rev

from git_client import (
    Backend,
    CatFile,
    EnvValue,
    Git,
    GitError,
    NeedsGitError,
    NotARepositoryError,
    PerformanceRecorder,
    ReadOnlyGit,
    RefUpdate,
    UnknownRevisionError,
    clone,
    encode,
    hash_object,
    init,
    mktree,
    native,
    pack_refs,
    repack,
    replace,
    replace_delete,
    rev_parse,
    tag,
    update_ref,
)
from git_client.config_file import ConfigSet
from git_client.testing import FakeGit, GitCall

_MISSING = "1" * 40


def blob(git: Git, text: str) -> str:
    [found] = hash_object(git, [encode(text)], write=True)
    return found


def test_smart_reads_full_object_ids_without_processes(repo: Git, git_calls: list[GitCall]) -> None:
    commit, tree = rev(repo, "HEAD"), rev(repo, "HEAD^{tree}")
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected_info = objects.info(commit)
        expected_tree = objects.read(tree)
    git_calls.clear()

    for client in (repo, repo.read_only()):
        assert rev_parse(client, commit, _MISSING) == [commit, None]
        with CatFile(client) as objects:
            assert objects.info(commit) == expected_info
            assert objects.info(_MISSING) is None
            assert objects.verify(f"{commit}^{{tree}}") == tree
            assert objects.read(commit, "tree") == expected_tree
            with pytest.raises(UnknownRevisionError, match=f"bad revision '{_MISSING}'"):
                objects.verify(_MISSING)
            with pytest.raises(UnknownRevisionError):
                objects.read(_MISSING)
    assert not git_calls


def test_git_backend_runs_git_for_every_read(repo: Git, git_calls: list[GitCall]) -> None:
    commit = rev(repo, "HEAD")
    git_calls.clear()
    client = Git(repo.directory, backend=Backend.GIT)
    assert rev_parse(client, commit)[0] == commit
    assert rev_parse(client.read_only(), commit)[0] == commit
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]] * 2


def test_read_only_keeps_the_backend(repo: Git) -> None:
    assert Git(repo.directory, backend=Backend.LIBGIT2).read_only().backend is Backend.LIBGIT2
    assert repo.backend is Backend.SMART


def test_fake_git_reads_through_git() -> None:
    fake = FakeGit()
    assert fake.backend is Backend.GIT
    assert fake.read_only().backend is Backend.GIT


@pytest.mark.parametrize("backend", list(Backend))
def test_names_other_than_full_ids_run_git_with_any_backend(
    repo: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    commit = rev(repo, "HEAD")
    git_calls.clear()
    assert rev_parse(Git(repo.directory, backend=backend), "HEAD")[0] == commit
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]]


def test_client_environment_override_falls_back_or_raises(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    commit = rev(repo, "HEAD")
    git_dir = Path(repo.directory) / ".git"
    git_calls.clear()
    assert rev_parse(ReadOnlyGit(tmp_path, git_dir=git_dir), commit)[0] == commit
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]]
    strict = ReadOnlyGit(tmp_path, git_dir=git_dir, backend=Backend.LIBGIT2)
    with pytest.raises(NeedsGitError, match="client's environment sets GIT_DIR"):
        rev_parse(strict, commit)


def test_process_environment_override_falls_back(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    commit = rev(repo, "HEAD")
    monkeypatch.setenv("GIT_DIR", os.fspath(Path(repo.directory) / ".git"))
    git_calls.clear()
    assert rev_parse(ReadOnlyGit(tmp_path), commit)[0] == commit
    assert len(git_calls) == 1
    with pytest.raises(NeedsGitError, match="environment sets GIT_DIR"):
        rev_parse(ReadOnlyGit(tmp_path, backend=Backend.LIBGIT2), commit)


def test_home_changed_since_libgit2_started_falls_back(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = rev(repo, "HEAD")
    rev_parse(repo, commit)  # libgit2 has started
    monkeypatch.setenv("HOME", os.fspath(tmp_path))
    with pytest.raises(NeedsGitError, match="HOME"):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), commit)


@pytest.fixture
def xdg_config(tmp_path: Path) -> Iterator[None]:
    """A config file where libgit2 looks for the XDG one, which git doesn't read under
    GIT_CONFIG_GLOBAL (as the tests run)."""
    (tmp_path / "xdg").mkdir()
    (tmp_path / "xdg" / "config").write_text("[user]\n\tname = XDG\n", encoding="utf-8")
    level = pygit2.enums.ConfigLevel.XDG
    searched = pygit2.settings.search_path[level]
    pygit2.settings.search_path[level] = os.fspath(tmp_path / "xdg")
    try:
        yield
    finally:
        pygit2.settings.search_path[level] = searched


@pytest.mark.usefixtures("xdg_config")
def test_xdg_config_under_global_config_falls_back(repo: Git) -> None:
    with pytest.raises(NeedsGitError, match="XDG"):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2), _MISSING)


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.LIBGIT2])
def test_replace_refs_fall_back_or_raise(
    repo: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    original, replacement = blob(repo, "original"), blob(repo, "replacement")
    replace(repo, original, replacement)
    client = Git(repo.directory, backend=backend)
    git_calls.clear()
    with CatFile(client) as objects:
        if backend is Backend.LIBGIT2:
            with pytest.raises(NeedsGitError, match="replace refs"):
                objects.read(original)
        else:
            assert objects.read(original) == ("blob", b"replacement")
            assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]


def test_replace_ref_uses_git_even_when_added_after_an_in_process_read(
    repo: Git, git_calls: list[GitCall]
) -> None:
    original, replacement = blob(repo, "original"), blob(repo, "replacement")
    with CatFile(repo) as objects:
        assert objects.read(original) == ("blob", b"original")
        replace(repo, original, replacement)
        git_calls.clear()
        assert objects.read(original) == ("blob", b"replacement")
        assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]
        replace_delete(repo, [original])
        assert objects.read(original) == ("blob", b"replacement")
        objects.close()
        assert objects.read(original) == ("blob", b"original")


def test_an_in_process_read_sees_what_git_wrote_before_it(
    repo: Git, git_calls: list[GitCall]
) -> None:
    new = blob(repo, "new")
    assert rev_parse(repo, new) == [new]  # a loose object
    with CatFile(repo) as objects:
        assert objects.read(new) == ("blob", b"new")
        repack(repo, all=True, delete=True)  # packed, and the loose one deleted
        pack_refs(repo, all=True)
        newer = blob(repo, "newer")
        git_calls.clear()
        assert rev_parse(repo, new, newer) == [new, newer]
        assert objects.read(new) == ("blob", b"new")
        assert objects.read(newer) == ("blob", b"newer")
    assert not git_calls


def test_rev_parse_opens_the_repository_once_for_all_its_full_ids(
    repo: Git, monkeypatch: pytest.MonkeyPatch, git_calls: list[GitCall]
) -> None:
    ids = [rev(repo, "HEAD"), rev(repo, "HEAD^{tree}"), _MISSING]
    opened: list[str] = []
    open_repository = native.open_repository

    def counted(directory: str, env: Mapping[str, str | bytes]) -> pygit2.Repository:
        opened.append(directory)
        return open_repository(directory, env)

    monkeypatch.setattr(native, "open_repository", counted)
    git_calls.clear()
    assert rev_parse(repo, *ids) == [*ids[:2], None]
    assert len(opened) == 1
    assert not git_calls


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.LIBGIT2])
def test_what_libgit2_fails_at_is_gits_to_answer(repo: Git, backend: Backend) -> None:
    commit = rev(repo, "HEAD")
    pack_refs(repo, all=True)
    with (Path(repo.directory) / ".git" / "packed-refs").open("a", encoding="utf-8") as file:
        file.write("not a ref\n")
    client = Git(repo.directory, backend=backend)
    if backend is Backend.LIBGIT2:
        with pytest.raises(NeedsGitError, match="corrupted packed references"):
            rev_parse(client, commit)
    else:
        with pytest.raises(GitError, match="unexpected line in .*packed-refs"):
            rev_parse(client, commit)


@pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_CONFIG_GLOBAL", "HOME"])
def test_what_a_git_subclass_adds_to_the_environment_is_seen(
    repo: Git, tmp_path: Path, git_calls: list[GitCall], variable: str
) -> None:
    commit = rev(repo, "HEAD")
    (tmp_path / "empty.gitconfig").touch()
    value = os.fspath(
        {
            "GIT_DIR": Path(repo.directory) / ".git",
            "GIT_CONFIG_GLOBAL": tmp_path / "empty.gitconfig",
            "HOME": tmp_path,
        }[variable]
    )

    class Adding(Git):
        def environment(
            self, env: Mapping[str, EnvValue] | None = None, *, english: bool = False
        ) -> dict[str, str]:
            return {**super().environment(env, english=english), variable: value}

    directory = tmp_path if variable == "GIT_DIR" else repo.directory
    with pytest.raises(NeedsGitError, match=f"client's environment sets {variable}"):
        rev_parse(Adding(directory, backend=Backend.LIBGIT2), commit)
    git_calls.clear()
    assert rev_parse(Adding(directory), commit) == [commit]
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-check"]]


def test_a_read_libgit2_refuses_is_not_recorded_as_its(repo: Git) -> None:
    original, replacement = blob(repo, "original"), blob(repo, "replacement")
    replace(repo, original, replacement)
    recorder = PerformanceRecorder()
    with pytest.raises(NeedsGitError):
        rev_parse(Git(repo.directory, backend=Backend.LIBGIT2, performance=recorder), original)
    assert recorder.events == ()


def test_a_timeout_bounds_git_alone(repo: Git, git_calls: list[GitCall]) -> None:
    commit = rev(repo, "HEAD")
    git_calls.clear()
    assert rev_parse(Git(repo.directory, timeout=10), commit, timeout=10)[0] == commit
    assert not git_calls


def test_hex_named_ref_is_left_to_git(repo: Git, git_calls: list[GitCall]) -> None:
    commit = rev(repo, "HEAD")
    tag(repo, commit)
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as objects:
        expected = objects.info(commit)
    assert expected is not None
    git_calls.clear()
    with CatFile(repo) as objects:
        assert objects.info(commit) == expected
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]


def test_a_directory_that_is_not_one_is_left_to_git(repo: Git) -> None:
    commit = rev(repo, "HEAD")
    with pytest.raises(NotARepositoryError):
        rev_parse(ReadOnlyGit(Path(repo.directory) / "a"), commit)
    with pytest.raises(NeedsGitError, match="isn't a directory"):
        rev_parse(ReadOnlyGit(Path(repo.directory) / "a", backend=Backend.LIBGIT2), commit)


def test_broken_config_is_left_to_git(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = rev(repo, "HEAD")
    config_path = tmp_path / "broken.gitconfig"
    config_path.write_text("[section\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.fspath(config_path))
    with pytest.raises(GitError, match="bad config"):
        rev_parse(ReadOnlyGit(repo.directory), commit)
    with pytest.raises(NeedsGitError, match="can't open the repository"):
        rev_parse(ReadOnlyGit(repo.directory, backend=Backend.LIBGIT2), commit)


def test_partial_clone_is_left_to_git(repo: Git, tmp_path: Path) -> None:
    repo.write_configs(ConfigSet("uploadpack.allowFilter", "true"))
    clone(
        repo, f"file://{Path(repo.directory).as_posix()}", tmp_path / "partial", filter="blob:none"
    )
    with pytest.raises(NeedsGitError, match="partial"):
        rev_parse(Git(tmp_path / "partial", backend=Backend.LIBGIT2), _MISSING)


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"object_format": "sha256"}, "object.?format"),
        pytest.param({"ref_format": "reftable"}, "refstorage", marks=pytest.mark.needs_git(2, 45)),
    ],
)
def test_repositories_libgit2_reads_unlike_git_are_left_to_git(
    repo: Git, tmp_path: Path, options: dict[str, str], reason: str
) -> None:
    init(repo, tmp_path / "other", **options)  # pyright: ignore[reportArgumentType]
    with pytest.raises(NeedsGitError, match=reason):
        rev_parse(Git(tmp_path / "other", backend=Backend.LIBGIT2), _MISSING)
    assert rev_parse(Git(tmp_path / "other"), _MISSING) == [None]


def test_peeled_tree_with_packed_replacement_uses_git(repo: Git, git_calls: list[GitCall]) -> None:
    commit, tree = rev(repo, "HEAD"), rev(repo, "HEAD^{tree}")
    [empty] = mktree(repo, [[]])
    replace(repo, tree, empty)
    pack_refs(repo, all=True)
    git_calls.clear()
    with CatFile(repo) as objects:
        assert objects.read(commit, "tree") == ("tree", b"")
    assert [call[:2] for call in git_calls] == [["cat-file", "--batch-command"]]


def test_packed_uppercase_replacement_is_left_to_git(repo: Git) -> None:
    original, replacement = blob(repo, "original"), blob(repo, "replacement")
    update_ref(repo, [RefUpdate(f"refs/replace/{original.upper()}", replacement)])
    pack_refs(repo, all=True)
    with CatFile(repo) as objects:
        assert objects.read(original) == ("blob", b"replacement")


@pytest.mark.parametrize("kind", ["commit", "tag"])
def test_type_suffix_requires_a_parseable_object(repo: Git, kind: str) -> None:
    [invalid] = hash_object(repo, [b"bad"], type=kind, literally=True, write=True)
    name = f"{invalid}^{{{kind}}}"
    assert rev_parse(Git(repo.directory, backend=Backend.GIT), name)[0] is None
    assert rev_parse(repo, name)[0] is None


def test_in_process_reads_count_as_reads_and_fallback_also_counts_as_a_process(
    repo: Git,
) -> None:
    commit = rev(repo, "HEAD")
    recorder = PerformanceRecorder()
    reader = ReadOnlyGit(repo.directory, performance=recorder)
    assert rev_parse(reader, commit)[0] == commit
    assert rev_parse(reader, "HEAD")[0] == commit
    assert [event.kind for event in recorder.events] == ["read", "read", "process"]
