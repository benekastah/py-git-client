from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import rev

from git_client import (
    Backend,
    CatFile,
    ConfigAdd,
    Git,
    GitCache,
    GitError,
    NotStartedError,
    PerformanceRecorder,
    ReadOnlyGit,
    Revisions,
    config_list,
    format_patch,
    rev_parse,
)
from git_client.client import git_popen, git_run
from git_client.native import Unanswerable
from git_client.plan import ConfigValue, Map, Plan, Value
from git_client.testing import FakeGit


def test_records_writes_and_backend_reads_but_omits_a_cache_hit(repo: Git) -> None:
    recorder = PerformanceRecorder()
    git = Git(repo.directory, performance=recorder, cache=GitCache())
    reader = git.read_only()
    git.write_configs(ConfigAdd("test.value", "value"))  # git's whatever the backend
    assert reader.prefix() == ""
    assert reader.cdup() == ""
    assert config_list(git=reader)["test.value"] == ["value"]

    assert [(event.kind, event.name) for event in recorder.events] == [
        ("process", "git"),
        ("read", "ReadOnlyGit.prefix"),
        ("process", "git"),
        ("read", "config_list"),  # in-process: libgit2's
    ]
    for event in recorder.events:
        assert event.end is not None and event.start <= event.end
    assert recorder.events[2].args[0] == "rev-parse"
    assert recorder.events[1].start <= recorder.events[2].start
    read_end, process_end = recorder.events[1].end, recorder.events[2].end
    assert read_end is not None and process_end is not None and process_end <= read_end


def test_records_format_patch_as_a_read(repo: Git) -> None:
    recorder = PerformanceRecorder()
    reader = ReadOnlyGit(repo.directory, performance=recorder)
    assert format_patch(reader, Revisions("HEAD")).startswith(b"From ")

    assert [(event.kind, event.name) for event in recorder.events] == [
        ("read", "format_patch"),
        ("process", "git"),
    ]


def test_cat_file_lifetime_is_separate_from_work(repo: Git) -> None:
    recorder = PerformanceRecorder()
    reader = ReadOnlyGit(repo.directory, performance=recorder, backend=Backend.GIT)
    with CatFile(reader) as objects:
        assert objects.resolve("HEAD") is not None
        (opened,) = [event for event in recorder.events if event.kind == "process"]
        assert opened.pid is not None and opened.end is None
        commit = objects.verify("HEAD")
        assert objects.read(commit)[0] == "commit"

    events = recorder.events
    assert [event.name for event in events if event.kind == "read"] == [
        "CatFile.resolve",
        "CatFile.verify",
        "CatFile.read",
    ]
    (process,) = [event for event in events if event.kind == "process"]
    assert process.persistent and process.pid is not None and process.returncode == 0
    assert process.args == ("cat-file", "--batch-command")
    work = [event for event in events if event.kind == "process_work"]
    assert [event.name for event in work] == [
        "CatFile.request",
        "CatFile.request",
        "CatFile.request",
        "CatFile.contents",
        "CatFile.shutdown",
    ]
    assert work[0].start <= process.start
    assert process.end is not None and work[-1].end is not None
    assert process.end <= work[-1].end
    assert opened.end is None  # snapshots are immutable


def test_records_process_failures_and_observes_exit_only_once(repo: Git, tmp_path: Path) -> None:
    recorder = PerformanceRecorder()
    git = Git(repo.directory, performance=recorder)
    with pytest.raises(GitError):
        git_run(git, "rev-parse", "--verify", "missing")
    with git_popen(git, "version") as process:
        process.communicate()
        assert process.poll() == process.wait() == 0
    broken = Git(repo.directory, program=str(tmp_path / "missing"), performance=recorder)
    with pytest.raises(FileNotFoundError):
        git_run(broken, "version")
    failed, exited, unstarted = recorder.events
    assert failed.pid is not None and failed.returncode != 0
    assert exited.pid is not None and exited.returncode == 0
    assert unstarted.pid is None and unstarted.returncode is None


def test_shared_recorder_records_each_thread(repo: Git) -> None:
    recorder = PerformanceRecorder()

    def head(_: int) -> str | None:
        return rev_parse(Git(repo.directory, performance=recorder, backend=Backend.GIT), "HEAD")[0]

    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(head, range(8)))
    assert answers[0] is not None and len(set(answers)) == 1
    assert sum(event.kind == "read" for event in recorder.events) == 8
    assert sum(event.kind == "process" for event in recorder.events) == 8


