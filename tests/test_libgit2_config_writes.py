"""Git.write_configs' sets and unsets of the repository's own config through libgit2: made
in-process as git makes them, and the cases git makes instead (Backend.SMART) or that raise
(Backend.LIBGIT2). Each is checked against what git makes of the same change in a copy of the
repository, read back by git itself (tests/oracle.py)."""

import os
import shutil
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from oracle import git_bytes, git_output

from git_client import (
    Backend,
    ConfigAdd,
    ConfigChange,
    ConfigLockedError,
    ConfigRenameSection,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
    Git,
    NeedsGitError,
    native,
    worktree_add,
)
from git_client.testing import GitCall

IN_PROCESS = [Backend.SMART, Backend.LIBGIT2]

# Values git and libgit2 quote or escape (or don't), each read back as written.
SPECIAL = (
    "",
    " lead",
    "trail ",
    "  ",
    "a;b",
    "a#b",
    'say "hi"',
    "back\\slash",
    "two\nlines",
    "\ttab",
    "back\bspace",
    "café",
)


def config_file(git: Git) -> Path:
    """The repository's own config file (a main worktree's)."""
    return Path(git.directory) / ".git" / "config"


def local_entries(git: Git) -> bytes:
    """The repository's own config file's entries, as git reads them."""
    return git_bytes(git.directory, "config", "--local", "--list", "-z")


def twin(repo: Git, tmp_path: Path) -> Git:
    """A copy of `repo` as it is now, with a client whose backend is git, to make the same
    changes in."""
    copy = tmp_path / "twin"
    shutil.copytree(repo.directory, copy, symlinks=True)
    return Git(copy, backend=Backend.GIT)


def outcome(git: Git, *changes: ConfigChange) -> object:
    """What write_configs gives, or the type of what it raises (and git's exit status)."""
    try:
        return git.write_configs(*changes)
    except Exception as error:  # noqa: BLE001  # compared with git's
        return type(error), getattr(error, "returncode", None)


@pytest.fixture
def configured(repo: Git) -> Git:
    """repo, with keys for the changes below to change, set by git."""
    Git(repo.directory, backend=Backend.GIT).write_configs(
        ConfigSet("existing.key", "old"),
        ConfigSet("existing.same", "same"),
        ConfigSet("existing.gone", "x"),
        ConfigAdd("existing.many", "1"),
        ConfigAdd("existing.many", "2"),
        ConfigSet("existing.one", "1"),
        ConfigAdd("existing.twice", "x"),
        ConfigAdd("existing.twice", "x"),
        ConfigSet("branch.Sub.key", "v"),
    )
    # newline="\n" so the file's line endings are git's \n on every system (text mode would
    # write \r\n on Windows, which the CRLF test below would make \r\r\n, a line git refuses).
    with config_file(repo).open("a", encoding="utf-8", newline="\n") as config:
        config.write("[existing]\n\tbare\n\tflag\n")  # keys with no value
    return repo


@pytest.mark.parametrize("backend", IN_PROCESS)
def test_sets_and_unsets_are_made_in_process_as_git_makes_them(
    configured: Git, tmp_path: Path, git_calls: list[GitCall], backend: Backend
) -> None:
    changes = (
        ConfigSet("new.key", "a value"),
        ConfigSet("Stack.perfLogMaxBytes", "1k"),
        ConfigSet("branch.Topic.remote", "origin"),
        ConfigSet("branch.topic.remote", "elsewhere"),
        ConfigSet("Existing.KEY", "replaced"),
        ConfigSet("existing.same", "same"),
        ConfigSet("existing.bare", "now set"),
        *(ConfigSet(f"quoting.value{i}", value) for i, value in enumerate(SPECIAL)),
        ConfigSet('sub.with "quotes" and \\.key', "v"),
        ConfigUnset("existing.gone"),
        ConfigUnset("existing.gone"),
        ConfigUnset("existing.many"),
        ConfigUnset("existing.one", "other"),
        ConfigUnset("existing.one", "1"),
        ConfigUnset("existing.twice", "x"),
        ConfigUnset("branch.Sub.key"),
        ConfigUnset("branch.sub.key"),
        ConfigUnset("no-such.key", "x"),
    )
    by_git = twin(configured, tmp_path)
    expected = by_git.write_configs(*changes)
    git_calls.clear()

    results = Git(configured.directory, backend=backend).write_configs(*changes)

    assert git_calls == []
    assert results == expected
    assert expected[-9:] == [
        ConfigResult.CHANGED,
        ConfigResult.NOT_FOUND,
        ConfigResult.SEVERAL_VALUES,
        ConfigResult.NOT_FOUND,
        ConfigResult.CHANGED,
        ConfigResult.SEVERAL_VALUES,
        ConfigResult.CHANGED,
        ConfigResult.NOT_FOUND,
        ConfigResult.NOT_FOUND,
    ]
    assert local_entries(configured) == local_entries(by_git)
    assert git_output(configured.directory, "config", "quoting.value6") == 'say "hi"'


