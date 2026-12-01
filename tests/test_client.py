import errno
import inspect
import os
import pickle
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    ALLOW_FILE_PROTOCOL,
    config_value,
    read_blob,
    reads_git_in_german,
    rev,
)
from oracle import git_bytes, git_output, git_result

import git_client
from git_client import (
    Ancestor,
    Arg,
    ArgumentListTooLongError,
    Backend,
    CatFile,
    ConfigAdd,
    ConfigChange,
    ConfigLockedError,
    ConfigRenameSection,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
    CorruptObjectError,
    CreateBranch,
    Git,
    GitCache,
    GitError,
    GitTimeoutError,
    Head,
    IndexEntry,
    IndexPath,
    NeedsGitError,
    NoAnswerError,
    NotARepositoryError,
    NotStartedError,
    Peel,
    ReadOnlyGit,
    RefUpdate,
    Revisions,
    Signature,
    TreePath,
    UnknownRevisionError,
    Upstream,
    add,
    branch,
    clone,
    commit,
    commit_tree,
    config_get,
    config_list,
    decode,
    find_git,
    hash_object,
    init,
    printable,
    replace,
    rev_list,
    rev_parse,
    submodule_add,
    update_index,
    update_ref,
    worktree_add,
)
from git_client.client import (
    added_environment,
    git_ok,
    git_passthrough,
    git_popen,
    git_run,
    git_run_bytes,
    git_succeeds,
    read_arguments_fit,
)
from git_client.performance import windows_command_units
from git_client.testing import FakeGit, GitCall, RepoTemplates


@pytest.mark.usefixtures("fresh_find_git")
def test_find_git_takes_the_projects_variable_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_PROJECT_GIT", "/opt/real/git")

    assert find_git("MY_PROJECT_GIT") == "/opt/real/git"


@pytest.mark.usefixtures("fresh_find_git")
def test_find_git_otherwise_finds_git_on_path_by_its_full_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MY_PROJECT_GIT", raising=False)

    found = Path(find_git("MY_PROJECT_GIT"))

    assert found.is_absolute()
    assert found.stem == "git"


def test_run_returns_stdout_stripped(repo: Git) -> None:
    assert git_run(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@pytest.mark.parametrize("char", ["\x85", "\u2028", "\u2029"])
def test_run_keeps_a_last_character_that_is_not_ascii_space(repo: Git, char: str) -> None:
    # Which str.strip() would take off, though git allows it at the end of a ref name.
    update_ref(repo, [RefUpdate(f"refs/heads/z{char}", rev(repo, "HEAD"))])

    assert (
        git_run(repo, "for-each-ref", "--format=%(refname)", "refs/heads/z*")
        == f"refs/heads/z{char}"
    )


@pytest.mark.parametrize("client", [Git, ReadOnlyGit, FakeGit])
def test_client_constructors_have_no_descriptor_inheritance_option(
    client: type[ReadOnlyGit],
) -> None:
    assert "close_fds" not in inspect.signature(client).parameters


@pytest.mark.skipif(sys.platform == "win32", reason="tests POSIX file descriptor inheritance")
def test_git_processes_ignore_the_descriptor_setting_on_legacy_clients(
    repo: Git, tmp_path: Path
) -> None:
    data = tmp_path / "inheritable"
    report = tmp_path / "inherited"
    launcher = tmp_path / "git-launcher"
    with data.open("wb") as file:
        fd = file.fileno()
        os.set_inheritable(fd, True)
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "try:\n"
            f"    inherited = os.path.samestat(os.fstat({fd}), os.stat({str(data)!r}))\n"
            "except OSError:\n"
            "    inherited = False\n"
            f"Path({str(report)!r}).write_text(str(inherited), encoding='utf-8')\n"
            f"os.execv({repo.program!r}, [{repo.program!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        isolated = Git(repo.directory, program=str(launcher))
        assert git_run(isolated, "rev-parse", "--show-prefix") == ""
        assert report.read_text(encoding="utf-8") == "False"

        git = Git(repo.directory, program=str(launcher))
        reader = ReadOnlyGit(repo.directory, program=str(launcher))
        vars(git)["close_fds"] = vars(reader)["close_fds"] = False
        for client in (git, git.read_only(), reader):
            report.unlink()
            assert client.prefix() == ""
            assert report.read_text(encoding="utf-8") == "False"

        report.unlink()
        with git_popen(git, "cat-file", "--batch") as process:
            process.communicate()
            assert process.returncode == 0
        assert report.read_text(encoding="utf-8") == "False"


def test_run_can_leave_the_output_as_git_wrote_it(repo: Git) -> None:
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    assert git_run(repo, "status", "--porcelain", strip=False) == " M a\n"
    assert git_run(repo, "status", "--porcelain") == "M a"


def test_prefix_is_the_path_from_the_top_of_the_worktree_down_to_the_directory(
    repo: Git,
) -> None:
    # With a space at its start, which stripping git's output would lose.
    below = Path(repo.directory) / " a" / "b"
    below.mkdir(parents=True)

    assert Git(below).prefix() == " a/b/"
    assert repo.prefix() == ""
    assert Git(Path(repo.directory) / ".git").prefix() == ""


def test_prefix_is_asked_of_git_once_per_directory_and_environment(
    repo: Git, git_calls: list[list[str]]
) -> None:
    below = Path(repo.directory) / "sub"
    below.mkdir()
    git = Git(repo.directory, cache=GitCache())

    assert git.prefix() == ""
    assert git.prefix(timeout=5) == ""
    assert len(git_calls) == 1

    # Another directory, or another client's settings, is another answer.
    git.directory = str(below)
    assert git.prefix() == "sub/"
    Git(below, work_tree=below, cache=git.cache).prefix()
    assert len(git_calls) == 3


def add_places(repo: Git) -> None:
    """Changes for repo_from: a deep subdirectory, a linked worktree (`linked`, beside the
    repository) and a submodule (`mod`) with a subdirectory, and a bare clone beside it
    (`bare.git`)."""
    top = Path(repo.directory)
    (top / "sub" / "deep" / "er").mkdir(parents=True)
    worktree_add(repo, str(top.parent / "linked"), "HEAD")
    (top.parent / "linked" / "sub").mkdir()
    submodule_add(Git(repo.directory, config=ALLOW_FILE_PROTOCOL), "./", "mod")
    (top / "mod" / "sub").mkdir()
    clone(Git(top.parent), "repo", "bare.git", bare=True)


@pytest.mark.parametrize(
    "where",
    [
        "repo",
        "repo/sub",
        "repo/sub/deep/er",
        "linked",
        "linked/sub",
        "repo/mod/sub",
        "bare.git",
        "repo/.git",
        "repo/.git/objects",
    ],
)
def test_cdup_and_prefix_are_what_git_prints_wherever_the_client_is(
    where: str, repo_from: Callable[[str, Callable[[Git], None]], Git], git_calls: list[list[str]]
) -> None:
    copy = Path(repo_from("places", add_places).directory).parent
    # Outside a worktree whose top it knows, git prints no cdup at all, not an empty line.
    cdup = git_bytes(copy / where, "rev-parse", "--show-cdup").removesuffix(b"\n")
    prefix = git_bytes(copy / where, "rev-parse", "--show-prefix").removesuffix(b"\n")
    git = Git(copy / where, cache=GitCache())
    started = len(git_calls)

    assert (git.cdup(), git.prefix()) == (decode(cdup), decode(prefix))
    assert len(git_calls) == started + 1


def test_cdup_outside_the_worktree_is_its_top(repo: Git, tmp_path: Path) -> None:
    git = Git(tmp_path, git_dir=Path(repo.directory) / ".git", work_tree=repo.directory)

    assert Path(git.cdup()) == Path(repo.directory)
    assert git.prefix() == ""


def test_prefix_tells_the_object_id_length_in_the_same_process(
    tmp_path: Path, git_calls: list[list[str]]
) -> None:
    init(Git(tmp_path), "sha256", object_format="sha256")
    git = Git(tmp_path / "sha256", cache=GitCache())
    started = len(git_calls)

    git.prefix()
    assert git.object_id_length() == 64
    assert len(git_calls) == started + 1


NO_NEWLINES_ON_WINDOWS = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows' file names can't hold a newline"
)