def test_fake_does_not_record_backend_work() -> None:
    recorder = PerformanceRecorder()
    fake = FakeGit(performance=recorder)
    fake.respond(["config"], stdout=b"test.value\nvalue\x00")
    assert config_list(fake.read_only()) == {"test.value": ["value"]}
    assert recorder.events == ()


def test_read_stopped_before_launch_records_no_events(repo: Git) -> None:
    recorder = PerformanceRecorder()
    reader = ReadOnlyGit(repo.directory, stopping=lambda: True, performance=recorder)
    with pytest.raises(NotStartedError):
        rev_parse(reader, "HEAD")
    with CatFile(reader) as objects, pytest.raises(NotStartedError):
        objects.resolve("HEAD")
    assert recorder.events == ()


def test_clients_sharing_one_recorder_all_record_to_it(repo: Git) -> None:
    recorder = PerformanceRecorder()
    first = ReadOnlyGit(repo.directory, performance=recorder, backend=Backend.GIT)
    second = ReadOnlyGit(repo.directory, performance=recorder, backend=Backend.GIT)

    rev_parse(first, "HEAD")
    rev_parse(second, "HEAD")

    assert [event.kind for event in recorder.events] == ["read", "process"] * 2
    assert first.performance is second.performance is recorder


def test_fully_cached_paths_do_not_count_but_partial_cache_misses_do(repo: Git) -> None:
    recorder = PerformanceRecorder()
    reader = ReadOnlyGit(repo.directory, performance=recorder, cache=GitCache())

    assert rev_parse(reader, git_path=[]) == []
    (head,) = rev_parse(reader, git_path=["HEAD"])
    assert rev_parse(reader, git_path=["HEAD"]) == [head]
    assert reader.object_id_length() == len(rev(repo, "HEAD"))
    assert len(rev_parse(reader, git_path=["HEAD", "index"])) == 2
    reader.forget()
    assert rev_parse(reader, git_path=["HEAD"]) == [head]

    assert [event.name for event in recorder.events if event.kind == "read"] == ["rev_parse"] * 3
    assert sum(event.kind == "process" for event in recorder.events) == 3


def test_detailed_plan_timing_distinguishes_callbacks_expansion_and_reads(repo: Git) -> None:
    recorder = PerformanceRecorder(detailed=True)
    git = Git(repo.directory, performance=recorder, config={"example.value": "expected"})
    plan = Plan(git)
    derived = plan.add(Map(ConfigValue, Value("example.value")))
    str(plan)  # predicts without executing the callback or Git reads
    assert {event.kind for event in recorder.events} == {"plan"}

    plan.execute()

    assert derived.get() == "expected"
    names = {(event.kind, event.name) for event in recorder.events}
    assert {
        ("plan", "Plan.order"),
        ("plan", "Plan.round"),
        ("plan", "Plan.schedule"),
        ("plan", "Plan.predict"),
        ("plan", "Plan.expand"),
        ("plan", "Plan.grow"),
        ("callback", "Map.callback"),
        ("native", "libgit2"),
    } <= names
    (callback,) = [event for event in recorder.events if event.kind == "callback"]
    (expansion,) = [event for event in recorder.events if event.name == "Plan.expand"]
    (body,) = [event for event in recorder.events if event.name == "config_list"]
    (native,) = [event for event in recorder.events if event.kind == "native"]
    assert callback.end is not None and callback.end <= expansion.start
    assert native.end is not None and body.end is not None
    assert body.start <= native.start <= native.end <= body.end
    assert callback.thread_id == expansion.thread_id == native.thread_id


def test_plan_details_are_opt_in(repo: Git) -> None:
    recorder = PerformanceRecorder()
    plan = Plan(Git(repo.directory, performance=recorder))
    plan.add(Map(ConfigValue, Value("example.value")))
    plan.execute()
    assert {event.kind for event in recorder.events} == {"read"}


def test_detailed_native_fallback_is_separate_from_git_process(
    repo: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*_args: object) -> None:
        raise Unanswerable("probe must fall back")

    monkeypatch.setattr("git_client.batch._libgit2_config", unavailable)
    recorder = PerformanceRecorder(detailed=True)
    git = Git(repo.directory, performance=recorder)

    config_list(git)

    read, native, process = recorder.events
    assert [event.kind for event in (read, native, process)] == ["read", "native", "process"]
    assert native.end is not None and native.end <= process.start
    assert process.end is not None and read.end is not None and process.end <= read.end
    assert read.thread_id == process.thread_id == native.thread_id
