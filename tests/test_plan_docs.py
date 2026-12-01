"""The README's table of what each plan node costs, kept true: every node class in it once,
the same in docs/plan.md, and in-process where its class starts no process."""

import re
from pathlib import Path

import pytest

import git_client.plan
from git_client import Backend, Git
from git_client.plan import Node, Plan

ROOT = Path(__file__).parent.parent
HEADER = "| Node | `Backend.SMART` (the default) | `Backend.GIT` |"


def table(path: Path) -> list[str]:
    """The table's rows, after its header and separator, in `path`."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = lines.index(HEADER) + 2
    end = next(i for i in range(start, len(lines)) if not lines[i].startswith("|"))
    return lines[start:end]


def rows() -> dict[str, tuple[str, str]]:
    """Each node class the README's table names, and what it says under each backend (the
    same as Backend.SMART where it says "the same")."""
    found: dict[str, tuple[str, str]] = {}
    for row in table(ROOT / "README.md"):
        nodes, smart, by_git = (cell.strip() for cell in row.strip("|").split("|"))
        by_git = smart.removeprefix("git: ") if by_git.startswith("the same") else by_git
        for name in re.findall(r"`([A-Z]\w*)`", nodes):
            assert name not in found, f"{name} is in the table twice"
            found[name] = (smart, by_git)
    return found


def node_classes() -> set[str]:
    """The node classes git_client.plan exports, but Node itself."""
    return {
        name
        for name in git_client.plan.__all__
        if isinstance(found := getattr(git_client.plan, name), type)
        and issubclass(found, Node)
        and found is not Node
    }


def test_the_table_names_every_node_class_once() -> None:
    assert set(rows()) == node_classes()


def test_docs_plan_has_the_readmes_table() -> None:
    assert table(ROOT / "docs" / "plan.md") == table(ROOT / "README.md")


@pytest.mark.parametrize("backend", [Backend.SMART, Backend.GIT])
def test_the_table_says_in_process_where_a_node_starts_no_process(
    backend: Backend, tmp_path: Path
) -> None:
    plan = Plan(Git(tmp_path, backend=backend))
    column = 0 if backend is Backend.SMART else 1

    said = {name: cells[column].startswith("in-process") for name, cells in rows().items()}

    node = {name: getattr(git_client.plan, name) for name in said}
    assert said == {name: not node[name].starts_process(plan) for name in said}
