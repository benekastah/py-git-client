"""Tags, made with `git tag`: one git for each, as git has no form that makes many (to point
many tags at objects in one process, see `update_ref`)."""

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, git_process, stdout_of
from git_client.current import check_on_branch
from git_client.porcelain import Message, message_args
from git_client.revisions import Head, Rev, revision_arg


def tag(
    git: Git,
    name: str,
    target: Rev = Head(),
    *,
    annotate: str | Message | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Make the tag `name` (`refs/tags/<name>`) at `target` (a `Rev` naming any object: by
    default `Head()`, HEAD's commit, where git tags given none),
    with one `git tag`: lightweight, a ref straight to it, or with `annotate`, annotated, a
    tag object holding that message (`--annotate`, the message on stdin: a str cleaned up as
    git does by default, "strip", or a `Message` with its `cleanup`). Raises GitError if git
    refuses: e.g. a tag that exists ("already exists"), a name git doesn't take, or a target
    that names nothing; ValueError for a message holding a NUL."""
    check_on_branch(git, target, timeout=timeout)
    args: list[str] = ["tag"]
    stdin = None
    if annotate is not None:
        options, stdin = message_args(annotate, stdin=True)
        args += ["--annotate", *options]
    args += ["--end-of-options", name, revision_arg(target)]
    stdout_of(args, git_process(git, *args, capture_output=True, input=stdin, timeout=timeout))
