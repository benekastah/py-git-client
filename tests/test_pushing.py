import pickle
from pathlib import Path
from typing import Literal
from unittest.mock import ANY

import pytest
from conftest import config_value, rev

from git_client import (
    ConfigAdd,
    ConfigSet,
    CreateBranch,
    FetchRefspec,
    Git,
    GitError,
    Head,
    PushRejectedError,
    PushStatus,
    PushUpdate,
    RefUpdate,
    RemoteError,
    TreePath,
    branch,
    clone,
    commit,
    commit_tree,
    fetch,
    for_each_ref,
    init,
    push,
    remote_add,
    tag,
    update_ref,
)
from git_client.pushing import (
    PushResult,
    _destinations,  # pyright: ignore[reportPrivateUsage]
)
from git_client.testing import FakeGit, GitCall


@pytest.mark.parametrize("atomic", [True, False], ids=["atomic", "not atomic"])
def test_push_reports_partial_publication(repo: Git, tmp_path: Path, atomic: bool) -> None:
    """A remote with two push URLs, where the lease holds at the first and not the second: git
    goes on to the second after updating the first, so the error's report says what each did,
    the upstream git set at the first (a line amid its report) included."""
    first = tmp_path / "first git"
    second = tmp_path / "second git"
    earlier = rev(repo, "HEAD")
    commit(repo, "old", allow_empty=True, quiet=True)
    old = rev(repo, "HEAD")
    remote_add(repo, "mirrors", str(first))
    for destination in (first, second):
        clone(repo, ".", str(destination), bare=True)
        repo.write_configs(ConfigAdd("remote.mirrors.pushurl", str(destination)))
    update_ref(Git(second), [RefUpdate("refs/heads/main", earlier, old)])
    commit(repo, "publish", allow_empty=True, quiet=True)
    published = rev(repo, "HEAD")

    with pytest.raises(PushRejectedError) as raised:
        push(
            repo,
            "mirrors",
            [
                PushUpdate("refs/heads/main", "refs/heads/main", lease=old),
                PushUpdate("refs/heads/new", published),
            ],
            atomic=atomic,
            set_upstream=True,
        )

    result = raised.value.result
    assert result.returncode != 0
    # In the order git reports them: what it updated before what it rejected.
    assert [
        (destination.url, [(ref.source, ref.target, ref.status) for ref in destination.refs])
        for destination in result.destinations
    ] == [
        (
            str(first),
            [
                ("refs/heads/main", "refs/heads/main", PushStatus.FAST_FORWARD),
                (published, "refs/heads/new", PushStatus.CREATED),
            ],
        ),
        (
            str(second),
            [
                ("refs/heads/main", "refs/heads/main", PushStatus.REJECTED),
                (published, "refs/heads/new", PushStatus.REJECTED),
            ]
            if atomic
            else [
                (published, "refs/heads/new", PushStatus.CREATED),
                ("refs/heads/main", "refs/heads/main", PushStatus.REJECTED),
            ],
        ),
    ]
    assert rev(Git(first), "refs/heads/main") == published
    assert rev(Git(second), "refs/heads/main") == earlier
    assert config_value(repo, "branch.main.remote") == "mirrors"
    assert result.destinations[0].refs[0].old_oid == old
    assert result.destinations[0].refs[0].new_oid == published
    assert "stale info" in result.stdout
    # Only where every destination said so: main went to the first mirror and was rejected by
    # the second, so where it stands is the report's to say, not the state's.
    assert result.pushed == (() if atomic else ("refs/heads/new",))
    assert result.deleted == ()


