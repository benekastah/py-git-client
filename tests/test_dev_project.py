"""dev_project.py's `release`, against a local bare repository standing in for origin."""

import json
import re
from pathlib import Path

import pytest
from conftest import blob_text, object_type, rev

import dev_project
from dev_project import ReleaseError
from git_client import (
    ConfigAdd,
    ConfigSet,
    CreateBranch,
    Git,
    Head,
    PushUpdate,
    Revisions,
    add,
    branch,
    commit,
    for_each_ref,
    init,
    push,
    rev_list,
    rev_parse,
    switch,
    tag,
    worktree_list,
)
from git_client import clone as clone_repo
from git_client.testing import RepoTemplates

PYPROJECT = """\
[tool.example]
version = "9.9.9"

[project]
name = "example"
version = "0.0.1"

[dependency-groups]
dev = []
"""
CHANGELOG = """\
# Changelog

## 0.0.2 (unreleased)

- Next.

## 0.0.1 (2026-01-02)

A paragraph,
wrapped.

### Added

- First,
  wrapped.
- Second.

## 0.0.0 (2026-01-01)

- Before.
"""


@pytest.mark.parametrize("text", ["0.0.1", "1.20.300", "0.0.0"])
def test_parse_version_reads_three_integers(text: str) -> None:
    assert ".".join(map(str, dev_project.parse_version(text))) == text


@pytest.mark.parametrize("text", ["1.2", "1.2.3.4", "v1.2.3", "1.2.3rc1", "01.2.3", " 1.2.3", ""])
def test_parse_version_refuses_anything_else(text: str) -> None:
    with pytest.raises(ReleaseError, match="isn't a version"):
        dev_project.parse_version(text)


def test_next_version_increments_the_patch() -> None:
    assert dev_project.next_version("1.2.9") == "1.2.10"


def test_pyproject_version_is_projects() -> None:
    assert dev_project.pyproject_version(PYPROJECT) == "0.0.1"


def test_set_pyproject_version_changes_only_projects() -> None:
    changed = dev_project.set_pyproject_version(PYPROJECT, "0.0.2")
    assert changed == PYPROJECT.replace('version = "0.0.1"', 'version = "0.0.2"')


def test_set_pyproject_version_keeps_windows_line_endings() -> None:
    crlf = PYPROJECT.replace("\n", "\r\n")
    changed = dev_project.set_pyproject_version(crlf, "0.0.2")
    assert changed == crlf.replace('version = "0.0.1"', 'version = "0.0.2"')


def test_set_pyproject_version_refuses_without_one() -> None:
    with pytest.raises(ReleaseError, match="no version"):
        dev_project.set_pyproject_version('[project]\nname = "x"\n', "0.0.2")


NOTES = "A paragraph, wrapped.\n\n### Added\n\n- First, wrapped.\n- Second."
"""CHANGELOG's 0.0.1 section, its wrapped lines joined: GitHub shows each line break in a
release's notes."""


def test_changelog_notes_are_the_versions_section() -> None:
    assert dev_project.changelog_notes(CHANGELOG, "0.0.1") == NOTES
    assert dev_project.changelog_notes(CHANGELOG, "0.0.0") == "- Before."


@pytest.mark.parametrize(
    ("markdown", "notes"),
    [
        ("a\nb", "a b"),
        ("a\n\nb", "a\n\nb"),
        ("- a\n  b\n- c", "- a b\n- c"),
        ("- a\n  - b\n    c", "- a\n  - b c"),
        ("1. a\n2) b\n   c", "1. a\n2) b c"),
        ("### H\ntext", "### H\ntext"),
        ("a (see\n#34) b", "a (see #34) b"),
        ("a\n```\nx\n  y\n```\nb", "a\n```\nx\n  y\n```\nb"),
        ("> q\n> r", "> q\n> r"),
        ("| a |\n| b |", "| a |\n| b |"),
    ],
)
def test_changelog_notes_join_only_wrapped_lines(markdown: str, notes: str) -> None:
    section = f"## 0.0.1 (2026-01-02)\n\n{markdown}\n"
    assert dev_project.changelog_notes(section, "0.0.1") == notes


def test_changelog_notes_refuse_an_undated_section() -> None:
    with pytest.raises(ReleaseError, match=r"0\.0\.2's section .*\(unreleased\).*date it"):
        dev_project.changelog_notes(CHANGELOG, "0.0.2")


