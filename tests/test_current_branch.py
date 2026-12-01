"""CurrentBranch() and Head(): what each is written as, and that every function that takes a
revision refuses a CurrentBranch() where HEAD is detached, before git runs, and never a Head().

`test_every_revision_parameter_is_covered` fails if a public function or method gains,
renames or loses a parameter that can hold a revision without its case here, so no function
can take a CurrentBranch() unchecked: one that did would give git "HEAD", or `@{1}`, which git
reads as HEAD's own reflog where it's detached.
"""

import annotationlib
import dataclasses
import inspect
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import rev
from oracle import git_result

import git_client
import git_client.diffs
import git_client.revisions
from git_client import (
    Backend,
    Bisect,
    BlameRequest,
    CatFile,
    CreateBranch,
    CurrentBranch,
    DetachedHeadError,
    DiffPatch,
    ForkPoint,
    Git,
    Head,
    IsAncestor,
    Parent,
    Peel,
    PushUpdate,
    Reflog,
    RefUpdate,
    Revisions,
    TemporaryIndex,
    Upstream,
    bisect_bad,
    bisect_good,
    bisect_reset,
    bisect_skip,
    bisect_start,
    blame,
    branch,
    cherry_pick,
    commit,
    commit_tree,
    diff_tree,
    for_each_ref,
    format_patch,
    ls_tree,
    merge,
    merge_base,
    merge_tree,
    patch_id,
    pull,
    push,
    read_tree,
    rebase,
    ref_transaction,
    replace,
    replace_delete,
    reset,
    restore,
    rev_list,
    rev_parse,
    revert,
    switch,
    symbolic_ref,
    tag,
    update_ref,
    worktree_add,
)
from git_client.current import check_on_branch
from git_client.testing import GitCall


@dataclass(frozen=True)
class Case:
    """One parameter that can hold a revision: `call` runs its function with `given` there
    (CurrentBranch(), or Head()), in a repository whose HEAD is detached. `head` False for one
    that takes no Head() there (pull's remote: only the current branch's upstream);
    `starts_git` True for one whose object runs a git before it's asked (a ref transaction)."""

    call: Callable[[Git, Any], object]
    head: bool = True
    starts_git: bool = False


def _transaction(git: Git, change: Callable[[Any], None]) -> None:
    with ref_transaction(git) as transaction:
        change(transaction)
        transaction.abort()


def _temporary_index(git: Git, given: object) -> None:
    with TemporaryIndex(git) as index:
        index.read_tree(given)  # pyright: ignore[reportArgumentType]


def _cat_file(git: Git, ask: Callable[[CatFile], object]) -> object:
    with CatFile(git) as objects:
        return ask(objects)


