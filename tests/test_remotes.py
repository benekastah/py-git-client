import pickle
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest
from conftest import ALLOW_FILE_PROTOCOL, object_type, rev

from git_client import (
    Arg,
    ConfigSet,
    CreateBranch,
    FetchRef,
    FetchRefspec,
    FetchRejectedError,
    FetchResult,
    FetchStatus,
    Git,
    GitError,
    PushUpdate,
    RefUpdate,
    RemoteError,
    RemoteRefs,
    RemoteUrls,
    branch,
    commit,
    commit_tree,
    fetch,
    for_each_ref,
    init,
    ls_remote,
    pull,
    push,
    remote,
    remote_add,
    rev_parse,
    submodule_add,
    symbolic_ref,
    update_ref,
)
from git_client.client import git_run
from git_client.testing import FakeGit, GitCall

Changes = Callable[[Git], None]

NEEDS_PORCELAIN = pytest.mark.needs_git(2, 41, reason="for fetch --porcelain")


def make_remote(git: Git) -> None:
    """make_repo's repository with a remote, origin (`../origin.git`), fetched once (with no
    FETCH_HEAD), then changed: `moved` fast-forwarded to `next`, `forced` rewritten to
    `loose`, `gone` deleted, `new` (at `next`) and the tag `late` (at `other`) added.
    refs/ids/ names the commits: `first` (main), `next` and `other` on it, and `loose`, a root
    commit. Local branches `local` and `local-forced` are at first."""
    first = rev(git, "HEAD")
    tree = rev(git, "HEAD^{tree}")
    ids = {
        "first": first,
        "next": commit_tree(git, tree, [first], "next\n"),
        "other": commit_tree(git, tree, [first], "other\n"),
        "loose": commit_tree(git, tree, [], "loose\n"),
    }
    update_ref(git, [RefUpdate(f"refs/ids/{name}", object_id) for name, object_id in ids.items()])
    init(git, "../origin.git", bare=True)
    # Relative, so a copy of the template fetches from its own copy of origin.
    remote_add(git, "origin", "../origin.git")
    branches = ("moved", "forced", "gone", "kept")
    updates = [PushUpdate(f"refs/ids/{name}", f"refs/ids/{name}") for name in ids]
    updates += [PushUpdate(f"refs/heads/{name}", first) for name in branches]
    push(git, "origin", updates)
    fetch(git, ["origin"], write_fetch_head=False)
    branch(git, create=CreateBranch("local", first))
    branch(git, create=CreateBranch("local-forced", first))
    changes = {"heads/moved": ids["next"], "heads/forced": ids["loose"], "heads/gone": None,
               "heads/new": ids["next"], "tags/late": ids["other"]}  # fmt: skip
    origin = Git(Path(git.directory).parent / "origin.git")
    update_ref(origin, [RefUpdate(f"refs/{ref}", to) for ref, to in changes.items()])


@pytest.fixture
def origin_fetched(repo_from: Callable[[str, Changes], Git]) -> tuple[Git, dict[str, str]]:
    """make_remote's repository, and its refs/ids/ commits by name."""
    git = repo_from("remote", make_remote)
    ids = for_each_ref(git, "refs/ids/")
    return git, {name.removeprefix("refs/ids/"): ref.object for name, ref in ids.items()}


def tracking(git: Git) -> dict[str, str]:
    """The repository's remote-tracking refs and tags, and where each points."""
    found = for_each_ref(git, "refs/remotes/", "refs/tags/")
    return {name: ref.object for name, ref in found.items()}


@NEEDS_PORCELAIN
def test_fetch_updates_and_prunes_and_reports_each_ref(
    origin_fetched: tuple[Git, dict[str, str]], git_calls: list[GitCall]
) -> None:
    git, ids = origin_fetched
    first, next_, loose = ids["first"], ids["next"], ids["loose"]
    git_calls.clear()

    result = fetch(git, ["origin"], prune=True, tags=False)

    assert len(git_calls) == 1
    assert result.returncode == 0
    assert result.refs is not None
    assert sorted(result.refs, key=lambda ref: ref.ref) == [
        FetchRef("refs/remotes/origin/forced", FetchStatus.FORCED, first, loose),
        FetchRef("refs/remotes/origin/gone", FetchStatus.PRUNED, first, None),
        FetchRef("refs/remotes/origin/moved", FetchStatus.FAST_FORWARD, first, next_),
        FetchRef("refs/remotes/origin/new", FetchStatus.NEW, None, next_),
    ]
    assert tracking(git) == {
        "refs/remotes/origin/forced": loose,
        "refs/remotes/origin/kept": first,
        "refs/remotes/origin/moved": next_,
        "refs/remotes/origin/new": next_,
    }