@pytest.mark.parametrize("date", ["Unreleased", "TBD", "2026-13-01"])
def test_changelog_notes_refuse_anything_but_a_date(date: str) -> None:
    changelog = CHANGELOG.replace("(2026-01-02)", f"({date})")
    with pytest.raises(ReleaseError, match=r"0\.0\.1's section .*not a date"):
        dev_project.changelog_notes(changelog, "0.0.1")


@pytest.mark.parametrize("changelog", [CHANGELOG.replace("## 0.0.1 ", "## 0.0.10 "), ""])
def test_changelog_notes_refuse_a_missing_section(changelog: str) -> None:
    with pytest.raises(ReleaseError, match=r"CHANGELOG\.md has no section for 0\.0\.1"):
        dev_project.changelog_notes(changelog, "0.0.1")


def test_changelog_notes_refuse_an_empty_section() -> None:
    with pytest.raises(ReleaseError, match=r"0\.0\.1's section .* is empty"):
        dev_project.changelog_notes("## 0.0.1 (2026-01-02)\n\n## 0.0.0 (2026-01-01)\n", "0.0.1")


def _changelog_of_size(notes: int) -> str:
    """A changelog whose 0.0.1 section gives notes of `notes` characters: one unwrapped line,
    which _unwrapped leaves as it is."""
    return f"## 0.0.1 (2026-01-02)\n\n{'x' * notes}\n"


def test_changelog_notes_refuse_notes_github_would_cut_off() -> None:
    over = _changelog_of_size(dev_project.NOTES_LIMIT + 1)

    with pytest.raises(ReleaseError, match=r"0\.0\.1's section .* 125,000 .* trim it"):
        dev_project.changelog_notes(over, "0.0.1")


def test_changelog_notes_allow_notes_at_the_limit() -> None:
    at_limit = _changelog_of_size(dev_project.NOTES_LIMIT)

    assert len(dev_project.changelog_notes(at_limit, "0.0.1")) == dev_project.NOTES_LIMIT


def make_origin_and_clone(directory: Path) -> None:
    """origin.git, a bare repository whose main has pyproject.toml (version 0.0.1) and uv.lock,
    and clone, a clone of it."""
    init(Git(directory), str(directory / "origin.git"), bare=True)
    clone_repo(Git(directory), str(directory / "origin.git"), str(directory / "clone"))
    clone = Git(directory / "clone")
    (directory / "clone" / "pyproject.toml").write_bytes(PYPROJECT.encode())
    (directory / "clone" / "uv.lock").write_bytes(b'version = "0.0.1"\n')
    (directory / "clone" / "CHANGELOG.md").write_bytes(CHANGELOG.encode())
    add(clone, ["pyproject.toml", "uv.lock", "CHANGELOG.md"])
    commit(clone, "first", quiet=True)
    push(clone, "origin", [PushUpdate("refs/heads/main", "main")])


GITHUB_ORIGIN = "https://github.com/example/repo.git"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/repo.git",
        "https://github.com/example/repo",
        "git@github.com:example/repo.git",
        "git@github.com:example/repo",
        "ssh://git@github.com/example/repo.git",
        "ssh://git@github.com:22/example/repo.git",
        "https://GitHub.com/example/repo",
        "https://user@github.com/example/repo.git",
        "https://github.com:443/example/repo",
    ],
)
def test_github_repo_reads_owner_and_name(url: str) -> None:
    assert dev_project.github_repo(url) == "example/repo"


@pytest.mark.parametrize(
    "url",
    [
        "/srv/repo.git",
        "https://gitlab.com/example/repo.git",
        "https://github.example.com/example/repo.git",
        "ssh://git@github.com:2222/example/repo.git",
        "https://github.com/example",
    ],
)
def test_github_repo_refuses_other_urls(url: str) -> None:
    with pytest.raises(ReleaseError, match="only github.com is supported"):
        dev_project.github_repo(url)


class FakeRun:
    """Stands in for dev_project._run, to test what's asked of gh, and how its answers are
    read, without the network: records each command and answers with `output`."""

    def __init__(self, output: str) -> None:
        self.output = output
        self.commands: list[list[str]] = []
        self.stdins: list[str | None] = []

    def __call__(self, args: list[str], cwd: Path, stdin: str | None = None) -> str:
        self.commands.append(args)
        self.stdins.append(stdin)
        return self.output


def check_runs(*runs: tuple[str, str | None]) -> str:
    """gh api's answer listing check runs, each a (status, conclusion)."""
    listed = [{"status": status, "conclusion": conclusion} for status, conclusion in runs]
    return json.dumps({"total_count": len(listed), "check_runs": listed})


