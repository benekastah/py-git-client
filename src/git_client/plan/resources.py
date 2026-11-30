"""What a plan's nodes declare they read and write, so the plan knows which it may run
earlier (see Plan): typed, so that two names for one thing can't miss each other."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

if TYPE_CHECKING:
    from git_client.plan.nodes import Node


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
class BranchConfig(Resource):
    """One branch's section of git's config: its keys `branch.<branch>.*` (the subsection as
    written), wherever git reads them from; part of CONFIG. What a write of a branch's own
    config (`git branch` creating, renaming or deleting it, or setting its upstream)
    declares, so that writes of two branches' don't conflict. Every key belongs to one
    branch's section or to CONFIG_BESIDES_BRANCHES, by its name alone: a bound for the plan's
    ordering, not git's config syntax."""

    branch: str

    @override
    def overlaps(self, other: Resource) -> bool:
        return other == self or isinstance(other, Config)


@dataclass(frozen=True)
class ConfigBesidesBranches(Resource):
    """Every key of git's config but the branches' sections (BranchConfig's), e.g. core.*,
    remote.*, `branch.autoSetupMerge`: CONFIG_BESIDES_BRANCHES, part of CONFIG. What a command
    that reads config but none of a branch's own declares (e.g. a ref write, for
    core.hooksPath and core.logAllRefUpdates), so that it doesn't conflict with a write of a
    branch's section."""

    @override
    def overlaps(self, other: Resource) -> bool:
        return isinstance(other, (Config, ConfigBesidesBranches))


CONFIG_BESIDES_BRANCHES = ConfigBesidesBranches()
"""What a node that reads config, but no branch's own section, declares."""


@dataclass(frozen=True)
class LocalRef(Resource):
    """A ref of the repository, by its full name (e.g. "refs/heads/main", or "HEAD"). It
    overlaps the same ref, and the refs its name is a directory of or under
    ("refs/heads/a" and "refs/heads/a/b"): git can't make one while the other exists, so
    writes of both conflict, and neither runs first, nor in one transaction with the other.
    Refs of no such relation ("refs/heads/a" and "refs/heads/ab") don't."""

    ref: str

    @override
    def overlaps(self, other: Resource) -> bool:
        """Whether `other` is this ref, or one its name is a directory of or under. Only among
        refs: a ref named as a RefPattern's or TrackingRef's prefix without its slash
        ("refs/remotes/origin", for "refs/remotes/origin/") isn't taken to overlap it, as git
        couldn't have both; a far-fetched ref, which no plan makes."""
        if not isinstance(other, LocalRef):
            return False
        mine, theirs = self.ref, other.ref
        return mine == theirs or mine.startswith(f"{theirs}/") or theirs.startswith(f"{mine}/")


@dataclass(frozen=True)
class RefPattern(Resource):
    """Every ref of the repository whose full name starts with `prefix`: "refs/heads/" the
    branches, "refs/" every ref (HEAD's target too), "" HEAD and pseudo-refs besides. What a
    read of many refs (`for-each-ref`'s patterns), or of a ref it can't name before it runs
    (a symbolic ref's target, an upstream), declares."""

    prefix: str

    @override
    def overlaps(self, other: Resource) -> bool:
        if isinstance(other, LocalRef):
            return other.ref.startswith(self.prefix)
        if isinstance(other, RefPattern):
            return other.prefix.startswith(self.prefix) or self.prefix.startswith(other.prefix)
        if isinstance(other, TrackingRef):
            if (prefixes := other.prefixes) is not None:
                return any(p.startswith(self.prefix) or self.prefix.startswith(p) for p in prefixes)
            # Unknown, it may be any ref under refs/ but a branch or tag (see TrackingRef).
            if self.prefix.startswith(("refs/heads/", "refs/tags/")):
                return False
            return self.prefix.startswith("refs/") or "refs/".startswith(self.prefix)
        return False


@dataclass(frozen=True)
class Objects(Resource):
    """Which objects the repository has: OBJECTS. A read of a name that may be an object's id,
    full or abbreviated, depends on it (an id of no object names nothing; an abbreviation may
    become ambiguous); what adds objects writes it, or ADDED_OBJECTS where its additions
    commute with another's (a fetch's). Objects never change, so a read of one by what names
    it reads nothing else of them."""


OBJECTS = Objects()
"""What a node that reads or adds to the repository's objects declares."""

REPLACE_REFS = RefPattern("refs/replace/")
"""The replace refs (`git replace`), which change the objects and history git reads past a
name (a parent, a peel, a path in a tree, a walk, a diff): what such a read declares."""


@dataclass(frozen=True)
class WorkingTree(Resource):
    """The plan's client's worktree: its files (its `.gitattributes` too, which diffs, patch
    ids and merges read), its index, and the state of an operation stopped in it (a rebase's,
    a merge's, ...): WORKTREE. Not another worktree's: a node run there declares nothing (see
    plan.porcelain)."""


WORKTREE = WorkingTree()
"""What a node that reads or changes the plan's client's worktree declares."""


@dataclass(frozen=True)
class Worktrees(Resource):
    """The repository's record of its other worktrees: where each is, whether it's locked, and
    its HEAD (which branch it has checked out, which git refuses to check out in another):
    WORKTREES. The plan's own worktree's HEAD is LocalRef("HEAD")."""


WORKTREES = Worktrees()
"""What a node that reads or changes the repository's worktrees declares."""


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