@NEEDS_PORCELAIN
def test_refspecs_say_where_each_goes_and_only_force_forces(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched

    with pytest.raises(FetchRejectedError) as raised:
        fetch(
            git,
            ["origin"],
            [
                FetchRefspec("refs/heads/forced", "refs/heads/local"),
                FetchRefspec("refs/heads/forced", "refs/heads/local-forced", force=True),
                FetchRefspec("refs/heads/moved"),
            ],
            tags=False,
        )

    result = raised.value.result
    assert result.returncode == raised.value.returncode == 1  # the rejection
    assert result.refs is not None
    assert set(result.refs) == {
        FetchRef("refs/heads/local", FetchStatus.REJECTED, ids["first"], ids["loose"]),
        FetchRef("refs/heads/local-forced", FetchStatus.FORCED, ids["first"], ids["loose"]),
        FetchRef("FETCH_HEAD", FetchStatus.NEW, None, ids["next"]),
        # What a named remote's config tracks, git updates too.
        FetchRef("refs/remotes/origin/forced", FetchStatus.FORCED, ids["first"], ids["loose"]),
        FetchRef("refs/remotes/origin/moved", FetchStatus.FAST_FORWARD, ids["first"], ids["next"]),
    }
    heads = for_each_ref(git, "refs/heads/")
    assert heads["refs/heads/local"].object == ids["first"]
    assert heads["refs/heads/local-forced"].object == ids["loose"]
    copy = pickle.loads(pickle.dumps(raised.value))  # e.g. from a worker process
    assert (type(copy), copy.result) == (FetchRejectedError, result)


def test_an_inherited_fetch_rejected_raises_a_plain_git_error(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    spec = FetchRefspec("refs/heads/forced", "refs/heads/local")

    # Without --porcelain, git reports no ref a program can read: a plain GitError.
    with pytest.raises(GitError) as raised:
        fetch(git, ["origin"], [spec], tags=False, inherit_output=True)

    assert (type(raised.value), raised.value.returncode) == (GitError, 1)
    assert for_each_ref(git, "refs/heads/")["refs/heads/local"].object == ids["first"]


@NEEDS_PORCELAIN
def test_tags_and_no_fetch_head(origin_fetched: tuple[Git, dict[str, str]]) -> None:
    git, ids = origin_fetched

    result = fetch(git, ["origin"], [FetchRefspec("refs/heads/moved")], tags=True,
                   write_fetch_head=False)  # fmt: skip

    assert result.refs is not None
    assert set(result.refs) == {
        FetchRef("refs/remotes/origin/moved", FetchStatus.FAST_FORWARD, ids["first"], ids["next"]),
        FetchRef("refs/tags/late", FetchStatus.NEW, None, ids["other"]),
    }
    assert rev_parse(git, "FETCH_HEAD")[0] is None
    assert tracking(git)["refs/tags/late"] == ids["other"]


def remote_only_commit(git: Git) -> str:
    """A commit only origin has, on its branch `moved`, with origin's HEAD at that branch
    (which git from 2.48 would create refs/remotes/origin/HEAD for, as it fetches)."""
    origin = Git(Path(git.directory).parent / "origin.git")
    made = commit_tree(origin, rev(origin, "refs/heads/moved^{tree}"), [], "remote only\n")
    update_ref(origin, [RefUpdate("refs/heads/moved", made)])
    symbolic_ref(origin, "HEAD", "refs/heads/moved")
    return made


def install_hook(git: Git) -> Path:
    """A reference-transaction hook that logs each run, in git's sh on every system: the log."""
    hooks = Path(git.directory) / ".git" / "hooks"
    log = Path(git.directory) / ".git" / "hook.log"
    script = f'echo "$1" >> "{log.as_posix()}"'
    (hooks / "reference-transaction").write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    (hooks / "reference-transaction").chmod(0o755)
    return log


@NEEDS_PORCELAIN
def test_a_dry_run_reports_what_fetch_would_do_and_writes_no_ref(
    origin_fetched: tuple[Git, dict[str, str]], git_calls: list[GitCall]
) -> None:
    git, ids = origin_fetched
    made = remote_only_commit(git)
    log = install_hook(git)
    before = tracking(git)
    git_calls.clear()

    result = fetch(git, ["origin"], prune=True, tags=False, dry_run=True)

    assert [call[0] for call in git_calls] == ["remote", git_calls[1][0]]
    assert "--dry-run" in git_calls[1]
    first, loose = ids["first"], ids["loose"]
    assert result.refs is not None
    assert sorted(result.refs, key=lambda ref: ref.ref) == [
        FetchRef("refs/remotes/origin/forced", FetchStatus.FORCED, first, loose),
        FetchRef("refs/remotes/origin/gone", FetchStatus.PRUNED, first, None),
        FetchRef("refs/remotes/origin/moved", FetchStatus.FORCED, first, made),
        FetchRef("refs/remotes/origin/new", FetchStatus.NEW, None, ids["next"]),
    ]
    # No ref, nor FETCH_HEAD, nor origin's HEAD, and no hook; but the objects are here.
    assert tracking(git) == before
    assert rev_parse(git, "FETCH_HEAD")[0] is None
    assert not log.exists()
    assert object_type(git, made) == "commit"
    # What it said a fetch would do is what one does.
    real = fetch(git, ["origin"], prune=True, tags=False)
    assert real.refs is not None
    assert sorted(real.refs, key=lambda ref: ref.ref) == sorted(
        result.refs, key=lambda ref: ref.ref
    )


def test_a_dry_run_starts_no_maintenance(
    origin_fetched: tuple[Git, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # git starts `git maintenance run --auto` after a fetch, which may gc: repack, pack refs,
    # prune. A dry run writes nothing, so starts none.
    fetched, _ = origin_fetched
    remote_only_commit(fetched)
    # The tests' config turns maintenance off: on, as a user's may.
    git = Git(fetched.directory, config={"maintenance.auto": "true", "gc.auto": "1"})
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))

    fetch(git, ["origin"], dry_run=True)

    started = [
        line for line in trace.read_text(encoding="utf-8").splitlines() if "run_command" in line
    ]
    assert started  # the trace records what git starts
    assert not [line for line in started if "maintenance" in line or " gc" in line]


def test_a_dry_run_before_git_2_41_reports_no_refs_and_writes_none(
    origin_fetched: tuple[Git, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    git_version: tuple[int, int, int],
) -> None:
    git, _ = origin_fetched
    if git_version >= (2, 41):
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")
    before = tracking(git)

    result = fetch(git, ["origin"], dry_run=True)

    assert result.refs is None
    assert tracking(git) == before
    assert rev_parse(git, "FETCH_HEAD")[0] is None


def test_before_git_2_41_it_fetches_and_reports_no_refs(
    origin_fetched: tuple[Git, dict[str, str]],
    git_calls: list[GitCall],
    monkeypatch: pytest.MonkeyPatch,
    git_version: tuple[int, int, int],
) -> None:
    git, ids = origin_fetched
    if git_version >= (2, 41):
        # As git 2.40 does --porcelain, which its fetch doesn't know.
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")
    git_calls.clear()

    result = fetch(git, ["origin"], [FetchRefspec("refs/heads/new", "refs/remotes/origin/new")])

    assert len(git_calls) == 2  # refused, then without
    assert result.returncode == 0
    assert result.refs is None
    assert tracking(git)["refs/remotes/origin/new"] == ids["next"]


def add_second(git: Git) -> None:
    """A second remote of make_remote's repository, `second`, at origin, not fetched yet."""
    remote_add(git, "second", "../origin.git")


@NEEDS_PORCELAIN
def test_several_remotes_are_fetched_by_one_git(
    origin_fetched: tuple[Git, dict[str, str]], git_calls: list[GitCall]
) -> None:
    git, ids = origin_fetched
    first, next_, loose = ids["first"], ids["next"], ids["loose"]
    add_second(git)
    git_calls.clear()

    result = fetch(git, ["origin", "second"], prune=True, tags=False)

    assert git_calls == [["fetch", "--porcelain", "--jobs=1", "--multiple", "--prune",
                          "--no-tags", "--", "origin", "second"]]  # fmt: skip
    assert result.returncode == 0
    assert result.refs is not None
    assert sorted(result.refs, key=lambda ref: ref.ref) == [
        FetchRef("refs/remotes/origin/forced", FetchStatus.FORCED, first, loose),
        FetchRef("refs/remotes/origin/gone", FetchStatus.PRUNED, first, None),
        FetchRef("refs/remotes/origin/moved", FetchStatus.FAST_FORWARD, first, next_),
        FetchRef("refs/remotes/origin/new", FetchStatus.NEW, None, next_),
        FetchRef("refs/remotes/second/forced", FetchStatus.NEW, None, loose),
        FetchRef("refs/remotes/second/kept", FetchStatus.NEW, None, first),
        FetchRef("refs/remotes/second/moved", FetchStatus.NEW, None, next_),
        FetchRef("refs/remotes/second/new", FetchStatus.NEW, None, next_),
    ]


@NEEDS_PORCELAIN
def test_several_remotes_are_reported_whatever_fetch_parallel_says(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    add_second(git)
    # In parallel, git would print each child fetch's porcelain lines on stderr.
    git.write_configs(ConfigSet("fetch.parallel", "0"))

    result = fetch(git, ["origin", "second"], tags=False)

    assert result.refs is not None
    assert FetchRef("refs/remotes/second/kept", FetchStatus.NEW, None, ids["first"]) in result.refs
    assert len(result.refs) == 7  # origin's moved, forced and new; second's four


def test_several_remotes_before_git_2_41(
    origin_fetched: tuple[Git, dict[str, str]],
    git_calls: list[GitCall],
    monkeypatch: pytest.MonkeyPatch,
    git_version: tuple[int, int, int],
) -> None:
    git, ids = origin_fetched
    add_second(git)
    if git_version >= (2, 41):
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")
    git_calls.clear()

    result = fetch(git, ["origin", "second"], tags=False)

    assert len(git_calls) == 2  # refused, then without
    assert git_calls[1][:3] == ["fetch", "--no-recurse-submodules", "--multiple"]
    assert (result.returncode, result.refs) == (0, None)
    fetched = tracking(git)
    assert fetched["refs/remotes/origin/new"] == fetched["refs/remotes/second/new"] == ids["next"]


def test_a_remote_that_fails_among_several_leaves_the_others_fetched(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    remote_add(git, "nowhere", "../no-such-repository")

    with pytest.raises(RemoteError) as raised:
        fetch(git, ["nowhere", "origin"], tags=False)

    assert raised.value.returncode == 1
    assert "could not fetch nowhere" in raised.value.stderr
    assert tracking(git)["refs/remotes/origin/new"] == ids["next"]


@pytest.mark.parametrize(
    ("remotes", "refspecs", "error", "says"),
    [
        ("origin", (), TypeError, "a sequence of remotes"),
        ([], (), ValueError, "no remote"),
        # git would fetch the default remote, without a word.
        (["origin", ""], (), ValueError, "empty"),
        (["origin", "second"], [FetchRefspec("refs/heads/a")], ValueError, "one remote"),
    ],
)
def test_fetch_refuses_what_it_cant_run(
    remotes: Any, refspecs: list[FetchRefspec], error: type[Exception], says: str
) -> None:
    git = FakeGit()  # which starts nothing: each is refused first

    with pytest.raises(error, match=says):
        fetch(git, remotes, refspecs)

    assert git.calls == []


def test_a_fetch_that_fails_raises_the_error_git_names(repo: Git) -> None:
    with pytest.raises(RemoteError) as raised:
        fetch(repo, ["no-such-remote"], tags=False)

    assert raised.value.returncode == 128
    assert "'no-such-remote' does not appear to be a git repository" in raised.value.stderr


@pytest.mark.parametrize(
    ("source", "destination", "says"),
    [
        ("", None, "empty source"),
        ("+refs/heads/a", None, "would force"),
        ("^refs/heads/a", None, "negative"),
        ("refs/heads/a:refs/heads/b", None, "':'"),
        ("refs/heads/a", "", "empty destination"),
        ("refs/heads/a", "refs/heads/b:refs/heads/c", "destination"),
    ],
)
def test_a_refspec_git_would_read_otherwise_is_refused(
    source: str, destination: str | None, says: str
) -> None:
    with pytest.raises(ValueError, match=says):
        FetchRefspec(source, destination)


OID = "a" * 40


@pytest.mark.parametrize(
    "stdout",
    [
        f"x {OID} {OID} refs/heads/a\n",  # a flag git doesn't document
        f"* {OID} {OID} refs/heads/a b\n",  # too many fields
        f"* {OID} {OID[1:]} refs/heads/a\n",  # not an object id
        f"* {OID} {OID}\n",  # no ref
    ],
)
def test_a_porcelain_line_git_never_gives_raises(stdout: str) -> None:
    git = FakeGit()
    git.respond(["fetch", "--porcelain"], stdout=stdout, stderr="what git said\n")

    with pytest.raises(GitError, match="fetch printed what it can't read") as raised:
        fetch(git, ["origin"])

    assert raised.value.stderr == "what git said\n"


@pytest.mark.parametrize(
    "line", [f"* {OID} refs/heads/a", f"*{OID} {OID} refs/heads/a", "a message", ""]
)
def test_a_line_not_shaped_as_porcelain_is_skipped(line: str) -> None:
    git = FakeGit()
    ref = f"* {'0' * 40} {OID} refs/heads/b\n"
    git.respond(["fetch", "--porcelain"], stdout=f"{ref}{line}\n{ref}")

    assert (
        fetch(git, ["origin"]).refs == (FetchRef("refs/heads/b", FetchStatus.NEW, None, OID),) * 2
    )


@pytest.mark.needs_git(2, 48, reason="for followRemoteHEAD")
def test_gits_warning_among_the_porcelain_lines_is_skipped(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    # git prints its warning that origin's HEAD isn't what origin/HEAD says to stdout, among
    # the refs, even with --porcelain.
    symbolic_ref(origin(git), "HEAD", "refs/heads/kept")
    symbolic_ref(git, "refs/remotes/origin/HEAD", "refs/remotes/origin/moved")
    git.write_configs(ConfigSet("remote.origin.followRemoteHEAD", "warn"))

    result = fetch(git, ["origin"], tags=False)

    assert result.stdout is not None
    assert "'HEAD' at 'origin' is 'kept', but we have 'moved' locally." in result.stdout
    assert result.returncode == 0
    assert result.refs is not None
    assert FetchRef("refs/remotes/origin/new", FetchStatus.NEW, None, ids["next"]) in result.refs
    assert len(result.refs) == 3  # moved, forced and new


class Recording(Git):
    """A Git that records each process's `timeout`."""

    seen: list[object]

    def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.seen.append(kwargs.get("timeout"))
        return super()._process(*args, **kwargs)


@pytest.mark.parametrize(
    "porcelain",
    [pytest.param(True, marks=NEEDS_PORCELAIN, id="porcelain"), pytest.param(False, id="without")],
)
def test_fetch_runs_git_with_the_clients_config_and_the_timeout_given(
    origin_fetched: tuple[Git, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    git_version: tuple[int, int, int],
    porcelain: bool,
) -> None:
    git, ids = origin_fetched
    if not porcelain and git_version >= (2, 41):
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")
    # A remote named only by the client's config.
    url = Path(origin(git).directory).as_posix()
    recording = Recording(git.directory, config={f"url.{url}.insteadOf": "probe"})
    recording.seen = []

    result = fetch(recording, ["probe"], [FetchRefspec("refs/heads/new", "refs/heads/fetched")],
                   timeout=30.0)  # fmt: skip

    assert result.returncode == 0
    assert for_each_ref(git, "refs/heads/fetched")["refs/heads/fetched"].object == ids["next"]
    assert recording.seen == [30.0] * (1 if porcelain else 2)


def test_an_inherited_fetch_leaves_its_output_to_the_tool(
    origin_fetched: tuple[Git, dict[str, str]],
    git_calls: list[GitCall],
    capfd: pytest.CaptureFixture[str],
) -> None:
    git, ids = origin_fetched
    git_calls.clear()

    result = fetch(git, ["origin"], prune=True, tags=False, inherit_output=True)

    assert result == FetchResult(0, None, None, None)
    # One git, without --porcelain, which an older git would refuse on the tool's stderr.
    assert git_calls == [["fetch", "--no-recurse-submodules", "--prune", "--no-tags", "--",
                          "origin"]]  # fmt: skip
    assert "origin/new" in capfd.readouterr().err  # git's summary, for the user
    assert tracking(git)["refs/remotes/origin/new"] == ids["next"]


def test_an_inherited_fetch_of_several_remotes_is_one_git(
    origin_fetched: tuple[Git, dict[str, str]], git_calls: list[GitCall]
) -> None:
    git, ids = origin_fetched
    add_second(git)
    git_calls.clear()

    result = fetch(git, ["origin", "second"], tags=False, inherit_output=True)

    assert result == FetchResult(0, None, None, None)
    assert git_calls == [["fetch", "--no-recurse-submodules", "--multiple", "--no-tags", "--",
                          "origin", "second"]]  # fmt: skip
    fetched = tracking(git)
    assert fetched["refs/remotes/origin/new"] == fetched["refs/remotes/second/new"] == ids["next"]


def test_an_inherited_fetch_that_fails_raises_a_plain_git_error(
    repo: Git, capfd: pytest.CaptureFixture[str]
) -> None:
    # Its stderr was the user's, so there's no message to tell the kind of error from.
    with pytest.raises(GitError) as raised:
        fetch(repo, ["no-such-remote"], inherit_output=True)

    assert (type(raised.value), raised.value.returncode, raised.value.stderr) == (GitError, 128, "")
    assert "'no-such-remote' does not appear to be a git repository" in capfd.readouterr().err


def test_an_inherited_fetchs_stdout_goes_where_its_told() -> None:
    git = FakeGit()
    git.respond(["fetch"])
    seen: list[dict[str, Any]] = []

    class Recording(FakeGit):
        def _process(self, *args: Arg, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen.append(kwargs)
            return git._process(*args, **kwargs)  # pyright: ignore[reportPrivateUsage]

    fetch(Recording(), ["origin"], inherit_output=True, stdout=subprocess.DEVNULL)

    # Not captured: git's stdin and stderr are the tool's.
    assert seen == [
        {
            "capture_output": False,
            "input": None,
            "stdout": subprocess.DEVNULL,
            "env": None,
            "timeout": ANY,
        }
    ]


def test_stdout_needs_inherit_output() -> None:
    with pytest.raises(ValueError, match="inherit_output"):
        fetch(FakeGit(), ["origin"], stdout=subprocess.DEVNULL)


def make_superproject(git: Git) -> None:
    """make_repo's repository as a submodule, `sub`, of `super`, cloned with it as `clone`
    (which may fetch submodules from a path); then a commit of sub's, refs/ids/new, that
    super's main points to and clone hasn't fetched."""
    allow = ("-c", "protocol.file.allow=always")
    top = Path(git.directory).parent
    init(Git(top), "super")
    sup = Git(top / "super")
    submodule_add(Git(sup.directory, config=ALLOW_FILE_PROTOCOL), "../repo", "sub")
    commit(sup, "add sub", quiet=True)
    git_run(Git(top), *allow, "clone", "--quiet", "--recurse-submodules", "super", "clone")
    Git(top / "clone").write_configs(ConfigSet("protocol.file.allow", "always"))
    commit(git, "new", quiet=True, allow_empty=True)
    update_ref(git, [RefUpdate("refs/ids/new", "HEAD")])
    pull(Git(top / "super" / "sub"), "origin", ["main"], quiet=True)
    commit(sup, "move sub", quiet=True, all=True)


@pytest.mark.parametrize(
    "how",
    [
        pytest.param("porcelain", marks=NEEDS_PORCELAIN),
        pytest.param("without"),
        pytest.param("inherited"),
    ],
)
def test_fetch_fetches_no_submodules_on_any_git(
    repo_from: Callable[[str, Changes], Git],
    monkeypatch: pytest.MonkeyPatch,
    git_version: tuple[int, int, int],
    how: str,
) -> None:
    sub = repo_from("superproject", make_superproject)
    new = rev(sub, "refs/ids/new")
    clone = Path(sub.directory).parent / "clone"
    if how == "without" and git_version >= (2, 41):
        monkeypatch.setattr("git_client.remotes._PORCELAIN", "--no-such-option")

    result = fetch(Git(clone), ["origin"], inherit_output=how == "inherited")

    assert result.returncode == 0
    # `git fetch` would have fetched it, by fetch.recurseSubmodules' on-demand.
    assert rev_parse(Git(clone / "sub"), new)[0] is None


def origin(git: Git) -> Git:
    """A client for make_remote's origin."""
    return Git(Path(git.directory).parent / "origin.git")


def test_remote_refs_lists_every_ref_and_symref(
    origin_fetched: tuple[Git, dict[str, str]], git_calls: list[GitCall]
) -> None:
    git, ids = origin_fetched
    symbolic_ref(origin(git), "HEAD", "refs/heads/kept")
    git_calls.clear()

    found = ls_remote(git, "origin", symrefs=True)

    assert len(git_calls) == 1
    assert found == RemoteRefs(
        {
            "HEAD": ids["first"],
            "refs/heads/forced": ids["loose"],
            "refs/heads/kept": ids["first"],
            "refs/heads/moved": ids["next"],
            "refs/heads/new": ids["next"],
            **{f"refs/ids/{name}": object_id for name, object_id in ids.items()},
            "refs/tags/late": ids["other"],
        },
        {"HEAD": "refs/heads/kept"},
    )


def test_remote_refs_takes_patterns_and_heads_only(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    patterns = ["refs/heads/moved", "refs/heads/gone", "late", "new"]

    found = ls_remote(git.read_only(), "origin", patterns, heads=True)

    assert found == RemoteRefs({"refs/heads/moved": ids["next"], "refs/heads/new": ids["next"]})


def test_remote_refs_runs_with_the_clients_config(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    # A URL rewritten from a name only the client's config gives.
    url = Path(origin(git).directory).as_posix()
    probing = Git(git.directory, config={f"url.{url}.insteadOf": "probe"})

    found = ls_remote(probing, "probe", ["refs/heads/kept"])

    assert found == RemoteRefs({"refs/heads/kept": ids["first"]})


def test_remote_refs_raises_what_git_says(repo: Git) -> None:
    with pytest.raises(GitError, match="'no-such-remote' does not appear to be a git repository"):
        ls_remote(repo, "no-such-remote")


@pytest.mark.parametrize(
    "stdout",
    [f"{OID[1:]}\trefs/heads/a\n", f"{OID} refs/heads/a\n", "ref: refs/heads/a HEAD\n"],
)
def test_remote_refs_raises_for_output_git_never_gives(stdout: str) -> None:
    git = FakeGit()
    git.respond(["ls-remote"], stdout=stdout)

    with pytest.raises(GitError, match="ls-remote printed what it can't read"):
        ls_remote(git, "origin")


def configured(git: Git, config: str) -> Git:
    """git, with config added to its repository's config file: git takes a remote's settings
    from the repository's config, not from the environment's or the command line's."""
    with (Path(git.directory) / ".git" / "config").open("a", encoding="utf-8") as file:
        file.write(config)
    return git


# Fetch and push rewrite a remote's URLs: url.<base>.insteadOf for each, and for pushes,
# url.<base>.pushInsteadOf first, but not of a pushurl.
REWRITES = """
[remote "a"]
    url = https://host/a
[remote "b"]
    url = https://host/b
    pushurl = https://other/b
[url "ssh://fetch/"]
    insteadOf = https://
[url "ssh://push/"]
    pushInsteadOf = https://host/
"""


def test_remotes_are_the_urls_git_fetches_from_and_pushes_to(
    repo: Git, git_calls: list[GitCall]
) -> None:
    git = configured(repo, REWRITES)
    git_calls.clear()

    assert remote(git.read_only(), ["b", "a"]) == {
        "b": RemoteUrls(fetch=("ssh://fetch/host/b",), push=("ssh://fetch/other/b",)),
        "a": RemoteUrls(fetch=("ssh://fetch/host/a",), push=("ssh://push/a",)),
    }
    assert len(git_calls) == 4  # two for each: git asks one remote at a time


def test_remotes_asks_only_the_urls_asked_for(repo: Git, git_calls: list[GitCall]) -> None:
    git = configured(repo, REWRITES)
    git_calls.clear()

    assert remote(git, ["b", "a"], push_urls=False) == {
        "b": RemoteUrls(fetch=("ssh://fetch/host/b",), push=()),
        "a": RemoteUrls(fetch=("ssh://fetch/host/a",), push=()),
    }
    assert remote(git, ["b"], fetch_urls=False) == {
        "b": RemoteUrls(fetch=(), push=("ssh://fetch/other/b",))
    }
    assert len(git_calls) == 3  # one for each remote and URL asked for
    with pytest.raises(ValueError, match="no URLs"):
        remote(git, ["b"], fetch_urls=False, push_urls=False)


def test_remotes_lists_every_url(repo: Git) -> None:
    git = configured(repo, """
[remote "r"]
    url = a 1
    pushurl = p1
    url = a2
    pushurl = p2
    pushurl = p3
""")  # fmt: skip

    assert remote(git, ["r"]) == {"r": RemoteUrls(fetch=("a 1", "a2"), push=("p1", "p2", "p3"))}


def remotes_elsewhere(repo: Git, tmp_path: Path) -> Git:
    """A client of `repo` with REWRITES, a remote with no URL ("n o"), and, by config git
    remote lists but get-url refuses, "g" in the global config and "cmd" in the environment's
    (as `git -c` gives it)."""
    config = tmp_path / "global"
    config.write_text('[remote "g"]\n    url = https://host/g\n', encoding="utf-8")
    git = configured(repo, REWRITES + '[remote "n o"]\n    fetch = +refs/*:refs/*\n')
    return Git(git.directory, global_config=config, config={"remote.cmd.url": "https://host/cmd"})


def test_remotes_of_none_named_are_every_remote_get_url_takes(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    git = remotes_elsewhere(repo, tmp_path)
    git_calls.clear()

    found = remote(git)

    assert list(found) == ["a", "b", "n o"]  # g and cmd left out
    assert found["n o"] == RemoteUrls(fetch=("n o",), push=("n o",))  # its name: a path
    assert len(git_calls) == 1 + 2 * 3 + 2  # the names, each remote's, and two refusals
    with pytest.raises(GitError, match="No such remote 'g'"):
        remote(git, ["g"])  # named: git's error


def test_remotes_names_alone_are_every_remote_git_lists_from_one_process(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    git = remotes_elsewhere(repo, tmp_path)
    git_calls.clear()

    found = remote(git.read_only(), fetch_urls=False, push_urls=False)

    assert sorted(found) == ["a", "b", "cmd", "g", "n o"]
    assert set(found.values()) == {RemoteUrls(fetch=(), push=())}
    assert git_calls == [["remote"]]


def test_remotes_of_no_names_given_is_empty_without_git(git_calls: list[GitCall]) -> None:
    assert remote(FakeGit(), []) == {}
    assert git_calls == []


def test_remotes_refuses_one_name_for_names() -> None:
    with pytest.raises(TypeError, match="not one"):
        remote(FakeGit(), "origin")


def test_remotes_raises_for_another_failure_of_get_url() -> None:
    git = FakeGit()
    git.respond(["remote", "get-url"], stderr="fatal: bad config line 1\n", returncode=128)
    git.respond(["remote"], "r\n")

    with pytest.raises(GitError, match="bad config"):
        remote(git)


def test_remotes_of_a_repository_with_none_is_empty(repo: Git) -> None:
    assert remote(repo) == {}


def test_remotes_of_no_remote_raises(repo: Git) -> None:
    with pytest.raises(GitError, match="No such remote '-r'"):
        remote(repo, ["-r"])


# Names git takes that str.splitlines() would split: line and paragraph separators, and NEL.
ODD = ["a b", "c\u0085d", "e f"]


def add_odd_branches(git: Git, target: str) -> None:
    """Add a branch of each ODD name to make_remote's origin, at target."""
    update_ref(origin(git), [RefUpdate(f"refs/heads/{name}", target) for name in ODD])


@NEEDS_PORCELAIN
def test_fetch_reports_refs_whose_names_splitlines_would_split(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    add_odd_branches(git, ids["next"])
    specs = [FetchRefspec(f"refs/heads/{name}", f"refs/heads/{name}") for name in ODD]

    result = fetch(git, ["origin"], specs, tags=False)

    assert result.refs is not None
    assert {ref.ref for ref in result.refs} >= {f"refs/heads/{name}" for name in ODD}


def test_remote_refs_lists_refs_whose_names_splitlines_would_split(
    origin_fetched: tuple[Git, dict[str, str]],
) -> None:
    git, ids = origin_fetched
    add_odd_branches(git, ids["next"])

    found = ls_remote(git, "origin", heads=True)

    assert {f"refs/heads/{name}" for name in ODD} <= found.refs.keys()
    assert found.refs[f"refs/heads/{ODD[0]}"] == ids["next"]


def test_remotes_keeps_a_url_that_splitlines_would_split(repo: Git) -> None:
    git = configured(repo, '[remote "r"]\n    url = https://host/a b\u0085c\n')

    assert remote(git, ["r"])["r"].fetch == ("https://host/a b\u0085c",)