def test_push_reports_noop_and_deletion(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    branch(repo, create=CreateBranch("obsolete", Head()))
    clone(repo, ".", str(destination), bare=True)

    result = push(
        repo,
        str(destination),
        [PushUpdate("refs/heads/main", "refs/heads/main"), PushUpdate("refs/heads/obsolete", None)],
    )

    assert result.returncode == 0
    assert len(result.destinations) == 1
    assert {ref.target: ref.status for ref in result.destinations[0].refs} == {
        "refs/heads/main": PushStatus.UP_TO_DATE,
        "refs/heads/obsolete": PushStatus.DELETED,
    }
    # The state it reached, not its account of the delta: a ref the remote already had is
    # there as much as one this push wrote (see PushResult.pushed).
    assert result.pushed == ("refs/heads/main",)
    assert result.deleted == ("refs/heads/obsolete",)


def test_push_reports_a_destination_that_failed_outright(repo: Git, tmp_path: Path) -> None:
    # Git ends the report of a destination whose push failed (here its unpacker refused the
    # pack) without "Done", and goes on to the next push URL.
    first, small, last = (tmp_path / name for name in ("first", "small", "last"))
    remote_add(repo, "mirrors", str(first))
    for destination in (first, small, last):
        clone(repo, ".", str(destination), bare=True)
        repo.write_configs(ConfigAdd("remote.mirrors.pushurl", str(destination)))
    Git(small).write_configs(ConfigSet("receive.maxInputSize", "1"))
    commit(repo, "publish", allow_empty=True, quiet=True)

    with pytest.raises(PushRejectedError) as raised:
        push(repo, "mirrors", [PushUpdate("refs/heads/main", "refs/heads/main")])

    result = raised.value.result
    assert result.returncode == 1
    assert [
        (destination.url, destination.done, [(r.status, r.summary) for r in destination.refs])
        for destination in result.destinations
    ] == [
        (str(first), True, [(PushStatus.FAST_FORWARD, ANY)]),
        (str(small), False, [(PushStatus.REJECTED, "[remote rejected] (unpacker error)")]),
        (str(last), True, [(PushStatus.FAST_FORWARD, ANY)]),
    ]
    assert result.stderr is not None
    assert "remote unpack failed" in result.stderr


def test_push_raises_for_a_destination_refused_before_any_ref(repo: Git, tmp_path: Path) -> None:
    # The pre-push hook refuses the middle push URL: git says so on stderr, goes on to the
    # next, and fails. Hooks run in git's sh on every system.
    first, middle, last = (tmp_path / name for name in ("first", "middle", "last"))
    remote_add(repo, "mirrors", str(first))
    for destination in (first, middle, last):
        clone(repo, ".", str(destination), bare=True)
        repo.write_configs(ConfigAdd("remote.mirrors.pushurl", str(destination)))
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text('#!/bin/sh\ncase "$2" in *middle) exit 1;; esac\n', encoding="utf-8")
    hook.chmod(0o755)
    commit(repo, "publish", allow_empty=True, quiet=True)

    with pytest.raises(GitError) as raised:
        push(repo, "mirrors", [PushUpdate("refs/heads/main", "refs/heads/main")])

    assert type(raised.value) is GitError
    assert raised.value.returncode == 1
    assert f"error: failed to push some refs to '{middle}'" in raised.value.stderr
    assert rev(Git(first), "main") == rev(Git(last), "main") == rev(repo, "main")
    assert rev(Git(middle), "main") != rev(repo, "main")


def test_push_stops_at_a_destination_it_cannot_reach(repo: Git, tmp_path: Path) -> None:
    # Git stops the whole push there: that destination and the ones after it aren't tried.
    first, last = tmp_path / "first", tmp_path / "last"
    remote_add(repo, "mirrors", str(first))
    for destination in (first, tmp_path / "missing", last):
        repo.write_configs(ConfigAdd("remote.mirrors.pushurl", str(destination)))
    for destination in (first, last):
        clone(repo, ".", str(destination), bare=True)
    commit(repo, "publish", allow_empty=True, quiet=True)

    with pytest.raises(RemoteError) as raised:
        push(repo, "mirrors", [PushUpdate("refs/heads/main", "refs/heads/main")])

    assert raised.value.returncode == 128
    assert rev(Git(first), "main") == rev(repo, "main")
    assert rev(Git(last), "main") != rev(repo, "main")


def test_push_raises_for_an_unreachable_destination(repo: Git, tmp_path: Path) -> None:
    with pytest.raises(RemoteError, match="does not appear to be a git repository"):
        push(repo, str(tmp_path / "missing"), [PushUpdate("refs/heads/main", "main")])


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_push_reports_full_ids_for_a_forced_update(
    tmp_path: Path, object_format: Literal["sha1", "sha256"]
) -> None:
    local = tmp_path / "work"
    init(Git(tmp_path), local, object_format=object_format)
    repo = Git(local)
    commit(repo, "old", allow_empty=True, quiet=True)
    destination = tmp_path / "remote"
    branch(repo, create=CreateBranch("work", Head()))
    clone(repo, ".", str(destination), bare=True)
    remote_add(repo, "origin", str(destination))
    commit(repo, "advance", allow_empty=True, quiet=True)
    old = rev(repo, "HEAD")
    new = rev(repo, "work")
    fetch(Git(destination), [str(repo.directory)], [FetchRefspec("main", "refs/heads/work")])

    result = push(
        repo,
        "origin",
        [PushUpdate("refs/heads/work", "refs/heads/work", lease=old)],
        set_upstream=True,
    )

    assert result.returncode == 0
    (reported,) = result.destinations
    (ref,) = reported.refs
    assert ref.status is PushStatus.FORCED
    assert (ref.old_oid, ref.new_oid) == (old, new)
    assert config_value(repo, "branch.work.remote") == "origin"


def test_push_reports_source_expressions_with_colons(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)

    result = push(repo, str(destination), [PushUpdate("refs/tags/blob", TreePath("HEAD", "a"))])

    assert result.returncode == 0
    (reported,) = result.destinations
    (ref,) = reported.refs
    assert (ref.source, ref.target) == ("HEAD:a", "refs/tags/blob")


def test_missing_remote_acknowledgement_is_not_a_rejection() -> None:
    # Git prints this row when the remote's report omits a ref after unpacking.
    (reported,) = _destinations(
        "To example\n!\trefs/heads/main:refs/heads/main\t[remote failure] (remote failed to report status)\nDone\n"
    )
    (ref,) = reported.refs
    assert ref.status is PushStatus.UNKNOWN
    # Where the ref stands is then unknown, so the state says nothing of it either way.
    state = PushResult(0, "", "", (reported,))
    assert state.pushed == () and state.deleted == ()


def test_the_state_names_the_tags_the_push_config_sent_too(repo: Git, tmp_path: Path) -> None:
    """With push.followTags git sends the annotated tags reachable from what it was asked to
    push, and those are as much the state it reached as the updates' own refs."""
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)
    repo.write_configs(ConfigSet("push.followTags", "true"))
    tag(repo, "v1", annotate="a release")  # annotated: --follow-tags sends these
    commit(repo, "after the tag", allow_empty=True, quiet=True)

    result = push(repo, str(destination), [PushUpdate("refs/heads/main", "main")])

    assert sorted(result.pushed) == ["refs/heads/main", "refs/tags/v1"]
    assert sorted(for_each_ref(Git(destination))) == ["refs/heads/main", "refs/tags/v1"]