@pytest.mark.needs_git(2, 46, 1, reason="older git crashes unsetting a key with no value by it")
@pytest.mark.parametrize("backend", IN_PROCESS)
def test_an_unset_by_value_removes_a_key_with_no_value_as_git_does(
    configured: Git, tmp_path: Path, git_calls: list[GitCall], backend: Backend
) -> None:
    by_git = twin(configured, tmp_path)
    expected = by_git.write_configs(ConfigUnset("existing.flag", "anything"))
    git_calls.clear()

    results = Git(configured.directory, backend=backend).write_configs(
        ConfigUnset("existing.flag", "anything")
    )

    assert git_calls == []
    assert results == expected == [ConfigResult.CHANGED]
    assert local_entries(configured) == local_entries(by_git)


@pytest.mark.parametrize("backend", IN_PROCESS)
def test_a_file_with_crlf_line_endings_is_written_as_git_writes_it(
    configured: Git, tmp_path: Path, git_calls: list[GitCall], backend: Backend
) -> None:
    file = config_file(configured)
    file.write_bytes(file.read_bytes().replace(b"\n", b"\r\n"))
    changes = (
        ConfigSet("existing.same", "same"),
        ConfigSet("existing.key", "new"),
        ConfigSet("new.key", "v"),
        ConfigUnset("existing.one", "1"),
    )
    by_git = twin(configured, tmp_path)
    expected = by_git.write_configs(*changes)
    git_calls.clear()

    assert Git(configured.directory, backend=backend).write_configs(*changes) == expected
    assert git_calls == []
    assert local_entries(configured) == local_entries(by_git)


def several_values(git: Git, tmp_path: Path) -> None:
    git.write_configs(ConfigAdd("a.b", "1"), ConfigAdd("a.b", "2"))


def an_include(git: Git, tmp_path: Path) -> None:
    included = tmp_path / "included"
    included.write_text("[a]\n\tb = included\n", encoding="utf-8")
    git.write_configs(ConfigSet("include.path", included.as_posix()))


def read_only(git: Git, tmp_path: Path) -> None:
    # Read-only on every system (on Windows, the file's read-only attribute): git keeps it so.
    config_file(git).chmod(0o400)


def nothing(git: Git, tmp_path: Path) -> None:
    pass


# Each case git makes and libgit2 would make otherwise (or not at all): what's set up, the
# change, and what NeedsGitError says of it.
FALLBACKS: dict[str, tuple[Callable[[Git, Path], None], ConfigChange, str]] = {
    "a set of a key with several values": (several_values, ConfigSet("a.b", "3"), "several"),
    "an unset of one of several values": (several_values, ConfigUnset("a.b", "1"), "several"),
    "an include in the file": (an_include, ConfigSet("a.b", "1"), "include"),
    "a name git refuses": (nothing, ConfigSet("a.1b", "x"), "digit"),
    "a key libgit2 refuses": (nothing, ConfigSet("-a.b", "x"), "libgit2"),
    "a key without a section": (nothing, ConfigSet("nosection", "x"), "libgit2"),
    "a tab in a subsection": (nothing, ConfigSet("a.x\ty.b", "1"), "subsection"),
    "a carriage return in the value": (nothing, ConfigSet("a.b", "x\ry"), "carriage return"),
    "a carriage return at the value's end": (nothing, ConfigSet("a.b", "x\r"), "carriage"),
    "a NUL": (nothing, ConfigSet("a.b", "x\0y"), "NUL"),
    "a read-only file": (read_only, ConfigSet("a.b", "1"), "permissions"),
}


