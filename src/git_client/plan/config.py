"""Nodes that read git's config, many in one process."""

from collections.abc import Generator, Hashable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, override

from git_client.batch import (
    CONFIG_LIST,
    ConfigType,
    config_entries,
    config_values_arguments,
    config_values_from,
)
from git_client.batch import ConfigValue as TypedValue
from git_client.client import stdout_of
from git_client.config_file import ConfigChange, ConfigResult
from git_client.plan.nodes import Effect, Map, Node, lift
from git_client.plan.resources import CONFIG, LocalRef, Resource

if TYPE_CHECKING:
    from git_client.plan.running import Plan


@dataclass(frozen=True, eq=False, init=False)
class ConfigValue(Node[str | None]):
    """A config key's value as git reads it (the last one, for a key with several), or None
    if it's not set. `key` is in the form git prints (`config()`'s): section and name in
    lower case. A key with no value (`[core] bare`) gives "". The ConfigValues that run at
    once are read by one `git config --list -z`, however many keys."""

    key: Node[str]

    def __init__(self, key: str | Node[str]) -> None:
        object.__setattr__(self, "key", lift(key))

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.key,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # Config depends on HEAD's branch, through includeIf "onbranch:".
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> Generator[None]:
        with plan.start(*CONFIG_LIST) as started:
            yield
            entries = config_entries(stdout_of(CONFIG_LIST, started.result()))
        plan.learn_config(entries)  # what else the plan wants to know from config (tracking refs)
        for node in nodes:
            values = entries.get(node.key.get())
            plan.set_result(node, (values[-1] or "") if values else None)

    def as_bool(self, default: bool = False) -> TypedConfig[bool]:
        """A node of the value as git reads a bool (`--type=bool`: "yes", "on", "1", no
        value...), or `default` if it's not set. It reads nothing until the plan runs."""
        return TypedConfig(self.key, "bool", default)

    def as_int(self, default: int = 0) -> TypedConfig[int]:
        """A node of the value as git reads an int (`--type=int`: "1k" is 1024), or
        `default`. It reads nothing until the plan runs."""
        return TypedConfig(self.key, "int", default)

    def as_type(self, type: ConfigType) -> TypedConfig[TypedValue | None]:
        """A node of the value as git reads `type` (any of `config_values`'s), or None if
        it's not set. It reads nothing until the plan runs."""
        return TypedConfig[TypedValue | None](self.key, type, None)

    def or_default(self, default: str) -> Node[str]:
        """A node of the value, or `default` if it's not set."""

        def value_or_default(value: str | None) -> str:
            return default if value is None else value

        return Map(value_or_default, self)


@dataclass(frozen=True, eq=False)
class TypedConfig[T](Node[T]):
    """A config key's value as git reads a `git_type` (`git config --type`, as
    `config_values` reads it), or `default` if it's not set: made by `ConfigValue.as_bool`,
    `as_int` and `as_type`. The TypedConfigs of one type that run at once are read by one
    `config_values` process: git, not Python, reads the config syntax. A value git can't
    read as the type fails that process, and so every read of the group (see Plan)."""

    key: Node[str]
    git_type: ConfigType
    default: T

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.key,)

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.git_type

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # Config depends on HEAD's branch, through includeIf "onbranch:".
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> Generator[None]:
        keys = list(dict.fromkeys(node.key.get() for node in nodes))
        args = config_values_arguments(keys, nodes[0].git_type)
        with plan.start(*args) as started:
            yield
            result = started.result()
        values = config_values_from(args, result, keys, nodes[0].git_type)
        for node in nodes:
            node.give(plan, values[node.key.get()])

    def give(self, plan: Plan, value: TypedValue | None) -> None:
        """Take `value`, as read, for the node's result (its default if not set)."""
        plan.set_result(self, self.default if value is None else value)


class WriteConfig(Effect[ConfigResult]):
    """Make `change` (a ConfigSet or ConfigUnset) to the repository's config, as
    `Git.write_configs` does (one `git config`), giving what it did."""

    def __init__(self, change: ConfigChange, *, after: Iterable[Node[object]] = ()) -> None:
        self.change = change
        super().__init__(after)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return (CONFIG,)

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        for node, result in zip(
            nodes, plan.git.write_configs(*(node.change for node in nodes)), strict=True
        ):
            plan.set_result(node, result)

    @override
    def __repr__(self) -> str:
        return f"WriteConfig({self.change!r})"


class TrackingRefs(Node[None]):
    """The plan's own read of the remotes' fetch refspecs (see TrackingRef), when whether
    two remotes share remote-tracking refs decides if their pushes may run together, and no
    ConfigValue's read this round tells it."""

    reported = False

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return (CONFIG,)

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> Generator[None]:
        with plan.start(*CONFIG_LIST) as started:
            yield
            plan.learn_config(config_entries(stdout_of(CONFIG_LIST, started.result())))
        for node in nodes:
            plan.set_result(node, None)