def test_the_state_names_the_ref_git_made_not_the_name_it_was_asked_for(
    repo: Git, tmp_path: Path
) -> None:
    """A target is a refspec's, which git reads its own way (`topic` is `refs/heads/topic`
    here): the state names the ref git reported, since only git expands one."""
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)

    result = push(repo, str(destination), [PushUpdate("topic", "refs/heads/main")])

    assert [ref.status for ref in result.destinations[0].refs] == [PushStatus.CREATED]
    assert result.pushed == ("refs/heads/topic",)
    assert for_each_ref(Git(destination), "refs/heads/topic")


OK_ROW = "=\trefs/heads/main:refs/heads/main\t[up to date]"


def test_an_unfinished_destination_leaves_the_state_unknown() -> None:
    """A destination git didn't finish may not have reported every ref, so the push's state
    is the report's to read, destination by destination (PushResult.pushed)."""
    unfinished = PushResult(1, "", "", _destinations(f"To A\n{OK_ROW}\n"))
    finished = PushResult(0, "", "", _destinations(f"To A\n{OK_ROW}\nDone\n"))

    assert unfinished.pushed == () and unfinished.deleted == ()
    assert finished.pushed == ("refs/heads/main",)


def test_destination_without_done_is_reported_unfinished() -> None:
    # Git ends a destination's report with "Done" unless its push failed outright.
    assert [(d.url, d.done) for d in _destinations(f"To A\n{OK_ROW}\nTo B\n{OK_ROW}\nDone\n")] == [
        ("A", False),
        ("B", True),
    ]
    assert [(d.url, d.done) for d in _destinations(f"To A\n{OK_ROW}\n")] == [("A", False)]