@pytest.mark.parametrize("case", FALLBACKS)
def test_what_libgit2_would_write_otherwise_is_gits(
    repo: Git, tmp_path: Path, git_calls: list[GitCall], case: str
) -> None:
    setup, change, reason = FALLBACKS[case]
    setup(Git(repo.directory, backend=Backend.GIT), tmp_path)
    before = local_entries(repo)
    by_git = twin(repo, tmp_path)
    expected = outcome(by_git, change)
    git_calls.clear()

    with pytest.raises(NeedsGitError, match=reason):
        Git(repo.directory, backend=Backend.LIBGIT2).write_configs(change)
    assert local_entries(repo) == before
    assert git_calls == []

    assert outcome(Git(repo.directory), change) == expected
    assert local_entries(repo) == local_entries(by_git)
    assert [call[0] for call in git_calls] == ["config"]
    mode = stat.S_IMODE(config_file(repo).stat().st_mode)
    assert mode == stat.S_IMODE(config_file(by_git).stat().st_mode)


def test_the_files_permissions_are_kept_in_process_where_libgit2_keeps_them(
    repo: Git, git_calls: list[GitCall]
) -> None:
    # A file libgit2 makes has its mode (0666 less the umask), which a config git made has.
    mode = stat.S_IMODE(config_file(repo).stat().st_mode)

    repo.write_configs(ConfigSet("a.b", "1"))

    assert git_calls == []
    assert stat.S_IMODE(config_file(repo).stat().st_mode) == mode


