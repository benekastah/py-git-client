"""Every collection parameter of the public API, and what an iterator does to it.

A parameter typed `Sequence` that the library reads more than once (to check it, then to give
it to git) is emptied by the first read if it's an iterator, and the call then quietly does
less than it was asked: these refuse one, with a TypeError naming the parameter. One read
once, and every parameter typed `Iterable`, takes any iterable and must give what a list
gives. The table below says which each parameter is, and `test_every_collection_parameter_is_covered`
fails if a parameter is added, renamed or removed without it, so the rule can't be documented
more completely than it's kept.

These run no git: what's asserted is that the library builds the same command, stdin and
environment from an iterator as from a list, which is its own doing, not git's (the behavior
each parameter's own tests check against real git, e.g.
`test_rebase_refuses_a_stop_at_that_isnt_a_sequence`). A FakeGit records every command, so a
parameter lost on a second read shows as a command built without it.
"""

import annotationlib
import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

import git_client
from git_client import (
    BlameRequest,
    ConfigLockedError,
    ConflictError,
    CorruptObjectError,
    DeleteBranches,
    Diff,
    DiffPatch,
    EmptyCherryPickError,
    FetchRefspec,
    FetchRejectedError,
    Git,
    GitError,
    GitTimeoutError,
    IndexEntry,
    MissingObjectError,
    NoAnswerError,
    NotARepositoryError,
    NotStartedError,
    OperationInProgressError,
    PatchFailedError,
    PushRejectedError,
    PushUpdate,
    ReadOnlyGit,
    RefUpdate,
    RemoteError,
    Revisions,
    TemporaryIndex,
    TreeEntry,
    UnknownRevisionError,
    UnmergedPathsError,
    WrongTypeError,
    add,
    bisect_start,
    blame,
    branch,
    commit_tree,
    diff_tree,
    fetch,
    for_each_ref,
    hash_object,
    ls_files,
    ls_remote,
    ls_tree,
    merge_tree,
    mktree,
    mv,
    parse_revisions,
    patch_id,
    pull,
    push,
    rebase,
    remote,
    replace_delete,
    restore,
    rev_parse,
    update_index,
    update_ref,
    verify_pack,
)
from git_client.testing import Call, FakeGit

ZEROS = "0" * 40

# What a parameter's annotation says it takes, in the signature's own words.
COLLECTIONS = ("Sequence[", "Iterable[")


@dataclass(frozen=True)
class Case:
    """One collection parameter: `call` runs its function with `items` for it, and `refused`
    says the library reads it more than once, so an iterator raises TypeError. `responses` are
    the commands FakeGit answers (`(arguments, stdout)`) for the call to reach the one under
    test."""

    call: Callable[[FakeGit, Any], object]
    items: list[Any]
    refused: bool = False
    responses: Sequence[tuple[list[str], str]] = ()


ERRORS = (
    ConfigLockedError,
    ConflictError,
    CorruptObjectError,
    EmptyCherryPickError,
    FetchRejectedError,
    GitError,
    GitTimeoutError,
    MissingObjectError,
    NoAnswerError,
    NotARepositoryError,
    NotStartedError,
    OperationInProgressError,
    PatchFailedError,
    PushRejectedError,
    RemoteError,
    UnknownRevisionError,
    UnmergedPathsError,
    WrongTypeError,
)


def _error_case(error: type[GitError | NoAnswerError]) -> Case:
    """An error's `args` is git's command line, which it reads once, into `command`."""
    return Case(lambda fake, items: error(items, 1, "no").command, ["log"])


# `cat-file --batch-check` answering the probe line of zeros, then one name: enough for a
# write's read of HEAD before it, and anything else answered with nothing.
RESOLVES_HEAD: list[tuple[list[str], str]] = [
    (["cat-file"], f"{ZEROS} missing\n{'1' * 40} commit 123\n"),
    ([], ""),
]


def _temporary_index(fake: FakeGit, call: Callable[[TemporaryIndex], object]) -> object:
    # A path of its own, as the one TemporaryIndex makes is a new scratch directory each time,
    # which would put a different GIT_INDEX_FILE in every call's environment. No file is made:
    # only git reads one, and FakeGit starts none.
    with TemporaryIndex(fake, "index") as index:
        return call(index)


