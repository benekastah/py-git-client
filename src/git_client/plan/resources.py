"""What a plan's nodes declare they read and write, so the plan knows which it may run
earlier (see Plan): typed, so that two names for one thing can't miss each other."""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Resource:
    """Something a node reads or writes. Two resources are the same if either `overlaps`
    the other: by default, if they're equal."""

    def overlaps(self, other: Resource) -> bool:
        """Whether `other` may be this resource, or share some of it."""
        return self == other


@dataclass(frozen=True)
class Config(Resource):
    """Git's config, all of it, every file git reads (included ones too): CONFIG. Whole,
    as which file a key is read from is git's to say (includes, includeIf)."""


CONFIG = Config()
"""What a node that reads or writes git's config declares."""


@dataclass(frozen=True)
class LocalRef(Resource):
    """A ref of the repository, by its full name (e.g. "refs/heads/main", or "HEAD")."""

    ref: str


def overlap(these: Iterable[Resource], those: Iterable[Resource]) -> bool:
    """Whether any of these resources may be one of those."""
    those = list(those)
    return any(this.overlaps(that) or that.overlaps(this) for this in these for that in those)


@dataclass(frozen=True)
class Access:
    """What a node reads and writes."""

    reads: frozenset[Resource]
    writes: frozenset[Resource]

    def conflicts(self, other: Access) -> bool:
        """Whether one writes what the other reads or writes: their order matters."""
        return overlap(self.writes, other.reads | other.writes) or overlap(other.writes, self.reads)