def head_path(git: Git) -> list[Path]:
    """Where git keeps HEAD (rev_parse's git_path), as a parametrized test's first question."""
    return rev_parse(git, git_path=["HEAD"])


@NO_NEWLINES_ON_WINDOWS
@pytest.mark.parametrize("ask", [Git.prefix, head_path])
def test_where_answers_take_a_path_with_a_newline(ask: Callable[[Git], object], repo: Git) -> None:
    # With a leading space too, which stripping git's answer would lose.
    below = Path(repo.directory) / " a\nb"
    below.mkdir()
    git = Git(below)
    ask(git)

    assert (git.prefix(), git.cdup()) == (" a\nb/", "../")
    assert rev_parse(git, git_path=["HEAD"]) == [Path(repo.directory) / ".git" / "HEAD"]


@NO_NEWLINES_ON_WINDOWS
def test_rev_parse_takes_a_path_with_a_newline_on_an_unborn_branch(
    tmp_path: Path,
) -> None:
    init(Git(tmp_path), " a\nb")
    git = Git(tmp_path / " a\nb")

    assert rev_parse(git, git_path=["HEAD"]) == [tmp_path / " a\nb" / ".git" / "HEAD"]
    assert rev_parse(git, "HEAD", symbolic_full_name=True) == [None]
    assert (git.prefix(), git.cdup()) == ("", "")


@NO_NEWLINES_ON_WINDOWS
def test_a_top_whose_path_ends_in_a_line_of_true_isnt_taken_for_the_marker(
    repo: Git, tmp_path: Path
) -> None:
    update_ref(repo, [RefUpdate("refs/heads/HEAD", "HEAD")])  # so git prints no HEAD line
    top = tmp_path / "w\ntrue"
    top.mkdir()
    git = Git(tmp_path, git_dir=Path(repo.directory) / ".git", work_tree=top, object_id_length=40)

    paths = rev_parse(git, git_path=["HEAD", "config"])

    assert paths == [Path(repo.directory) / ".git" / name for name in ("HEAD", "config")]
    assert rev_parse(git, "HEAD", symbolic_full_name=True) == [None]
    assert (git.prefix(), Path(git.cdup())) == ("", top)


def test_a_failed_prefix_is_not_remembered(tmp_path: Path) -> None:
    git = Git(tmp_path / "later", cache=GitCache())
    (tmp_path / "later").mkdir()
    with pytest.raises(GitError):
        git.prefix()

    init(Git(tmp_path), "later")
    assert git.prefix() == ""


def test_object_id_length_follows_a_change_of_directory(repo: Git, tmp_path: Path) -> None:
    init(Git(tmp_path), "sha256", object_format="sha256")
    git = Git(repo.directory, cache=GitCache())
    assert git.object_id_length() == 40

    git.directory = str(tmp_path / "sha256")
    assert git.object_id_length() == 64


def test_a_failure_raises_with_what_git_said(repo: Git) -> None:
    with pytest.raises(GitError) as raised:
        git_run(repo, "switch", "no-such-branch")

    assert raised.value.command == ["switch", "no-such-branch"]
    assert raised.value.returncode != 0
    assert "no-such-branch" in raised.value.stderr


def test_a_failures_message_cuts_a_long_command_short() -> None:
    error = GitError(["log", "--", *(f"file{i}" for i in range(100))], 1, "boom")

    first_line = str(error).splitlines()[0]
    assert first_line.startswith("git log -- file0 file1 ")
    assert first_line.endswith("… failed (1):")
    assert len(first_line) == len("git ") + 200 + len(" failed (1):")
    assert len(error.command) == 102


def test_a_failures_message_says_timed_out_only_of_a_timeout() -> None:
    # A tool may raise a GitError with no exit status for a command it refused.
    refused = GitError(["fetch"], None, "refused: an untrusted remote")
    timed_out = GitTimeoutError(["fetch"], None, "")

    assert str(refused) == "git fetch failed (no exit status):\nrefused: an untrusted remote"
    assert str(timed_out) == "git fetch failed (timed out):\n"
    assert str(pickle.loads(pickle.dumps(timed_out))) == str(timed_out)


def test_a_failures_message_can_be_written_whatever_bytes_git_was_given() -> None:
    # A path that isn't UTF-8, as decode gives it: its byte as a surrogate, which UTF-8 can't
    # write.
    error = GitError(["add", "caf\udce9"], 128, "fatal: pathspec 'caf\udce9' did not match\n")

    assert str(error).encode("utf-8") == (
        b"git add caf\\xe9 failed (128):\nfatal: pathspec 'caf\\xe9' did not match"
    )
    assert (error.command, error.stderr) == (
        ["add", "caf\udce9"],
        "fatal: pathspec 'caf\udce9' did not match\n",
    )
    assert str(GitError(["add", "\ud800"], 128, "")).startswith("git add \\ud800 failed")


def test_a_failure_keeps_what_git_printed_to_stdout(repo: Git) -> None:
    with pytest.raises(GitError) as raised:
        git_run(repo, "show-ref", "--verify", "refs/heads/main", "refs/heads/nope")

    assert raised.value.stdout.startswith(rev(repo, "main"))


@pytest.fixture
def waiting(repo: Git) -> Git:
    """repo, with aliases that run past a timeout of 0.2s: `git wait`, for 10s, and `git
    pause`, for 0.3s."""
    for alias, seconds in (("wait", 10), ("pause", 0.3)):
        sleep = f'"{Path(sys.executable).as_posix()}" -c "import time; time.sleep({seconds})"'
        repo.write_configs(ConfigSet(f"alias.{alias}", f"!{sleep}"))
    return repo


def test_a_command_past_the_clients_timeout_raises(waiting: Git) -> None:
    with pytest.raises(GitTimeoutError) as raised:
        git_run(Git(waiting.directory, timeout=0.2), "wait")

    assert raised.value.command == ["wait"]
    assert raised.value.returncode is None


def test_a_commands_own_timeout_takes_the_clients_place(waiting: Git) -> None:
    client = Git(waiting.directory, timeout=0.2)

    with pytest.raises(GitTimeoutError):
        git_ok(waiting, "wait", timeout=0.2)
    assert git_run(client, "pause", timeout=None) == ""
    assert git_passthrough(client, "pause", timeout=10)


def test_succeeds_raises_rather_than_say_no_past_a_timeout(waiting: Git) -> None:
    with pytest.raises(GitTimeoutError):
        git_succeeds(waiting, "wait", timeout=0.2)


@pytest.mark.parametrize("cause", ["timeout", "stopping"])
def test_no_answer_from_git_isnt_a_git_error(waiting: Git, cause: str) -> None:
    # So `except GitError`, for git's no, doesn't take "git didn't answer" for it.
    if cause == "timeout":
        git = Git(waiting.directory, timeout=0.2)
    else:
        git = Git(waiting.directory, stopping=lambda: True)

    with pytest.raises(NoAnswerError):
        try:
            git_ok(git, "wait")
        except GitError:
            pytest.fail("raised a GitError")