type Refspecs = Mapping[str, frozenset[str]] | None
"""Where a push to each configured remote, by its name, updates remote-tracking refs: the
literal starts of its fetch refspecs' destinations (see pushing.tracking_prefixes); None
where they weren't read."""


@dataclass(frozen=True)
class TrackingRef(Resource):
    """The remote-tracking ref git updates as it pushes `ref` to `remote`, which the remote's
    fetch refspecs say: somewhere under `prefixes`, the literal starts of their destinations
    (`refs/remotes/origin/` for `+refs/heads/*:refs/remotes/origin/*`).

    They're known once `source`, the push's probe of every remote's refspecs, has read them
    in this run (a push asks it lazily, as the probe runs after the push is asked: see
    Node.probes); until then, or if it didn't read them, or `remote` isn't a configured
    remote's name (a URL: git updates the tracking refs of the remotes whose URL matches it
    after rewriting, which the plan doesn't reimplement), they're unknown (None).

    Pushes to one remote don't conflict through it (git refuses to fetch two refs into one
    remote-tracking ref). Those to two remotes do while either's prefixes aren't known, or if
    they're prefix-related: a conservative bound, not git's refspec matching, whose false
    positives cost only reordering. Until its prefixes are known, it may be any local ref
    under refs/ but a branch or tag: a plan assumes no fetch refspec maps a ref onto a
    branch or tag but one of the same name (a mirror's maps each onto itself), which a push
    leaves where it was."""

    remote: str
    ref: str
    source: Node[Refspecs] | None = None

    @property
    def prefixes(self) -> frozenset[str] | None:
        """The starts of the refs it may be, if known (see the class)."""
        if self.source is None or not self.source.done:
            return None
        known = self.source.get()
        return None if known is None else known.get(self.remote)

    @property
    def unknown(self) -> bool:
        """Whether its prefixes aren't known (yet)."""
        return self.prefixes is None

    @override
    def overlaps(self, other: Resource) -> bool:
        prefixes = self.prefixes
        if isinstance(other, TrackingRef):
            if other.remote == self.remote:
                return False
            theirs = other.prefixes
            if prefixes is None or theirs is None:
                return True
            return any(a.startswith(b) or b.startswith(a) for a in prefixes for b in theirs)
        if not isinstance(other, LocalRef):
            return False
        if prefixes is not None:
            return other.ref.startswith(tuple(prefixes))
        return (
            other.ref.startswith("refs/")  # not HEAD, which a fetch refspec can't name
            and not other.ref.startswith(("refs/heads/", "refs/tags/"))
        )


@dataclass(frozen=True)
class Added(Resource):
    """What a node that only adds to `to` writes, where two such additions leave the same in
    either order: it overlaps what `to` overlaps (a read of it waits, as does any other write
    of it), but not another Added, so two of them commute. A read declares `to`, never an
    Added. ADDED_OBJECTS: the objects a fetch brings; a fetch's tags too, as far as the plan
    assumes (see plan.remotes.Fetch)."""

    to: Resource

    @override
    def overlaps(self, other: Resource) -> bool:
        if isinstance(other, Added):
            return False
        return self.to.overlaps(other) or other.overlaps(self.to)


ADDED_OBJECTS = Added(OBJECTS)
"""What a node declares that adds objects in a way that commutes with another's (a fetch)."""


@dataclass(frozen=True)
class RemoteRepository(Resource):
    """Every ref at `remote` (a name, a URL or a path): what a read of what a remote has
    declares (`ls-remote`, a fetch). It overlaps every RemoteRef and RemoteRepository, at any
    remote: a name and a URL, or two names, may be one repository, which only git (or the
    server) could say. Only pushes write a remote, as RemoteRefs. A remote that is this
    repository (`.`) has its refs: a node that reads it declares them too."""

    remote: str

    @override
    def overlaps(self, other: Resource) -> bool:
        return isinstance(other, RemoteRef | RemoteRepository)


@dataclass(frozen=True)
class FetchedRefs(Resource):
    """The local refs a fetch from `remote` may update (or prune) through its configured
    fetch refspecs: those under `prefixes`, the literal starts of their destinations, known
    once `source`, the fetch's probe of every remote's refspecs, has read them in this run (as
    TrackingRef's). Unknown (None) until then, if the probe didn't read them, or for a
    `remote` that isn't a configured remote's name (a URL, a path or a group): then it may be
    any ref under refs/. Known, they're those and `refs/remotes/<remote>/HEAD`, which git may
    point at the remote's HEAD's (`remote.<name>.followRemoteHEAD`, git 2.48). A bound for the
    plan's ordering, not git's refspec matching: it overlaps what a RefPattern of each prefix
    overlaps (another FetchedRefs too, of the same remote as well). A plan assumes each
    configured refspec's destination is a full ref name (`refs/...`), as git's own are."""

    remote: str
    source: Node[Refspecs] | None = None

    @property
    def prefixes(self) -> frozenset[str] | None:
        """The starts of the refs it may be, if known (see the class)."""
        if self.source is None or not self.source.done:
            return None
        known = self.source.get()
        return None if known is None else known.get(self.remote)

    @override
    def overlaps(self, other: Resource) -> bool:
        prefixes = self.prefixes
        patterns: list[Resource] = [RefPattern("refs/")]
        if prefixes is not None:
            patterns = [*map(RefPattern, prefixes), LocalRef(f"refs/remotes/{self.remote}/HEAD")]
        return any(p.overlaps(other) or other.overlaps(p) for p in patterns)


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
