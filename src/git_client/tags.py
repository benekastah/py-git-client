"""Tags, made with `git tag`: one git for each, as git has no form that makes many (to point
many tags at objects in one process, see `update_refs`)."""

from git_client.client import CLIENT_TIMEOUT, Git, Timeout, encode, stdout_of


def create_tag(
    git: Git,
    name: str,
    target: str = "HEAD",
    *,
    message: str | None = None,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> None:
    """Make the tag `name` (`refs/tags/<name>`) at `target` (a revision naming any object),
    with one `git tag`: lightweight, a ref straight to it, or with `message`, annotated, a tag
    object holding the message (`--annotate`, the message as it is, but for the newline git
    ends it with). Raises GitError if git refuses: e.g. a tag that exists ("already exists"),
    a name git doesn't take, or a target that names nothing."""
    args: list[str] = ["tag"]
    stdin = None
    if message is not None:
        args += ["--annotate", "--cleanup=verbatim", "--file=-"]
        stdin = encode(message if message.endswith("\n") else message + "\n")
    args += ["--end-of-options", name, target]
    stdout_of(args, git.process(*args, capture_output=True, input=stdin, timeout=timeout))
