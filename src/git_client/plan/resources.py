"""What a plan's nodes declare they read and write, so the plan knows which it may run
earlier (see Plan): typed, so that two names for one thing can't miss each other."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import override


@dataclass(frozen=True)
class Resource:
    """Something a node reads or writes. Two resources are the same if either `overlaps`
    the other: by default, if they're equal."""

    def overlaps(self, other: Resource) -> bool:
        """Whether `other` may be this resource, or share some of it."""
        return self == other


@dataclass(frozen=True)
class Config(Resource):
    """Git's config, all of it: CONFIG."""


CONFIG = Config()
"""What a node that reads or writes git's config declares."""


@dataclass(frozen=True)
class LocalRef(Resource):
    """A ref of the repository, by its full name (e.g. "refs/heads/main")."""

    ref: str


@dataclass(frozen=True)
class RemoteRef(Resource):
    """A ref at a remote (as a push names it: a name or a URL), by its full name there. It
    overlaps the same ref at any remote: a remote's name and its URL, or two URLs, may be
    one repository, which only git (or the server) could say."""

    remote: str
    ref: str

    @override
    def overlaps(self, other: Resource) -> bool:
        return isinstance(other, RemoteRef) and other.ref == self.ref


@dataclass(frozen=True)
class TrackingRef(Resource):
    """The remote-tracking ref git updates as it pushes `ref` to `remote`, which the remote's
    fetch refspecs say: somewhere under `prefixes`, the literal starts of their
    destinations (`refs/remotes/origin/` for `+refs/heads/*:refs/remotes/origin/*`), once
    the plan has read them and while no node before the push that hasn't run may write
    config (Plan.tracking_prefixes), or None. A push by a URL keeps them unknown: git
    updates the tracking refs of the remotes whose URL matches it after rewriting.

    Pushes to one remote don't conflict through it (git refuses to fetch two refs into one
    remote-tracking ref). Those to two remotes do while their prefixes aren't known, or if
    they're prefix-related: a conservative bound, not git's refspec matching, whose false
    positives cost only reordering. Until its prefixes are known, it may be any local ref
    under refs/ but a branch or tag: a plan assumes no fetch refspec maps a ref onto a
    branch or tag but one of the same name (a mirror's maps each onto itself), which a push
    leaves where it was."""

    remote: str
    ref: str
    prefixes: frozenset[str] | None = None

    @override
    def overlaps(self, other: Resource) -> bool:
        if isinstance(other, TrackingRef):
            if other.remote == self.remote:
                return False
            if self.prefixes is None or other.prefixes is None:
                return True
            return any(
                a.startswith(b) or b.startswith(a) for a in self.prefixes for b in other.prefixes
            )
        if not isinstance(other, LocalRef):
            return False
        if self.prefixes is not None:
            return other.ref.startswith(tuple(self.prefixes))
        return (
            other.ref.startswith("refs/")  # not HEAD, which a fetch refspec can't name
            and not other.ref.startswith(("refs/heads/", "refs/tags/"))
        )

    @property
    def unknown(self) -> bool:
        """Whether its prefixes aren't known yet."""
        return self.prefixes is None


def tracking_prefixes(entries: Mapping[str, list[str | None]]) -> dict[str, frozenset[str]]:
    """Where a push to each configured remote, by its name, updates remote-tracking refs
    (TrackingRef's prefixes), from config()'s entries: the literal start (before any `*`)
    of each of its fetch refspecs' destinations (remote.<name>.fetch, all of them), but
    negative ones (`^`), which fetch nothing. A push by a URL isn't here: git updates the
    tracking refs of the remotes whose URL it matches after rewriting both (insteadOf), which
    the plan doesn't reimplement."""
    found: dict[str, set[str]] = {}
    for key, values in entries.items():
        section, _, rest = key.partition(".")
        name, _, variable = rest.rpartition(".")
        if section != "remote" or not name:
            continue
        prefixes = found.setdefault(name, set())
        if variable != "fetch":
            continue
        for value in values:
            source, colon, destination = (value or "").removeprefix("+").partition(":")
            if colon and destination and not source.startswith("^"):
                prefixes.add(destination.split("*", 1)[0])
    return {name: frozenset(prefixes) for name, prefixes in found.items()}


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