@pytest.mark.parametrize(
    "row",
    [
        "something else",
        "=\trefs/heads/main:refs/heads/main",
        "=\trefs/heads/main\t[up to date]",
        "?\trefs/heads/main:refs/heads/main\t[up to date]",
    ],
    ids=["unrecognized", "too few columns", "no colon", "unknown flag"],
)
def test_destination_with_an_unrecognized_row_is_left_out(row: str) -> None:
    assert _destinations(f"To A\n{OK_ROW}\n{row}\n{OK_ROW}\nDone\n") == ()


def test_push_reports_a_rejected_deletion_with_an_empty_source(repo: Git, tmp_path: Path) -> None:
    # Git names the source of a deletion it rejects itself "(delete)".
    destination = tmp_path / "remote"
    branch(repo, create=CreateBranch("obsolete", Head()))
    clone(repo, ".", str(destination), bare=True)
    stale = rev(repo, "HEAD")
    commit(repo, "moved", allow_empty=True, quiet=True)
    fetch(
        Git(destination),
        [str(repo.directory)],
        [FetchRefspec("main", "refs/heads/obsolete", force=True)],
    )

    with pytest.raises(PushRejectedError) as raised:
        push(repo, str(destination), [PushUpdate("refs/heads/obsolete", None, lease=stale)])

    result = raised.value.result
    assert result.returncode != 0
    (reported,) = result.destinations
    (ref,) = reported.refs
    assert (ref.source, ref.target, ref.status) == ("", "refs/heads/obsolete", PushStatus.REJECTED)
    assert "(delete):refs/heads/obsolete" in result.stdout


def test_fake_git_answers_push_by_its_documented_command() -> None:
    # The README tells FakeGit users to respond to exactly this command.
    fake = FakeGit()
    fake.respond(["-c", "core.abbrev=no", "push", "--porcelain"], stdout=f"To A\n{OK_ROW}\nDone\n")

    result = push(fake, "origin", [PushUpdate("refs/heads/main", "main")])

    assert [(d.url, [r.status for r in d.refs]) for d in result.destinations] == [
        ("A", [PushStatus.UP_TO_DATE])
    ]
    assert fake.commands == [
        ["-c", "core.abbrev=no", "push", "--porcelain", "--", "origin", "main:refs/heads/main"]
    ]


def diverge(repo: Git, destination: Path, *branches: str) -> None:
    """Give each branch a commit locally, and the destination's branch another."""
    for name in branches:
        branch(repo, create=CreateBranch(name, Head()))
    clone(repo, ".", str(destination), bare=True)
    other = Git(destination)
    tree = rev(other, "main^{tree}")
    for name in branches:
        commit = commit_tree(other, tree, [name], "theirs\n")
        update_ref(other, [RefUpdate(f"refs/heads/{name}", commit)])
        ours = commit_tree(repo, tree, [name], "ours\n")
        update_ref(repo, [RefUpdate(f"refs/heads/{name}", ours)])