CASES: dict[str, Case] = {
    "Bisect.good.commits": Case(lambda git, r: Bisect(git).good(r)),
    "Bisect.bad.commit": Case(lambda git, r: Bisect(git).bad(r)),
    "Bisect.skip.commits": Case(lambda git, r: Bisect(git).skip(r)),
    "Bisect.reset.commit": Case(lambda git, r: Bisect(git).reset(r)),
    "CatFile.info.rev": Case(lambda git, r: _cat_file(git, lambda o: o.info(r))),
    "CatFile.resolve.rev": Case(lambda git, r: _cat_file(git, lambda o: o.resolve(r))),
    "CatFile.verify.rev": Case(lambda git, r: _cat_file(git, lambda o: o.verify(r))),
    "RefTransaction.update.new": Case(
        lambda git, r: _transaction(git, lambda t: t.update("refs/heads/x", r)), starts_git=True
    ),
    "RefTransaction.update.old": Case(
        lambda git, r: _transaction(git, lambda t: t.update("refs/heads/x", "main", r)),
        starts_git=True,
    ),
    "RefTransaction.delete.old": Case(
        lambda git, r: _transaction(git, lambda t: t.delete("refs/heads/x", r)), starts_git=True
    ),
    "RefTransaction.verify.old": Case(
        lambda git, r: _transaction(git, lambda t: t.verify("refs/heads/x", r)), starts_git=True
    ),
    "TemporaryIndex.read_tree.tree": Case(_temporary_index),
    "bisect_bad.commit": Case(lambda git, r: bisect_bad(git, r)),
    "bisect_good.commits": Case(lambda git, r: bisect_good(git, r)),
    "bisect_reset.commit": Case(lambda git, r: bisect_reset(git, r)),
    "bisect_skip.commits": Case(lambda git, r: bisect_skip(git, r)),
    "bisect_start.bad": Case(lambda git, r: bisect_start(git, r)),
    "bisect_start.good": Case(lambda git, r: bisect_start(git, "main", [r])),
    "blame.requests": Case(lambda git, r: blame(git, [BlameRequest("a", r)])),
    "branch.create": Case(lambda git, r: branch(git, create=CreateBranch("x", r))),
    "cherry_pick.commits": Case(lambda git, r: cherry_pick(git, r)),
    "commit_tree.tree": Case(lambda git, r: commit_tree(git, r, [], "m")),
    "commit_tree.parents": Case(lambda git, r: commit_tree(git, Peel("main", "tree"), [r], "m")),
    "diff_tree.diffs": Case(lambda git, r: diff_tree(git, [(r, "main")])),
    "for_each_ref.contains": Case(lambda git, r: for_each_ref(git, contains=r)),
    "for_each_ref.no_contains": Case(lambda git, r: for_each_ref(git, no_contains=r)),
    "for_each_ref.merged": Case(lambda git, r: for_each_ref(git, merged=r)),
    "for_each_ref.no_merged": Case(lambda git, r: for_each_ref(git, no_merged=r)),
    "for_each_ref.points_at": Case(lambda git, r: for_each_ref(git, points_at=r)),
    "for_each_ref.ahead_behind": Case(lambda git, r: for_each_ref(git, ahead_behind=r)),
    "format_patch.revisions": Case(lambda git, r: format_patch(git, Revisions(r))),
    "ls_tree.tree": Case(lambda git, r: ls_tree(git, r)),
    "merge.commit": Case(lambda git, r: merge(git, r, quiet=True)),
    "merge_base.commits": Case(lambda git, r: merge_base(git, r, "main")),
    "merge_base.is_ancestor": Case(
        lambda git, r: merge_base(git, is_ancestor=IsAncestor(r, "main"))
    ),
    "merge_base.fork_point": Case(lambda git, r: merge_base(git, fork_point=ForkPoint("main", r))),
    "merge_tree.pairs": Case(lambda git, r: merge_tree(git, [(r, "main")])),
    "patch_id.specs": Case(lambda git, r: patch_id(git, [DiffPatch(r)])),
    "pull.remote": Case(lambda git, r: pull(git, Upstream(r)), head=False),
    "push.updates": Case(lambda git, r: push(git, "origin", [PushUpdate("refs/heads/x", r)])),
    "read_tree.tree": Case(lambda git, r: read_tree(git, r)),
    "rebase.upstream": Case(lambda git, r: rebase(git, r, "main")),
    "rebase.branch": Case(lambda git, r: rebase(git, "main", r)),
    "rebase.onto": Case(lambda git, r: rebase(git, "main", "main", onto=r)),
    "replace.original": Case(lambda git, r: replace(git, r, "main")),
    "replace.replacement": Case(lambda git, r: replace(git, "main", r)),
    "replace_delete.originals": Case(lambda git, r: replace_delete(git, [r])),
    "reset.commit": Case(lambda git, r: reset(git, r, quiet=True)),
    "restore.source": Case(lambda git, r: restore(git, ["a"], source=r)),
    "rev_list.revisions": Case(lambda git, r: rev_list(git, Revisions(r))),
    "rev_parse.names": Case(lambda git, r: rev_parse(git, r)),
    "revert.commits": Case(lambda git, r: revert(git, r)),
    # Parent(r, 0): CurrentBranch() alone, as "HEAD", is refused (see test_porcelain).
    "switch.target": Case(lambda git, r: switch(git, Parent(r, 0), detach=True, quiet=True)),
    "switch.create": Case(lambda git, r: switch(git, create=CreateBranch("x", r), quiet=True)),
    "tag.target": Case(lambda git, r: tag(git, "t", r)),
    "update_ref.updates": Case(lambda git, r: update_ref(git, [RefUpdate("refs/heads/x", r)])),
    "worktree_add.commit": Case(lambda git, r: worktree_add(git, "../w", r, detach=True)),
    "worktree_add.create": Case(
        lambda git, r: worktree_add(git, "../w", create=CreateBranch("x", r))
    ),
}

