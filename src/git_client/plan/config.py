"""Nodes that read and write git's config: the reads of a round in one read of it."""

from collections.abc import Hashable, Iterable, Sequence
from typing import TYPE_CHECKING, Literal, Self, override

from git_client.batch import (
    ConfigType,
    config_get,
    config_get_colorbool,
    config_key,
    config_list,
)
from git_client.batch import ConfigValue as TypedValue
from git_client.client import Backend, write_config_changes
from git_client.config_file import (
    ConfigAdd,
    ConfigChange,
    ConfigRenameSection,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
)
from git_client.plan import cost as plan_cost
from git_client.plan.nodes import Effect, Map, Node, lift
from git_client.plan.resources import CONFIG, LocalRef, Resource

if TYPE_CHECKING:
    from git_client.plan.running import Plan

# The config files an in-process read of the config reads (the system's, the user's, the
# repository's), for the plan's costs: unmeasured.
CONFIG_FILES = 3

type Scope = Literal["local", "global", "system", "worktree"]


class ConfigRead[T](Node[T]):
    """A read of one config key (`key`, in any case where git takes any: section and name,
    not the subsection, which git matches as written; see `config_key`; ConfigColorbool's in
    lower case only, as git matches it): ConfigValue's, TypedConfig's or ConfigColorbool's.

    `pure` (the default) says the read is wanted only for its result. With `pure=False`, the
    read must be made whether or not anything reads its result, and the plan never drops it,
    nor its group, which reads every key at once either way: a group of config reads runs if
    any member is `pure=False` or wanted (see docs/plan.md, ConfigRead(pure=False)). It
    changes nothing else: the read still runs as early as it may, and in a group with the
    others, and is never named in the debug log of reads nothing used (logged_if_unused).
    The plan drops no read, but a dry run (Plan.execute) doesn't make a `pure=False` one, as
    it's wanted for more than its result. It doesn't order the read after a hook's change of
    config: that's `Plan(safe_hooks=False)`'s."""

    def __init__(self, key: str | Node[str], *, pure: bool = True) -> None:
        self.key = lift(key)
        self.pure = pure

    @property
    @override
    def logged_if_unused(self) -> bool:
        """A `pure=False` read is kept whether or not anything uses it: never logged."""
        return self.pure and super().logged_if_unused

    @override
    def inputs(self) -> Iterable[Node[object]]:
        return (self.key,)

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        # Config depends on HEAD's branch, through includeIf "onbranch:".
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()


class ConfigList(Node[dict[str, list[str | None]]]):
    """Read git's effective config, preserving all values for each key."""

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return CONFIG, LocalRef("HEAD")

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) else CONFIG_FILES

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        # One read for the group, as ConfigValue does. Every member asks the same thing (the
        # node takes no argument, so Node.batch_key keys them all alike), and reading per
        # member ran `git config --list` once for each answer that was already in hand.
        entries = config_list(plan.git)
        for node in nodes:
            plan.set_result(node, entries)

    git_command = "config --list"