CASES: dict[str, Case] = {
    "Git.ceiling_directories": Case(
        lambda fake, items: Git(ceiling_directories=items), [Path.cwd()], refused=True
    ),
    "ReadOnlyGit.ceiling_directories": Case(
        lambda fake, items: ReadOnlyGit(ceiling_directories=items), [Path.cwd()], refused=True
    ),
    "Revisions.include": Case(lambda fake, items: Revisions(items), ["main"], refused=True),
    "Revisions.exclude": Case(
        lambda fake, items: Revisions("main", exclude=items), ["old"], refused=True
    ),
    "Revisions.paths": Case(
        lambda fake, items: Revisions("main", paths=items), ["src"], refused=True
    ),
    "DeleteBranches.names": Case(
        lambda fake, items: branch(fake, delete=DeleteBranches(items)), ["topic"]
    ),
    "TemporaryIndex.add.paths": Case(
        lambda fake, items: _temporary_index(fake, lambda index: index.add(items)), ["a"]
    ),
    "TemporaryIndex.update_index.entries": Case(
        lambda fake, items: _temporary_index(fake, lambda index: index.update_index(items)),
        [IndexEntry("100644", ZEROS, "a")],
    ),
    "add.paths": Case(lambda fake, items: add(fake, items), ["a"]),
    "bisect_start.good": Case(lambda fake, items: bisect_start(fake, "bad", items), ["good"]),
    "blame.requests": Case(
        lambda fake, items: blame(fake, items), [BlameRequest("a", "main")], refused=True
    ),
    "branch.delete": Case(lambda fake, items: branch(fake, delete=items), ["topic"]),
    "commit_tree.parents": Case(
        lambda fake, items: commit_tree(fake, "tree", items, "m"), ["parent"]
    ),
    # Any matches a walk (Revisions) too, which isn't a sequence.
    "diff_tree.diffs": Case(
        lambda fake, items: diff_tree(fake, cast("Sequence[Diff]", items)), ["p0"], refused=True
    ),
    "diff_tree.paths": Case(
        lambda fake, items: diff_tree(fake, ["p0"], paths=items), ["src"], refused=True
    ),
    "diff_tree.pathspecs": Case(
        lambda fake, items: diff_tree(fake, ["p0"], pathspecs=items), ["src"], refused=True
    ),
    "fetch.refspecs": Case(
        lambda fake, items: fetch(fake, ["origin"], items), [FetchRefspec("refs/heads/main")]
    ),
    "fetch.remotes": Case(lambda fake, items: fetch(fake, items), ["origin"], refused=True),
    "for_each_ref.contains": Case(
        lambda fake, items: for_each_ref(fake, contains=items), ["main"], refused=True
    ),
    "for_each_ref.no_contains": Case(
        lambda fake, items: for_each_ref(fake, no_contains=items), ["main"], refused=True
    ),
    "for_each_ref.merged": Case(
        lambda fake, items: for_each_ref(fake, merged=items), ["main"], refused=True
    ),
    "for_each_ref.no_merged": Case(
        lambda fake, items: for_each_ref(fake, no_merged=items), ["main"], refused=True
    ),
    "for_each_ref.points_at": Case(
        lambda fake, items: for_each_ref(fake, points_at=items), ["main"], refused=True
    ),
    "for_each_ref.sort": Case(
        lambda fake, items: for_each_ref(fake, sort=items), ["refname"], refused=True
    ),
    "hash_object.contents": Case(
        lambda fake, items: hash_object(fake, items), [b"a\n"], refused=True
    ),
    "ls_files.paths": Case(lambda fake, items: ls_files(fake, items), ["a"]),
    "ls_remote.patterns": Case(
        lambda fake, items: ls_remote(fake, "origin", items), ["refs/heads/main"]
    ),
    "ls_tree.paths": Case(lambda fake, items: ls_tree(fake, "tree", items), ["a"]),
    "merge_tree.pairs": Case(lambda fake, items: merge_tree(fake, items), [(ZEROS, ZEROS)]),
    "mktree.trees": Case(
        lambda fake, items: mktree(fake, items),
        [[TreeEntry("100644", "blob", ZEROS, "a")]],
        refused=True,
    ),
    "mv.sources": Case(lambda fake, items: mv(fake, items, "to"), ["a"], refused=True),
    "parse_revisions.texts": Case(lambda fake, items: parse_revisions(items), ["main"]),
    "patch_id.specs": Case(
        lambda fake, items: patch_id(fake, items), [DiffPatch((ZEROS, ZEROS))], refused=True
    ),
    "pull.branches": Case(
        lambda fake, items: pull(fake, "origin", items), ["main"], responses=RESOLVES_HEAD
    ),
    "push.updates": Case(
        lambda fake, items: push(fake, "origin", items), [PushUpdate("refs/heads/main", "main")]
    ),
    "rebase.stop_at": Case(
        lambda fake, items: rebase(fake, "main", stop_at=items), [ZEROS], refused=True
    ),
    "remote.names": Case(lambda fake, items: remote(fake, items), ["origin"]),
    "replace_delete.originals": Case(lambda fake, items: replace_delete(fake, items), ["old"]),
    "restore.paths": Case(lambda fake, items: restore(fake, items), ["a"]),
    "rev_parse.git_path": Case(
        lambda fake, items: rev_parse(fake, git_path=items), ["HEAD"], refused=True
    ),
    "update_index.entries": Case(
        lambda fake, items: update_index(fake, items), [IndexEntry("100644", ZEROS, "a")]
    ),
    "update_ref.updates": Case(
        lambda fake, items: update_ref(fake, items), [RefUpdate("refs/heads/main", "main")]
    ),
    "verify_pack.indexes": Case(
        lambda fake, items: verify_pack(fake, items), ["pack.idx"], refused=True
    ),
    **{f"{error.__name__}.args": _error_case(error) for error in ERRORS},
}


