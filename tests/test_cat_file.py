import gc
import io
import os
import pickle
import subprocess
import sys
import threading
import time
import tracemalloc
import types
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Any

import pytest
from conftest import rev

from git_client import (
    Ancestor,
    Arg,
    Backend,
    CatFile,
    ConfigSet,
    CorruptObjectError,
    EnvValue,
    Git,
    GitError,
    GitTimeoutError,
    Head,
    NeedsGitError,
    NotARepositoryError,
    Peel,
    Reflog,
    RefUpdate,
    Rev,
    TreePath,
    UnknownRevisionError,
    Upstream,
    WrongTypeError,
    commit,
    commit_tree,
    encode,
    for_each_ref,
    hash_object,
    init,
    native,
    replace,
    tag,
    update_ref,
)
from git_client import cat_file as cat_file_module
from git_client.client import FATAL, git_popen, object_header
from git_client.testing import GitCall, real_git


def test_resolves_names_to_object_ids(repo: Git) -> None:
    with CatFile(repo) as cat_file:
        assert cat_file.resolve("HEAD") == rev(repo, "HEAD")
        assert cat_file.resolve(Peel("main", "tree")) == rev(repo, "main^{tree}")


def test_info_gives_the_type_and_size(repo: Git) -> None:
    with CatFile(repo) as cat_file:
        found = cat_file.info(TreePath("HEAD", "a"))

    assert found is not None
    assert (found.type, found.size) == ("blob", 2)


def test_a_name_that_names_nothing_resolves_to_none(repo: Git) -> None:
    with CatFile(repo) as cat_file:
        assert cat_file.resolve("no-such-branch") is None
        # "<name> missing", in three parts, the last two of which aren't a type and size.
        assert cat_file.resolve("no-such branch") is None
        # And again, with a byte that isn't UTF-8 (as decode gives a path).
        assert cat_file.resolve(TreePath("HEAD", "\udce9 x")) is None


# Which git would read as more than a name: syntax, or a line it would take otherwise (HEAD\r
# as HEAD).
@pytest.mark.parametrize("name", ["", "HEAD\nHEAD", "HEAD\r", "HEAD\0junk", "main@{u}", "HEAD~1"])
def test_a_str_that_isnt_a_name_raises_and_starts_no_git(
    repo: Git, name: str, git_calls: list[list[str]]
) -> None:
    with CatFile(repo) as cat_file:
        for read in (cat_file.info, cat_file.resolve, cat_file.verify):
            with pytest.raises(ValueError, match="isn't a name"):
                read(name)

    assert git_calls == []


def test_keeps_answering_after_a_name_git_exits_on(repo: Git) -> None:
    # main has no upstream: git cat-file exits rather than saying @{u} names nothing.
    with CatFile(repo) as cat_file:
        assert cat_file.resolve(Upstream("main")) is None
        assert cat_file.resolve("main") == rev(repo, "main")
        assert cat_file.resolve(Upstream("main")) is None
        assert cat_file.resolve("main") == rev(repo, "main")


def test_a_name_git_exits_on_starts_no_more_processes(
    repo: Git, git_calls: list[list[str]]
) -> None:
    # One process up to each name git exits on, and one more after it: no other to try the
    # name again, nor to check the repository, when the process that exited says enough.
    with CatFile(repo) as cat_file:
        assert cat_file.resolve("HEAD") is not None
        assert cat_file.resolve(Upstream("main")) is None
        assert cat_file.resolve("HEAD") is not None
        assert cat_file.resolve(Peel(Upstream("main"), "tree")) is None
        cat_file.close()
        assert cat_file.resolve(Upstream("main")) is None

    assert git_calls == [["cat-file", "--batch-command"]] * 3