def test_a_config_that_is_a_symbolic_link_is_gits(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    target = tmp_path / "elsewhere.config"
    shutil.copyfile(config_file(repo), target)
    config_file(repo).unlink()
    try:
        config_file(repo).symlink_to(target)
    except OSError:  # Windows without the privilege
        pytest.skip("this system can't make a symbolic link")
    with pytest.raises(NeedsGitError, match="symbolic link"):
        Git(repo.directory, backend=Backend.LIBGIT2).write_configs(ConfigSet("a.b", "1"))
    git_calls.clear()

    assert repo.write_configs(ConfigSet("a.b", "1")) == [ConfigResult.CHANGED]

    assert [call[0] for call in git_calls] == ["config"]
    assert git_output(repo.directory, "config", "a.b") == "1"


def test_a_held_lock_is_left_to_git_which_waits_for_it(repo: Git, git_calls: list[GitCall]) -> None:
    repo.write_configs(ConfigSet("core.configLockTimeout", "0"))  # git fails at once on it
    (config_file(repo).parent / "config.lock").write_bytes(b"")
    with pytest.raises(NeedsGitError, match="lock"):
        Git(repo.directory, backend=Backend.LIBGIT2).write_configs(ConfigSet("a.b", "1"))
    git_calls.clear()

    with pytest.raises(ConfigLockedError):
        repo.write_configs(ConfigSet("a.b", "1"), wait=0.1)

    assert git_calls and {call[0] for call in git_calls} == {"config"}


def test_a_config_file_named_in_the_environment_is_gits(
    repo: Git, tmp_path: Path, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    # git config writes the file GIT_CONFIG names.
    named = tmp_path / "named.config"
    monkeypatch.setenv("GIT_CONFIG", str(named))

    assert repo.write_configs(ConfigSet("a.b", "1")) == [ConfigResult.CHANGED]

    assert [call[0] for call in git_calls] == ["config"]
    assert named.read_text(encoding="utf-8") == "[a]\n\tb = 1\n"


@pytest.mark.parametrize("backend", IN_PROCESS)
def test_a_worktrees_own_config_doesnt_change_where_a_write_goes(
    repo: Git, git_calls: list[GitCall], backend: Backend
) -> None:
    # git config without --worktree writes the repository's own file whatever
    # extensions.worktreeConfig says, and so does libgit2.
    repo.write_configs(ConfigSet("extensions.worktreeConfig", "true"))
    git_calls.clear()

    Git(repo.directory, backend=backend).write_configs(ConfigSet("a.b", "local"))

    assert git_calls == []
    assert git_output(repo.directory, "config", "--local", "a.b") == "local"
    assert not (config_file(repo).parent / "config.worktree").exists()


def test_a_linked_worktree_writes_the_repositorys_config(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    worktree_add(repo, tmp_path / "linked", "HEAD", detach=True)
    linked = Git(tmp_path / "linked")
    git_calls.clear()

    results = linked.write_configs(ConfigSet("a.b", "1"), ConfigSet("a.c", "2"))

    assert results == [ConfigResult.CHANGED] * 2
    # pygit2 gives no common directory for a linked worktree: git says where it is, once.
    assert [call[0] for call in git_calls] == ["rev-parse"]
    assert git_output(repo.directory, "config", "--local", "a.c") == "2"
    with pytest.raises(NeedsGitError, match="linked worktrees"):
        Git(linked.directory, backend=Backend.LIBGIT2).write_configs(ConfigSet("a.b", "2"))


@pytest.mark.parametrize(
    ("changes", "where"),
    [
        ((ConfigAdd("a.b", "1"), ConfigAdd("a.b", "2")), {}),
        ((ConfigSet("a.b", "1"), ConfigRenameSection("a", "c")), {}),
        ((ConfigSet("a.b", "1"),), {"scope": "global"}),
        ((ConfigSet("a.b", "1"),), {"file": "other.config"}),
        ((ConfigSet("a.b", "1"),), {"scope": "worktree"}),
    ],
    ids=["adds", "a section's rename", "another scope", "a file", "the worktree scope"],
)
def test_writes_libgit2_doesnt_make_are_gits_whatever_the_backend(
    repo: Git,
    tmp_path: Path,
    git_calls: list[GitCall],
    changes: tuple[ConfigChange, ...],
    where: dict[str, str],
) -> None:
    global_config = tmp_path / "global" if where.get("scope") == "global" else None
    client = Git(repo.directory, backend=Backend.LIBGIT2, global_config=global_config)

    results = client.write_configs(*changes, **where)  # pyright: ignore[reportArgumentType]

    assert results == [ConfigResult.CHANGED] * len(changes)
    started = [call[0] for call in git_calls]
    # The set before a rename is libgit2's.
    assert started.count("config") == len(changes) - isinstance(changes[-1], ConfigRenameSection)


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_each_change_sees_the_ones_before_it(repo: Git, backend: Backend) -> None:
    # A git one (an add) between libgit2's: each reads the file as the last left it.
    results = Git(repo.directory, backend=backend).write_configs(
        ConfigSet("a.b", "1"), ConfigAdd("a.b", "2"), ConfigUnset("a.b"), ConfigUnset("a.b", "1")
    )

    assert results == [
        ConfigResult.CHANGED,
        ConfigResult.CHANGED,
        ConfigResult.SEVERAL_VALUES,
        ConfigResult.CHANGED,
    ]
    assert git_output(repo.directory, "config", "--get-all", "a.b") == "2"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows gives a file no mode from a umask")
def test_a_umask_the_tool_changes_is_seen(repo: Git, git_calls: list[GitCall]) -> None:
    # The config git made has 0666 less the umask it ran with; libgit2's would have less.
    old = os.umask(0o077)
    try:
        repo.write_configs(ConfigSet("a.b", "1"))
    finally:
        os.umask(old)

    assert [call[0] for call in git_calls] == ["config"]
    assert stat.S_IMODE(config_file(repo).stat().st_mode) == 0o666 & ~old


@pytest.mark.skipif(sys.platform == "win32", reason="Windows gives a file no mode from a umask")
def test_the_mode_libgit2_gives_a_new_file_is_found_without_proc() -> None:
    # As on macOS, which has no /proc: from a file made for it.
    umask = os.umask(0o027)
    os.umask(umask)

    assert native._probed_mode() == 0o666 & ~umask  # pyright: ignore[reportPrivateUsage]