def collection_parameters() -> set[str]:
    """Every parameter of the public API whose annotation says it takes a collection, as
    `<function>.<parameter>` or `<class>[.<method>].<parameter>`."""
    found: set[str] = set()
    for name in git_client.__all__:
        public = getattr(git_client, name)
        targets = [(name, public)] if inspect.isfunction(public) else []
        if inspect.isclass(public):
            targets = [(name, public)]
            targets += [
                (f"{name}.{attribute}", member)
                for attribute in vars(public)
                if not attribute.startswith("_")
                and inspect.isfunction(member := getattr(public, attribute))
            ]
        for label, target in targets:
            # Annotations as written: evaluating them raises for a class defined before a type
            # it names (errors.py's PushResult), and the words are what the API promises.
            signature = inspect.signature(target, annotation_format=annotationlib.Format.STRING)
            found |= {
                f"{label}.{parameter.name}"
                for parameter in signature.parameters.values()
                if any(kind in str(parameter.annotation) for kind in COLLECTIONS)
            }
    return found


def test_every_collection_parameter_is_covered() -> None:
    assert set(CASES) == collection_parameters()


def outcome(case: Case, items: object) -> tuple[list[Call], object]:
    """What the call did with `items`: every command FakeGit was asked to run (its arguments,
    stdin and environment), and what the call returned or raised."""
    fake = FakeGit()
    for arguments, stdout in case.responses:
        fake.respond(arguments, stdout=stdout)
    answer: object
    try:
        answer = case.call(fake, items)
    except Exception as error:  # noqa: BLE001 (whatever it raises, it must raise the same)
        answer = (type(error), str(error))
    return fake.calls, answer


REFUSED = sorted(key for key, case in CASES.items() if case.refused)
READ_ONCE = sorted(key for key, case in CASES.items() if not case.refused)


@pytest.mark.parametrize("key", REFUSED)
def test_a_parameter_read_twice_refuses_an_iterator(key: str, git_calls: list[object]) -> None:
    case = CASES[key]
    for iterable in ((item for item in case.items), set(map(repr, case.items))):
        with pytest.raises(TypeError, match="sequence"):
            case.call(FakeGit(), iterable)
    assert git_calls == []  # before git starts


@pytest.mark.parametrize("key", READ_ONCE)
def test_a_parameter_read_once_takes_an_iterator(key: str) -> None:
    case = CASES[key]
    given = outcome(case, list(case.items))

    # First that the call shows its items at all, so an emptied iterator couldn't pass as one.
    assert given != outcome(case, []), "this case can't tell its items from none"
    assert outcome(case, iter(case.items)) == given
