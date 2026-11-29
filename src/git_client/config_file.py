"""The changes `Git.write_configs` makes to a repository's config, and what each did."""

import enum
from dataclasses import dataclass


@dataclass(frozen=True)
class ConfigSet:
    """For `Git.write_configs`: set `key` to `value`, as `git config <key> <value>`."""

    key: str
    value: str


@dataclass(frozen=True)
class ConfigUnset:
    """For `Git.write_configs`: remove `key`, as `git config --unset <key>`; with a
    `value`, only that value of it, as `git config --unset --fixed-value <key> <value>` (for
    a key with several values). A key with no value (a line holding only its name) is
    removed whatever `value` says, as git does from 2.46.1 (older git crashes on it)."""

    key: str
    value: str | None = None


@dataclass(frozen=True)
class ConfigAdd:
    """For `Git.write_configs`: add `value` to `key`'s, whatever it has, as `git config --add
    <key> <value>` (for a key that takes several, e.g. remote.<name>.fetch)."""

    key: str
    value: str


@dataclass(frozen=True)
class ConfigRenameSection:
    """For `Git.write_configs`: rename the section `old` (e.g. "branch.topic") to `new`, its
    keys with it, as `git config --rename-section <old> <new>`. A section that isn't there
    raises GitError."""

    old: str
    new: str


type ConfigChange = ConfigSet | ConfigUnset | ConfigAdd | ConfigRenameSection


class ConfigResult(enum.Enum):
    """What one change of `Git.write_configs` did."""

    CHANGED = "changed"
    """It was made. A set always is, even to the value the key had, which git writes again."""
    NOT_FOUND = "not found"
    """An unset of a key, or of a value, that isn't set: nothing to remove."""
    SEVERAL_VALUES = "several values"
    """An unset of a key with several values (or of a value it has more than once), which git
    refuses, leaving them all: give the value to remove."""
