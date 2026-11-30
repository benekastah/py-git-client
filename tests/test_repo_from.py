"""Tests of conftest's repo_from, the template builder most of these tests use."""

import os
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def test_two_modules_that_build_one_name_each_get_their_own_template(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each module's changes leave a file of its own, which the other's template lacks. In one
    # process, without xdist, the module that runs second sees the first's template if a
    # template is the name's alone.
    for module in ("one", "two"):
        pytester.makepyfile(
            **{
                f"test_{module}": f"""
                from pathlib import Path

                from conftest import repo_from

                from git_client import Git


                def make(git: Git) -> None:
                    (Path(git.directory) / "{module}").write_bytes(b"")


                def test_it(repo_from) -> None:
                    files = {{path.name for path in Path(repo_from("shared", make).directory).iterdir()}}
                    assert files == {{".git", "a", "{module}"}}
                """
            }
        )
    # conftest.py, imported from these tests' directory as a module of its own: the project's
    # conftest is pytester's, and has none.
    path = [str(Path(__file__).parent), *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, path)))

    result = pytester.runpytest_subprocess("-p", "git_client.testing", "-p", "no:xdist")

    result.assert_outcomes(passed=2)