@pytest.mark.parametrize(
    ("runs", "status"),
    [
        ((), "missing"),
        ((("queued", None),), "pending"),
        ((("in_progress", None),), "pending"),
        ((("completed", "success"),), "success"),
        ((("completed", "failure"),), "failure"),
        ((("completed", "cancelled"),), "cancelled"),
        ((("completed", None),), "no conclusion"),
        ((("completed", "success"), ("completed", "success")), "success"),
        ((("completed", "success"), ("in_progress", None)), "pending"),
        ((("completed", "success"), ("completed", "failure")), "failure"),
    ],
)
def test_ci_status_needs_every_run_to_succeed(
    monkeypatch: pytest.MonkeyPatch, runs: tuple[tuple[str, str | None], ...], status: str
) -> None:
    run = FakeRun(check_runs(*runs))
    monkeypatch.setattr(dev_project, "_run", run)
    assert dev_project.ci_status(Path(), "example/repo", "abc123") == status
    assert run.commands == [
        [
            "gh",
            "api",
            "--method",
            "GET",
            "repos/example/repo/commits/abc123/check-runs",
            "-f",
            "check_name=CI passed",
            "-f",
            "app_id=15368",
        ]
    ]


def test_open_pr_opens_it_on_the_repository_and_returns_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = FakeRun("Warning: 1 uncommitted change\nhttps://github.com/example/repo/pull/7")
    monkeypatch.setattr(dev_project, "_run", run)
    url = dev_project.open_pr(Path(), "example/repo", "start-0.0.2", "Title", "Body")
    assert url == "https://github.com/example/repo/pull/7"
    assert run.commands == [
        [
            "gh",
            "pr",
            "create",
            "--repo",
            "example/repo",
            "--base",
            "main",
            "--head",
            "start-0.0.2",
            "--title",
            "Title",
            "--body",
            "Body",
        ]
    ]


def test_create_release_publishes_the_tag_with_notes_and_returns_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = FakeRun("https://github.com/example/repo/releases/tag/v0.0.1")
    monkeypatch.setattr(dev_project, "_run", run)
    url = dev_project.create_release(Path(), "example/repo", "v0.0.1", "- First.")
    assert url == "https://github.com/example/repo/releases/tag/v0.0.1"
    assert run.commands == [
        [
            "gh",
            "release",
            "create",
            "v0.0.1",
            "--repo",
            "example/repo",
            "--verify-tag",
            "--title",
            "v0.0.1",
            "--notes-file",
            "-",
        ]
    ]
    assert run.stdins == ["- First."]


class FakeGitHub:
    """Stands in for what dev_project asks of gh and uv, which would reach the network: the CI
    status of a commit, the PRs opened, and the lock files updated; and for origin's URLs."""

    def __init__(self, status: str = "success") -> None:
        self.status = status
        self.asked: list[str] = []
        self.prs: list[tuple[str, str, str]] = []
        self.locked: list[Path] = []
        self.releases: list[tuple[str, str]] = []
        self.urls = [GITHUB_ORIGIN]

    def origin_urls(self, repo: Path) -> list[str]:
        """origin's fetch and push URLs: example/repo on GitHub, for which the tests' local
        bare repository stands in."""
        return self.urls

    def ci_status(self, repo: Path, github: str, sha: str) -> str:
        assert github == "example/repo"
        self.asked.append(sha)
        return self.status

    def open_pr(self, worktree: Path, github: str, branch: str, title: str, body: str) -> str:
        assert github == "example/repo"
        self.prs.append((branch, title, body))
        return f"https://github.com/example/pull/{len(self.prs)}"

    def create_release(self, repo: Path, github: str, tag: str, notes: str) -> str:
        assert github == "example/repo"
        self.releases.append((tag, notes))
        return f"https://github.com/example/repo/releases/tag/{tag}"

    def uv_lock(self, worktree: Path) -> None:
        self.locked.append(worktree)
        lock = worktree / "uv.lock"
        lock.write_bytes(lock.read_bytes().replace(b"0.0.1", b"0.0.2"))


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(dev_project, "ci_status", fake.ci_status)
    monkeypatch.setattr(dev_project, "open_pr", fake.open_pr)
    monkeypatch.setattr(dev_project, "create_release", fake.create_release)
    monkeypatch.setattr(dev_project, "uv_lock", fake.uv_lock)
    monkeypatch.setattr(dev_project, "origin_urls", fake.origin_urls)
    return fake