def test_verify_gives_the_id_or_git_s_reason_without_another_process(
    repo: Git, git_calls: list[list[str]]
) -> None:
    with CatFile(repo) as cat_file:
        main = cat_file.verify("main")
        # Names cat-file says nothing of but "missing" (or "ambiguous"): in rev-parse's words.
        with pytest.raises(UnknownRevisionError) as missing:
            cat_file.verify("refs/heads/nope")
        # Names git exits on, at a later request, then at a new process's first.
        with pytest.raises(UnknownRevisionError) as no_upstream:
            cat_file.verify(Upstream("main"))
        with pytest.raises(UnknownRevisionError, match="log for 'HEAD' only has 1 entries"):
            cat_file.verify(Reflog("HEAD", 999))

    assert git_calls == [["cat-file", "--batch-command"]] * 2
    assert main == rev(repo, "main")
    assert (missing.value.stderr, missing.value.reason) == (
        "fatal: bad revision 'refs/heads/nope'",
        "",
    )
    assert no_upstream.value.stderr == "fatal: no upstream configured for branch 'main'"
    assert no_upstream.value.reason == no_upstream.value.stderr


def test_a_reason_crosses_from_a_worker_process(repo: Git) -> None:
    with CatFile(repo) as cat_file, pytest.raises(UnknownRevisionError) as raised:
        cat_file.verify("nope")

    copy = pickle.loads(pickle.dumps(raised.value))

    assert (copy.stderr, copy.reason) == ("fatal: bad revision 'nope'", "")


def test_verify_says_a_name_that_names_the_wrong_type_names_something(repo: Git) -> None:
    with CatFile(repo) as cat_file, pytest.raises(WrongTypeError) as raised:
        cat_file.verify(Peel(Peel("HEAD", "tree"), "commit"))

    assert (raised.value.expected, raised.value.found) == ("commit", "tree")
    assert "expected commit type, but the object dereferences to tree type" in str(raised.value)


def tag_main(git: Git) -> None:
    """Make a tag named main, like the branch: git warns that main is ambiguous, but
    resolves it."""
    tag(git, "main", Head())


def test_info_gives_what_git_warned_of_the_name(
    repo_from: Callable[[str, Callable[[Git], None]], Git],
) -> None:
    repo = repo_from("main-tag", tag_main)

    with CatFile(repo) as cat_file:
        ambiguous = cat_file.info("main")
        branch = cat_file.info("refs/heads/main")

    assert ambiguous is not None and branch is not None
    assert ambiguous.warnings == ("warning: refname 'main' is ambiguous.",)
    assert branch.warnings == ()