# The types that can hold a revision: Rev itself, its objects, and what holds one (found
# below, from their fields), by the names annotations give them.
_REVISION_TYPES = {"Rev", "Upstream", "Push", "Reflog", "CurrentBranch", "Head"}


def _holding_revisions() -> set[str]:
    """The names of the public types that can hold a revision, at any depth."""
    found = set(_REVISION_TYPES)
    classes = {
        name: value
        for module in (git_client, git_client.diffs, git_client.revisions)
        for name, value in vars(module).items()
        if inspect.isclass(value) and dataclasses.is_dataclass(value)
    }
    added = True
    while added:
        added = False
        for name, cls in classes.items():
            annotations = annotationlib.get_annotations(cls, format=annotationlib.Format.STRING)
            if name not in found and any(_names(str(a), found) for a in annotations.values()):
                found.add(name)
                added = True
    return found | {"Diff"}  # a type alias: a Rev, a pair of them or a MergeBase


def _names(annotation: str, types: set[str]) -> bool:
    return any(re.search(rf"\b{name}\b", annotation) for name in types)


def revision_parameters() -> set[str]:
    """Every parameter of the public API (git_client's, not the plan's: see test_plan_head)
    whose annotation can hold a revision, as `<function>.<parameter>` or
    `<class>.<method>.<parameter>`; not the revision objects' own."""
    types = _holding_revisions()
    targets: list[tuple[str, Callable[..., object]]] = []
    for name in git_client.__all__:
        public = getattr(git_client, name)
        if inspect.isfunction(public):
            targets.append((name, public))
        elif inspect.isclass(public) and name not in types:
            targets += [
                (f"{name}.{attribute}", member)
                for attribute in vars(public)
                if not attribute.startswith("_")
                and inspect.isfunction(member := getattr(public, attribute))
            ]
    found: set[str] = set()
    for label, target in targets:
        signature = inspect.signature(target, annotation_format=annotationlib.Format.STRING)
        found |= {
            f"{label}.{parameter.name}"
            for parameter in signature.parameters.values()
            if parameter.name not in ("self", "git") and _names(str(parameter.annotation), types)
        }
    return found


def test_every_revision_parameter_is_covered() -> None:
    assert set(CASES) == revision_parameters()


@pytest.fixture
def detached(repo: Git) -> Git:
    """`repo`, its HEAD detached at main."""
    switch(repo, "main", detach=True, quiet=True)
    return repo


@pytest.mark.parametrize("key", sorted(CASES))
def test_a_current_branch_where_head_is_detached_raises_before_git_runs(
    detached: Git, git_calls: list[GitCall], key: str
) -> None:
    case = CASES[key]
    git_calls.clear()

    with pytest.raises(DetachedHeadError, match=r"HEAD is detached.*CurrentBranch\(\)"):
        case.call(detached, CurrentBranch())

    # In-process: libgit2 reads HEAD (see current.head_branch).
    assert case.starts_git or git_calls == []


@pytest.mark.parametrize("key", sorted(key for key, case in CASES.items() if case.head))
def test_head_where_head_is_detached_is_never_refused(detached: Git, key: str) -> None:
    # Whatever else the call does (git may refuse it for its own reasons), Head() is HEAD's
    # commit, detached or not.
    refused: type[BaseException] | None = None
    try:
        CASES[key].call(detached, Head())
    except Exception as error:  # noqa: BLE001 (git's other reasons are no concern here)
        refused = type(error)
    assert refused is not DetachedHeadError


def test_a_current_branch_nested_in_another_object_is_refused(detached: Git) -> None:
    for given in (Parent(Upstream(CurrentBranch())), Reflog(CurrentBranch(), 1)):
        with pytest.raises(DetachedHeadError):
            rev_parse(detached, given)


def test_a_reflog_of_the_current_branch_is_never_heads(detached: Git, tmp_path: Path) -> None:
    # git's own `@{1}` falls back to HEAD's reflog where it's detached: CurrentBranch()'s doesn't.
    assert git_result(detached.directory, "rev-parse", "--verify", "@{1}").returncode == 0
    with pytest.raises(DetachedHeadError):
        rev_parse(detached, Reflog(CurrentBranch(), 1))