def test_once_stopping_says_so_no_git_starts(repo: Git) -> None:
    stop = threading.Event()
    git = Git(repo.directory, stopping=stop.is_set, backend=Backend.GIT)  # a process to keep
    branch(git, create=CreateBranch("before", Head()))
    stop.set()

    with pytest.raises(NotStartedError) as raised:
        git_run(git, "branch", "after")
    with pytest.raises(NotStartedError):
        git_passthrough(git, "branch", "after")

    assert str(raised.value) == "git branch after failed (not started):\nthe tool is stopping"
    assert raised.value.returncode is None
    assert rev_parse(repo, "before")[0] is not None
    assert rev_parse(repo, "after")[0] is None


def test_stopping_starts_no_cat_file_but_leaves_a_running_one(repo: Git) -> None:
    stop = threading.Event()
    git = Git(repo.directory, stopping=stop.is_set, backend=Backend.GIT)  # a process to keep
    with CatFile(git) as running:
        head = running.resolve("HEAD")
        stop.set()

        assert running.resolve("HEAD") == head
        with CatFile(git) as new, pytest.raises(NotStartedError, match="cat-file"):
            new.resolve("HEAD")


def test_resolve_gives_what_each_name_names_or_none_in_order_from_one_process(
    repo: Git, git_calls: list[GitCall]
) -> None:
    head, blob = git_output(repo.directory, "rev-parse", "HEAD", "HEAD:a").split()

    reader = ReadOnlyGit(repo.directory, backend=Backend.GIT)
    found = rev_parse(reader, "no-such-branch", "main", TreePath("HEAD", "a"), "main")

    assert found == [None, head, blob, head]
    assert [call for call in git_calls if call[0] == "cat-file"] == [["cat-file", "--batch-check"]]


def test_resolve_of_no_names_starts_no_git(git_calls: list[GitCall]) -> None:
    assert rev_parse(FakeGit()) == []
    assert git_calls == []


def test_resolve_gives_none_for_an_object_the_repository_lacks(repo: Git) -> None:
    # A submodule's commit, which is in the submodule's repository, not this one.
    update_index(repo, [IndexEntry("160000", f"{'1' * 40}", "mod")])
    commit(repo, "add mod", quiet=True)

    blob = rev(repo, "HEAD:a")
    assert rev_parse(repo, "0123" * 10, TreePath("HEAD", "mod"), TreePath("HEAD", "a")) == [
        None,
        None,
        blob,
    ]


def test_resolve_gives_none_for_a_name_git_exits_on_and_asks_again_for_the_rest(
    repo: Git, git_calls: list[GitCall]
) -> None:
    # main has no upstream: git cat-file exits rather than saying @{u} names nothing.
    head, blob = git_output(repo.directory, "rev-parse", "HEAD", "HEAD:a").split()

    upstream = Upstream("main")
    found = rev_parse(repo, "main", upstream, TreePath("HEAD", "a"), upstream, "nothing")

    assert found == [head, None, blob, None, None]
    # One, and one more after each exit.
    assert [call for call in git_calls if call[0] == "cat-file"] == [
        ["cat-file", "--batch-check"]
    ] * 3


def test_resolve_reads_a_fakes_answers_after_its_answer_for_the_name_sent_first() -> None:
    git = FakeGit()
    answers = f"{'0' * 40} missing\n{'a' * 40} commit 100\nmain missing\n"
    git.respond(["cat-file", "--batch-check"], answers)

    assert rev_parse(git, "HEAD", "main") == ["a" * 40, None]
    assert git.calls[0].input == b"0" * 40 + b"\nHEAD\nmain\n"


def test_resolve_raises_for_a_fakes_answer_to_more_names_than_it_sent() -> None:
    git = FakeGit()
    git.respond(["cat-file", "--batch-check"], f"{'0' * 40} missing\nHEAD missing\nx missing\n")

    with pytest.raises(GitError, match="2 answers for 1 name"):
        rev_parse(git, "HEAD")


def test_resolve_gives_the_id_git_found_even_if_it_found_a_damaged_copy_first() -> None:
    # As after a repack: git reads the object from another pack than the one it found damaged.
    # Real git's words for a damaged object (see the test of a corrupt one), on a fake's answer:
    # which pack git finds an object in can't be chosen.
    git = FakeGit()
    git.respond(
        ["cat-file", "--batch-check"],
        f"{'0' * 40} missing\n{'a' * 40} commit 100\n",
        f"error: unable to unpack {'a' * 40} header\n",
    )

    assert rev_parse(git, "HEAD") == ["a" * 40]


@pytest.mark.parametrize("stdout", [f"{'a' * 40} commit 100\n", ""])
def test_resolve_raises_for_a_fake_answer_without_one_for_the_name_sent_first(
    stdout: str,
) -> None:
    # As a FakeGit answered cat-file before resolve sent a name of all zeros first: rather
    # than take the id for that name's answer, and say HEAD names nothing.
    git = FakeGit()
    git.respond(["cat-file", "--batch-check"], stdout)

    with pytest.raises(GitError, match="all zeros"):
        rev_parse(git, "HEAD")


def test_resolve_raises_for_a_corrupt_object_rather_than_say_it_names_nothing(
    damaged_repo: Git,
) -> None:
    # Loose, cat-file says the name is missing; packed, it exits.
    with pytest.raises(CorruptObjectError):
        rev_parse(damaged_repo, "main", Ancestor("HEAD", 1))
    with pytest.raises(CorruptObjectError):
        rev_parse(damaged_repo, Peel("main", "tree"), "main")
    assert rev_parse(damaged_repo, Upstream("main")) == [None]


# What isn't one line, or is git's syntax (which parse_revision reads into an object), or
# like an option.
@pytest.mark.parametrize("name", ["HEAD\nHEAD", "HEAD\r", "HEAD\0", "", "HEAD~1", "-x"])
def test_rev_parse_refuses_a_str_that_isnt_a_name_starting_no_git(
    repo: Git, name: str, git_calls: list[GitCall]
) -> None:
    with pytest.raises(ValueError, match="isn't a name"):
        rev_parse(repo, "HEAD", name)
    assert git_calls == []


def test_rev_parse_takes_a_ref_like_an_option_in_full(repo: Git) -> None:
    update_ref(repo, [RefUpdate("refs/tags/-x", "HEAD")])

    assert rev_parse(repo, "refs/tags/-x") == [rev(repo, "HEAD")]


def test_resolve_raises_for_what_isnt_a_name_naming_nothing(
    tmp_path: Path, git_calls: list[GitCall]
) -> None:
    (tmp_path / "plain").mkdir()
    git = Git(tmp_path / "plain", ceiling_directories=[tmp_path])

    with pytest.raises(NotARepositoryError):
        rev_parse(git, "HEAD")
    assert len(git_calls) == 1


def test_var_gives_gits_value_for_a_variable(repo: Git) -> None:
    ident = repo.var("GIT_AUTHOR_IDENT")

    assert ident is not None
    assert ident.startswith("Test <test@example.com> ")