@pytest.fixture
def repos(repo_templates: RepoTemplates, tmp_path: Path) -> Path:
    """A copy of make_origin_and_clone's repositories, with a commit in clone that origin
    hasn't got, which a release mustn't tag."""
    repo_templates.build("release-origin-and-clone", make_origin_and_clone)
    directory = repo_templates.copy("release-origin-and-clone", tmp_path / "repos")
    clone = Git(directory / "clone")
    (directory / "clone" / "local").write_bytes(b"local\n")
    add(clone, ["local"])
    commit(clone, "not pushed", quiet=True)
    return directory


def test_release_tags_origins_main_publishes_it_and_opens_the_next_versions_pr(
    repos: Path, github: FakeGitHub
) -> None:
    origin = Git(repos / "origin.git")
    main = rev(origin, "main")

    tag, release, url = dev_project.publish(repos / "clone", "0.0.1")

    assert (tag, release, url) == (
        "v0.0.1",
        "https://github.com/example/repo/releases/tag/v0.0.1",
        "https://github.com/example/pull/1",
    )
    assert github.asked == [main]
    assert github.releases == [("v0.0.1", NOTES)]
    assert object_type(origin, "v0.0.1") == "tag"
    assert rev(origin, "v0.0.1^{commit}") == main
    start = rev(origin, "start-0.0.2")
    assert rev(origin, f"{start}^") == main
    assert blob_text(origin, f"{start}:pyproject.toml") == PYPROJECT.replace(
        'version = "0.0.1"', 'version = "0.0.2"'
    )
    assert blob_text(origin, f"{start}:uv.lock") == 'version = "0.0.2"\n'
    assert rev_list(origin, Revisions(start), max_count=1)[0].subject == (
        "Start version 0.0.2, after releasing 0.0.1"
    )
    [(branch, title, body)] = github.prs
    assert (branch, title) == ("start-0.0.2", "Start version 0.0.2, after releasing 0.0.1")
    assert body.startswith("Opened by `python3 dev.py release 0.0.1`")
    clone = Git(repos / "clone")
    assert not github.locked[0].exists()
    assert len(worktree_list(clone)) == 1
    assert rev_parse(clone, "refs/heads/start-0.0.2") == [None]


def tag_names(git: Git) -> str:
    """The repository's tags' names, a line each, sorted, as `git tag` lists them."""
    return "\n".join(name.removeprefix("refs/tags/") for name in for_each_ref(git, "refs/tags/"))


def test_release_refuses_another_version(repos: Path, github: FakeGitHub) -> None:
    with pytest.raises(ReleaseError, match=r"pyproject\.toml's version is 0\.0\.1"):
        dev_project.publish(repos / "clone", "0.0.2")
    assert tag_names(Git(repos / "origin.git")) == ""


def test_release_refuses_a_tag_on_origin(repos: Path, github: FakeGitHub) -> None:
    tag(Git(repos / "origin.git"), "v0.0.1", "main")
    with pytest.raises(ReleaseError, match="v0.0.1 exists on origin"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert github.prs == []


def test_release_refuses_a_local_tag(repos: Path, github: FakeGitHub) -> None:
    tag(Git(repos / "clone"), "v0.0.1", Head())
    with pytest.raises(ReleaseError, match="v0.0.1 exists locally"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert tag_names(Git(repos / "origin.git")) == ""


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("pending", "hasn't finished.*wait"),
        ("missing", "hasn't reported.*wait"),
        ("failure", "concluded failure"),
    ],
)
def test_release_refuses_until_ci_passed(
    repos: Path, github: FakeGitHub, status: str, message: str
) -> None:
    github.status = status
    with pytest.raises(ReleaseError, match=message):
        dev_project.publish(repos / "clone", "0.0.1")
    assert tag_names(Git(repos / "origin.git")) == ""
    assert rev_parse(Git(repos / "clone"), "refs/tags/v0.0.1") == [None]