def test_push_updates_many_refs_in_one_process(
    repo: Git, tmp_path: Path, git_calls: list[GitCall]
) -> None:
    destination = tmp_path / "remote"
    branch(repo, create=CreateBranch("obsolete", Head()))
    clone(repo, ".", str(destination), bare=True)
    head = rev(repo, "HEAD")
    git_calls.clear()

    result = push(
        repo,
        str(destination),
        [
            PushUpdate("refs/heads/new", "refs/heads/main"),
            PushUpdate("refs/tags/v1", head, lease=""),
            PushUpdate("refs/heads/obsolete", None, force=True),
        ],
    )

    assert git_calls == [
        [
            "-c",
            "core.abbrev=no",
            "push",
            "--porcelain",
            "--force-with-lease=refs/tags/v1:",
            "--",
            str(destination),
            "refs/heads/main:refs/heads/new",
            f"{head}:refs/tags/v1",
            "+:refs/heads/obsolete",
        ]
    ]
    assert result.returncode == 0
    (reported,) = result.destinations
    assert {ref.target: ref.status for ref in reported.refs} == {
        "refs/heads/new": PushStatus.CREATED,
        "refs/heads/obsolete": PushStatus.DELETED,
        "refs/tags/v1": PushStatus.CREATED,
    }


def test_push_keeps_the_updates_git_accepts_unless_atomic(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    diverge(repo, destination, "forced", "kept")
    theirs = rev(Git(destination), "kept")

    with pytest.raises(PushRejectedError) as raised:
        push(
            repo,
            str(destination),
            [
                PushUpdate("refs/heads/forced", "refs/heads/forced", force=True),
                PushUpdate("refs/heads/kept", "refs/heads/kept"),
            ],
        )

    result = raised.value.result
    assert result.returncode == 1
    (reported,) = result.destinations
    assert [(ref.target, ref.status) for ref in reported.refs] == [
        ("refs/heads/forced", PushStatus.FORCED),
        ("refs/heads/kept", PushStatus.REJECTED),
    ]
    assert rev(Git(destination), "forced") == rev(repo, "forced")
    assert rev(Git(destination), "kept") == theirs


def test_atomic_push_updates_nothing_when_git_rejects_one(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    diverge(repo, destination, "forced", "kept")
    before = for_each_ref(Git(destination))

    with pytest.raises(PushRejectedError) as raised:
        push(
            repo,
            str(destination),
            [
                PushUpdate("refs/heads/forced", "refs/heads/forced", force=True),
                PushUpdate("refs/heads/kept", "refs/heads/kept"),
            ],
            atomic=True,
        )

    result = raised.value.result
    assert result.returncode == 1
    (reported,) = result.destinations
    assert {ref.status for ref in reported.refs} == {PushStatus.REJECTED}
    assert for_each_ref(Git(destination)) == before


def test_push_skips_the_pre_push_hook_only_if_asked(repo: Git, tmp_path: Path) -> None:
    # Hooks run in git's sh on every system.
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    update = PushUpdate("refs/heads/new", "refs/heads/main")

    with pytest.raises(GitError, match="failed to push some refs"):
        push(repo, str(destination), [update])
    assert push(repo, str(destination), [update], no_verify=True).returncode == 0
    assert rev(Git(destination), "new") == rev(repo, "main")


def test_an_inherited_push_reports_and_leaves_stderr_to_the_tool(
    repo: Git, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho on stdout\necho on stderr >&2\n", encoding="utf-8")
    hook.chmod(0o755)

    result = push(repo, str(destination), [PushUpdate("refs/heads/new", "main")],
                  inherit_output=True)  # fmt: skip

    assert result.returncode == 0
    assert result.stderr is None
    assert [ref.status for d in result.destinations for ref in d.refs] == [PushStatus.CREATED]
    # git gives the hook its own stdout, which push reads its report from.
    assert result.stdout.startswith("on stdout\n")
    assert "on stderr\n" in capfd.readouterr().err


def test_push_reads_a_remote_like_an_option_as_a_remote(repo: Git) -> None:
    with pytest.raises(GitError) as raised:
        push(repo, "--version", [PushUpdate("refs/heads/main", "main")])

    assert raised.value.returncode == 128
    assert "'--version'" in raised.value.stderr
    assert "git version" not in raised.value.stdout


def test_push_needs_an_update(repo: Git) -> None:
    # Without a refspec, git would push what its config says to.
    with pytest.raises(ValueError, match="no updates"):
        push(repo, "origin", [])


@pytest.mark.parametrize(
    ("source", "reason"),
    [("+main", "would force"), ("", "would delete")],
    ids=["plus", "empty"],
)
def test_push_refuses_a_source_its_refspec_would_misread(
    repo: Git, git_calls: list[GitCall], source: str, reason: str
) -> None:
    # Only `force` forces and only None deletes; git reads "+main:..." and ":..." so.
    with pytest.raises(ValueError, match=reason):
        push(repo, "origin", [PushUpdate("refs/heads/main", source)])
    assert git_calls == []


@pytest.mark.parametrize("target", ["", "refs/heads/a:refs/heads/b"])
def test_push_refuses_a_target_its_refspec_would_misread(target: str) -> None:
    # git would read "main:" as main to its own name, and a ":" as another refspec's part (or,
    # in --force-with-lease=<target>:<lease>, the lease's start).
    with pytest.raises(ValueError, match="target"):
        PushUpdate(target, "main")


def test_a_rejection_raises_with_what_git_said(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    diverge(repo, destination, "kept")

    with pytest.raises(PushRejectedError) as raised:
        push(repo, str(destination), [PushUpdate("refs/heads/kept", "refs/heads/kept")])

    error = raised.value
    assert error.returncode == error.result.returncode == 1
    assert error.stdout == error.result.stdout
    assert error.stderr == error.result.stderr
    assert error.command[:4] == ["-c", "core.abbrev=no", "push", "--porcelain"]


def test_an_inherited_push_that_git_rejects_raises_without_stderr(
    repo: Git, tmp_path: Path
) -> None:
    destination = tmp_path / "remote"
    diverge(repo, destination, "kept")

    with pytest.raises(PushRejectedError) as raised:
        push(
            repo,
            str(destination),
            [PushUpdate("refs/heads/kept", "refs/heads/kept")],
            inherit_output=True,
        )

    assert raised.value.result.stderr is None
    assert raised.value.stderr == ""


def test_a_push_rejected_error_survives_pickling(repo: Git, tmp_path: Path) -> None:
    # As a GitError does, so it can cross from a worker process.
    destination = tmp_path / "remote"
    diverge(repo, destination, "kept")
    with pytest.raises(PushRejectedError) as raised:
        push(repo, str(destination), [PushUpdate("refs/heads/kept", "refs/heads/kept")])

    copy = pickle.loads(pickle.dumps(raised.value))

    assert type(copy) is PushRejectedError
    assert copy.result == raised.value.result
    assert str(copy) == str(raised.value)


def test_a_dry_run_that_git_would_reject_raises(repo: Git, tmp_path: Path) -> None:
    destination = tmp_path / "remote"
    diverge(repo, destination, "kept")
    theirs = rev(Git(destination), "kept")

    with pytest.raises(PushRejectedError) as raised:
        push(
            repo, str(destination), [PushUpdate("refs/heads/kept", "refs/heads/kept")], dry_run=True
        )

    statuses = [ref.status for d in raised.value.result.destinations for ref in d.refs]
    assert statuses == [PushStatus.REJECTED]
    assert rev(Git(destination), "kept") == theirs


def test_an_inherited_push_that_fails_raises_without_stderr(repo: Git, tmp_path: Path) -> None:
    # Hooks run in git's sh on every system.
    destination = tmp_path / "remote"
    clone(repo, ".", str(destination), bare=True)
    hook = Path(repo.directory) / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    with pytest.raises(GitError) as raised:
        push(repo, str(destination), [PushUpdate("refs/heads/new", "main")], inherit_output=True)

    assert (raised.value.returncode, raised.value.stderr) == (1, "")