@pytest.mark.parametrize(
    "identity",
    [
        "",  # unable to auto-detect email address, unless this machine's name gives one
        "[user]\n\tuseConfigOnly = true\n",  # no email was given
        "[user]\n\tuseConfigOnly = true\n\temail = a@example.com\n",  # no name was given
        "[user]\n\tname =\n\temail = a@example.com\n",  # empty ident name
    ],
)
def test_var_gives_none_when_git_has_no_value_for_it(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config").write_text(identity, encoding="utf-8")
    anonymous = Git(repo.directory, global_config=tmp_path / "config")
    if (
        not identity
        and git_result(
            repo.directory, "var", "GIT_AUTHOR_IDENT", env=added_environment(anonymous)
        ).returncode
        == 0
    ):
        pytest.skip("git finds an email address from this machine's name")

    assert anonymous.var("GIT_AUTHOR_IDENT") is None


def test_var_refuses_a_name_git_would_read_as_an_option(
    repo: Git, git_calls: list[list[str]]
) -> None:
    with pytest.raises(ValueError, match="-l"):
        repo.var("-l")
    assert git_calls == []


def test_var_raises_for_what_isnt_a_missing_value(repo: Git) -> None:
    with pytest.raises(GitError):
        repo.var("NO_SUCH_VARIABLE")
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[core\n")
    with pytest.raises(GitError, match="bad config line"):
        repo.var("GIT_AUTHOR_IDENT")


def test_ok_answers_yes_for_exit_0_and_no_for_exit_1(
    repo: Git, capfd: pytest.CaptureFixture[str]
) -> None:
    commit(repo, "second", quiet=True, allow_empty=True)
    (Path(repo.directory) / "a").write_bytes(b"changed\n")

    assert git_ok(repo, "merge-base", "--is-ancestor", "HEAD~1", "HEAD")
    assert not git_ok(repo, "merge-base", "--is-ancestor", "HEAD", "HEAD~1")
    assert git_ok(repo, "diff", "--quiet", "--cached")
    assert not git_ok(repo, "diff", "--quiet")
    assert not git_ok(repo, "config", "--get", "no.such-key")
    assert capfd.readouterr() == ("", "")  # git's output discarded


def test_ok_raises_for_a_failure(repo: Git) -> None:
    with pytest.raises(UnknownRevisionError) as raised:
        git_ok(repo, "merge-base", "--is-ancestor", "no-such-branch", "HEAD")

    assert raised.value.returncode == 128
    assert "no-such-branch" in raised.value.stderr


def test_succeeds_answers_yes_for_exit_0_and_no_for_any_other(
    repo: Git, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    assert git_succeeds(repo, "rev-parse", "--verify", "HEAD")
    assert not git_succeeds(repo, "config", "--get", "no.such-key")  # exit 1
    assert not git_succeeds(repo, "merge-base", "--is-ancestor", "no-such-branch", "HEAD")  # 128
    assert capfd.readouterr() == ("", "")  # git's output, and its fatal: line, discarded
    assert not git_succeeds(Git(tmp_path / "no-such-directory"), "status")


def locked_config(repo: Git) -> Path:
    """Lock repo's config file, as a process writing it does, and have git fail at once on
    the lock, as git before 2.56 does; the lock file, to remove to release it."""
    repo.write_configs(ConfigSet("core.configLockTimeout", "0"))
    lock = Path(repo.directory) / ".git" / "config.lock"
    lock.write_bytes(b"")
    return lock


def test_write_configs_waits_while_the_config_file_is_locked(repo: Git) -> None:
    lock = locked_config(repo)
    timer = threading.Timer(0.2, lock.unlink)
    start = time.monotonic()
    timer.start()
    try:
        repo.write_configs(ConfigSet("x.y", "z"))
    finally:
        timer.join()

    assert time.monotonic() - start >= 0.2
    assert config_value(repo, "x.y") == "z"


def test_write_configs_gives_up_once_its_wait_is_over(repo: Git) -> None:
    locked_config(repo)
    start = time.monotonic()

    with pytest.raises(ConfigLockedError):
        repo.write_configs(ConfigSet("x.y", "z"), wait=0.2)

    assert time.monotonic() - start >= 0.2


def test_write_configs_tries_another_failure_once(repo: Git, git_calls: list[list[str]]) -> None:
    with pytest.raises(GitError) as raised:
        repo.write_configs(ConfigSet("no-section", "x"))

    assert raised.value.returncode == 2  # git config's for a key without a section
    assert len(git_calls) == 1


def test_write_configs_of_no_change_starts_no_process(
    repo: Git, git_calls: list[list[str]]
) -> None:
    assert repo.write_configs() == []
    assert git_calls == []


def test_write_configs_says_what_each_change_did(repo: Git) -> None:
    repo.write_configs(ConfigAdd("branch.m.x", "1"))
    repo.write_configs(ConfigAdd("branch.m.x", "2"))
    repo.write_configs(ConfigSet("branch.m.y", "1"))

    results = repo.write_configs(
        ConfigSet("branch.m.z", "new"),
        ConfigUnset("branch.m.y"),
        ConfigUnset("branch.m.y"),  # no longer set
        ConfigUnset("branch.m.x"),  # git won't choose one of its two values
        ConfigUnset("branch.m.x", "3"),
        ConfigUnset("branch.m.x", "2"),
    )

    assert results == [
        ConfigResult.CHANGED,
        ConfigResult.CHANGED,
        ConfigResult.NOT_FOUND,
        ConfigResult.SEVERAL_VALUES,
        ConfigResult.NOT_FOUND,
        ConfigResult.CHANGED,
    ]
    found = {
        key: values for key, values in config_list(repo).items() if key.startswith("branch.m.")
    }
    assert found == {"branch.m.x": ["1"], "branch.m.z": ["new"]}


def test_write_configs_raises_what_git_rejects_keeping_the_changes_before(repo: Git) -> None:
    repo.write_configs(ConfigAdd("branch.m.x", "1"))
    repo.write_configs(ConfigAdd("branch.m.x", "2"))

    with pytest.raises(GitError) as raised:
        repo.write_configs(ConfigSet("branch.m.y", "1"), ConfigSet("branch.m.x", "3"))

    assert raised.value.returncode == 5  # git config's for a key with several values
    assert config_value(repo, "branch.m.y") == "1"


@pytest.mark.parametrize(("key", "returncode"), [("no-section", 2), ("branch.a.1x", 1)])
def test_write_configs_raises_for_an_unset_git_rejects(
    repo: Git, key: str, returncode: int
) -> None:
    # A key git can't take, not one that isn't set.
    with pytest.raises(GitError) as raised:
        repo.write_configs(ConfigUnset(key))

    assert raised.value.returncode == returncode


def test_write_configs_tells_an_empty_value_to_unset_from_none(repo: Git) -> None:
    repo.write_configs(ConfigAdd("branch.m.x", ""))
    repo.write_configs(ConfigAdd("branch.m.x", "2"))
    repo.write_configs(ConfigAdd("branch.m.y", "1"))
    repo.write_configs(ConfigAdd("branch.m.y", "1"))

    results = repo.write_configs(ConfigUnset("branch.m.x", ""), ConfigUnset("branch.m.y", "1"))

    # The empty value only; then both of y's values are 1, which git won't choose between.
    assert results == [ConfigResult.CHANGED, ConfigResult.SEVERAL_VALUES]
    assert config_list(repo)["branch.m.x"] == ["2"]


def test_write_configs_tries_an_unset_again_while_locked(repo: Git) -> None:
    repo.write_configs(ConfigSet("branch.m.x", "1"))
    lock = locked_config(repo)
    with pytest.raises(ConfigLockedError):
        repo.write_configs(ConfigUnset("branch.m.x"), wait=0.2)
    timer = threading.Timer(0.2, lock.unlink)

    timer.start()
    try:
        assert repo.write_configs(ConfigUnset("branch.m.x")) == [ConfigResult.CHANGED]
    finally:
        timer.join()


def test_write_configs_adds_values_and_renames_sections(repo: Git) -> None:
    results = repo.write_configs(
        ConfigAdd("branch.m.x", "1"),
        ConfigAdd("branch.m.x", "2"),
        ConfigRenameSection("branch.m", "branch.n"),
    )

    assert results == [ConfigResult.CHANGED] * 3
    assert config_list(repo).get("branch.n.x") == ["1", "2"]
    assert "branch.m.x" not in config_list(repo)


@pytest.mark.parametrize(
    "change",
    [
        ConfigSet("--unset", "a.b"),
        ConfigSet("--remove-section", "a"),
        ConfigAdd("--unset", "a.b"),
        ConfigUnset("--remove-section", "a"),
        ConfigRenameSection("--remove-section", "a"),
    ],
)
def test_write_configs_takes_a_key_or_section_starting_with_a_dash_as_one(
    repo: Git, change: ConfigChange
) -> None:
    repo.write_configs(ConfigSet("a.b", "1"))

    with pytest.raises(GitError):
        repo.write_configs(change)
    assert config_get(repo, "a.b") == {"a.b": "1"}


def test_write_configs_rename_of_no_section_raises(repo: Git) -> None:
    with pytest.raises(GitError):
        repo.write_configs(ConfigRenameSection("no.such", "other"))


def test_write_configs_to_a_file_or_a_scope(repo: Git, tmp_path: Path) -> None:
    file, global_file = tmp_path / "file.config", tmp_path / "global.config"
    client = Git(repo.directory, global_config=global_file)

    client.write_configs(ConfigSet("x.y", "in a file"), ConfigAdd("x.z", "1"), file=file)
    client.write_configs(ConfigSet("user.name", "Only This Test"), scope="global")

    assert "x.y" not in config_list(client)  # the file isn't read
    assert file.read_text(encoding="utf-8") == "[x]\n\ty = in a file\n\tz = 1\n"
    assert config_get(client, "user.name")["user.name"] == "Only This Test"
    assert global_file.exists()


def test_write_configs_to_the_local_or_worktree_scope(repo: Git) -> None:
    repo.write_configs(ConfigSet("extensions.worktreeConfig", "true"))

    repo.write_configs(ConfigSet("x.local", "1"), scope="local")
    repo.write_configs(ConfigSet("x.worktree", "2"), scope="worktree")

    [top] = rev_parse(repo, git_path=["config.worktree"])
    assert config_get(repo, "x.local", "x.worktree") == {"x.local": "1", "x.worktree": "2"}
    assert "worktree = 2" in top.read_text(encoding="utf-8")


def test_write_configs_to_a_relative_file_is_from_the_clients_directory(repo: Git) -> None:
    repo.write_configs(ConfigSet("x.y", "z"), file="relative.config")

    assert (Path(repo.directory) / "relative.config").is_file()


def test_write_configs_takes_a_file_or_a_scope_not_both(repo: Git, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="file or a scope"):
        repo.write_configs(ConfigSet("x.y", "z"), file=tmp_path / "x", scope="global")


def test_write_configs_refuses_a_scope_git_doesnt_have(repo: Git) -> None:
    with pytest.raises(ValueError, match="no scope 'file'"):
        repo.write_configs(ConfigSet("x.y", "z"), scope="file")  # pyright: ignore[reportArgumentType]


GOOD = (ConfigSet("branch.m.x", "1"), ConfigUnset("branch.m.y"))


@pytest.mark.parametrize(
    "changes",
    [
        ("--unset", "branch.m.x"),
        (*GOOD, [ConfigSet("branch.m.x", "1")]),
        (*GOOD, "a str"),
        (*GOOD, ("branch.m.x", "1")),
    ],
    ids=["the old form", "a list after changes", "a str after changes", "a tuple after changes"],
)
def test_write_configs_refuses_what_isnt_a_change_before_making_any(
    repo: Git, git_calls: list[list[str]], changes: tuple[object, ...]
) -> None:
    with pytest.raises(TypeError, match="ConfigSet, ConfigUnset"):
        repo.write_configs(*changes)  # pyright: ignore[reportArgumentType]

    assert git_calls == []


def test_input_and_output_keep_their_line_endings(repo: Git) -> None:
    # On Windows, text mode would write each \n as \r\n; hash-object would then hash those.
    blob = git_run(repo, "hash-object", "-w", "--stdin", input="one\ntwo\n")

    assert read_blob(repo, blob) == b"one\ntwo\n"


def test_text_that_isnt_utf8_comes_back_as_it_was(repo: Git) -> None:
    blob = git_run_bytes(repo, "hash-object", "-w", "--stdin", input=b"caf\xe9\n").decode().strip()

    assert git_run(repo, "cat-file", "blob", blob) == "caf\udce9"
    assert git_run_bytes(repo, "cat-file", "blob", blob) == b"caf\xe9\n"


def test_printable_replaces_the_bytes_that_arent_utf8() -> None:
    assert printable(decode(b"caf\xe9 \xc3\xa9t\xc3\xa9")) == "caf\ufffd \u00e9t\u00e9"


def test_printable_replaces_any_other_surrogate_too() -> None:
    # Not from decode: e.g. from json.loads('"\\ud800"').
    assert printable("caf\udce9 \ud800") == "caf\ufffd \ufffd"
    # A truncated sequence is one U+FFFD, as without the other surrogate.
    assert printable(decode(b"\xf0\x9f") + "\ud800") == "\ufffd\ufffd"


def test_git_dir_and_work_tree_reach_a_repository_from_outside_it(
    repo: Git, tmp_path: Path
) -> None:
    (Path(repo.directory) / "new.txt").write_bytes(b"new\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    git = Git(outside, git_dir=Path(repo.directory) / ".git", work_tree=repo.directory)

    add(git, ["new.txt"])

    assert rev_parse(repo, IndexPath("new.txt")) == hash_object(repo, [b"new\n"])
    assert Path(git.read_only().cdup()) == Path(repo.directory)


def test_git_dir_alone_is_the_repository_with_the_directory_as_its_worktree(
    repo: Git, tmp_path: Path
) -> None:
    # As git takes GIT_DIR without GIT_WORK_TREE: the current directory is the top.
    git = ReadOnlyGit(tmp_path, git_dir=Path(repo.directory) / ".git")

    assert rev_parse(git, "HEAD") == [rev(repo, "HEAD")]
    assert git.prefix() == ""


def test_a_relative_git_dir_is_from_the_clients_directory(repo: Git) -> None:
    top = Path(repo.directory)
    git = Git(top.parent, git_dir=Path(top.name) / ".git")

    assert rev_parse(git, "HEAD") == [rev(repo, "HEAD")]


def test_config_is_seen_by_every_command_after_whats_inherited(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "x.inherited",
        "GIT_CONFIG_VALUE_0": "ours",
    }.items():
        monkeypatch.setenv(name, value)
    git = Git(repo.directory, config={"x.client": "given", "x.inherited": "overridden"})

    found = config_get(git, "x.client", "x.inherited")
    reader = config_get(git.read_only(), "x.client")

    assert found == {"x.client": "given", "x.inherited": "overridden"}
    assert reader == {"x.client": "given"}
    assert config_get(repo, "x.inherited", "x.client") == {"x.inherited": "ours", "x.client": None}


def test_config_reaches_the_git_that_git_runs(repo: Git, tmp_path: Path) -> None:
    # submodule add runs a clone, which needs protocol.file.allow for a local source.
    module = tmp_path / "module"
    init(Git(tmp_path), str(module))
    commit(Git(module), "first", allow_empty=True, quiet=True)

    submodule_add(Git(repo.directory, config={"protocol.file.allow": "always"}), str(module), "m")

    assert (Path(repo.directory) / "m" / ".git").exists()


@pytest.mark.parametrize("count", ["", " +1"])
def test_config_follows_any_inherited_count_git_takes(
    repo: Git, monkeypatch: pytest.MonkeyPatch, count: str
) -> None:
    # git reads an empty count as none, and a count as strtoul does (leading space, a sign).
    monkeypatch.setenv("GIT_CONFIG_COUNT", count)
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "x.inherited")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "ours")
    git = Git(repo.directory, config={"x.client": "given"})

    found = config_get(git, "x.inherited", "x.client")

    assert found == {"x.inherited": "ours" if count else None, "x.client": "given"}


@pytest.mark.parametrize("count", ["many", "1k", "0x1", "-1", "1 ", str(2**31)])
def test_config_refuses_an_inherited_count_git_refuses(
    repo: Git, monkeypatch: pytest.MonkeyPatch, count: str
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", count)
    git = Git(repo.directory, config={"x.client": "given"})

    with pytest.raises(ValueError, match="GIT_CONFIG_COUNT"):
        config_get(git, "x.client")
    with pytest.raises(GitError, match="bogus count|too many entries"):  # as git refuses it
        git_run(repo, "config", "--get", "x.client")


def test_global_config_is_the_file_git_reads_and_writes_as_global(
    repo: Git, tmp_path: Path
) -> None:
    file = tmp_path / "global.config"
    file.write_text("[x]\n\tglobal = 1\n", encoding="utf-8")
    git = Git(repo.directory, global_config=file)

    git.write_configs(ConfigSet("x.written", "2"), scope="global")

    assert config_get(git, "x.global", "x.written") == {"x.global": "1", "x.written": "2"}
    assert config_get(repo, "x.global")["x.global"] is None


def test_ceiling_directories_stop_git_looking_for_a_repository(repo: Git, tmp_path: Path) -> None:
    below = Path(repo.directory) / "below"
    below.mkdir()

    assert Git(below, ceiling_directories=[tmp_path]).prefix() == "below/"
    with pytest.raises(NotARepositoryError):
        Git(below, ceiling_directories=[tmp_path, repo.directory]).prefix()


def test_ceiling_directories_are_a_sequence(tmp_path: Path) -> None:
    # They're read twice: each is checked, then they're joined for GIT_CEILING_DIRECTORIES.
    # An iterator would be empty the second time, leaving git no ceiling at all.
    with pytest.raises(TypeError, match="sequence"):
        Git(tmp_path, ceiling_directories=(path for path in [tmp_path]))  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match="sequence"):
        ReadOnlyGit(tmp_path, ceiling_directories={tmp_path})  # pyright: ignore[reportArgumentType]


def test_ceiling_directories_are_absolute_paths_each(tmp_path: Path) -> None:
    # git ignores a relative one, and would split one holding the separator in two.
    with pytest.raises(ValueError, match="absolute"):
        Git(tmp_path, ceiling_directories=["relative"])
    with pytest.raises(ValueError, match="separator"):
        Git(tmp_path, ceiling_directories=[f"{tmp_path / 'a'}{os.pathsep}{tmp_path / 'b'}"])


def test_object_directory_is_where_git_reads_and_writes_objects(repo: Git, tmp_path: Path) -> None:
    objects = tmp_path / "objects"
    objects.mkdir()
    git = Git(repo.directory, object_directory=objects)

    [blob] = hash_object(git, [b"elsewhere\n"], write=True)

    assert read_blob(git, blob) == b"elsewhere\n"
    assert (objects / blob[:2] / blob[2:]).is_file()
    assert rev_parse(repo, blob) == [None]


def test_literal_history_reads_commits_without_replacements(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)
    second = rev(repo, "HEAD")
    # A root commit in its place: replaced, `second` has no parent.
    replace(repo, second, commit_tree(repo, rev(repo, "HEAD^{tree}"), [], "replacement"))
    literal = Git(repo.directory, literal_history=True)

    assert rev_list(repo, Revisions(second), count=True) == 1
    assert rev_list(literal, Revisions(second), count=True) == 2
    assert rev_list(literal.read_only(), Revisions(second), count=True) == 2


def test_literal_history_reads_commits_without_grafts_or_a_shallow_boundary(
    repo: Git,
) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)
    second = rev(repo, "HEAD")
    commit(repo, "third", allow_empty=True, quiet=True)
    third = rev(repo, "HEAD")
    shallow, grafts = rev_parse(repo, git_path=["shallow", "info/grafts"])
    shallow.write_text(second + "\n", encoding="utf-8")  # second's parents hidden
    grafts.parent.mkdir(exist_ok=True)
    grafts.write_text(third + "\n", encoding="utf-8")  # third grafted with no parents
    literal = Git(repo.directory, literal_history=True)

    assert rev_list(repo, Revisions(second), count=True) == 1
    assert rev_list(repo, Revisions(third), count=True) == 1
    assert rev_list(literal, Revisions(second), count=True) == 2
    assert rev_list(literal, Revisions(third), count=True) == 3


def test_a_clients_settings_are_its_own(repo: Git) -> None:
    config = {"x.y": "1"}
    git = Git(repo.directory, config=config)
    config["x.y"] = "2"

    assert config_get(git, "x.y")["x.y"] == "1"


def test_no_typed_function_takes_an_environment_but_hook_run() -> None:
    # A hook may rely on any variable; anything else git reads is a setting or an argument.
    functions = [getattr(git_client, name) for name in git_client.__all__]
    clients_and_functions = [
        found for found in functions if inspect.isfunction(found) or found in (Git, ReadOnlyGit)
    ]
    takes = [
        found.__name__
        for found in clients_and_functions
        if "env" in inspect.signature(found).parameters
    ]

    assert takes == ["hook_run"]


def author_name(git: Git) -> str:
    """The author's name git would put in a commit now: fails the test if it has none."""
    ident = git.var("GIT_AUTHOR_IDENT")
    assert ident is not None, "git has no author identity"
    return ident.split(" <")[0]


def test_each_command_gets_the_environment_as_it_is_then(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The library keeps the environment it built for git till ours changes.
    names = [author_name(repo)]
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Ours")
    names.append(author_name(repo))
    monkeypatch.delenv("GIT_AUTHOR_NAME")
    names.append(author_name(repo))

    assert names == [names[0], "Ours", names[0]]
    assert names[0] != "Ours"


def test_each_command_gets_the_environment_of_an_os_environ_put_in_its_place(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As mock.patch("os.environ", {...}) does.
    environ = {**os.environ, "GIT_AUTHOR_NAME": "First"}
    monkeypatch.setattr(os, "environ", environ)
    names = [author_name(repo)]
    environ["GIT_AUTHOR_NAME"] = "Second"
    names.append(author_name(repo))

    assert names == ["First", "Second"]


def test_text_reaches_git_as_utf8(repo: Git) -> None:
    author = Signature("Zoë 张", "z@example.com", datetime.now(UTC))
    commit(repo, "Zoë 张", quiet=True, allow_empty=True, author=author)

    assert git_bytes(repo.directory, "log", "-1", "--format=%an %s") == "Zoë 张 Zoë 张\n".encode()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows passes text to git as str")
def test_text_reaches_git_as_utf8_whatever_the_locales_encoding(repo: Git) -> None:
    # In a Python of its own, since the filesystem encoding is set as Python starts: ASCII,
    # in the C locale, when Python neither coerces it nor uses UTF-8 mode. (Its command line
    # is ASCII too, so the name is escaped there.)
    script = (
        "import sys; from datetime import UTC, datetime;"
        " from git_client import Git, Signature, commit;"
        " author = Signature('Zo\\u00eb \\u5f20', 'z@example.com', datetime.now(UTC));"
        " commit(Git(sys.argv[1]), 'Zo\\u00eb \\u5f20', quiet=True, allow_empty=True, author=author)"
    )
    subprocess.run(
        [sys.executable, "-c", script, repo.directory],
        env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"},
        check=True,
    )

    assert git_bytes(repo.directory, "log", "-1", "--format=%an %s") == "Zoë 张 Zoë 张\n".encode()


@pytest.fixture
def german(repo: Git, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user who reads git in German, if git's translations are installed."""
    reads_git_in_german(
        repo,
        monkeypatch,
        "rev-parse",
        "--verify",
        "no-such-branch",
        english=b"Needed a single revision",
    )


@pytest.mark.usefixtures("german")
def test_captured_messages_are_in_english_whatever_the_users_language(repo: Git) -> None:
    with pytest.raises(UnknownRevisionError) as raised:
        git_run(repo, "rev-parse", "--verify", "no-such-branch")

    assert "Needed a single revision" in raised.value.stderr


@pytest.mark.usefixtures("german")
def test_passthrough_speaks_the_users_language(repo: Git, tmp_path: Path) -> None:
    with (tmp_path / "out").open("wb") as out:
        git_passthrough(repo, "status", stdout=out)

    assert "Auf Branch main" in (tmp_path / "out").read_text(encoding="utf-8")


@pytest.mark.usefixtures("german")
def test_captured_and_passthrough_commands_keep_their_languages_in_turn(
    repo: Git, tmp_path: Path
) -> None:
    # The environment kept for one isn't the other's.
    said: list[str] = []
    for _ in range(2):
        with (tmp_path / "out").open("wb") as out:
            git_passthrough(repo, "status", stdout=out)
        said.append((tmp_path / "out").read_text(encoding="utf-8"))
        with pytest.raises(UnknownRevisionError):
            git_run(repo, "rev-parse", "--verify", "no-such-branch")

    assert all("Auf Branch main" in each for each in said)


def test_what_git_runs_keeps_the_users_locale(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only recorded, so it needn't be installed. Hooks run in git's sh on every system.
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    seen = tmp_path / "seen"
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-commit"
    hook.write_text(f'#!/bin/sh\necho "$LC_ALL $LANG" > "{seen.as_posix()}"\n', encoding="utf-8")
    hook.chmod(0o755)

    commit(repo, "hooked", quiet=True, allow_empty=True)

    assert seen.read_text(encoding="utf-8").strip() == "de_DE.UTF-8 fr_FR.UTF-8"


@pytest.mark.usefixtures("german")
def test_a_git_that_a_hook_runs_speaks_english_too(repo: Git, tmp_path: Path) -> None:
    # Its environment is the captured git's: GIT_TEXTDOMAINDIR, which git has no other way to
    # be given, reaches what git runs.
    said = tmp_path / "said"
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        f'#!/bin/sh\ngit rev-parse --verify no-such-branch 2> "{said.as_posix()}"\nexit 0\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)

    commit(repo, "hooked", quiet=True, allow_empty=True)

    assert "Needed a single revision" in said.read_text(encoding="utf-8")


def test_only_passthrough_reads_the_tools_stdin(repo: Git) -> None:
    # In a Python of its own, given stdin: on Windows, git inherits the process's standard
    # handle, not fd 0, so the tests' process can't stand in for it.
    script = (
        "import sys; from git_client import Git;"
        " from git_client.client import git_passthrough, git_run; git = Git(sys.argv[1]);"
        " print(git_run(git, 'hash-object', '--stdin'), flush=True);"
        " git_passthrough(git, 'hash-object', '--stdin')"
    )
    printed = subprocess.run(
        [sys.executable, "-c", script, repo.directory],
        input=b"the tool's\n",
        capture_output=True,
        check=True,
    ).stdout.split()

    # The ids of an empty blob, and of the tool's stdin.
    assert printed == [
        b"e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
        b"e6f364be0ca5213da8cb6a285b49e8438e386b94",
    ]


def test_importing_the_library_leaves_tempfile_out() -> None:
    # In a Python of its own, as pytest has imported it here: tempfile takes a few
    # milliseconds to import, which every tool would pay at its start.
    script = "import sys, git_client; print('tempfile' in sys.modules)"

    imported = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, check=True
    ).stdout

    assert imported.strip() == b"False"


def test_runs_in_its_directory_wherever_we_are(
    repo: Git, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    top = rev_parse(repo, show_toplevel=True)
    assert top is not None
    assert top.resolve() == Path(repo.directory).resolve()


def test_a_path_given_as_bytes_reaches_git(repo: Git) -> None:
    name = "café".encode()
    (Path(repo.directory) / "café").write_bytes(b"x\n")

    git_run_bytes(repo, "add", "--", name)

    assert git_run_bytes(repo, "diff", "--cached", "--name-only", "-z") == name + b"\0"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows passes arguments as str")
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS refuses a file name that isn't UTF-8")
def test_a_path_given_as_bytes_reaches_git_as_it_is(repo: Git) -> None:
    name = b"caf\xe9"
    (Path(repo.directory) / name.decode("utf-8", "surrogateescape")).write_bytes(b"x\n")

    git_run_bytes(repo, "add", "--", name)

    assert git_run_bytes(repo, "diff", "--cached", "--name-only", "-z") == name + b"\0"


@pytest.mark.usefixtures("fresh_find_git")
def test_find_git_never_takes_a_git_in_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "git.exe" if sys.platform == "win32" else "git"
    planted, real = tmp_path / "repo", tmp_path / "bin"
    for directory in (planted, real):
        directory.mkdir()
        (directory / name).write_bytes(b"")
        (directory / name).chmod(0o755)
    monkeypatch.chdir(planted)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(real)]))

    assert find_git() == str(real / name)


@pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows runs a batch file by its extension"
)
@pytest.mark.usefixtures("fresh_find_git")
def test_find_git_never_takes_a_batch_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # cmd.exe would read &, | and % in git's arguments (e.g. a branch name) as its own.
    shims, real = tmp_path / "shims", tmp_path / "bin"
    shims.mkdir()
    real.mkdir()
    for name in ("git.cmd", "git.bat"):
        (shims / name).write_text("@echo off\n", encoding="utf-8")
    (real / "git.exe").write_bytes(b"")
    monkeypatch.setenv("PATH", os.pathsep.join([str(shims), str(real)]))

    assert find_git() == str(real / "git.exe")


@pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows runs a batch file by its extension"
)
@pytest.mark.usefixtures("fresh_find_git")
@pytest.mark.parametrize("name", ["git-ai.cmd", "GIT.BAT"])
def test_find_git_refuses_a_batch_file_the_projects_variable_names(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # As on PATH: cmd.exe would read &, | and % in git's arguments as its own.
    monkeypatch.setenv("MY_PROJECT_GIT", f"C:\\tools\\{name}")

    with pytest.raises(ValueError, match="MY_PROJECT_GIT"):
        find_git("MY_PROJECT_GIT")


@pytest.mark.usefixtures("fresh_find_git")
def test_find_git_fails_rather_than_run_whatever_git_is_nearby(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(["", "."]))

    with pytest.raises(FileNotFoundError):
        find_git()


def test_passthrough_sends_gits_output_where_its_told(repo: Git, tmp_path: Path) -> None:
    with (tmp_path / "out").open("wb") as out:
        assert git_passthrough(repo, "rev-parse", "--abbrev-ref", "HEAD", stdout=out)
        assert not git_passthrough(
            repo, "rev-parse", "--quiet", "--verify", "no-such-branch", stdout=out
        )

    assert (tmp_path / "out").read_bytes().strip() == b"main"


def test_a_git_error_survives_pickling(repo: Git) -> None:
    with pytest.raises(GitError) as raised:
        git_run(repo, "show-ref", "--verify", "refs/heads/main", "refs/heads/nope")

    copy = pickle.loads(pickle.dumps(raised.value))

    assert (copy.command, copy.returncode, copy.stderr, copy.stdout) == (
        raised.value.command,
        raised.value.returncode,
        raised.value.stderr,
        raised.value.stdout,
    )


class ToolError(GitError):
    pass


def test_a_subclass_of_git_error_survives_pickling_with_its_notes() -> None:
    error = ToolError(["status"], 1, "boom")
    error.add_note("while checking the stack")

    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is ToolError
    assert copy.__notes__ == ["while checking the stack"]


def test_object_id_length_is_read_from_git_once(repo: Git, git_calls: list[GitCall]) -> None:
    git = Git(repo.directory, cache=GitCache(), backend=Backend.GIT)
    assert [git.object_id_length(), git.object_id_length()] == [40, 40]
    assert git_calls == [["rev-parse", "--show-object-format"]]


@pytest.mark.parametrize("cache", [None, GitCache()], ids=["uncached", "cached"])
def test_object_id_length_is_libgit2s_under_smart(
    repo: Git, git_calls: list[GitCall], cache: GitCache | None
) -> None:
    git = Git(repo.directory, cache=cache)
    assert [git.object_id_length(), git.object_id_length()] == [40, 40]
    assert git_calls == []


def test_object_id_length_of_sha256_is_gits_where_libgit2_cant_read_it(
    tmp_path: Path, git_calls: list[GitCall]
) -> None:
    init(Git(tmp_path), "sha256", object_format="sha256")
    git_calls.clear()

    assert Git(tmp_path / "sha256").object_id_length() == 64
    assert git_calls == [["rev-parse", "--show-object-format"]]
    with pytest.raises(NeedsGitError, match="sha256"):
        Git(tmp_path / "sha256", backend=Backend.LIBGIT2).object_id_length()


def test_object_id_length_asks_git_once_for_threads_asking_at_once(
    repo: Git, git_calls: list[GitCall]
) -> None:
    failures: list[None] = [None]

    class SlowGit(Git):
        """Takes long enough to answer that the threads all ask before it does, and fails the
        first time."""

        def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            time.sleep(0.05)
            if failures:
                failures.pop()
                raise GitError(args, 1, "failed")
            return super()._process(*args, **kwargs)

    git = SlowGit(repo.directory, cache=GitCache(), backend=Backend.GIT)

    def length(_: int) -> int | None:
        try:
            return git.object_id_length()
        except GitError:
            return None

    with ThreadPoolExecutor(4) as pool:
        lengths = list(pool.map(length, range(4)))

    # The thread that asked first failed; the others waited for it, then one asked again.
    assert sorted(lengths, key=str) == [40, 40, 40, None]
    assert git_calls == [["rev-parse", "--show-object-format"]]


def make_sha256_repo_with_sha1_ids(directory: Path) -> None:
    """A SHA-256 repository, `repo`, with one commit, that also knows each object's SHA-1 id
    (extensions.compatObjectFormat)."""
    init(Git(directory), "repo", object_format="sha256")
    git = Git(directory / "repo")
    git.write_configs(ConfigSet("extensions.compatObjectFormat", "sha1"))
    commit(git, "first", quiet=True, allow_empty=True)


def resolve_one(git: Git, name: str) -> str | None:
    return rev_parse(git, name)[0]


def resolve_with_cat_file(git: Git, name: str) -> str | None:
    with CatFile(git) as cat_file:
        return cat_file.resolve(name)


@pytest.mark.needs_git(2, 46, reason="extensions.compatObjectFormat")
@pytest.mark.parametrize("ask", [resolve_one, resolve_with_cat_file], ids=["resolve", "CatFile"])
def test_object_id_length_is_the_repositorys_whatever_ids_were_read(
    ask: Callable[[Git, str], str | None], repo_templates: RepoTemplates, tmp_path: Path
) -> None:
    try:
        repo_templates.build("sha256 with sha1 ids", make_sha256_repo_with_sha1_ids)
    except GitError as error:
        # As the git on macOS CI says: it's built without what makes the SHA-1 ids.
        if "compatibility hash algorithm support requires Rust" not in error.stderr:
            raise
        pytest.skip("this git can't keep SHA-1 ids beside SHA-256 ones (it's built without Rust)")
    git = Git(repo_templates.copy("sha256 with sha1 ids", tmp_path / "copy") / "repo")
    sha1 = git_output(git.directory, "rev-parse", "--output-object-format=sha1", "HEAD")

    assert ask(git, sha1) == sha1  # git gives a SHA-1 id back for one
    assert git.object_id_length() == 64


def test_a_failed_object_id_length_is_not_remembered(tmp_path: Path) -> None:
    git = Git(tmp_path / "later", cache=GitCache())
    (tmp_path / "later").mkdir()
    with pytest.raises(GitError):
        git.object_id_length()

    init(Git(tmp_path), "later")
    assert git.object_id_length() == 40


@pytest.mark.parametrize("client", [Git, ReadOnlyGit, FakeGit])
def test_object_id_length_given_starts_no_git(
    client: type[ReadOnlyGit], tmp_path: Path, git_calls: list[GitCall]
) -> None:
    # Not a repository: git, if asked, would fail.
    git = client(tmp_path, object_id_length=64)
    assert git.object_id_length() == 64
    assert git_calls == []


@pytest.mark.parametrize("length", [0, 39, 41, 63])
def test_object_id_length_given_is_40_or_64(length: int) -> None:
    with pytest.raises(ValueError, match="40 or 64"):
        Git(object_id_length=length)


def test_argument_list_too_long_is_a_launch_error(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_large(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.E2BIG, "argument list too long")

    monkeypatch.setattr("git_client.performance.subprocess.Popen", too_large)
    with pytest.raises(ArgumentListTooLongError) as caught:
        git_run(repo, "version")
    assert caught.value.command == ["version"]
    assert caught.value.returncode is None
    assert isinstance(caught.value.__cause__, OSError)


def test_windows_command_budget_measures_quoted_utf16_and_terminator() -> None:
    assert windows_command_units(["git", "x 😀"]) == 11


@pytest.mark.skipif(sys.platform == "win32", reason="Windows uses the quoted command line budget")
def test_posix_argument_budget_counts_encoded_arguments_and_environment(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    def limit(_name: str) -> int:
        return 16_384

    def environment(
        _git: ReadOnlyGit, env: Mapping[str, str] | None, **_options: object
    ) -> dict[str, str]:
        return dict(env or {})

    monkeypatch.setattr("git_client.client.os.sysconf", limit)
    monkeypatch.setattr("git_client.client.environment_for", environment)
    assert read_arguments_fit(repo, ["log", "x" * 7_000], None)
    assert not read_arguments_fit(repo, ["log", "é" * 7_000], None)
    assert not read_arguments_fit(repo, ["log"], {"GIT_BUDGET_TEST": "x" * 13_000})
