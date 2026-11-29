"""An operation git stopped part-way in a worktree (a conflict, or a commit to edit), as an
object: `StoppedRebase`, `StoppedCherryPick`, `StoppedRevert`, `StoppedMerge` and `StoppedAm`,
whose methods go on with it, abort it or skip past where it stopped, through `continue_`,
`abort` and `skip`."""

from dataclasses import dataclass
from typing import ClassVar, Literal

from git_client.client import CLIENT_TIMEOUT, Git, Timeout
from git_client.porcelain import CommandOutput, SequenceOperation, Stdout, abort, continue_, skip


@dataclass(frozen=True)
class _Stopped:
    """An operation stopped in `git`'s worktree, which goes on with `continue_` or is put back
    with `abort`. Each method is one git, as the function of its name, passing it the method's
    arguments (not `author` or `committer`, which only the functions take: git's own identity
    makes the commits): it raises ConflictError if git stops again, and a plain GitError if
    there's no such operation in progress."""

    git: Git
    _operation: ClassVar[SequenceOperation]

    def continue_(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> CommandOutput:
        """Commit what the user resolved and go on: `continue_(git, <operation>, ...)`."""
        return continue_(
            self.git, self._operation, inherit_output=inherit_output, stdout=stdout,
            timeout=timeout,
        )  # fmt: skip

    def abort(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> CommandOutput:
        """Put back what the operation changed: `abort(git, <operation>, ...)`."""
        return abort(
            self.git, self._operation, inherit_output=inherit_output, stdout=stdout,
            timeout=timeout,
        )  # fmt: skip


@dataclass(frozen=True)
class _Skippable(_Stopped):
    """A stopped operation that can skip the commit it stopped at (all but a merge)."""

    _operation: ClassVar[Literal["cherry-pick", "revert", "rebase", "am"]]

    def skip(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> CommandOutput:
        """Drop the commit it stopped at and go on: `skip(git, <operation>, ...)`."""
        return skip(
            self.git, self._operation, inherit_output=inherit_output, stdout=stdout,
            timeout=timeout,
        )  # fmt: skip


@dataclass(frozen=True)
class _Editable(_Stopped):
    """A stopped operation whose `continue_` can open the editor on the commit it makes."""

    _operation: ClassVar[Literal["merge", "revert"]]

    def continue_(
        self,
        *,
        edit: bool = False,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> CommandOutput:
        """Commit what the user resolved and go on, `edit` opening the editor on the commit
        (with `inherit_output`): `continue_(git, <operation>, edit=edit, ...)`."""
        return continue_(
            self.git, self._operation, edit=edit, inherit_output=inherit_output,
            stdout=stdout, timeout=timeout,
        )  # fmt: skip


@dataclass(frozen=True)
class StoppedRebase(_Skippable):
    """A rebase stopped in `git`'s worktree (`git rebase --continue`, `--abort`, `--skip`)."""

    _operation = "rebase"


@dataclass(frozen=True)
class StoppedCherryPick(_Skippable):
    """A cherry-pick stopped in `git`'s worktree (`git cherry-pick --continue`, ...)."""

    _operation = "cherry-pick"


@dataclass(frozen=True)
class StoppedRevert(_Skippable, _Editable):
    """A revert stopped in `git`'s worktree (`git revert --continue`, ...)."""

    _operation: ClassVar[Literal["revert"]] = "revert"


@dataclass(frozen=True)
class StoppedMerge(_Editable):
    """A merge stopped in `git`'s worktree (`git merge --continue`, `--abort`; it has no
    `--skip`)."""

    _operation = "merge"


@dataclass(frozen=True)
class StoppedAm(_Skippable):
    """A `git am` stopped in `git`'s worktree (`git am --continue`, ...)."""

    _operation = "am"