class ConfigValue(ConfigRead[str | None]):
    """A config key's value as git reads it (the last one, for a key with several), or None
    if it's not set; a key with no value (`[core]` then `bare`) gives "", as `config_get`
    does. A key that isn't one (e.g. "nodot", "a.", "a b.c"), which `git config --get`
    refuses, finds nothing (None), with no error. The ConfigValues that run at once are read
    by one `config_list`, however many keys: in-process under the client's Backend.SMART (or
    one git process where libgit2 would read the config unlike git, e.g. one with includes),
    one `git config --list -z` under Backend.GIT."""

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return None

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        # The estimate takes libgit2 to answer where it may: a fallback isn't foreseen.
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def disk_reads(cls, nodes: Sequence[Node[object]], plan: Plan) -> int:
        return 0 if cls.starts_process(plan) else CONFIG_FILES

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        entries = config_list(plan.git)
        for node in nodes:
            values = entries.get(config_key(node.key.get()))
            plan.set_result(node, (values[-1] or "") if values else None)

    def as_bool(self, default: bool = False) -> TypedConfig[bool]:
        """A node of the value as git reads a bool (`--type=bool`: "yes", "on", "1", no
        value...), or `default` if it's not set, as pure as this one. It reads nothing until
        a plan runs it."""
        return TypedConfig(self.key, "bool", default, pure=self.pure)

    def as_int(self, default: int = 0) -> TypedConfig[int]:
        """A node of the value as git reads an int (`--type=int`: "1k" is 1024), or
        `default`, as `as_bool`."""
        return TypedConfig(self.key, "int", default, pure=self.pure)

    def as_type(self, type: ConfigType) -> TypedConfig[TypedValue | None]:
        """A node of the value as git reads `type` (any of `config_get`'s), or None if it's
        not set, as `as_bool`."""
        return TypedConfig[TypedValue | None](self.key, type, None, pure=self.pure)

    def or_default(self, default: str) -> Node[str]:
        """A node of the value, or `default` if it's not set."""

        def value_or_default(value: str | None) -> str:
            return default if value is None else value

        return Map(value_or_default, self)

    git_command = "config --list"

    @override
    def __repr__(self) -> str:
        return f"ConfigValue({self.key!r})"


class TypedConfig[T](ConfigRead[T]):
    """A config key's value as git reads a `git_type` (`config_get(type=...)`), or `default`
    if it's not set: made by ConfigValue's `as_bool`, `as_int` and `as_type`. The
    TypedConfigs of one type that run at once are read by one `config_get`, a git process
    whatever the client's backend: git, not Python or libgit2, reads values as a type. A
    value git can't read as the type fails that process, and so every read of the group (see
    Plan)."""

    def __init__(
        self, key: str | Node[str], git_type: ConfigType, default: T, *, pure: bool = True
    ) -> None:
        super().__init__(key, pure=pure)
        self.git_type: ConfigType = git_type
        self.default: T = default

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.git_type

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        keys = list(dict.fromkeys(node.key.get() for node in nodes))
        values = config_get(plan.git, *keys, type=nodes[0].git_type)
        for node in nodes:
            value = values[node.key.get()]
            plan.set_result(node, node.default if value is None else value)

    git_command = "config --get"

    @override
    def describe(self) -> str:
        return f"{super().describe()} --type={self.git_type}"

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        return f"{super().describe_group(nodes, plan)} --type={nodes[0].git_type}"

    @override
    def __repr__(self) -> str:
        return f"TypedConfig({self.key!r}, {self.git_type!r})"


class ConfigColorbool(ConfigRead[bool]):
    """Whether to color output as git decides for the color setting `key` (e.g.
    "color.stack"), as `config_get_colorbool` says (`git config --get-colorbool`): by its
    value, or color.ui's where it isn't set, and for "auto" (the default) by `stdout_is_tty`
    and the environment's TERM (and GIT_PAGER_IN_USE), which the plan doesn't change. git
    matches the key in lower case only ("color.myStack" finds nothing, so the default), unlike
    ConfigValue's. git takes one key a process (no batch form), so each pair of `key` and
    `stdout_is_tty` is a git of its own, whatever the client's backend (libgit2 doesn't decide
    color as git does); the ConfigColorbools of a round with the same pair share it, as they
    ask git the same question, a read with no side effect: each gets what it would alone,
    failure too. A value git can't read fails its group alone (a read; see Plan)."""

    def __init__(self, key: str | Node[str], *, stdout_is_tty: bool, pure: bool = True) -> None:
        super().__init__(key, pure=pure)
        self.stdout_is_tty = stdout_is_tty

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.key.get(), self.stdout_is_tty

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        first = nodes[0]
        colored = config_get_colorbool(plan.git, first.key.get(), stdout_is_tty=first.stdout_is_tty)
        for node in nodes:
            plan.set_result(node, colored)

    git_command = "config --get-colorbool"

    @override
    def describe(self) -> str:
        return f"{super().describe()}{' --stdout-is-tty' if self.stdout_is_tty else ''}"

    @override
    def __repr__(self) -> str:
        return f"ConfigColorbool({self.key!r}, stdout_is_tty={self.stdout_is_tty!r})"