def test_release_refuses_an_undated_changelog_before_tagging(
    repos: Path, github: FakeGitHub
) -> None:
    clone = Git(repos / "clone")
    switch(clone, create=CreateBranch("undated", "origin/main"), quiet=True)
    changelog = repos / "clone" / "CHANGELOG.md"
    changelog.write_bytes(CHANGELOG.replace("0.0.1 (2026-01-02)", "0.0.1 (unreleased)").encode())
    commit(clone, "undate", quiet=True, all=True)
    push(clone, "origin", [PushUpdate("refs/heads/main", "undated")])
    with pytest.raises(ReleaseError, match="unreleased"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert tag_names(Git(repos / "origin.git")) == ""
    assert github.releases == []


def fail_to_release(repo: Path, github: str, tag: str, notes: str) -> str:
    raise ReleaseError("gh release create failed")


def test_release_says_how_to_finish_when_the_release_fails(
    repos: Path, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(dev_project, "create_release", fail_to_release)
    monkeypatch.setattr(dev_project.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(
        ReleaseError,
        match=r"(?s)pushed v0\.0\.1.*gh release create failed.*by hand.*gh release create v0\.0\.1"
        r".*start-0\.0\.2",
    ) as e:
        dev_project.publish(repos / "clone", "0.0.1")
    notes = re.search(r'--notes-file "([^"]+)"`', str(e.value))
    assert notes is not None
    assert Path(notes.group(1)).read_text(encoding="utf-8") == NOTES
    assert object_type(Git(repos / "origin.git"), "v0.0.1") == "tag"
    assert github.prs == []


def test_release_says_how_to_finish_when_the_release_and_its_notes_fail(
    repos: Path, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_space(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError("No space left on device")

    monkeypatch.setattr(dev_project, "create_release", fail_to_release)
    monkeypatch.setattr(dev_project.tempfile, "mkstemp", no_space)
    with pytest.raises(
        ReleaseError,
        match=r"(?s)pushed v0\.0\.1.*gh release create failed.*by hand.*--notes-file NOTES`,"
        r" NOTES holding CHANGELOG\.md's section for 0\.0\.1",
    ):
        dev_project.publish(repos / "clone", "0.0.1")


def test_release_says_how_to_finish_when_the_next_version_fails(
    repos: Path, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(worktree: Path, github: str, branch: str, title: str, body: str) -> str:
        raise ReleaseError("gh pr create failed")

    monkeypatch.setattr(dev_project, "open_pr", fail)
    with pytest.raises(
        ReleaseError, match=r"(?s)pushed v0\.0\.1.*gh pr create failed.*by hand"
    ) as e:
        dev_project.publish(repos / "clone", "0.0.1")
    assert "gh release create" not in str(e.value)  # published already
    assert object_type(Git(repos / "origin.git"), "v0.0.1") == "tag"
    assert len(worktree_list(Git(repos / "clone"))) == 1


def test_release_command_names_a_missing_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    def which(name: str) -> str | None:
        return None if name == "gh" else name

    monkeypatch.setattr(dev_project.shutil, "which", which)
    with pytest.raises(SystemExit, match="needs gh"):
        dev_project.release(["0.0.1"])


def test_release_refuses_and_keeps_a_local_next_version_branch(
    repos: Path, github: FakeGitHub
) -> None:
    clone = Git(repos / "clone")
    branch(clone, create=CreateBranch("start-0.0.2", Head()))
    mine = rev(clone, "start-0.0.2")
    with pytest.raises(ReleaseError, match="start-0.0.2.* exists locally"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert rev(clone, "start-0.0.2") == mine
    assert tag_names(Git(repos / "origin.git")) == ""


def test_release_refuses_a_next_version_branch_on_origin(repos: Path, github: FakeGitHub) -> None:
    branch(Git(repos / "origin.git"), create=CreateBranch("start-0.0.2", "main"))
    with pytest.raises(ReleaseError, match="start-0.0.2.* exists on origin"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert tag_names(Git(repos / "origin.git")) == ""


def test_release_refuses_an_origin_not_on_github(repos: Path, github: FakeGitHub) -> None:
    github.urls = ["/srv/repo.git"]
    with pytest.raises(ReleaseError, match="only github.com is supported"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert github.asked == []
    assert tag_names(Git(repos / "origin.git")) == ""


def test_release_says_how_to_finish_when_interrupted_after_the_tag(
    repos: Path,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupt(worktree: Path) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(dev_project, "uv_lock", interrupt)
    with pytest.raises(KeyboardInterrupt):
        dev_project.publish(repos / "clone", "0.0.1")
    assert re.search(r"(?s)pushed v0\.0\.1.*by hand", capsys.readouterr().err)
    assert len(worktree_list(Git(repos / "clone"))) == 1


def test_release_drops_the_tag_it_couldnt_push(repos: Path, github: FakeGitHub) -> None:
    clone = Git(repos / "clone")
    clone.write_configs(ConfigSet("remote.origin.pushurl", (repos / "missing.git").as_posix()))
    with pytest.raises(ReleaseError, match="push"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert tag_names(clone) == ""


@pytest.mark.parametrize(
    ("url", "rewrite"),
    [
        ("gh:example/repo", {"git@github.com:": "gh:"}),
        ("gh:example/repo", {"https://github.com/": "gh:"}),
        ("https://github.com/example/repo.git", {"git@github.com:": "https://github.com/"}),
    ],
)
def test_origin_github_repo_follows_insteadof(
    repos: Path, url: str, rewrite: dict[str, str]
) -> None:
    clone = Git(repos / "clone")
    clone.write_configs(ConfigSet("remote.origin.url", url))
    for base, alias in rewrite.items():
        clone.write_configs(ConfigSet(f"url.{base}.insteadOf", alias))
    assert dev_project.origin_github_repo(repos / "clone") == "example/repo"


def test_origin_github_repo_refuses_a_local_origin(repos: Path) -> None:
    with pytest.raises(ReleaseError, match="only github.com is supported"):
        dev_project.origin_github_repo(repos / "clone")


def test_origin_github_repo_refuses_github_rewritten_elsewhere(repos: Path) -> None:
    # CI would be checked on GitHub, but the tag pushed to the mirror.
    clone = Git(repos / "clone")
    clone.write_configs(
        ConfigSet("remote.origin.url", GITHUB_ORIGIN),
        ConfigSet("url.https://mirror.example/.insteadOf", "https://github.com/"),
    )
    with pytest.raises(ReleaseError, match="only github.com is supported"):
        dev_project.origin_github_repo(repos / "clone")


def test_origin_github_repo_refuses_pushing_elsewhere(repos: Path) -> None:
    clone = Git(repos / "clone")
    clone.write_configs(
        ConfigSet("remote.origin.url", GITHUB_ORIGIN),
        ConfigSet("remote.origin.pushurl", "git@github.com:other/repo.git"),
    )
    with pytest.raises(ReleaseError, match="more than one repository.*other/repo"):
        dev_project.origin_github_repo(repos / "clone")


def test_origin_github_repo_follows_pushinsteadof(repos: Path) -> None:
    clone = Git(repos / "clone")
    clone.write_configs(
        ConfigSet("remote.origin.url", "gh:example/repo"),
        ConfigSet("url.https://github.com/.insteadOf", "gh:"),
        ConfigSet("url.git@github.com:other/.pushInsteadOf", "gh:example/"),
    )
    with pytest.raises(ReleaseError, match="more than one repository.*other/repo"):
        dev_project.origin_github_repo(repos / "clone")


def test_release_keeps_a_next_version_branch_it_didnt_create(
    repos: Path, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The branch appears between the refusals and `worktree add` (say, made in another
    # terminal), so `worktree add -b` fails; the cleanup must leave it.
    real_git = dev_project._git  # pyright: ignore[reportPrivateUsage]

    def git(repo: Path, *args: str, stdin: str | None = None) -> str:
        if args[:2] == ("worktree", "add"):
            real_git(repo, "branch", "start-0.0.2", "origin/main")
        return real_git(repo, *args, stdin=stdin)

    monkeypatch.setattr(dev_project, "_git", git)
    with pytest.raises(ReleaseError, match="already exists"):
        dev_project.publish(repos / "clone", "0.0.1")
    assert rev_parse(Git(repos / "clone"), "refs/heads/start-0.0.2") != [None]


@pytest.mark.parametrize("key", ["remote.origin.url", "remote.origin.pushurl"])
def test_origin_github_repo_refuses_a_second_url_elsewhere(repos: Path, key: str) -> None:
    # git fetches from the first URL but pushes to every one.
    clone = Git(repos / "clone")
    clone.write_configs(ConfigSet("remote.origin.url", GITHUB_ORIGIN))
    if key == "remote.origin.pushurl":
        clone.write_configs(ConfigSet(key, GITHUB_ORIGIN))
    clone.write_configs(ConfigAdd(key, "git@github.com:other/repo.git"))
    with pytest.raises(ReleaseError, match="more than one repository.*other/repo"):
        dev_project.origin_github_repo(repos / "clone")


def test_origin_github_repo_ignores_case(repos: Path) -> None:
    clone = Git(repos / "clone")
    clone.write_configs(
        ConfigSet("remote.origin.url", "https://github.com/Example/Repo"),
        ConfigSet("remote.origin.pushurl", "git@github.com:example/repo.git"),
    )
    assert dev_project.origin_github_repo(repos / "clone") == "Example/Repo"