def test_on_a_branch_each_is_gits_own_form(repo: Git) -> None:
    commit(repo, "second", allow_empty=True, quiet=True)

    assert rev_parse(repo, CurrentBranch(), Head(), Reflog(CurrentBranch(), 1)) == [
        rev(repo, "HEAD"),
        rev(repo, "HEAD"),
        rev(repo, "@{1}"),
    ]


def test_head_on_a_ref_that_is_no_branch_is_no_current_branch(repo: Git) -> None:
    # git has no current branch there either: `@{upstream}` says HEAD points to no branch.
    update_ref(repo, [RefUpdate("refs/notes/x", Head())])
    symbolic_ref(repo, "HEAD", "refs/notes/x")
    said = git_result(repo.directory, "rev-parse", "@{upstream}").stderr.decode()
    assert "HEAD does not point to a branch" in said

    with pytest.raises(DetachedHeadError):
        rev_parse(repo, Upstream(CurrentBranch()))


def test_an_unborn_branch_is_the_current_branch(repo: Git) -> None:
    switch(repo, orphan="unborn", quiet=True)

    assert rev_parse(repo, CurrentBranch()) == [None]  # git's HEAD names nothing yet


def test_under_backend_git_the_check_is_one_symbolic_ref(
    detached: Git, git_calls: list[GitCall]
) -> None:
    git = Git(detached.directory, backend=Backend.GIT)
    git_calls.clear()

    with pytest.raises(DetachedHeadError):
        rev_parse(git, Upstream(CurrentBranch()))

    assert git_calls == [["symbolic-ref", "--quiet", "HEAD"]]


def test_under_backend_libgit2_the_check_is_libgit2s(
    detached: Git, git_calls: list[GitCall]
) -> None:
    strict = Git(detached.directory, backend=Backend.LIBGIT2)
    git_calls.clear()

    with pytest.raises(DetachedHeadError):
        rev_parse(strict, Upstream(CurrentBranch()))

    assert git_calls == []


def test_a_call_without_one_reads_nothing_of_head(detached: Git, git_calls: list[GitCall]) -> None:
    git = Git(detached.directory, backend=Backend.GIT)
    git_calls.clear()

    rev_parse(git, "main", Head())

    assert [call[0] for call in git_calls] == ["cat-file"]


def test_a_current_branch_in_a_set_is_found(detached: Git) -> None:
    with pytest.raises(DetachedHeadError):
        check_on_branch(detached, frozenset({CurrentBranch()}), {Upstream(CurrentBranch())})


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_a_linked_worktrees_own_head_is_checked(
    repo: Git, tmp_path: Path, backend: Backend
) -> None:
    worktree_add(repo, tmp_path / "linked", "main", detach=True)
    linked = Git(tmp_path / "linked", backend=backend)
    on_main = Git(repo.directory, backend=backend)

    with pytest.raises(DetachedHeadError):
        rev_parse(linked, Upstream(CurrentBranch()))
    assert rev_parse(on_main, CurrentBranch()) == [rev(repo, "main")]


# None once meant HEAD's commit where these took it: it's Head() now, as their default.
NONE_FOR_HEAD: list[Callable[[Git], Any]] = [
    lambda git: reset(git, None),  # pyright: ignore[reportArgumentType]
    lambda git: tag(git, "t", None),  # pyright: ignore[reportArgumentType]
    lambda git: CreateBranch("x", None),  # pyright: ignore[reportArgumentType]
    lambda git: ForkPoint("main", None),  # pyright: ignore[reportArgumentType]
    lambda git: bisect_bad(git, None),  # pyright: ignore[reportArgumentType]
    lambda git: rev_parse(git, None),  # pyright: ignore[reportArgumentType]
]


@pytest.mark.parametrize("call", NONE_FOR_HEAD)
def test_none_for_head_raises_naming_head_before_git_runs(
    repo: Git, git_calls: list[GitCall], call: Callable[[Git], object]
) -> None:
    with pytest.raises(TypeError, match=r"None isn't a revision.*Head\(\)"):
        call(repo)
    assert git_calls == []