class WriteConfig(Effect[ConfigResult]):
    """Make `change` (a ConfigSet, ConfigUnset, ConfigAdd or ConfigRenameSection) to the
    repository's config, or `scope`'s, with `Git.write_configs`, giving what it did (a
    ConfigResult: an unset that removes nothing isn't a failure). Anything else git refuses
    fails it. The WriteConfigs of a scope that run at once are one `write_configs`, in program
    order (`batches_in_order`): under the client's Backend.SMART, a set or unset of the
    repository's own config is libgit2's, in-process (or one `git config` where libgit2
    would write it unlike git: see `write_configs`); any other change is one `git config`
    each, tried again while the file is locked. The first that fails leaves the ones after
    it in the group unmade (`Plan.leave`), as a halt would."""

    batches_in_order = True

    def __init__(
        self,
        change: ConfigChange,
        *,
        scope: Scope | None = None,
        after: Iterable[Node[object]] = (),
    ) -> None:
        super().__init__(after)
        self.change = change
        self.scope: Scope | None = scope

    @override
    def batch_key(self, plan: Plan) -> Hashable:
        return self.scope

    @override
    def reads(self, plan: Plan) -> Iterable[Resource]:
        return ()

    @override
    def writes(self, plan: Plan) -> Iterable[Resource]:
        # Any scope's file may be read with the repository's (git reads them all).
        return (CONFIG,)

    def _in_process(self, plan: Plan) -> bool:
        """Whether libgit2 makes the change, as the plan's costs estimate it: a fallback to
        git isn't foreseen."""
        return (
            plan.git.backend is not Backend.GIT
            and self.scope in (None, "local")
            and isinstance(self.change, (ConfigSet, ConfigUnset))
        )

    @override
    @classmethod
    def starts_process(cls, plan: Plan) -> bool:
        # The estimate takes libgit2 to write where it may: a group of another scope, or of
        # adds or renames, starts gits all the same (see group_cost).
        return plan.git.backend is Backend.GIT

    @override
    @classmethod
    def group_cost(cls, nodes: Sequence[Node[object]], plan: Plan) -> float:
        writes = [node for node in nodes if isinstance(node, WriteConfig)]
        in_process = sum(node._in_process(plan) for node in writes)
        # In-process, each change reads the config files and the file it writes, and writes
        # that; a git each, otherwise.
        return (
            plan_cost.process_start() * (len(writes) - in_process)
            + plan_cost.disk_io() * (CONFIG_FILES + 2) * in_process
            + plan_cost.node_base_cost * len(nodes)
        )

    git_command = "config"

    @override
    @classmethod
    def describe_group(cls, nodes: Sequence[Self], plan: Plan) -> str:
        if all(node._in_process(plan) for node in nodes):
            return "in-process"
        return f"git {cls.git_command}"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        changes = [node.change for node in nodes]
        results = write_config_changes(plan.git, changes, scope=nodes[0].scope)
        for position, node in enumerate(nodes):
            if position and plan.aborting:
                return  # give up once the plan says so, as before each git
            try:
                result = next(results)
            except Exception as error:  # noqa: BLE001  # the node's failure
                plan.fail(node, error)
                for later in nodes[position + 1 :]:
                    plan.leave(later)
                return
            plan.set_result(node, result)

    @override
    def describe(self) -> str:
        match self.change:
            case ConfigSet(key, value):
                change = f"{key}={value}"
            case ConfigAdd(key, value):
                change = f"--add {key}={value}"
            case ConfigUnset(key, value):
                change = f"--unset {key}" + ("" if value is None else f" {value}")
            case ConfigRenameSection(old, new):
                change = f"--rename-section {old} {new}"
        scope = "" if self.scope is None else f" --{self.scope}"
        return f"WriteConfig {change}{scope}"

    @override
    def __repr__(self) -> str:
        return f"WriteConfig({self.change!r})"