# What str.splitlines() ends a line at, and str.strip() strips, besides ASCII: all fine in a ref
# name.
LINE_BREAKS = ["\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("char", LINE_BREAKS)
def test_info_keeps_a_warning_that_quotes_a_name_with_a_line_break_whole(
    repo: Git, char: str
) -> None:
    name = f"a{char}b"
    head = rev(repo, "HEAD")
    update_ref(repo, [RefUpdate(f"refs/heads/{name}", head)])
    update_ref(repo, [RefUpdate(f"refs/tags/{name}", head)])

    with CatFile(repo) as cat_file:
        info = cat_file.info(name)

    assert info is not None
    assert info.warnings == (f"warning: refname '{name}' is ambiguous.",)


@pytest.mark.parametrize("char", LINE_BREAKS)
def test_verify_keeps_a_reason_that_quotes_a_name_with_a_line_break_whole(
    repo: Git, char: str
) -> None:
    name = f"a{char}b"
    update_ref(repo, [RefUpdate(f"refs/heads/{name}", rev(repo, "HEAD"))])

    with CatFile(repo) as cat_file, pytest.raises(UnknownRevisionError) as raised:
        cat_file.verify(Upstream(name))

    assert raised.value.reason == f"fatal: no upstream configured for branch '{name}'"


def warn_as_git_starts(git: Git) -> None:
    """Set a config key git warns of as it starts, as deprecated."""
    git.write_configs(ConfigSet("core.fsyncObjectFiles", "true"))


@pytest.mark.parametrize("env", [{}, {"GIT_TRACE": "2"}], ids=["config", "trace"])
def test_what_git_says_as_it_starts_is_of_no_name(
    repo_from: Callable[[str, Callable[[Git], None]], Git],
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    repo = repo_from("warns-as-git-starts", warn_as_git_starts)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    git = Git(repo.directory)

    with CatFile(git) as cat_file:
        head = cat_file.info("HEAD")
    with CatFile(git) as cat_file, pytest.raises(UnknownRevisionError) as raised:
        cat_file.verify("nope")

    assert head is not None and head.warnings == ()
    assert (raised.value.stderr, raised.value.reason) == ("fatal: bad revision 'nope'", "")


def break_a_ref(git: Git) -> None:
    """Make refs/heads/broken a ref file that holds no id, which git warns of and ignores."""
    (Path(git.directory) / ".git" / "refs" / "heads" / "broken").write_text(
        "garbage\n", encoding="utf-8"
    )


def test_a_warning_is_no_reason(repo_from: Callable[[str, Callable[[Git], None]], Git]) -> None:
    repo = repo_from("broken-ref", break_a_ref)

    with CatFile(repo) as cat_file, pytest.raises(UnknownRevisionError) as raised:
        cat_file.verify("broken")

    assert raised.value.stderr == (
        "warning: ignoring broken ref refs/heads/broken\nfatal: bad revision 'broken'"
    )
    assert raised.value.reason == ""


def test_verify_gives_only_what_git_said_of_that_name(
    repo_from: Callable[[str, Callable[[Git], None]], Git],
) -> None:
    repo = repo_from("main-tag", tag_main)

    with CatFile(repo) as cat_file:
        assert cat_file.verify("main") == rev(repo, "refs/heads/main")
        with pytest.raises(UnknownRevisionError) as raised:
            cat_file.verify("no-such-branch")

    assert raised.value.stderr == "fatal: bad revision 'no-such-branch'"


class StartsKeepingGit(Git):
    """A Git that keeps each long-lived process it starts. It runs git itself: Git for
    Windows' launcher on PATH starts git as a child, which killing the launcher leaves
    running."""

    def __init__(self, directory: str) -> None:
        super().__init__(directory, program=real_git(), backend=Backend.GIT)
        self.started: list[subprocess.Popen[bytes]] = []

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        self.started.append(super()._popen(*args, env=env, stderr=stderr))
        return self.started[-1]


def test_a_process_that_stopped_between_requests_is_started_again(repo: Git) -> None:
    git = StartsKeepingGit(repo.directory)

    with CatFile(git) as cat_file:
        cat_file.resolve("main")
        git.started[-1].kill()  # by the OOM killer, say
        git.started[-1].wait()

        assert cat_file.resolve("main") == rev(repo, "main")
        assert cat_file.read(rev(repo, "HEAD:a")) == ("blob", b"a\n")
    assert len(git.started) == 2


def test_a_cat_file_no_longer_used_stops_its_process(repo: Git) -> None:
    git = StartsKeepingGit(repo.directory)
    cat_file = CatFile(git)
    cat_file.resolve("HEAD")

    del cat_file

    assert git.started[0].poll() is not None


def test_exiting_leaves_a_cat_file_another_thread_uses_alone(repo: Git) -> None:
    # A daemon thread's requests carry on as Python exits, rather than lose the process.
    script = """
import sys, threading, time
from git_client import CatFile, Git
cat_file = CatFile(Git(sys.argv[1], program=sys.argv[2]))
def resolve():
    while True:
        cat_file.resolve("HEAD")
threading.Thread(target=resolve, daemon=True).start()
time.sleep(0.2)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, repo.directory, real_git()],
        capture_output=True,
        check=True,
    )

    assert b"Exception in thread" not in result.stderr


class InterruptedPipe(io.BufferedWriter):
    """CatFile's end of its process's stdin, which raises KeyboardInterrupt from a flush (once
    it has sent what was written) while `interrupt` says so, as Ctrl-C could as CatFile waits
    for the answer."""

    def __init__(self, pipe: io.FileIO) -> None:
        super().__init__(pipe)
        self.interrupt = False

    def flush(self) -> None:
        super().flush()
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt


class InterruptibleGit(StartsKeepingGit):
    """A Git whose long-lived processes' stdin is an InterruptedPipe."""

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        process = super()._popen(*args, env=env, stderr=stderr)
        assert process.stdin is not None
        pipe = io.FileIO(os.dup(process.stdin.fileno()), "w")
        process.stdin.close()
        process.stdin = InterruptedPipe(pipe)
        return process

    def interrupt(self) -> None:
        """Interrupt the next request, once it's sent."""
        stdin = self.started[-1].stdin
        assert isinstance(stdin, InterruptedPipe)
        stdin.interrupt = True


def test_a_request_interrupted_once_sent_leaves_no_answer_for_the_next(repo: Git) -> None:
    git = InterruptibleGit(repo.directory)
    commit, blob = rev(repo, "HEAD"), rev(repo, "HEAD:a")

    with CatFile(git) as cat_file:
        cat_file.resolve("HEAD")
        git.interrupt()
        with pytest.raises(KeyboardInterrupt):
            cat_file.resolve(Peel("HEAD", "tree"))
        assert cat_file.resolve("HEAD") == commit
        git.interrupt()
        with pytest.raises(KeyboardInterrupt):
            cat_file.read(commit)
        assert cat_file.read(blob) == ("blob", b"a\n")


def test_a_read_interrupted_before_its_content_leaves_none_for_the_next(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Content whose first line reads as an object's header: the answer to the next request,
    # if it were left in the pipe.
    blob = hash_object(repo, [encode(f"{'1' * 40} commit 1\n")], write=True)[0]

    def interrupted(line: bytes) -> tuple[str, str, int] | None:
        """object_header, interrupted at the header of blob's content (by Ctrl-C, say)."""
        header = object_header(line)
        if header is not None and header[0] == blob:
            raise KeyboardInterrupt
        return header

    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:
        cat_file.resolve("HEAD")
        with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
            patched.setattr("git_client.cat_file.object_header", interrupted)
            cat_file.read(blob)
        assert cat_file.resolve("HEAD") == rev(repo, "HEAD")


def test_a_process_whose_setting_up_fails_is_stopped(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = StartsKeepingGit(repo.directory)

    def cant_read(pipe: IO[bytes]) -> None:
        raise RuntimeError("can't start new thread")  # as Windows' reading thread can

    with CatFile(git) as cat_file:
        with monkeypatch.context() as patched, pytest.raises(RuntimeError):
            patched.setattr("git_client.cat_file.Output", cant_read)
            cat_file.resolve("HEAD")
        assert git.started[0].wait(10) is not None
        assert cat_file.resolve("HEAD") == rev(repo, "HEAD")


def test_a_stop_interrupted_leaves_the_next_request_another_process(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    end = cat_file_module._end  # pyright: ignore[reportPrivateUsage]

    def interrupted(*args: Any) -> None:
        """_end, then Ctrl-C (a second one, say, as it waits for the process to exit)."""
        end(*args)
        raise KeyboardInterrupt

    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:
        with monkeypatch.context() as patched:
            patched.setattr(cat_file_module, "_end", interrupted)
            cat_file.resolve("HEAD")
            with pytest.raises(KeyboardInterrupt):
                cat_file.close()
        assert cat_file.resolve("HEAD") == rev(repo, "HEAD")


class KeepsItsCatFile(StartsKeepingGit):
    """A client with a CatFile of its own, which holds it weakly."""

    def __init__(self, directory: str) -> None:
        super().__init__(directory)
        self.cat_file = CatFile(self, weak=True)


def test_a_client_that_keeps_a_cat_file_stops_it_when_no_longer_used(repo: Git) -> None:
    # By its reference count, rather than whenever the garbage collector gets to it.
    git = KeepsItsCatFile(repo.directory)
    git.cat_file.resolve("HEAD")
    started = git.started
    gc.disable()
    try:
        del git
        assert started[0].poll() is not None
    finally:
        gc.enable()


def test_a_cat_file_whose_git_is_gone_raises(repo: Git) -> None:
    cat_file = CatFile(Git(repo.directory), weak=True)

    with pytest.raises(ReferenceError):
        cat_file.resolve("HEAD")


def test_a_directory_that_isnt_a_repository_is_an_error_not_an_empty_answer(
    tmp_path: Path,
) -> None:
    (tmp_path / "plain").mkdir()
    git = Git(tmp_path / "plain", ceiling_directories=[tmp_path])

    with CatFile(git) as cat_file:
        with pytest.raises(NotARepositoryError):
            cat_file.resolve("HEAD")
        with pytest.raises(NotARepositoryError):
            cat_file.read("0" * 40)


def test_a_broken_config_is_an_error_not_an_empty_answer(repo: Git) -> None:
    with (Path(repo.directory) / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[core\n")

    with CatFile(repo) as cat_file, pytest.raises(GitError, match="bad config line"):
        cat_file.resolve("HEAD")


def test_threads_can_share_it(repo: Git) -> None:
    expected: dict[Rev, str | None] = {
        "HEAD": rev(repo, "HEAD"),
        Peel("HEAD", "tree"): rev(repo, "HEAD^{tree}"),
        TreePath("HEAD", "a"): rev(repo, "HEAD:a"),
        "no-such-branch": None,
    }
    wrong: list[tuple[Rev, str | None]] = []

    def resolve_each(cat_file: CatFile) -> None:
        for _ in range(50):
            for name, object_id in expected.items():
                if (found := cat_file.resolve(name)) != object_id:
                    wrong.append((name, found))

    with CatFile(repo) as cat_file:
        threads = [
            threading.Thread(target=resolve_each, args=(cat_file,), daemon=True) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))

    assert not any(thread.is_alive() for thread in threads)  # out of step, they'd hang
    assert wrong == []


def test_sees_refs_as_they_are_when_asked(repo: Git) -> None:
    with CatFile(repo) as cat_file:
        before = cat_file.resolve("main")
        commit(repo, "second", quiet=True, allow_empty=True)

        assert cat_file.resolve("main") != before
        assert cat_file.resolve("main") == rev(repo, "main")


def test_reads_replace_refs_once_until_closed(repo: Git) -> None:
    head = rev(repo, "HEAD")
    replacement = commit_tree(repo, Peel(head, "tree"), [], "replacement\n")
    # Backend.GIT: libgit2 would answer the first read, and git the next, which sees them.
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:
        before = cat_file.read(head)
        replace(repo, head, replacement)

        assert cat_file.read(head) == before
        cat_file.close()
        assert cat_file.read(head) == cat_file.read(replacement) != before


def test_libgit2_looks_for_replace_refs_once_until_closed(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Listing every ref, as looking for them does, costs time in proportion to how many.
    looks: list[object] = []
    look = native._refuse_replace_refs  # pyright: ignore[reportPrivateUsage]

    def counted(repository: Any) -> None:
        looks.append(repository)
        look(repository)

    head = rev(repo, "HEAD")
    monkeypatch.setattr(native, "_refuse_replace_refs", counted)

    with CatFile(repo) as cat_file:
        cat_file.read(head)
        assert cat_file.resolve("HEAD") == head
        assert cat_file.info(head) is not None
        assert len(looks) == 1
        cat_file.close()
        cat_file.read(head)
        assert len(looks) == 2


def test_reads_an_objects_type_and_content(repo: Git) -> None:
    blob = rev(repo, "HEAD:a")

    with CatFile(repo) as cat_file:
        assert cat_file.read(blob) == ("blob", b"a\n")
        kind, commit = cat_file.read(rev(repo, "HEAD"))

    assert kind == "commit"
    assert commit.endswith(b"\n\nfirst\n")


READ_AHEAD = cat_file_module._READ_AHEAD  # pyright: ignore[reportPrivateUsage]


def read_with_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have Outputs read their pipes with a thread, as on Windows, where only that runs: so that
    it's tested on every system."""
    monkeypatch.setattr(cat_file_module, "sys", types.SimpleNamespace(platform="win32"))


@pytest.fixture(params=["poll", "thread"])
def reading(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """How Outputs read their pipes: with poll, as on Linux and macOS, or with a thread (see
    read_with_a_thread)."""
    if request.param == "poll" and sys.platform == "win32":
        pytest.skip("Windows can't poll a pipe")
    if request.param == "thread":
        read_with_a_thread(monkeypatch)
    return str(request.param)


def chunks_read_ahead(output: Any) -> int:
    """How many chunks an Output's thread holds that no read has taken, once it holds as many
    as it may: it should then wait for room."""
    deadline = time.monotonic() + 10
    while output._chunks.qsize() < READ_AHEAD:
        assert time.monotonic() < deadline, "the thread didn't read ahead"
        time.sleep(0.01)
    time.sleep(0.05)  # Time to read more, which it mustn't.
    return output._chunks.qsize()


def test_reading_a_large_object_holds_it_once(
    repo: Git, monkeypatch: pytest.MonkeyPatch, reading: str
) -> None:
    size = 8 * 1024 * 1024
    [blob] = hash_object(repo, [b"x" * size], write=True)
    read = cat_file_module.Output.read
    read_ahead: list[int] = []

    def once_read_ahead(output: Any, size: int, deadline: float | None) -> bytes:
        """Output.read, once its thread holds all it may: that's held besides the object."""
        if size > 1 and reading == "thread":
            read_ahead.append(chunks_read_ahead(output))
        return read(output, size, deadline)

    monkeypatch.setattr(cat_file_module.Output, "read", once_read_ahead)
    with CatFile(Git(repo.directory, backend=Backend.GIT)) as cat_file:
        cat_file.resolve("HEAD")
        tracemalloc.start()
        try:
            _, content = cat_file.read(blob)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert len(content) == size
    assert peak < 1.25 * size
    assert read_ahead == ([READ_AHEAD] if reading == "thread" else [])


def test_closing_output_whose_thread_waits_for_room_lets_git_exit(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_with_a_thread(monkeypatch)
    [blob] = hash_object(repo, [b"x" * (8 * 1024 * 1024)], write=True)
    process = git_popen(repo, "cat-file", "--batch")
    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(blob.encode() + b"\n")
        process.stdin.flush()
        output = cat_file_module.Output(process.stdout)
        chunks_read_ahead(output)

        output.close()
        process.stdin.close()

        # The thread closes the pipe, so git's writes of the rest fail, and it exits.
        assert process.wait(10) is not None
    finally:
        process.kill()
        process.wait()


def test_reads_an_object_of_the_type_asked_for(repo: Git) -> None:
    commit, tree = rev(repo, "HEAD"), rev(repo, "HEAD^{tree}")
    blob = rev(repo, "HEAD:a")

    with CatFile(repo) as cat_file:
        assert cat_file.read(blob, "blob") == ("blob", b"a\n")
        # A commit's tree, as `git cat-file tree <commit>` reads it.
        assert cat_file.read(commit, "tree") == cat_file.read(tree)
        with pytest.raises(WrongTypeError) as raised:
            cat_file.read(blob, "commit")
        with pytest.raises(UnknownRevisionError):
            cat_file.read("0" * 40, "commit")
        with pytest.raises(ValueError):  # from a caller whose types aren't checked
            cat_file.read(commit, "HEAD")  # pyright: ignore[reportArgumentType]

    assert (raised.value.expected, raised.value.found) == ("commit", "blob")
    assert "expected commit type, but the object dereferences to blob type" in str(raised.value)


def test_reading_an_object_that_isnt_there_fails(repo: Git) -> None:
    with CatFile(repo) as cat_file:
        with pytest.raises(UnknownRevisionError, match="0{40}"):
            cat_file.read("0" * 40)
        with pytest.raises(ValueError):
            cat_file.read("main")
        # And it's still in step.
        assert cat_file.read(rev(repo, "HEAD:a")) == ("blob", b"a\n")


def test_a_corrupt_object_isnt_taken_for_a_missing_one(damaged_repo: Git) -> None:
    commit = for_each_ref(damaged_repo, "refs/heads/main")["refs/heads/main"].object  # not read
    top = Path(damaged_repo.directory)
    blob = hash_object(damaged_repo, [(top / "a").read_bytes()], path="a")[
        0
    ]  # HEAD:a would read the commit

    with CatFile(damaged_repo) as cat_file:
        # cat-file exits on it, at a new process's first request.
        with pytest.raises(CorruptObjectError, match=f"object {commit} .* is corrupt"):
            cat_file.resolve(Peel("main", "tree"))
        # Loose, it says the name is missing; packed, it exits.
        with pytest.raises(CorruptObjectError):
            cat_file.verify(Ancestor("HEAD", 1))
        # Loose, it says the object is missing; packed, it stops after the header.
        with pytest.raises(CorruptObjectError):
            cat_file.read(commit)
        with pytest.raises(CorruptObjectError):
            cat_file.read(commit, "tree")
        # What isn't damaged is read, and what isn't there is still missing.
        assert cat_file.read(blob) == ("blob", b"a\n")
        assert cat_file.resolve("no-such-branch") is None
        assert cat_file.resolve(Upstream("main")) is None
        with pytest.raises(UnknownRevisionError):
            cat_file.verify("no-such-branch")
        with pytest.raises(UnknownRevisionError):
            cat_file.read("0" * 40)


def test_a_corrupt_object_cat_file_answers_of_keeps_its_process(
    repo: Git, git_version: tuple[int, int, int]
) -> None:
    commit, blob = rev(repo, "HEAD"), rev(repo, "HEAD:a")
    loose = Path(repo.directory) / ".git" / "objects" / commit[:2] / commit[2:]
    loose.chmod(0o644)  # git makes it read-only
    loose.write_bytes(b"garbage")
    git = StartsKeepingGit(repo.directory)

    with CatFile(git) as cat_file:
        # cat-file says HEAD~1 is missing, and what's damaged on stderr: an answer in full.
        with pytest.raises(CorruptObjectError):
            cat_file.verify(Ancestor("HEAD", 1))
        assert cat_file.resolve(blob) == blob
    # So its process is kept. git 2.36 dies on it instead ("fatal: loose object ... is
    # corrupt"), and CatFile starts another. Which release stopped dying isn't pinned down:
    # CI runs 2.36 and the newest git, where it answers.
    expected = [FATAL, 0] if git_version < (2, 37) else [0]
    assert [process.returncode for process in git.started] == expected


def test_works_in_a_sha256_repository(tmp_path: Path) -> None:
    git = Git(tmp_path / "repo")
    init(Git(tmp_path), str(tmp_path / "repo"), object_format="sha256")
    blob = hash_object(git, [encode("content\n")], write=True)[0]

    with CatFile(git) as cat_file:
        assert len(blob) == 64
        assert cat_file.resolve(blob) == blob
        assert cat_file.read(blob) == ("blob", b"content\n")


def test_a_libgit2_client_in_a_sha256_repository_runs_no_git_to_read(
    tmp_path: Path, git_calls: list[GitCall]
) -> None:
    init(Git(tmp_path), str(tmp_path / "repo"), object_format="sha256")
    blob = hash_object(Git(tmp_path / "repo"), [encode("content\n")], write=True)[0]
    git_calls.clear()

    with CatFile(Git(tmp_path / "repo", backend=Backend.LIBGIT2)) as cat_file:
        with pytest.raises(NeedsGitError):
            cat_file.read(blob)
        with pytest.raises(NeedsGitError):
            cat_file.read(blob, "blob")
    assert git_calls == []


def test_its_process_holds_no_descriptor_of_ours_open(repo: Git) -> None:
    # One the tool inherited, say, or a pipe another thread was setting up for its process:
    # held by a cat-file that lives as long as the tool, it would never see EOF.
    read_end, write_end = os.pipe()
    os.set_inheritable(write_end, True)
    with CatFile(repo) as cat_file:
        cat_file.resolve("HEAD")
        os.close(write_end)
        os.set_blocking(read_end, False)
        try:
            assert os.read(read_end, 1) == b""
        finally:
            os.close(read_end)


def test_stopping_leaves_no_pipe_open(repo: Git) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        cat_file = CatFile(repo)
        cat_file.resolve(Upstream("main"))  # git exits, and the next request starts another
        cat_file.resolve("main")
        cat_file.close()
        del cat_file
        gc.collect()

    assert [w for w in caught if issubclass(w.category, ResourceWarning)] == []


class GitThatCantStart(Git):
    """A git whose long-lived process can't start (e.g. a tool's that's shutting down)."""

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        raise RuntimeError("not now")


def test_a_process_that_cant_start_leaves_no_file_open(repo: Git) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        cat_file = CatFile(GitThatCantStart(repo.directory, backend=Backend.GIT))
        with pytest.raises(RuntimeError):
            cat_file.resolve("HEAD")
        del cat_file
        gc.collect()

    assert [w for w in caught if issubclass(w.category, ResourceWarning)] == []


class GitThatDropsStderr(Git):
    """A git whose popen takes `stderr`, but doesn't pass it on."""

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        return super()._popen(*args, env=env)


def test_verify_says_so_when_git_said_nothing_of_the_name(repo: Git) -> None:
    with (
        CatFile(GitThatDropsStderr(repo.directory)) as cat_file,
        pytest.raises(UnknownRevisionError) as raised,
    ):
        cat_file.verify(Upstream("main"))

    assert (
        raised.value.stderr
        == "fatal: bad revision 'main@{upstream}': git exited without saying why"
    )
    assert raised.value.reason == ""


class GitWithoutBatchCommand(Git):
    """A git older than 2.36, whose cat-file exits with a usage error at --batch-command."""

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(129)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )


def test_a_git_without_batch_command_is_an_error_not_an_empty_answer(repo: Git) -> None:
    with (
        CatFile(GitWithoutBatchCommand(repo.directory, backend=Backend.GIT)) as cat_file,
        pytest.raises(GitError, match="2.36"),
    ):
        cat_file.resolve("HEAD")


class GitThatDiesMidObject(Git):
    """A git whose cat-file answers the request CatFile sends first, then says an object has
    100 bytes, and stops after 10."""

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        script = (
            "import sys; sys.stdin.readline();"
            " sys.stdout.write('0' * 40 + ' missing\\n'); sys.stdout.flush();"
            " sys.stdin.readline(); sys.stdout.write(sys.argv[1] + ' blob 100\\n' + 'x' * 10)"
        )
        return subprocess.Popen(
            [sys.executable, "-c", script, "1" * 40],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )


def test_an_object_cut_short_is_an_error_not_its_content(repo: Git) -> None:
    with (
        CatFile(GitThatDiesMidObject(repo.directory, backend=Backend.GIT)) as cat_file,
        pytest.raises(GitError, match="10 of its 100 bytes"),
    ):
        cat_file.read("1" * 40)


class GitThatAnswersOnce(Git):
    """A git whose cat-file answers the first request (and the one CatFile sends first, before
    it) with an object, then runs `then` (Python), whatever it's asked."""

    def __init__(self, directory: str, then: str) -> None:
        super().__init__(directory, backend=Backend.GIT)
        self.then = then
        self.started: list[subprocess.Popen[bytes]] = []

    def _popen(
        self,
        *args: Arg,
        env: Mapping[str, EnvValue] | None = None,
        stderr: int | IO[bytes] = subprocess.DEVNULL,
    ) -> subprocess.Popen[bytes]:
        script = (
            "import os, sys, time\n"
            "for _ in range(2):\n"
            "    sys.stdin.readline()\n"
            "    sys.stdout.write(sys.argv[1] + ' commit 1\\n'); sys.stdout.flush()\n" + self.then
        )
        self.started.append(
            subprocess.Popen(
                [sys.executable, "-c", script, "1" * 40],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
        )
        return self.started[-1]


# As a lazy fetch in a partial clone can: git exits once it's done with what it writes.
WRITES_ON = """
try:
    while True:
        sys.stdout.write("x" * 65536)
except OSError:
    os._exit(3)
"""


def test_closing_stops_a_process_writing_what_nothing_reads(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("git_client.cat_file.EXIT_WAIT", 60)  # past which it would be killed
    git = GitThatAnswersOnce(repo.directory, WRITES_ON)
    cat_file = CatFile(git)
    cat_file.resolve("HEAD")

    cat_file.close()

    assert git.started[0].returncode == 3


def test_closing_kills_a_process_that_doesnt_exit(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("git_client.cat_file.EXIT_WAIT", 0.01)
    git = GitThatAnswersOnce(repo.directory, "time.sleep(60)")
    cat_file = CatFile(git)
    cat_file.resolve("HEAD")

    cat_file.close()

    assert git.started[0].returncode not in (None, 0)


@pytest.mark.parametrize(
    "answer", ["", f"{'1' * 40} blob 100\n" + "x" * 10], ids=["nothing", "part of an object"]
)
def test_a_request_past_the_client_s_timeout_stops_the_process(repo: Git, answer: str) -> None:
    then = (
        "sys.stdin.readline(); sys.stderr.write('still looking\\n'); sys.stderr.flush()\n"
        f"sys.stdout.write({answer!r}); sys.stdout.flush(); time.sleep(60)"
    )
    git = GitThatAnswersOnce(repo.directory, then)

    with CatFile(git) as cat_file:
        cat_file.resolve("HEAD")  # with no timeout: Python's start isn't timed
        git.timeout = 0.2
        with pytest.raises(GitTimeoutError) as raised:
            cat_file.read("1" * 40)
        assert git.started[0].poll() is not None
        git.timeout = None
        # Another process answers the next.
        assert cat_file.resolve("HEAD") == "1" * 40
    assert len(git.started) == 2
    assert raised.value.stderr == "still looking"
    assert raised.value.__notes__ == [f"no answer for {'1' * 40} within 0.2 seconds"]
