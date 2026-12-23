# py-git-client

Run git from Python with as few processes as possible. Starting a process costs well under a
millisecond on Linux, but several on macOS and tens on Windows, so a tool that runs git many
times a command is only as fast as the number of git processes it starts. py-git-client is
what git-stack, git-recommit and move-forward share for that:

- **One way to start git** (`Git`), the quickest each system allows: by its full path, with
  `-C` rather than a working directory. Text and paths go to git as git expects them.
  Every operation is a typed function: no caller passes git a command line.
- **One long-lived `git cat-file --batch-command`** (`CatFile`) for resolving names and
  reading objects, which keeps answering after git exits on a name (e.g. `@{u}` without an
  upstream).
- **Batched reads and writes**, each one process: every config entry (`config_list`), refs with
  their upstreams, symbolic refs, HEAD and typed tracking fields (`for_each_ref`), patch ids for many
  walks and diffs (`patch_id`, one `git patch-id` for all), where git keeps many files in the
  git directory, the git directory and the common one (`rev_parse`), objects
  (`hash_object`), and ref updates in one transaction (`update_ref`; `ref_transaction` to
  prepare them, then commit or abort).
- **Remotes**: a fetch, and what it did to each ref (`fetch`), the refs a remote has
  (`ls_remote`), and the URLs git fetches each from and pushes it to (`remote`).
- **Other writes and merges**, each one process: a three-way merge of contents
  (`merge_file`), and branches created, renamed, deleted (many in one process) and given
  upstreams (`branch`).
- **Merges of many pairs of commits in one process** (`merge_tree`, git 2.39's `git
  merge-tree --stdin`; on git 2.38, one each), each with a merge base of its own if given
  (git 2.40), as for a cherry-pick: each merge's tree and conflicted paths, or why git
  couldn't merge that pair.

It depends on `pygit2` (libgit2, installed as a wheel: no compiler needed), and needs Python
3.15 or newer and git 2.36 or newer (for `git cat-file --batch-command`; 2.38 for `merge_tree`).

## Installing

```sh
uv add git+https://github.com/benekastah/py-git-client
```

or `pip install git+https://github.com/benekastah/py-git-client`.

## Using it

```python
import os
import sys

from git_client import (
    CatFile,
    ConfigSet,
    ConfigUnset,
    Git,
    IsAncestor,
    ObjectType,
    RefUpdate,
    Upstream,
    config_get,
    config_get_colorbool,
    config_list,
    for_each_ref,
    hash_object,
    merge_base,
    merge_file,
    parse_revision,
    rebase,
    rev_parse,
    update_ref,
)

# The git on PATH (wrappers such as git-ai included), unless $MY_TOOL_GIT names another:
# a tool names its own variable so its users can choose, e.g. git itself, for speed. Only
# PATH's absolute directories count: an empty or relative entry (e.g. ".") is skipped, on
# purpose, so a git that a repository holds is never run from it.
# Raises FileNotFoundError if there's neither, and, on Windows, ValueError if the variable
# names a batch file (.bat, .cmd), which cmd.exe runs, reading &, | and % in arguments.
git = Git("path/to/repo", env_var="MY_TOOL_GIT", timeout=120)  # seconds; None (the default): none
# Settings for every command a client runs (see "A client's settings" below).
elsewhere = Git(
    "path/to/anywhere",
    git_dir="path/to/repo/.git",  # the repository, from outside it
    work_tree="path/to/repo",  # and its worktree's top
    config={"protocol.file.allow": "always"},  # as `git -c key=value`, for every command
    global_config=os.devnull,  # no global config: or a file of the tool's
    literal_history=True,  # no replace refs, grafts or shallow boundary
)

# Each git command is a function, named after it, taking typed options (no command line),
# returning what git said parsed, and raising GitError where git fails.
merge_base(git, is_ancestor=IsAncestor("a", "b"))  # True, or False: git's no (exit status 1)
# An object id for each revision, in order, or None for one that names nothing, from one git
# (one more after each name git exits on, e.g. a branch's @{upstream} when it has none).
head, upstream = rev_parse(git, "HEAD", Upstream("main"))
# What a user typed, in git's syntax, read into its object first (see "Revisions").
[typed] = rev_parse(git, parse_revision("HEAD~2"))
git.var("GIT_AUTHOR_IDENT")  # git's value, or None if no identity is set
git.prefix()  # "src/" in path/to/repo/src: from the top of the worktree; "" at the top;
git.cdup()  # "../" there: the way up to the top, as git prints it, asked with prefix()
# Each change as git config makes it (a set or unset of the repository's own config by
# libgit2, in-process: see "Backends"; else a git config each, tried again while locked);
# what each did: an unset that removes nothing is NOT_FOUND, or SEVERAL_VALUES (for a key
# with several values: give the one to remove), not an error. ConfigAdd(key, value) adds a
# value (--add), ConfigRenameSection(old, new) renames a section; file=path writes that file
# (--file), scope="global" that scope's.
# ConfigUnset(key, value) removes only that value, or a key with no value whatever value
# says (as git from 2.46.1; older git crashes on it). Keys and sections go after
# --end-of-options: one starting with "-" is a key git refuses (GitError), not an option.
git.write_configs(ConfigSet("branch.a.base", "main"), ConfigUnset("branch.a.old"))
# Its own timeout (rebasing the current branch onto main); past one,
rebase(git, "main", CurrentBranch(), inherit_output=True, timeout=None)
# git is stopped (see below) and GitTimeoutError raised; with inherit_output, git's input and
# output are the tool's, for the user; else its output is read, and its stdin is nothing

with CatFile(git) as cat_file:  # one process for every lookup in the block
    head = cat_file.resolve("HEAD")  # an object id, or None if it names nothing
    main = cat_file.info("main")  # its id, type, size and git's warnings (e.g. ambiguous), or None
    # An object id, or UnknownRevisionError: git's reason. Any revision (see "Revisions").
    upstream = cat_file.verify(Upstream("main"))
    readme = cat_file.resolve(TreePath("HEAD", "README.md"))
    if readme is not None:
        kind, content = cat_file.read(readme)
    wanted: ObjectType = "tree"  # or "blob", "commit", "tag"
    _, tree = cat_file.read(upstream, wanted)  # its tree; WrongTypeError if it has none

remotes = config_list(git)["remote.origin.url"]  # every value of each key
# Keys exactly as `git config --list -z` prints them: section and name in lower case, the
# subsection as written. config_list(git).get("init.defaultBranch") finds nothing, with no error.
# config_get (below) finds a key in any case git takes.
default_branch = config_list(git).get("init.defaultbranch")
push_remote = config_list(git).get("branch.Topic.pushremote")
# Values read by git as a type ("bool", "int", "bool-or-int", "bool-or-str", "path",
# "expiry-date", "color"; none: as written), the last of each key's, or None if it isn't set:
# {"commit.gpgSign": True, "merge.verifySignatures": None}. One git per call, so one per type.
# Each key found as `git config --get` finds it (section and name in any case, the subsection
# as written), keyed as given. GitError for a value git can't read as the type.
signing = config_get(git, "commit.gpgSign", "merge.verifySignatures", type="bool")
# Whether to color output, as git decides for a setting, color.ui, and "auto" on a terminal.
colored = config_get_colorbool(git, "color.stack", stdout_is_tty=sys.stdout.isatty())
for ref in for_each_ref(git, "refs/heads/").values():
    print(ref.name, ref.object, ref.upstream, ref.head)
# Typed attributes, each read only if asked (None otherwise), in the same one process: how
# each branch stands against its upstream and what it pushes to, as git says it (a Track:
# ahead, behind, or gone; None with none), the upstream's remote ("." for a local branch) and
# name there, git's push destination and its remote, the committer date, and commits ahead of
# and behind a base (git 2.41's %(ahead-behind:...); before, one more process per ref).
both = for_each_ref(git, "refs/heads/", track=True, push_track=True, remotes=True, dates=True)
counted = for_each_ref(git, "refs/heads/", ahead_behind="refs/heads/main")
print(both["refs/heads/main"].track, counted["refs/heads/a"].ahead_behind)  # Track(), (0, 0)
# For showing, each name and its upstream's ("" if none) as git shortens them: "main",
# "origin/main", or "heads/v1" where a tag is named v1 too.
shown = for_each_ref(git, "refs/heads/", short_names=True)["refs/heads/main"].short_name  # "main"
# for-each-ref's filters (contains, no_contains, merged, no_merged, points_at) and order:
# the branches main has, newest first, then by name; the first 10.
done = for_each_ref(git, "refs/heads/", merged="main", sort=["-committerdate", "refname"], count=10)
# Each filter takes one revision or several: git keeps a ref matching any of contains',
# merged's and points_at's, and only one matching none of no_contains' and no_merged's. An
# empty contains, merged or points_at would keep none, where git with no such option keeps
# every ref: it raises ValueError, as count=0 does. An empty no_contains or no_merged keeps
# them all, which is what excluding none means.
landed = for_each_ref(git, "refs/heads/", merged=["a", "b"])

# Give git full ref names: a short one is ambiguous when a tag has the same name.
old = for_each_ref(git, "refs/heads/old")["refs/heads/old"].object
update_ref(git, [RefUpdate("refs/heads/old", None, old=old)])  # all or none; only if unmoved

# Absolute Paths, where git itself looks: in a linked worktree, HEAD is its own and refs the
# main repository's; config such as core.hooksPath moves hooks.
head_file, hooks = rev_parse(git, git_path=["HEAD", "hooks"])
# What HEAD points at: "refs/heads/main", "HEAD" when detached, or None when git can't say (a
# branch with no commits yet). A ref's full name for any name that is one, None for others.
[head] = rev_parse(git, "HEAD", symbolic_full_name=True)
# The client's git directory (in a linked worktree, its own: its HEAD, index and rebase state),
# and the common one, with the refs, objects and config. Both can be cached (see "Caching").
# NotARepositoryError if there's no repository.
own, common = rev_parse(git, git_dir=True), rev_parse(git, git_common_dir=True)
# The worktree's top, as git names it (absolute, symlinks resolved); None in a bare repository
# or a git directory. A process of its own (cached).
top = rev_parse(git, show_toplevel=True)

# Blobs: as they are (no filters or line-ending conversion), written, with one process...
[raw] = hash_object(git, [b"one\r\n"], write=True)
# ...or as `git add` would store one at a path (its clean filter, `text`, core.autocrlf), and
# written only if asked.
cleaned = hash_object(git, [b"one\r\n"], path="notes.txt", write=True)[0]
# From a subdirectory, for a path as git reports it (from the top): paths_from_top=True.

# A three-way merge of contents, writing nothing to the repository: the result, with conflict
# markers, and how many conflicts it has (at most 127). GitError if git can't merge them.
# style: "merge", "diff3" or "zdiff3" (None: as merge.conflictStyle says); favor: "ours",
# "theirs" or "union" resolves every conflict; marker_size: 7 by default.
merged, conflicts = merge_file(
    git, ours=b"ours\n", base=b"base\n", theirs=b"theirs\n", style="zdiff3", marker_size=10
)
```

```python
# Needs git 2.38.
from git_client import (
    Git,
    merge_tree,
)

# Merges of commits, each a revision (each pair as `git merge-tree --write-tree` merges it),
# with one git for all of them, after one CatFile resolves the names that aren't full ids
# (in-process where libgit2 answers): whether each is clean, its tree and its conflicted paths
# (from git.directory), or, if git couldn't merge a pair (clean is None), why.
git = Git("path/to/repo")
for merge in merge_tree(git, [("a", "b"), ("b", "a")]):
    if merge.clean is None:
        print(merge.error)  # e.g. UnknownRevisionError (a name that names nothing)
    else:
        print(merge.clean, merge.tree, merge.conflicts)  # e.g. True, "<a tree id>", ()
```

```python
# Needs git 2.40.
from git_client import (
    Git,
    Merge,
    merge_tree,
)

# A Merge gives the merge base (pairs and Merges mix, still in one git). Cherry-picking a
# commit onto a is merging it into a with its parent as the base: Merge(a, commit,
# base=<its parent>). Here, b's changes since main, onto a. From git 2.45, all three can be
# trees. merge-ort's result can differ from `git apply --3way` of `git show`'s patch: it finds
# renames, and for a merge commit brings in its second parent's changes.
git = Git("path/to/repo")
[picked] = merge_tree(git, [Merge("a", "b", base="main")])
print(picked.clean, picked.tree)  # e.g. True, "<a tree id>"
```

A CatFile's process stops once nothing uses it. With a client's `timeout`, a request it
doesn't answer in time raises `GitTimeoutError`, and the next request starts another process.
A `Git` subclass that keeps a CatFile of
itself makes it with `CatFile(self, weak=True)`, so the two make no reference cycle (which
would keep the client and its process until the garbage collector ran). Don't pass
`weak=True` for a client nothing else holds: it would be freed at once.

Paths a tool got from the filesystem (rather than from git) can be given as bytes, in the
filesystem's encoding; text, as str, which reaches git as UTF-8 whatever the locale's
encoding. Both go for arguments, and paths for a client's settings. Output is decoded as
UTF-8 with surrogateescape, so bytes that aren't UTF-8 survive a round trip through `encode`. Those
surrogates can't be written as UTF-8 (to a file, a web page, JSON), so for a tool that stores
or shows text, `printable(text)`, for what `config_list` or `for_each_ref` gave, replaces each with
U+FFFD. Commands whose output the library reads run with `GIT_TEXTDOMAINDIR` naming no
directory, so git finds no translation and its messages are in English whatever the user's
language, which is how the library tells its failures apart. The user's locale (`LC_ALL`,
`LANG`, `LC_CTYPE`, ...) is left as it is, so what git runs (hooks, filters, credential
helpers, gpg, ssh) runs in it; only a git that those start themselves (e.g. a hook's `git`)
speaks English too, as git takes its language from its environment alone, which they inherit.
git's own pattern matching (`log --grep`, `--author`, `-G`, `-i`, `git grep`) follows the
user's `LC_CTYPE` from git 2.39, and C's before; `-P` patterns are UTF-8 on every version.
A write with `inherit_output`, whose output is the user's, keeps the user's language for
git's messages as well.

#### A client's settings

A `Git` or `ReadOnlyGit` takes no environment: what a tool would set in git's environment for
every command is a setting, named for what it does, which the client gives git as the variable
git reads (so it reaches hooks, and the git a hook runs, as that variable would). The tool's
own environment reaches git as it is, but where a setting is given.

- `git_dir` is the repository (`GIT_DIR`), and `work_tree` its worktree's top
  (`GIT_WORK_TREE`), for a client outside them; a relative path is from the client's
  directory. With `git_dir` alone, the client's directory is the top, as for git.
- `object_directory` is where git reads and writes objects (`GIT_OBJECT_DIRECTORY`).
- `ceiling_directories`, absolute paths, stop git looking up for a repository
  (`GIT_CEILING_DIRECTORIES`); a relative one, or one holding `os.pathsep`, raises
  `ValueError`.
- `config`, `{key: value}`, is config every command reads, as `git -c key=value` gives it,
  after every file git reads; given in the environment (`GIT_CONFIG_COUNT`,
  `GIT_CONFIG_KEY_<n>`, `GIT_CONFIG_VALUE_<n>`, after any the tool's environment gives), so
  command lines stay the same. If the environment's `GIT_CONFIG_COUNT` is one git refuses,
  each command raises `ValueError`, as git would fail.
- `global_config` is the file git reads and writes as the global config
  (`GIT_CONFIG_GLOBAL`; `os.devnull` for none).
- `literal_history=True` reads history as the commits record it: no replace refs, grafts or
  shallow boundary, so a commit's parents are the ones it names (for a result that has to
  outlive what a replacement or a shallow fetch says; past a shallow clone's boundary, git
  fails on the missing parent).

A client's `read_only()` has the same settings. They're fixed when the client is made: for
others, make another client (a `GitCache` can be shared between them).

Past its timeout, or when the tool is interrupted (`KeyboardInterrupt`) while it runs, git is
first asked to stop (on Linux and macOS with SIGINT, as Ctrl-C asks it), so it can remove its
lock files, and killed if it hasn't exited 5 seconds later (at once, if the tool is interrupted
again meanwhile): git usually exits within milliseconds, but can take over a second on a busy
machine. The call then waits at most a second more for its output. When the tool has no
terminal (CI, a service), a command with a timeout runs in a process group of its own on Linux
and macOS, so what git started (hooks, ssh, credential helpers) is stopped with it. With a
terminal, git stays in its foreground, as from a shell, so it can ask for a password or open an
editor whatever its timeout, and only git is stopped. On Windows, git and what it started are
killed: past a timeout at once, with no chance to clean up, and on an interrupt once git has
exited, or had 5 seconds to handle the Ctrl-C that reached it too. What outlives git's own
exit then (e.g. a hook that ignores Ctrl-C) runs on: Windows finds what git started through
git.

A git in a group of its own doesn't get a signal sent to the tool's group (e.g. SIGTERM from
`timeout`, or a CI runner cancelling a job), and Python's default SIGTERM ends the tool without
stopping it. So a tool should turn SIGTERM into an exception in its main thread; any exception
that reaches a running command stops git as an interrupt does:

```python
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # 128 + SIGTERM, as a shell reports it
```

Like Ctrl-C's `KeyboardInterrupt`, that exception is raised in the main thread alone, so it
stops only a git the main thread runs. A git another thread runs goes on until it finishes or
times out, and is orphaned if the tool is killed first; to have it stopped with the tool, give
those commands no timeout, so git stays in the tool's group and gets the signal itself.

On Linux and macOS, a tool started with SIGINT ignored (e.g. with `&` from a script, which
leaves it ignored without job control) passes that on to git, which then can't be asked to
stop: past a timeout, on an interrupt or `stop_running()`, it's killed 5 seconds later, with no
chance to remove its lock files. Such a tool should take SIGINT back first:

```python
signal.signal(signal.SIGINT, signal.default_int_handler)  # Ctrl-C raises KeyboardInterrupt
```

`Git(..., process_groups=False)` keeps git in the tool's group whatever its timeout: past one,
or on an interrupt, only git is stopped, and what it started runs on, as with a terminal. In
exchange each command starts faster without a terminal: by about 50 µs on Linux, and more on
macOS, where a group of its own keeps Python from using posix_spawn. It suits a tool that runs
many short commands, whose git starts nothing that could outlive it.

Git processes start with only their standard streams. Launches close extra inheritable file
descriptors or handles.

A tool that's shutting down can have its clients start no more git, whichever thread asks,
with `stopping`, which each client asks before it starts git:

```python
stop = threading.Event()
git = Git("path/to/repo", stopping=stop.is_set)
stop.set()  # e.g. on Ctrl-C, from any thread
try:
    fetch(git, ["origin"])
except NotStartedError:  # each command from now on, which starts no git
    pass
```

It doesn't stop a git that's already running: a command runs on until it finishes or times
out (or its thread is interrupted, as above), and a `CatFile`'s process keeps answering until
it's closed, though one that has to start (again) raises. `FakeGit` takes it too.

`stop_running()` stops the gits a client has in flight, from any thread, as a timeout or an
interrupt stops one: git is asked to stop first, so it removes its lock files, and killed if
it hasn't exited 5 seconds later. It's for the gits a thread can't reach, since
`KeyboardInterrupt` reaches the main thread alone:

```python
stop = threading.Event()
git = Git("path/to/repo", stopping=stop.is_set)
stop.set()  # nothing more starts
git.stop_running()  # and the gits other threads are waiting on stop now
```

The command whose git is stopped raises `GitError`, as it does for a git any other process
killed, so a tool that means to stop work tells its threads so itself rather than reading the
error. A `CatFile`'s process is stopped too, and started again by its next request; the
request whose process it stops as it starts raises `GitError`. Called with nothing running, it
does nothing.

A client is a context manager, which bounds the gits it starts: leaving the block stops the
ones still in flight and starts no more, so a tool that leaves by an exception leaves no git
of that client running, whichever thread started it.

```python
with Git("path/to/repo") as git:
    status(git)
# Its gits are stopped; a command now raises NotStartedError.
```

Its `read_only()` view shares the block: one `with` covers both, and `stop_running()` on
either stops both. `stop_running()` on its own leaves the client usable; leaving the block
doesn't.

### Revisions

A revision a function takes is a `Rev`: a `str` that is only a name (a ref's, in full or as
git expands it, e.g. "main", "origin/main"; an object id, full or abbreviated; "HEAD"), or an
object for each of git's operators (`gitrevisions(7)`), which nest where git's syntax does.
The library writes each as the syntax git reads unambiguously. What git takes implicitly, the
current branch or HEAD's commit, is given explicitly: `CurrentBranch()`, the branch HEAD points
at, and `Head()`, HEAD's commit. A function given a `CurrentBranch()` (in any object) raises
`DetachedHeadError` before git runs where HEAD is detached, from one read of HEAD (in-process
where libgit2 reads it); `Head()` is HEAD's commit, detached or not:

```python
from git_client import (
    AllParents,
    Ancestor,
    CurrentBranch,
    Head,
    IndexPath,
    MergeBase,
    Parent,
    Peel,
    PreviousBranch,
    Push,
    Reflog,
    Revisions,
    SymmetricDifference,
    TreePath,
    Upstream,
)

Parent("main")  # main^1: the first parent; Parent("main", 2), a merge's second
Ancestor("main", 3)  # main~3: three generations back, by first parents
Peel("v1", "commit")  # v1^{commit}: "tree", "blob", "tag", "object"; Peel("v1"), v1^{}
TreePath("main", "src/a.py")  # main:src/a.py, from the top of the tree
IndexPath("src/a.py")  # :0:src/a.py, the staged blob; IndexPath(path, 2), a conflict's ours
Upstream("feat")  # feat@{upstream}, a bare branch name
Upstream(CurrentBranch())  # @{upstream}: the current branch's; CurrentBranch().upstream too
Push("feat")  # feat@{push}; Push(CurrentBranch()), @{push}
Reflog("main", 2)  # main@{2}; Reflog("HEAD", 2), HEAD's own reflog
Reflog(CurrentBranch(), 2)  # @{2}: the current branch's, never HEAD's (detached: an error)
PreviousBranch()  # @{-1}: the branch checked out before this one
Ancestor(Upstream(CurrentBranch()), 2)  # @{upstream}~2
Parent(Head())  # HEAD^1: Head() is HEAD's commit, as the name "HEAD" is
# In a walk only: git's main..a, a...b and a^@.
Revisions("a", exclude="main")
Revisions(SymmetricDifference("a", "b"))
Revisions(AllParents("a"), no_walk=True)
MergeBase("main", "a")  # in a diff only: git diff's main...a, from their merge base to a
```

A `Name` is a name as a `str` is (and equal to it), with git's operators as methods, each
making the object above; each object has them too, but a `TreePath`, after which git takes
none (`/` binds tighter than `-` in Python, and `^` looser than both):

```python
from git_client import Name

head = Name("HEAD")
head - 2  # Ancestor("HEAD", 2): HEAD~2
head.parent(2)  # Parent("HEAD", 2): HEAD^2
(head - 1).peel("tree")  # Peel(Ancestor("HEAD", 1), "tree"): HEAD~1^{tree}
head / "src/a.py"  # TreePath("HEAD", "src/a.py"): HEAD:src/a.py
Name("feat").upstream - 1  # Ancestor(Upstream("feat"), 1); .push, Push("feat"); not of "HEAD"
Name("a") ^ "b"  # SymmetricDifference("a", "b"), for a walk: a...b
```

To read git's syntax, e.g. what a user typed, `parse_revision` gives the object for one
revision and `parse_revisions` the `Revisions` for a walk's, as `git rev-list` takes them. Each
reads only git's documented operators, leaving every name (as a `Name`) to git: no rule for
which ref a short name means is ported. What isn't supported raises ValueError naming it: a
message search (`:/text`, `rev^{/text}`, which has no object), a reflog date
(`main@{yesterday}`), `rev^!` and `rev^-`, `@{...}` after anything but a name
(`@{-1}@{upstream}`), and, in `parse_revision`, a range or an exclude:

```python
from git_client import Name, parse_revision, parse_revisions

assert parse_revision("HEAD~2") == Name("HEAD") - 2  # and == Ancestor("HEAD", 2)
assert parse_revision("@{u}:src") == Upstream(CurrentBranch()) / "src"  # HEAD@{u} too
assert parse_revision("@{1}") == Reflog(CurrentBranch(), 1)  # HEAD@{1}: Reflog("HEAD", 1)
assert parse_revision(":2:a.py") == IndexPath("a.py", 2)
walk = parse_revisions(["main..feat", "^old"])  # Revisions("feat", exclude=["main", "old"])
assert parse_revisions("a...b") == Revisions(SymmetricDifference("a", "b"))
```

A `str` holding an operator (`~`, `^`, `:`, `..`, `@{`) raises ValueError, starting no git:
git's ref-name rules (`git check-ref-format`) forbid each in a name, so no ref is refused, and a
string never means more than it says. So do "" and "@" (HEAD's alias: give "HEAD"), a name
starting with `-`, which git would read as an option (a ref named so is given in full,
"refs/heads/-x"), and a control character: no function takes git's syntax in a str, so a
revision a user typed (e.g. a tool's argument, "HEAD~2") goes through `parse_revision`
first. A `TreePath` or `IndexPath` names no commit, so it takes no operator after it
(TypeError), nor does a walk take one (`Revisions`, `blame`, `cherry_pick`, `revert`, `reset`:
TypeError), where git would read a `..` in its path as a range; and its path is from the top:
not "", "/a", or relative ("./a", "../a").

### Commits

`rev_list` lists the commits git's revision walk finds, with what each says of itself, from one
`git rev-list`, or with `count=True`, how many it finds, without listing them: in-process (see
"Backends") for a walk libgit2 walks as git does, one include and any excludes, maybe
`first_parent` and `merges`:

```python
from datetime import UTC, datetime

from git_client import (
    Git,
    Revisions,
    rev_list,
)

git = Git("path/to/repo")
# git's main..a: reachable from a (or each of several) and from none of the excludes.
for commit in rev_list(git, Revisions("a", exclude="main"), reverse=True):  # oldest first
    commit.id, commit.parents, commit.subject  # full ids; a merge's first parent first
    commit.author.name, commit.author.email, commit.author.date  # an aware datetime, or None
    commit.committer  # a Signature too; commit.message: None, unless messages=True
mine = Revisions(
    ["a", "b"],
    exclude="main",
    merges=False,  # True: only merges
    since=datetime(2026, 1, 1, tzinfo=UTC),  # by the committer's date
    author="<me@example.com>",  # a fixed string in "Name <email>", with no mailmap
    paths=["src"],  # changing these paths, from the top of the worktree ("": all of it), literally
)
rev_list(git, mine, count=True)  # how many
rev_list(git, Revisions("a", exclude="main", merges=True), count=True, max_count=1) == 1  # any?
# Leaving out each commit whose patch is already in main: git's --cherry-pick --right-only
# main...a (--left-only main...a is Revisions("main", exclude="a", cherry_pick=True)).
rev_list(git, Revisions("a", exclude="main", cherry_pick=True), topo_order=True, max_count=10)
# Only the commits given, each once, and none of their ancestors (--no-walk; no exclude or
# SymmetricDifference), each with its id as git abbreviates it (%h: core.abbrev, longer where
# needed to be unique).
for commit in rev_list(git, Revisions(["a", "main"], no_walk=True), short_ids=True):
    print(commit.short_id, commit.subject)
```

The revisions reach git on its stdin, as many as it takes, each a `Rev` (see "Revisions"),
so none is read as an option or as more than one revision. Each message is read as UTF-8
whatever `i18n.logOutputEncoding` says. A date is None where the commit records none, or one a
datetime can't hold (a bad zone, a year past 9999), which git takes and fsck only warns of.
`first_parent=True` follows only each merge's first parent. A path with a NUL raises
ValueError: git's command line, where each goes as a pathspec, can't hold one.

### Reflogs

`reflog` reads where refs have been, from their reflogs, with one `git log --walk-reflogs`
for all of them:

```python
from git_client import (
    Git,
    reflog,
)

git = Git("path/to/repo")
for ref, entries in reflog(git, "refs/heads/b", "HEAD").items():  # by each ref as given
    for entry in entries:  # newest first; [] for a ref with no reflog
        entry.index  # its place: the ref's @{index}, 0 the newest
        entry.id, entry.message  # the commit the ref moved to, and why, as git wrote it
        entry.name, entry.email  # who moved it
```

Each ref is a full name: `HEAD` or one starting with `refs/`. A shorter one (`origin/main`)
raises ValueError, because git names its entries by whichever ref it finds the reflog of, so
they might not match the name given. So do names holding `~`, `^` or `:` (no ref's name can,
so git reads a revision, e.g. `refs/heads/main~1`, and prints nothing), `..` (a range), `@{`
or a NUL. A ref that names nothing raises
`UnknownRevisionError`, for the whole call. git prints neither an
entry's old id nor, beside its index, its date, so an entry has neither. `reflog` runs `git
log --walk-reflogs -z --no-show-signature --format=<fields> --end-of-options <refs> --`, so a
`FakeGit` test responds to `["log", "--walk-reflogs"]` with each entry's selector, id, name,
email and message, each ended by a NUL.

### Ancestry

How commits are related, as `git merge-base` answers: `merge_base` gives a list of the merge
bases of commits (a list of one id without `all`, [] for none), or, in one of git's modes,
`is_ancestor`, `independent` or `fork_point`, its answer:

```python
from git_client import (
    ForkPoint,
    Git,
    IsAncestor,
    merge_base,
)

git = Git("path/to/repo")
merge_base(git, "main", "a")  # [a best common ancestor's id], or [] with no history in common
merge_base(git, "main", "a", all=True)  # all of them (several after criss-cross merges)
# One answer for more commits: main's against a merge of a and b, as git merge-base takes
# them, or with octopus=True, what all three have in common.
merge_base(git, "main", "a", "b", octopus=True)
merge_base(git, is_ancestor=IsAncestor("main", "a"))  # whether main is in a's history (or is a)
merge_base(git, "main", "a", "b", independent=True)  # the ids of those no other reaches
# Where a forked from main, looking in main's reflog too, for a commit main was rewritten
# from; None if git finds none. main must be a ref: a name that names none raises. The commit
# is Head() by default, HEAD's, as git takes it given none.
merge_base(git, fork_point=ForkPoint("refs/heads/main", "a"))
```

Each runs one `git merge-base` (or none, where libgit2 answers: see "Backends"), so
`is_ancestor` takes one process a pair under `Backend.GIT`: git has no form for
many pairs (to test many refs against one commit, `for_each_ref(git, merged=...)` asks once).
`independent` takes as many commits as fit on a command line. A name that names nothing
raises `UnknownRevisionError`, and one that names no commit (e.g. a tree) `WrongTypeError`.
`fork_point` gives None for a full id the repository lacks, as git says nothing of it, as when
it finds no fork point. A mode given arguments it doesn't take (commits with `is_ancestor` or
`fork_point`, `all` or `octopus` with any mode), or two modes, raise ValueError.
In a `FakeGit` test, respond to `["merge-base", "--is-ancestor"]` (or `--all`, `--octopus`,
`--independent`, `--fork-point`; `["merge-base", "--end-of-options"]` for merge bases
without `all` or `octopus`) with exit status 0 and the ids, one a line, or 1 for git's no.

### Diffs and trees

`diff_tree` lists the paths each of many diffs changes, with a `CatFile` to resolve the names
and one `git diff-tree --stdin` for all the diffs: as git's raw output (the default), how many
lines each adds and removes there (`output="numstat"`), or each diff's patch
(`output=Patch(...)`):

```python
from git_client import (
    ReadOnlyGit,
    Revisions,
    diff_tree,
)

reader = ReadOnlyGit("path/to/repo")
# A commit, against its parent (a root commit against nothing; a merge isn't diffed, as git
# does by default: give (merge.parents[0], merge.id) for its first parent's), or a pair,
# (old, new), of commits or trees: any revision, e.g. commit.id from rev_list(), "main",
# Peel("a", "tree"), TreePath("main", "src"); or MergeBase("main", "a"), git diff's main...a,
# from their merge base to a (libgit2's, or one git rev-parse for all it can't be sure of).
for changes in diff_tree(reader, ["main", ("main", "a"), MergeBase("main", "a")]):
    for change in changes:  # in git's order, recursing into directories; [] if none
        change.status, change.path  # "A", "D", "M", "R", "T", ...; from the top
        change.old_mode, change.new_mode, change.old_id, change.new_id  # "000000", zeros: none
        change.old_path, change.similarity  # a rename's; None otherwise
[counts] = diff_tree(reader, [("a", "main")], output="numstat", paths=["src", "README.md"])
for count in counts:  # only those paths, literally; one list each diff
    count.path, count.added, count.removed  # both None for a binary file
# Or each commit a walk lists, by its id (git log --raw): the walk (libgit2's, in-process, or
# one git rev-list) and the diff-tree, newest first, or as rev_list's reverse=True and
# topo_order=True say.
walk = Revisions("a", exclude="main")
for commit_id, changes in diff_tree(reader, walk, reverse=True, topo_order=True).items():
    [change.path for change in changes]  # [] for a merge, which isn't diffed
```

A patch comes file by file, with the same processes and arguments, from the same `diff-tree`
that gives its raw and numstat output, with full object ids:

```python
from git_client import (
    Patch,
    ReadOnlyGit,
    diff_tree,
)

reader = ReadOnlyGit("path/to/repo")
# git's -U3; binary=True: --binary, a patch git apply takes.
[files] = diff_tree(reader, [("a", "main")], output=Patch(context=3, binary=False))
for file in files:  # one for each change the raw output lists
    file.change.path, file.change.status  # its TreeChange
    file.added, file.removed  # as numstat counts them
    file.patch  # bytes, from its "diff --git" line; a type change's has two such parts
```

Each output finds renames, as `git diff` and `git log` do by default (so a rename is one path, its
new one); `renames=False` gives a deletion and an addition, as diff-tree, git's plumbing, does
by default. Past `diff.renameLimit`, git finds only exact renames, warning only on its stderr,
which is dropped. `diff_tree` also takes `ignore_submodules=True`, to leave out submodules'
changes, and `pathspecs`, git's pathspecs as a user types them (from the client's directory,
with wildcards and magic). A file that becomes a symlink or a submodule, or the reverse, has
status `T`; one that becomes a directory, or the reverse, is deleted and its new form added. No
other diff config changes what git reports (not `diff.noprefix` or `diff.context`; the library
overrides `diff.suppressBlankEmpty` and `core.quotePath`), but the attributes git reads (the
worktree's `.gitattributes`, `info/attributes` and `core.attributesFile`, not the diffed trees'),
e.g. `binary` or `-diff`, apply to a file's patch. A name that is empty or holds a
newline, a carriage return or a NUL, and a path or pathspec that holds a NUL (git's command
line, where they go, can't hold one), raise ValueError; a name that names nothing,
`UnknownRevisionError`; one that names what isn't a commit (in a pair, a tree),
`WrongTypeError`. As it uses a `CatFile`, a `FakeGit` can't answer it (it raises
`UnexpectedCommand`): a project tests the code that calls it on a real repository (e.g. one of
the plugin's repository templates), and checks the processes it starts with `git_calls`. Merges'
combined diffs (`-c`, `--cc`, `-m`) and copies (`-C`) aren't supported.

`ls_tree` lists a tree's entries, from one `git ls-tree -z` (which takes one tree, so it's
one process for each):

```python
from git_client import (
    ReadOnlyGit,
    ls_tree,
)

reader = ReadOnlyGit("path/to/repo")
for entry in ls_tree(reader, "main"):  # a tree, or a commit's; its top, in git's order
    entry.mode, entry.type, entry.id, entry.path  # "100644", "blob" ("tree", "commit"), ...
ls_tree(reader, "main", recursive=True)  # every file, in every directory (none of those)
# Only these paths, from the top, literally: a directory's own entry, or with recursive=True
# or a path ending in "/", its files.
ls_tree(reader, "main", ["README.md", "src/"])
```

A name that names nothing raises `UnknownRevisionError`, and one of a blob `WrongTypeError`. A
`FakeGit` test responds to `["ls-tree", "-z", "--full-tree"]` with git's output.

### Patch ids

`patch_id` gives the patch id (`git patch-id --stable`) of each patch of many specs, a
`CommitPatches` (each commit a `Revisions` walks) or a `DiffPatch` (a `Diff`, whose names a
`CatFile` resolves). One `git patch-id` hashes the batch. Git generates each distinct diff
once with `git diff-tree -p --stdin`, one command per `reverse` and `context` setting. This
includes commits libgit2 walks and batches of path-filtered walks with `merges=False` and
`full_diff=True` at the same patch settings. For such a batch, `git log` selects the commits
of each distinct walk without printing patches. Other Git walks use `git log -p`. The results
of each walk keep Git's order. Two patches with the same id make the same change, as `git
cherry` sees it:

```python
from git_client import (
    CommitPatches,
    DiffPatch,
    ReadOnlyGit,
    Revisions,
    patch_id,
)

reader = ReadOnlyGit("path/to/repo")
landed, squashed, reverted = patch_id(
    reader,
    [
        # main's commits that branch a doesn't have, newest first, only those changing these
        # paths (from the top, literally), but each with its whole patch.
        CommitPatches(Revisions("main", "a", merges=False, paths=["src"]), full_diff=True),
        DiffPatch(("main", "a")),  # a pair (old, new) of commits or trees; or a commit
        # Each of a's commits undone, with the id of a commit reverting it; with no context,
        # even one made after the lines around it changed.
        CommitPatches(Revisions("a", "main"), reverse=True, context=0),
    ],
)
for patch_id, commit in landed:  # a CommitPatches' commits; a commit's DiffPatch the commit
    ...
for patch_id, zeros in squashed:  # a pair's commit is all zeros; [] if it changes nothing
    ...
```

Whatever the user's diff and log config says, patches include submodule changes (each as the
commits it moves between), with git's usual `a/` and `b/` prefixes,
renames, the context asked for (3 lines by default, and none more between hunks), the myers
algorithm and no textconv, none for a merge, and a walk is the one `rev_list` takes: so the ids
are those `git log -p | git patch-id --stable` gives with git's default config, the same for a
commit, a diff of it, and a reversed revert of it. The repository's attributes still apply (the
worktree's `.gitattributes`, uncommitted edits too, not the diffed commits', and
`info/attributes`, which git can't be told to skip), but not the user's (`core.attributesFile`)
or the system's: a file marked `binary` or `-diff` there is hashed by its blobs' ids, so a
checkout whose attributes differ gets other ids. A `FakeGit` test of `CommitPatches` responds
to `["-c", "diff.suppressBlankEmpty=false", "-c", "core.quotePath=true", "-c",
"core.attributesFile=", "log"]` and `["patch-id", "--stable"]`; a `DiffPatch` needs a real
repository, as `diff_tree` does.

### Blame

`blame` says which commit each line of a file came from, with `git blame --porcelain`, one
process for each file (git blames one at a time), after `cdup()`:

```python
from git_client import (
    BlameRequest,
    ReadOnlyGit,
    blame,
)

reader = ReadOnlyGit("path/to/repo")
lines, since = blame(
    reader,
    [
        BlameRequest("README.md", "main"),  # a path from the top, in a revision
        # In a range, start..end; a line older than start is start's, a boundary.
        BlameRequest("README.md", "main", start="a"),
    ],
)
for line in lines:  # one for each line of the file, in order
    line.line, line.commit, line.boundary  # 1 for the first; the commit it's blamed on
    line.original_line, line.path  # its number and path in that commit (renames followed)
    line.previous_commit, line.previous_path  # the commit before it git looked in, or None
    line.content  # bytes, without its newline
# With reverse=True (which needs a start, an ancestor of end), each line of the file in start
# is blamed on the last commit up to end that has it.
```

Only the commits `ignore_revs_file=Path(...)` lists (git's `--ignore-revs-file`, a path from the
client's directory) are passed over, not `blame.ignoreRevsFile`'s, and a root commit isn't a
boundary, whatever `blame.showRoot` says. Moved and copied lines (`-M`, `-C`) aren't looked
for. A str revision that isn't only a name (see "Revisions"), a path that is empty or holds a
NUL (git's command line, where it goes, can't hold one), or `reverse` with
no start raise ValueError; a revision that names nothing, `UnknownRevisionError`. A `FakeGit`
test responds to `["blame", "--porcelain"]` with git's output; as `blame` asks `cdup()` first,
the test's `FakeGit` subclass can override `cdup`.

### Writing trees and commits

`mktree` writes many trees from their entries with one `git mktree -z --batch`, and
`commit_tree` a commit of a tree with one `git commit-tree` (git has no form that writes many
commits), without an index:

```python
from datetime import UTC, datetime

from git_client import (
    Git,
    RefUpdate,
    Signature,
    TreeEntry,
    hash_object,
    rev_parse,
    update_ref,
)
from git_client import commit_tree, mktree

git = Git("path/to/repo")
[blob] = hash_object(git, [b"print('hello')\n"], write=True)
# hash_object(git, contents, type="commit", literally=False, write=True, path=None): any
# type of object, through a path's filters (from the top with paths_from_top=True), or as it
# is (git hash-object)
# Each entry is one name, in any order (git sorts them). A tree that holds another needs its
# id: one call for each depth, each writing that depth's trees for any number of commits.
[src] = mktree(git, [[TreeEntry("100644", "blob", blob, "main.py")]])
[top, empty] = mktree(git, [[TreeEntry("040000", "tree", src, "src")], []])
[head] = rev_parse(git, "HEAD")
assert head is not None
commit = commit_tree(
    git,
    top,
    [head],  # in order; [] for a root commit
    b"Add main.py\n",  # stored as it is (a str as UTF-8): no newline added, no cleanup
    author=Signature("Ann", "ann@example.com", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
    committer=None,  # git's own (user.name, GIT_COMMITTER_NAME, ...), now
    sign=False,  # True: -S, with the default key; "KEY": -SKEY
)
update_ref(git, [RefUpdate("refs/heads/new", commit)])  # putting it on a branch is a write too
```

They run no hook and change no index or ref (building trees on a temporary index runs the
`post-index-change` hook for each `read-tree`, `update-index` and `write-tree`). An identity
given is set for that one process (`GIT_AUTHOR_NAME`, `_EMAIL` and `_DATE`), whole, whatever
the environment says; one not given is git's. Its date is needed (for now,
`datetime.now().astimezone()`), with a time zone of whole minutes, from 1970 on. A `Signature`
from `rev_list()` carries git's date as printed (`raw_date`), which `commit_tree` writes while
`date` still describes it, so a commit read and written again keeps a date a datetime can't
hold (e.g. past the year 9999). A str message is stored as UTF-8 and labeled so; bytes are
labeled as `i18n.commitEncoding` says. commit-tree doesn't read `commit.gpgSign`: a tool that
follows it reads it and passes `sign=True`.

git checks that each tree entry's object exists and is of its mode's kind (`missing=True` leaves
that to the caller), and refuses a path with a "/". Otherwise mktree writes what it's given: a
name given twice, ".", "..", ".git" or a mode that isn't one of git's give a tree `git fsck`
reports, which is git's check of trees. An empty path, or a field mktree's input can't hold,
raises ValueError. A `FakeGit` test responds to `["mktree"]` with an id on a line for each
tree, and to `["commit-tree"]` (for a str message, `["-c", "i18n.commitEncoding=UTF-8",
"commit-tree"]`) with the commit's id and a newline.

### Staging and snapshots

`add` stages paths in the index, as `git add` does, and `snapshot_tree` writes a tree of the
working tree as it is on disk, as `git stash` records it:

```python
from pathlib import Path

from git_client import (
    Git,
    add,
    snapshot_tree,
)

git = Git("path/to/repo")
Path(git.directory, "src").mkdir(exist_ok=True)
Path(git.directory, "src", "new.py").write_text("print('hi')\n", encoding="utf-8")
Path(git.directory, "a[1].txt").write_text("x\n", encoding="utf-8")
paths = ls_files(git)  # the index's paths, from the top (git ls-files)
tree = snapshot_tree(git)  # tracked files (and what's staged), as on disk; HEAD's tree if clean
with_new = snapshot_tree(git, include_untracked=True)  # `git stash -u`: not ignored files
add(git, ["src/new.py", "a[1].txt"], intent_to_add=True)  # from the top, exact (not patterns)
add(git, ["src/new.py"])  # its content, now; update=True: tracked changes; all=True: new files too
add(git, update=True)  # with no paths: the whole worktree
```

`snapshot_tree` works in a temporary index, a plain copy of the real one (so `git add` reads
only the files that changed), then `git add --update` (or `--all`) and `git write-tree`: a
`git rev-parse --git-path index` and two more processes, and nothing is committed. The real
index and the working tree are left as they were. A path unmerged in the index takes the
working tree's file. `add` is one `git add` for all its paths, given on stdin, and none
for none (unless `update` or `all`, which then stage the whole worktree), in the
repository's index or a `TemporaryIndex` (`index=`; see below). With
`intent_to_add`, the index gets an empty entry for each untracked file, so `git diff` and `git
status` show it as new (` A`) and not as untracked. Neither runs a hook. A `FakeGit` test
responds to `["rev-parse", "--path-format=absolute", "--git-path", "index"]` with a path,
`["add"]` and `["write-tree"]` with an id.

### Repositories, tags, remotes and the index

`init` and `clone` make repositories, `tag` a tag, `remote_add` and `remote_set_head` a
remote and its HEAD, and `symbolic_ref` a symbolic ref (or reads one); `mv`, `update_index`,
`read_tree` and `write_tree` change an index or write its tree, the repository's or a
`TemporaryIndex`:

```python
from git_client import (
    Git,
    IndexEntry,
    TemporaryIndex,
    clone,
    hash_object,
    init,
    read_tree,
    remote_add,
    symbolic_ref,
    tag,
    update_index,
    write_tree,
)

git = Git("path/to/repo")
init(git, "../made", initial_branch="main")  # from the client's directory; bare=True, ...
clone(git, ".", "../cloned.git", bare=True)  # a path or URL; no_checkout=True, filter="blob:none"
tag(git, "v1")  # lightweight, at Head(); or tag(git, "v1.0", "main", annotate="Release 1.0")
remote_add(git, "cloned", "../cloned.git")  # from the worktree's top; nothing fetched
# Its HEAD: a branch's tracking branch, None to delete it, or auto=True (with None): as the
# remote's HEAD says, asking it (over the network for a URL).
remote_set_head(git, "origin", None, auto=True)
symbolic_ref(git, "refs/heads/current", "refs/heads/main", message="for a test")
# Without a target, where it points (short=True: "origin/main"), None if it isn't symbolic.
print(symbolic_ref(git, "refs/heads/current"))  # refs/heads/main
# A tree made in a temporary index, leaving the real one as it is: in a temporary directory
# the block removes, or TemporaryIndex(git, path) (from the client's directory), kept.
[blob] = hash_object(git, [b"print('hi')\n"], write=True)
with TemporaryIndex(git) as index:
    read_tree(git, "HEAD", index=index)  # None: an empty index
    update_index(git, [IndexEntry("100755", blob, "tool.py")], index=index)  # mode "0" removes
    tree = write_tree(git, index=index)
    # Or its methods, which call those with its client: index.read_tree("HEAD"),
    # index.update_index(entries), index.add(paths, ...) and index.write_tree().
```

A `TemporaryIndex` given no path is only in its `with` block (ValueError outside it, and for a
second block); one given a path is used as it is, with or without a block (any number of
them), and kept. Either starts empty, until git writes it. An index is its client's: given to
another client's function, it would mix the two repositories in one index.

`apply` applies a patch (`git apply`), to the worktree's files, or with `cached`, to the index
alone (`--cached`, the repository's or a `TemporaryIndex`'s), from the top of the worktree
wherever the client is (a `git rev-parse` for `cdup()`, unless the cache knows it). With
`three_way` (`--3way`), what doesn't apply as it is is merged from the blobs the patch names.
A commit's patch, as git applies a binary file's, is its `diff_tree` patches, joined:

```python
from git_client import (
    ConflictError,
    Git,
    Patch,
    PatchFailedError,
    TemporaryIndex,
    diff_tree,
)

git = Git("path/to/repo")
# Does the commit's change replay onto another tree, and to what tree?
[patches] = diff_tree(git, ["main"], output=Patch(binary=True))  # full ids: --full-index
with TemporaryIndex(git) as index:
    index.read_tree("main")  # here, the tree it's replayed onto
    try:
        index.apply(b"".join(p.patch for p in patches), three_way=True)
        tree = index.write_tree()
    except PatchFailedError, ConflictError:  # nothing changed; or the conflict's stages
        tree = None
```

It's all or nothing: where a file's part doesn't apply (its lines, or the file it changes,
aren't there, or the file it adds is; with `three_way` in the worktree, a file isn't as the
index has it), nothing changes, and it raises `PatchFailedError`. A binary file's part
applies only as `Patch(binary=True)` gives it. A three-way conflict raises `ConflictError`,
its stages left in the index (and markers in the files, without `cached`). Whitespace is taken as it is, whatever
`apply.whitespace` says. An empty patch starts no git; no hook runs.

Each is one git process: `mv(git, sources, destination)` (`git mv`) and `update_index` take
many in it (`update-index -z --index-info`), and so does `add` (see above); git has no form of
the others for many. Each takes names and paths after `--end-of-options` or `--`, so one that
starts with `-` isn't read as an option, and revisions as `Rev`s (see "Revisions").
`remote_add` stores a relative path as given, which git reads from the top of the worktree. An annotated tag's message (`annotate`) is
cleaned up as `git tag` does by default, or as its `Message` says (see "Porcelain writes").
`clone` runs the post-checkout hook, as git does; the others run none but the
reference-transaction hook, for ref changes.

### Push results

`push` makes many changes to a remote's refs with one `git push`, and says where it left
each ref, with what git reported at each destination (each push URL) beside it. Where git
rejected an update, it raises `PushRejectedError`, with that report as its `result`, and
where the push failed otherwise, the `GitError` git's message names (see below):

```python
git = Git("path/to/repo")
result = push(
    git,
    "origin",  # a remote's name, or a URL
    [
        PushUpdate("refs/heads/a", "a"),  # origin's a to our a, if that's a fast-forward
        PushUpdate("refs/heads/b", "b", force=True),  # even if it isn't
        # Only if origin's main is still at that object ("": only if it has no main).
        PushUpdate("refs/heads/main", "main", lease=rev_parse(git, "origin/main")[0]),
        # PushUpdate("refs/heads/old", None) would delete origin's old.
    ],
    atomic=True,  # all or none, at each destination; also set_upstream, no_verify, dry_run
)
# Where the push left the remote's refs, as git named them: the state it reached, not its
# account of the delta, so a ref the remote already had is here with the ones it wrote.
result.pushed  # ("refs/heads/a", "refs/heads/b", "refs/heads/main")
result.deleted  # the refs it removed, e.g. ("refs/heads/old",)

result.stdout, result.stderr  # what git printed (its exit status, 0, is result.returncode)
for destination in result.destinations:  # in order, as git printed them
    destination.url  # as git printed it
    destination.done  # False: the push there failed outright (e.g. an unpacker error)
    for ref in destination.refs:  # each ref git reported there
        ref.target, ref.source, ref.status  # e.g. PushStatus.FAST_FORWARD, REJECTED
        ref.old_oid, ref.new_oid  # full object ids, for a fast-forward or forced update
```

A `PushUpdate` whose source starts with `+` or is `""`, or whose target is `""` or holds a
`:`, raises ValueError: only `force` forces, and only None deletes.

`pushed` and `deleted` name the refs as git named them, which is the only way they are named
in full: a target is a refspec's, and git reads `topic` as `refs/heads/topic` by rules of its
own. They hold a ref only where every destination git reported finished its report and said
so, since one that didn't say leaves that ref's state there unknown; a push that returned
reached every destination, so the two agree. Both include the refs git pushed besides the
updates' (`push.followTags`), those being as much the state it reached, and `destinations`
says which URL did what.

If git rejected one or more updates (a ref whose status is REJECTED: not a fast-forward, a
lease that didn't hold, one the remote refused, or with `dry_run`, one git would reject),
`push` raises `PushRejectedError`, a `GitError` whose `result` is the report it would have
returned, so a tool still sees what git did at each destination:

```python
git = Git("path/to/repo")
try:
    result = push(git, "origin", [PushUpdate("refs/heads/a", "a")])
except PushRejectedError as error:
    result = error.result  # the same report: which updates were made, which rejected
```

A push that failed without rejecting an update raises the `GitError` git's message names,
as any function does: `RemoteError` for a destination git can't reach (e.g. not a
repository), which stops the push there, the push URLs after it untried; a plain `GitError`
where the pre-push hook refused one, after git went on to the others. So a report `push`
returns is of a push that succeeded at every destination.

Without `atomic`, git makes the changes it can and rejects the others. A ref git didn't hear
back about has status UNKNOWN. A destination whose push failed outright (e.g. an unpacker
error) has `done` False, and its refs rejected, and git goes on to the next push URL. Git's push config still applies (e.g.
`push.followTags`, whose tags it reports too). Other switches (push options, `--mirror`,
...) aren't supported. `push` runs `git -c core.abbrev=no push --porcelain [options] --
<remote> <refspecs>`, so a `FakeGit` test responds to `["-c", "core.abbrev=no", "push",
"--porcelain"]` with porcelain output.

`push(..., inherit_output=True)` leaves git's stdin and stderr to the tool, so the user sees its progress, hints and the remote's messages, and can
answer a prompt (e.g. for a password); its stdout is still captured, for the report, and
`stderr` is None (`PushRejectedError`'s `result.stderr` too). So the refs' lines are
`--porcelain`'s, in `stdout` (`!<TAB>main:refs/heads/main<TAB>[rejected] (stale info)`), and the
terminal shows none of git's own (`! [rejected] main -> main (stale info)`), only its stderr
(`error: failed to push some refs`, hints): a tool shows each ref's outcome from the report's
`destinations`. A pre-push hook's stdout is git's, so what it prints is in `stdout`, before
the report, for the tool to print once git is done: it doesn't show as the hook runs (its
stderr does).

### Remotes

`fetch` fetches from one remote or several with one `git fetch`, and reads what it did to
each ref. It raises when git fails: `FetchRejectedError` where git rejected a ref (e.g. not a
fast-forward, without `force`), with git's report, the refs it updated included, as its
`result`, and otherwise the `GitError` git's message names (e.g. `RemoteError`):

```python
git = Git("path/to/repo")
result = fetch(
    git,
    ["origin"],  # a remote's name, a URL, or a path ("." for this repository)
    [
        # origin's main into origin/main, only if that's a fast-forward.
        FetchRefspec("refs/heads/main", "refs/remotes/origin/main"),
        FetchRefspec("refs/heads/a", "refs/heads/a", force=True),  # even if it isn't
        FetchRefspec("refs/heads/b"),  # into FETCH_HEAD only
    ],  # none: the remote's configured refspecs
    prune=True,  # delete remote-tracking refs origin no longer has
    tags=False,  # no tags (True: every tag; None, the default: as the config says)
)  # also write_fetch_head=False, and dry_run=True (below)
for ref in result.refs or ():  # None before git 2.41
    ref.ref, ref.status  # e.g. "refs/heads/a", FetchStatus.FORCED; "FETCH_HEAD", NEW
    ref.old_oid, ref.new_oid  # full object ids, or None for none (new, or pruned)
```

With `dry_run=True`, `refs` is what git would do (`--dry-run`): it writes no ref, nor
FETCH_HEAD, nor a remote's HEAD, and runs no hook nor maintenance (gc), but brings the
objects (unreferenced, till `gc`), so their ids can be read; it takes a `git remote` more.

Given several remotes, or a group (`remotes.<group>`), `fetch` fetches each one's configured
refspecs with one `git fetch --multiple` (git fetches them one after another), and takes no
refspecs (ValueError for several; git exits 128 for a group); `refs` then holds every
remote's, together, as git reports the local ref each went to, not the remote it came from.
An empty remote name raises ValueError (git would fetch the default remote):

```python
git = Git("path/to/repo")
try:
    result = fetch(git, ["origin", "upstream"], prune=True)  # remote names or groups only
except FetchRejectedError as error:
    error.result.refs  # each ref git reported: the rejected ones, and those it updated
except RemoteError as error:
    error.stderr  # why one couldn't be fetched (the others were, where git went on)
```

A `FetchRefspec` whose source is empty, starts with `+` or `^`, or holds a `:`, or whose
destination is `""` or holds a `:`, raises ValueError: only `force` forces, and only None leaves out the
destination. Fetching from a remote's name, git also updates (and reports) the remote-tracking
refs its config maps what's fetched to. `fetch` runs `git fetch --porcelain --jobs=1 [options]
-- <remote> <refspecs>` (with `--multiple` and no refspecs for several remotes; `--jobs=1` as
git prints the porcelain lines of child fetches run in parallel, as `fetch.parallel` can ask, on
stderr), so a `FakeGit` test responds to `["fetch", "--porcelain"]` with porcelain output; lines
of other shapes (git prints some messages to stdout) are skipped. Git before 2.41 has no
`--porcelain`: fetch runs again without it, and `refs` is None. A ref already up to date isn't
in `refs` (git lists those only with `--verbose`). Its output is captured, so nothing shows
while git fetches; with `--porcelain` git prints no summary (`From ...`, `[new branch]`), and
older git's goes to `stderr`.

`fetch(..., inherit_output=True)` leaves git's input and output to the tool (its stdout to
`stdout=`, if given, e.g. `sys.stderr` when the tool's stdout is for JSON), so the user sees its progress and summary, and can answer a prompt:

```python
git = Git("path/to/repo")
result = fetch(git, ["origin", "upstream"], prune=True, inherit_output=True)
result.refs  # None: stdout, stderr and refs are git's to print
```

It runs once, without `--porcelain`, whose refusal by a git older than 2.41 would reach the
user, and fetches several remotes as many at once as `fetch.parallel` says, so a `FakeGit` test
responds to `["fetch", "--no-recurse-submodules"]`. A failure, a rejection too, raises a plain
`GitError` (its `stderr` "", git's message having gone to the user).

`fetch` fetches no submodules, on any git: git takes no `--recurse-submodules` with
`--porcelain`, so it ignores `fetch.recurseSubmodules` (whose default fetches the submodule
commits a fetched superproject commit needs), and on older git `fetch` passes
`--no-recurse-submodules` to match. A tool that wants them runs `git submodule update`, or
fetches in each submodule.

`ls_remote` asks a remote what refs it has, with one `git ls-remote` (a remote each), and
raises GitError if git can't (e.g. it can't reach the remote):

```python
git = Git("path/to/repo")  # or a ReadOnlyGit
found = ls_remote(git, "origin", symrefs=True)  # every ref, and where HEAD points
found.refs  # {"HEAD": "<id>", "refs/heads/main": "<id>", ...}
found.symrefs  # {"HEAD": "refs/heads/main"}
# Branches that end with one of the patterns, at a "/" ("main" matches refs/heads/main).
ls_remote(git, "origin", ["refs/heads/main", "refs/heads/gone"], heads=True).refs
```

Config for it alone (e.g. a URL rewrite, `url.<base>.insteadOf`) goes in a client's `config`
(see "A client's settings"). A `FakeGit` test responds to `["ls-remote"]`.

`remote` gives the URLs git fetches each remote from and pushes it to, as git rewrites them
(`url.<base>.insteadOf`, and for pushes `pushInsteadOf`), from `git remote get-url --all`
and `get-url --push --all`: a process for each remote and kind of URL asked for, as git asks
one remote at a time (`git remote -v` lists them all at once, but only each remote's first
fetch URL).

```python
git = Git("path/to/repo")  # or a ReadOnlyGit
# By name, in order: RemoteUrls(fetch=("git@github.com:me/repo.git",), push=(...)), each push
# URL its pushurls, else its URLs. Two processes; [] gives {}, with none.
remote(git, ["origin"])["origin"].push
remote(git, push_urls=False)  # every remote's fetch URLs (push=()): 1 + 1 a remote
# Every remote's name, as `git remote` lists them, from that one process (URLs all ()).
names = list(remote(git, fetch_urls=False, push_urls=False))
```

git prints a URL a line each, as it is, so one with a newline in it reads as two. A remote named
that the repository's own config doesn't name raises GitError: git ignores one set only in the
global or system config, or by the client's `config` (or the environment's);
with no names and URLs to ask, such a remote, which `git remote` lists, is left out (asking
names alone keeps it). A `FakeGit` test responds to `["remote"]` (for the names) and
`["remote", "get-url"]`.

### Branches

`branch` runs one `git branch` on a `Git` (a `ReadOnlyGit` has none), in the mode it's given,
exactly one of `create`, `delete`, `move` and `set_upstream`: a name for a mode's simple case,
or an object with its options (a `CreateBranch` always: it says where the branch starts). `check_ref_format` says whether a name can be a branch's:

```python
from git_client import (
    CreateBranch,
    Git,
    MoveBranch,
    SetUpstream,
    branch,
    check_ref_format,
)

git = Git("path/to/repo")
branch(git, create="topic")  # CreateBranch("topic"): at Head(), HEAD's commit, as git
# At a start point; force=True moves an existing one. track: True follows the start point,
# False nothing, "inherit" the start point's upstream, None (the default) as
# branch.autoSetupMerge says; to follow the current branch, CurrentBranch() is the start
# point (Head() names a commit, not a branch: ValueError). switch and worktree_add take
# a CreateBranch (or a name) too.
branch(git, create=CreateBranch("mine", "origin/main", track=False))
branch(git, set_upstream=SetUpstream("mine", "origin/main"))  # branch.mine.remote and .merge
branch(git, set_upstream=SetUpstream("mine", None))  # no upstream (GitError if it has none)
branch(git, move=MoveBranch("mine", "ours"))  # with its config and reflog; force=True replaces
check_ref_format(git, "a..b")  # False, as git's check-ref-format --branch says; a ReadOnlyGit too
# One git for all of them: it deletes each it can (with its config), says why not of others.
# A name, names, or DeleteBranches(names, force=True): -D, even unmerged.
result = branch(git, delete=["topic", "ours", "missing"])
result.deleted  # {"topic": "<full id>", "ours": "<full id>"}: by name, what each pointed at
result.returncode, result.stderr  # 1 as some weren't deleted, and git's reasons
```

Names go to git after `--end-of-options`, so a name starting with `-` is a name, which git
refuses as a branch's. git decides what a valid name is and whether a branch can be deleted,
created, renamed or tracked, and `branch` raises GitError when it refuses (when deleting, only
for a failure not of a single branch, e.g. not a repository, as its result says which it
deleted). `check_ref_format` says no to a name git expands rather than takes as it is (`@{-1}`,
the branch checked out before), as git-stack checked with a second `check-ref-format`. A
`FakeGit` test responds to `["-c", "core.abbrev=no", "branch"]` for `delete`, with a line
`Deleted branch <name> (was <id>).` for each branch deleted, to `["branch"]` for the other
modes, and to `["check-ref-format", "--branch"]` with the name and exit status 0, or 128 for
no.

### Ref transactions

`update_ref` makes its changes, or none, at once. `ref_transaction` lets a tool decide
between git checking them and git making them, over one `git update-ref --stdin`:

```python
from git_client import (
    Git,
    ref_transaction,
)

git = Git("path/to/repo")
main, a = rev_parse(git, "main", "a")
with ref_transaction(git, message="publish") as transaction:  # message: for the reflogs
    transaction.update("refs/heads/a", main, a)  # to main, only if a is still at a
    transaction.verify("refs/heads/b", main)  # changes nothing, but only if b is at main
    transaction.verify("refs/heads/c", None)  # only if there's no c
    transaction.delete("refs/heads/old")  # wherever it is
    transaction.prepare()  # git checks every change and locks its ref: GitError if it can't
    ...  # nothing else can move those refs now: e.g. push, and commit only if that worked
    transaction.commit()  # or abort(); a block that ends without either makes no change
```

An `old` of None, for `update` and `delete`, is anywhere, and all zeros nowhere (the ref must
not exist yet). git checks refs and values (an object id, or any revision), and raises
GitError at `prepare` or `commit` if it can't make a change, as the `reference-transaction`
hook, which runs, can say too; after a GitError, the transaction takes nothing more. A value
that's empty or holds a NUL raises ValueError, as git would read it differently.
`deref=False` changes a symbolic ref itself, not the ref it points to. A `FakeGit` can't start
it.

Each step (start, `prepare`, `commit`, `abort`) has `timeout` seconds (the client's unless
given) for git to answer, past which git is stopped and `GitTimeoutError` raised. Stopping git
aborts what it hasn't committed, with two exceptions. On Windows, stopping git kills it, so a
transaction it had prepared leaves its refs' lock files (`<ref>.lock` in the git directory):
every later change to those refs fails until they're removed (elsewhere git removes them as it
stops). And stopped while committing, git may have made some changes and not others.

### Status and worktrees

`status` reads a worktree's status from one `git status --porcelain=v2 -z`, and `worktree_list`
lists a repository's worktrees from one `git worktree list --porcelain -z`. Both take a
`ReadOnlyGit`:

```python
reader = ReadOnlyGit("path/to/repo")
found = status(
    reader,
    untracked="all",  # git's --untracked-files: "no", "normal" or "all"; None: its config
    ignored="no",  # or "traditional" or "matching", as git's --ignored
    ignore_submodules=None,  # or "none", "untracked", "dirty" or "all"; None: its config
    renames=None,  # True or False: --renames or --no-renames; None: its config
    branch=True,  # also read where HEAD is, into found.branch
)
for entry in found.entries:  # paths from the worktree's top, as git gives them
    match entry:
        case Renamed():  # a Changed, with entry.original and entry.similarity
            entry.index, entry.worktree  # e.g. "R" and "."
        case Changed() | Unmerged():  # Unmerged: a conflict
            entry.index, entry.worktree, entry.submodule  # e.g. "." and "M", None
        case Untracked() | Ignored():
            entry.path
assert found.branch is not None
found.branch.head, found.branch.upstream  # "main", "origin/main"; None if detached, or none
found.branch.ahead_behind  # (0, 0); None without an upstream

for worktree in worktree_list(reader):  # the main one first
    worktree.path, worktree.head, worktree.branch  # branch: "refs/heads/main"; None if detached
    worktree.locked, worktree.prunable  # git's reason ("" if none), or None
```

git runs `status` with `--no-optional-locks`, so it doesn't refresh the index, as a plain `git
status` would, writing the stat information it found stale. That makes it a read, but a
repository whose index is stale pays for that at each call. A `ReadOnlyGit`'s
`-c core.fsmonitor=false` also keeps an fsmonitor from speeding it up; a `Git` keeps it.

A file's filter driver (`filter.<driver>.clean` or `.process`, the driver its attributes name)
is a program git runs to compare a file whose stat changed. A `Git`'s `status` runs them, as git
does, so it answers exactly. A `ReadOnlyGit`'s (a `Git`'s `read_only()` too), the client for a
repository the tool may not trust, runs none, nor does `in_progress` (whose answer doesn't
depend on them): it reads the config (in-process, or one `git config --list`) and turns each
driver it defines off with `-c`, and raises `GitError` for one whose name holds a `=`, which `-c`
can't name. A file such a driver changes (e.g. git-lfs's) is then compared as it is on disk, so
it may be reported modified where git wouldn't. Either client can choose: `filters=True` runs
them, `filters=False` turns them off. A submodule's own config isn't read: git's status of a
submodule (unless `ignore_submodules` is "dirty" or "all") still runs the drivers only it
defines.

A `FakeGit` test responds to `["--no-optional-locks", "status", "--porcelain=v2", "-z"]` (and
with `filters=False` to `["config", "--list"]`, b"" for no driver) and to `["worktree", "list",
"--porcelain", "-z"]` with git's output.

`worktree_add`, `worktree_remove` and `worktree_prune` are `git worktree`'s writes, one process
each, which take a `Git`:

```python
git = Git("path/to/repo")
# A path from the client's directory; a commit, or a branch, checked out there unless detach.
worktree_add(git, "../scratch", "main", detach=True)  # git runs the post-checkout hook
worktree_remove(git, "../scratch", force=True)  # even with changes (not if it's locked)
# A new branch checked out there: a CreateBranch (-b; -B with force), at its start point.
worktree_add(git, "../feature", create=CreateBranch("feature", "main"))
worktree_remove(git, "../feature")
worktree_prune(git)  # forget those git would prune, e.g. whose directory is gone
```

Each raises `GitError` for what git refuses (`UnknownRevisionError` for a commit that names
nothing), e.g. a branch checked out in another worktree, or changes without `force`. A failing
post-checkout hook makes `worktree_add` raise too, but git has added the worktree by then: the
caller removes it if it doesn't want it.

### Hooks and messages

`hook_run` runs one of the repository's hooks with one `git hook run`, and `stripspace` cleans a
message up as git does, with one `git stripspace`:

```python
git = Git("path/to/repo")
# Wherever git finds it (core.hooksPath, ...); none: success, unless ignore_missing=False.
result = hook_run(git, "commit-msg", "path/to/message", ignore_missing=True, env=None)
result.returncode, result.stderr  # its answer, and all it printed (git sends stdout there)
stripspace(git.read_only(), "Subject  \n\n\n# a comment\n", strip_comments=True)  # "Subject\n"
stripspace(git, "Subject\n; a comment\n", strip_comments=True, comment_char=";")
```

`hook_run` returns a hook's failure rather than raise: it's the hook's answer. It raises
`GitError` when git runs no hook and says why: without one and `ignore_missing=False`, or for a
name newer git doesn't know as a hook's. git's other failures (e.g. 2.36's outside a
repository) come back as a result, as their exit status can't be told from a hook's. A
`FakeGit` test responds to `["hook", "run"]`. `stripspace` takes the comment character from
core.commentChar unless given one; for `auto`, it takes "#" (only `git commit` chooses one from
the message). It reads nothing, so a `ReadOnlyGit` offers it.

### Porcelain writes

`switch`, `reset`, `merge`, `cherry_pick`, `revert`, `rebase`, `commit`, `restore`, `pull` and
`am` each run one git of that name, taking a `Git`, with typed switches, and return what it did,
read from the repository (see below), never from what git printed:

```python
git = Git("path/to/repo")
# Or create="topic" (at Head()), orphan="topic" (a branch with no commits), a target with
# detach=True, and force=True (throw away changes in the way). CreateBranch's force=True
# moves an existing branch (--force-create).
switch(git, create=CreateBranch("topic", "main", track=False))
# A Message gives its cleanup, as merge's message and tag's annotate take one: "verbatim"
# keeps the comment line.
new = commit(git, Message("Say why\n\n# kept\n", cleanup="verbatim"), allow_empty=True)
assert rev_parse(git, "HEAD") == [new]  # commit returns the new commit's id
commit(git, amend=Amend(no_edit=True), allow_empty=True)  # HEAD's message; True: a new one
(Path("path/to/repo") / "README.md").write_text("# Changed\n", encoding="utf-8")
commit(git, "Change the README", all=True)  # also allow_empty, no_verify; a bytes message
# goes on stdin as it is
# The new HEAD (None on a branch with no commits yet, as for orphan=). quiet: git prints nothing (switch, reset, merge,
# commit, pull), which shows only with inherit_output, as captured output is read only for errors.
main = switch(git, "main", quiet=True)
try:
    # The commits it made, oldest first. -x; several commits; ff, allow_empty.
    picked = cherry_pick(git, "topic", record_origin=True)
except ConflictError:  # it stopped: resolved by the user, or given up with abort()
    abort(git, "cherry-pick")  # or skip(git, "cherry-pick"): on to the next commit
# The new HEAD. Or "soft", "mixed" (the default), "keep", "merge".
assert reset(git, Ancestor("HEAD", 1), mode="hard") == main
# HEAD afterwards, and how: MergeKind.UP_TO_DATE, FAST_FORWARD or MERGE (pull's can be REBASE).
# ff="only": fast-forward, or fail; no_commit=True stops before committing (MERGE, HEAD as it
# was); rebase(..., apply=True) uses the apply backend.
result = merge(git, "topic", ff="no", message="Merge topic")
assert result.kind is MergeKind.MERGE and rev_parse(git, "HEAD") == [result.head]
revert(git, "topic")  # with git's message; edit=True (with inherit_output) opens the editor
# git's input and output the tool's (its stdout to sys.stderr, here), for git to show its
# progress and ask the user, as a shell would: then nothing is captured.
merge(git, "topic", inherit_output=True, stdout=sys.stderr)
# topic's commits that main lacks onto main~1, as `git rebase --onto main~1 main topic`.
# update_refs=True moves the branches in between too (git 2.38), False never, None: the config.
# rebase_merges=True recreates merges while retaining their branch points.
# False flattens them; None follows Git's configuration.
# A RebaseResult: HEAD, and the other branches it moved ({"refs/heads/b": "<id>", ...}).
assert rebase(git, "main", "topic", onto=Ancestor("main", 1), update_refs=False).moved_refs == {}
# Stop at a commit (a full id) for the user to change: an interactive rebase, the library's
# sequence editor marking it "edit". root=True: from the root (--root).
root_commit = rev_list(git, Revisions("HEAD"))[-1].id  # a line of commits: its oldest
rebase(git, None, CurrentBranch(), root=True, stop_at=[root_commit])
# What git takes implicitly is given, or a default of Head() (reset's commit, tag's target):
# a rebase's upstream and branch (git rebase alone is rebase(git, Upstream(CurrentBranch()),
# CurrentBranch()), with git's --fork-point), pull's source (pull(git, Upstream(CurrentBranch())): the current branch's
# upstream, git pull alone; or a remote and its branches, pull(git, "origin", ["main"])).
# CurrentBranch() raises DetachedHeadError, before git runs, where HEAD is detached.
try:
    switch(git, "topic")  # which git refuses: the rebase hasn't finished
except OperationInProgressError as error:
    assert error.operation == "rebase"  # or "merge", "cherry-pick", "revert" or "am"
# Each stopped operation goes on, is aborted or skipped through its own function, given an
# action: rebase(git, action="abort"), or sequence(git, "rebase", "abort"), which calls it;
# continue_(git, op), abort(git, op) and skip(git, op) are sequence with each action. Or as
# an object holding the client, whose methods call those functions, passing inherit_output,
# stdout and timeout, and going on, committer (and author and edit to a merge's and a
# revert's): StoppedRebase, StoppedCherryPick, StoppedRevert, StoppedMerge (no skip) and
# StoppedAm.
# Going on returns what the operation returns (a RebaseResult here); aborting, None.
if "rebase" in in_progress(git):
    StoppedRebase(git).abort()  # abort(git, "rebase"); continue_() and skip() too
restore(git, ["README.md"], source="HEAD")  # git restore: from a source, or None, the index
restore(git, ["README.md"], source=Head(), staged=True)  # the index alone; worktree=True: both
restore(git, ["README.md"], side="ours")  # an unmerged path's side, "ours" or "theirs"
```

Hooks run as they would from a shell (pre-commit, commit-msg, post-checkout, ...): only
`commit(no_verify=True)` skips pre-commit and commit-msg. No editor opens unless asked
(`merge` and `revert`'s `edit=True`, which for `action="continue"` edits the commit it
makes), whatever git's default for a terminal: going on with a stopped operation keeps the
message git prepared (GIT_EDITOR=":"); `commit` takes
its message, or, amending, keeps the commit's. Without `inherit_output`, git reads nothing,
so `edit=True` raises ValueError: an editor given no terminal (e.g. vim) would wait for one,
forever without a timeout.

The writes that make commits take who makes them, each a `Signature` with its date, as
`commit_tree` takes it (whole, whatever the environment says; ValueError for one with no
date), or git's own if None: `commit`, `merge` and `revert` an `author` and a `committer`;
`cherry_pick`, `rebase` and `am` a `committer`, as each commit keeps its author (or takes its
patch's); `pull` a `committer`, and an `author` for a merge commit (not with `rebase=True`);
and `sequence`, `continue_` and `skip` both, for the commits going on makes (an `author` only
for a merge or a revert; an abort, which makes none, takes neither). They reach hooks as
git's variables for them (`GIT_AUTHOR_NAME`, ...). `commit(git, "m", author=Signature("Ann",
"ann@example.com", datetime.now().astimezone()))`. Amending, git keeps the amended commit's
author unless one is given, which replaces it (`--reset-author`).

What a write returns is read from the repository, with the library's own reads, in-process
where libgit2 answers (see "Backends"), so it's the same whatever the backend, and whether or
not git's output is captured: HEAD (`rev_parse`) after `commit`, `reset` and `switch`; before
and after `merge` (and what it merges), to tell the `MergeKind`, with `no_commit` also whether
HEAD has the commit where it didn't move (`merge_base`); before `cherry_pick`, `revert` and
`am`, and after, walking back from HEAD (`HEAD~0`, `HEAD~1`, ...) to it; for `rebase`, the
branches before (unless `update_refs=False`), and HEAD, those branches and, if one moved,
HEAD's branch after; and for `pull`, HEAD before, and HEAD, FETCH_HEAD (the commit it merged)
and HEAD's parent after, in one `git cat-file --batch-check` whatever the backend, as only git
reads FETCH_HEAD, and where HEAD is that commit, whether it has HEAD before (`merge_base`). A
commit merged or pulled is peeled to its commit (an annotated tag's). `restore` returns
nothing. A stopped operation's `continue_` and `skip` return what the operation does (a merge's
continue, kind MERGE), read the same way, and `abort` None, reading nothing. A write that
raises reads nothing after git.

`switch` passes its arguments to git as they are, and git decides what they mean: a target
that names no branch but a remote's (`origin/feat` for `"feat"`) makes git create that branch
tracking it (`checkout.guess`), `track` without `create` creates a branch from the remote
branch named, and `start_point` without `create`, or `detach` with it, are usage errors. A
target that's also a tag's name has git warn that it's ambiguous, though switch takes only a
branch: `warn_ambiguous_refs=False` turns that warning off for the call
(`-c core.warnAmbiguousRefs=false`).

A stopped operation's object (`StoppedRebase(git)`, ...) is a handle, not a check: making one
reads nothing, and its methods raise as their functions do, a plain `GitError` if no such
operation is in progress. `rebase_in_progress` and the like give the one in progress (see
"Operations in progress").

A failure raises `GitError`, a hook's refusal too, and a conflict that stops a
merge, cherry-pick, revert or rebase (git's exit status 1) raises `ConflictError`, the stopped
operation left for the user or for `abort` and `skip`. With captured output, that's from what
git says (a `CONFLICT (` line); with `inherit_output`, whose output the library doesn't see,
from exit status 1 and unmerged paths in the index, asked with one more git after such a failure
(`ls-files --unmerged -z -- :/`; so a rebase refused for unmerged paths already in the index
raises it too), and every other failure is a plain `GitError` with no `stderr`. So with
`inherit_output`, a conflict `rerere.autoUpdate` resolved and staged (git still stops, but
leaves no unmerged path) is a plain `GitError`, where captured output raises `ConflictError`. A
cherry-pick stopped by a commit that makes no change (it was empty, without `allow_empty`, or
HEAD has its change already) raises `EmptyCherryPickError`, with captured output, as does
`commit` in it (but not in a rebase stopped on an empty commit, which git says to skip with `git
rebase --skip`: a plain `GitError`). Any other stop
that isn't a conflict (e.g. a revert that makes no change, or a pick of several commits stopped
partway by an untracked file) is a plain `GitError`, the operation still in progress.
`abort` and `skip` with nothing to abort or skip raise a plain `GitError`.

A write git refuses to start because an earlier merge, cherry-pick, revert, rebase or `git am`
hasn't finished (exit status 128) raises `OperationInProgressError`, whose `operation` (an
`Operation`) is the one git names: `"merge"`, `"cherry-pick"`, `"revert"`, `"rebase"` or
`"am"`, for the tool to tell the user to `--continue` or `--abort` it. A write refused for unmerged
paths (exit status 128) raises `UnmergedPathsError` instead: a stopped operation leaves them,
but so does something that's no operation (e.g. `git stash pop`'s conflict), so there may be
nothing to continue or abort, only paths to resolve and add, or reset. A tool can attempt the
write and catch these rather than look for an operation itself, but only where git refuses,
which isn't everywhere (git 2.36 to 2.56):

- `switch` refuses during any of them (during a bisect, it only warns).
- `rebase` refuses during a rebase or `git am`, but during a merge, cherry-pick or revert only
  for unmerged paths or staged changes, as a plain `GitError` (exit status 1; see above for
  `inherit_output`).
- `merge` refuses an unfinished merge or cherry-pick, or unmerged paths. It goes ahead in a
  rebase that stopped to edit a commit, or whose conflict is resolved; in a revert whose
  conflict is resolved, it refuses the staged changes, a plain `GitError`.
- `cherry_pick` and `revert` refuse unmerged paths, and, given several commits, a stopped
  cherry-pick or revert of several. Otherwise they go ahead: in a rebase stopped to edit, say,
  or refuse staged changes, a plain `GitError`.
- `commit` concludes a stopped merge, cherry-pick, revert or rebase, refusing only unmerged
  paths; with `amend`, it refuses an unfinished merge or cherry-pick.
- `reset` refuses an unfinished merge or unmerged paths with mode `"soft"` or `"keep"`, never
  with the others, saying "in the middle of a merge" of both, so it's a plain `GitError`.

With `inherit_output`, git's message goes to the tool's stderr, which the library doesn't read:
a refusal is a plain `GitError`.

Each revision is a `Rev` (see "Revisions"): a str that isn't only a name, e.g. one starting
with `-`, raises ValueError, starting no git. A `FakeGit` test responds to the command's name
(e.g. `["merge"]`; `["-c", "rebase.updateRefs=false", "rebase"]` for `update_refs=False`), and
to an `inherit_output` stop of a merge, cherry-pick, revert, rebase or skip (exit status 1)
also to `["ls-files", "--unmerged", "-z", "--", ":/"]`, whose stdout, empty or not, says
whether it was a conflict. A `FakeGit` reads through git (`Backend.GIT`), so it responds to the
reads above too: each `rev_parse` of names is `["cat-file", "--batch-check"]` (see `rev_parse`;
`respond(..., once=True)` gives the answer before git runs, a later response the one after);
`merge` asks `HEAD` and its commit (`<commit>^{commit}`) before and `HEAD` after; `cherry_pick`
and `revert` `HEAD` before and `HEAD~0` to `HEAD~<n>` after, for n commits (going on, and `am`,
`HEAD~0` to `HEAD~7`, then `HEAD~8` to `HEAD~23`, and so on, until HEAD before is among them);
`rebase` `["for-each-ref"]` (unless `update_refs=False`), then `HEAD` and each branch, and,
where one moved, `["rev-parse", "--verify", "--quiet", "--symbolic-full-name", "HEAD"]`;
`merge(no_commit=True)` `["merge-base", "--is-ancestor"]` where HEAD didn't move; and `pull`
`HEAD` before and `HEAD`, `FETCH_HEAD^{commit}` and `HEAD^` after (and `["merge-base",
"--is-ancestor"]` where HEAD is the commit pulled). Not supported: `commit`'s signing and
paths, `reset`'s paths, `merge`'s `--squash` and several commits, `rebase`'s `--exec` and other
interactive edits, and the operations' `--continue`.

### Operations in progress

Three ways to ask what a worktree is in the middle of. `rebase_in_progress`, `am_in_progress`,
`merge_in_progress`, `revert_in_progress`, `cherry_pick_in_progress` and `bisect_in_progress` each
give that one operation if it's in progress, as git status would say, as its object (a
`StoppedRebase`, ..., a `Bisect`: see "Porcelain writes"), holding the client to go on with it or
abort it, or None; from libgit2, in-process, wherever libgit2 can tell as git would. libgit2 gives
one state at a time, looking for a rebase, `git am`, merge, revert, cherry-pick and bisect in that
order, so it can't say whether an operation it looks for earlier is in progress too; and it doesn't
read git's sequencer state, which alone can record a cherry-pick or revert, so `revert_in_progress`
and `cherry_pick_in_progress` are in-process only where libgit2 sees one of the two stopped. There,
and where git knows no worktree (a bare repository, or from in the git directory), these take one
`git status` (`Backend.LIBGIT2` raises `NeedsGitError`). `in_progress` asks git, with one `git
status` (in English, its long format), and gives the set of operations it says are in progress: it
sees every state git records, at the cost of a `git status`. `repository_state` gives libgit2's own
answer, in-process, one `RepositoryState`, with libgit2's names. Each takes a `ReadOnlyGit` (or a
`Git`). The objects the `*_in_progress` give hold the client given, and are generic over it
(`StoppedRebase[ReadOnlyGit]`): one holding a `ReadOnlyGit` says what's stopped, but only one
holding a `Git` (or a subclass: a tool's own, a `FakeGit`) goes on with it or aborts it. Its methods
take a `self` holding a `Git`, so a type checker refuses them on the other, and they raise
`TypeError` there at runtime:

```python
reader = ReadOnlyGit("path/to/repo")
# NONE, MERGE, REVERT, REVERT_SEQUENCE, CHERRYPICK, CHERRYPICK_SEQUENCE, BISECT, REBASE,
# REBASE_INTERACTIVE, REBASE_MERGE, APPLY_MAILBOX or APPLY_MAILBOX_OR_REBASE.
assert repository_state(reader) == RepositoryState.NONE
# Of "merge", "cherry-pick", "revert", "rebase", "am" and "bisect".
assert in_progress(reader) == frozenset()
assert rebase_in_progress(reader) is None  # in-process here
# Or, during a rebase, its StoppedRebase, e.g. to abort it, holding a Git:
if stopped := rebase_in_progress(Git("path/to/repo")):
    stopped.branch()  # the branch it rebases ("feat"), or None for a detached HEAD
    stopped.abort()
```

A `StoppedRebase`'s `branch()` is the branch it rebases (one `git branch`, which says so of
HEAD). git says nothing of the other branches a rebase with `--update-refs` will move.

Each worktree has its own: an operation stopped in one isn't seen from another. Outside a
repository, each raises `NotARepositoryError`; in a bare repository, `repository_state` says
NONE, and `git status`, which needs a worktree, raises `GitError` (as `in_progress` and the
`*_in_progress` do).

What each says of each stopped state, with git 2.36 to 2.56:

| Stopped                                         | repository_state    | in_progress            |
|-------------------------------------------------|---------------------|------------------------|
| merge: conflict, or `--no-commit` (or detached) | MERGE               | merge                  |
| cherry-pick of one commit: conflict             | CHERRYPICK          | cherry-pick            |
| cherry-pick of several: conflict                | CHERRYPICK_SEQUENCE | cherry-pick            |
| cherry-pick of several: a file in the way       | NONE                | cherry-pick            |
| cherry-pick of several: conflict, `git commit`  | NONE                | cherry-pick            |
| revert of one commit: conflict                  | REVERT              | revert                 |
| revert of several: conflict                     | REVERT_SEQUENCE     | revert                 |
| revert of several: a file in the way            | NONE                | revert                 |
| rebase: conflict, edit, or a failed `exec`      | REBASE_INTERACTIVE  | rebase                 |
| rebase with `--apply`: conflict                 | REBASE              | rebase                 |
| `rebase --rebase-merges`: conflict at a merge   | REBASE_INTERACTIVE  | rebase, merge          |
| `git am`: conflict                              | APPLY_MAILBOX       | am                     |
| bisect                                          | BISECT              | bisect                 |
| bisect, and a merge stopped on a conflict       | MERGE               | bisect, merge          |

"A file in the way" is an untracked file, or a change to a tracked one, that stops the first
commit before anything changes; "`git commit`", the conflict resolved and committed with `git
commit` rather than `--continue`. Either way git keeps the operation in its sequencer state
alone, and libgit2, which sees a cherry-pick or revert only while its CHERRY_PICK_HEAD or
REVERT_HEAD exists, misses it. libgit2 also gives one state at a time. Not states git records,
so neither says anything: `merge --squash` and `cherry-pick -n` on a conflict, and a cherry-pick
of one commit refused for a file in the way (it changes nothing, and leaves nothing to
continue).

So where those gaps don't matter, `repository_state` costs nothing; where they do (e.g. after a
cherry-pick of several commits that failed), `in_progress` is the one git agrees
with. `repository_state` reads the repository the client's `git_dir` (or the environment's
GIT_DIR) names, as git does (a relative one from the client's directory), and raises ValueError
for a client's `work_tree`, or GIT_COMMON_DIR or GIT_WORK_TREE in the environment, which would
point git elsewhere than libgit2. It raises
`GitError` for a repository libgit2 can't open (reftable or SHA-256), where `in_progress`
works. It reads the repository on disk even for a `FakeGit`, which fakes git's output alone:
give the `FakeGit` the directory of a real one.
`in_progress` raises `GitError` for a line of git's that says something is in
progress that it doesn't know, rather than say nothing is. A `FakeGit` test responds to
`["config", "--list"]` (see "Status and worktrees") and to `["-c",
"status.displayCommentPrefix=false"]` (the start of its arguments) with git's output, e.g. `"On
branch main\nYou have unmerged paths.\n"`.

### Stash, replacements, submodules, patches and packs

A function for each of these git commands, named after it, one process each:

```python
from git_client import (
    Ancestor,
    Git,
    Revisions,
    bisect_start,
    format_patch,
    pack_refs,
    repack,
    stash_create,
)

git = Git("path/to/repo")
snapshot = stash_create(git)  # the worktree as a stash commit, changing nothing; None if clean
# stash_push(git, include_untracked=False, message=None) and stash_pop(git, index=False) too
# Oldest first, as `am` takes them.
mailbox = format_patch(git, Revisions("HEAD", Ancestor("HEAD", 1)))
# am(git, mailbox) applies them; a patch that doesn't apply raises, leaving the am in progress
pack_refs(git, all=True)
repack(git, all=True, delete=True)
# A Bisect, whose methods each return a BisectStep, what git said: next, the commit it
# checked out to test; first_bad, once found; candidates, with only skipped commits left; or
# bad_merge_base, a merge base marked bad (the bug was fixed, not introduced, after it).
bisect = bisect_start(git)  # no bad or good commit yet: git waits (an empty first_step)
bisect.bad()  # at Head(); its good(*commits), bad(commit), skip(*commits) each give the step
step = bisect.good(Ancestor("HEAD", 1))  # first_bad: HEAD, unless HEAD is a merge (then a next)
bisect.reset()  # back where it started (not HEAD); reset(commit) checks that out
```

`replace(git, original, replacement, force=False)` and `replace_delete(git, originals)`
(many in one) write `refs/replace/`; `submodule_add(git, url, path)` adds a submodule (a
`file://` URL needs `protocol.file.allow` in the client's config); `worktree_lock(git, path,
reason=None)` locks a linked worktree; and `verify_pack(git, indexes)` checks packs, giving
each one's objects as `PackedObject`s (id, type, size, size in the pack, offset, and a delta's
depth and base). `format_patch` reads a lone revision as `git rev-list` does, its whole
history (`--root`), not "since that commit" as `git format-patch <commit>` would, and leaves
the user's `format.*` config out (no cover letter, signature, extra headers or base, whatever
it says).

`bisect_start(git, bad=None, good=())` starts a bisect: given no commit, as above, git waits
to be told; given a bad one and good ones, it checks out a commit to test, the `Bisect`'s
`first_step` (or names the first bad commit, if they're adjacent). `bisect_good`,
`bisect_bad`, `bisect_skip` and `bisect_reset` are its steps, each one `git bisect` (`good`
and `skip` take many commits in it, and one at least: `Head()` for the one checked out, which
git marks given none), which the `Bisect`'s methods call. Making a `Bisect`
reads nothing: `Bisect(git)` is the one in progress (`in_progress` says whether
one is), with an empty `first_step`. Without one in progress, `bisect_reset` does nothing, as
git does. Each step is read from what git prints for people, in English (as git 2.36 to 2.56
print it); each commit is a `Rev`, and a str starting with `-` raises ValueError, as `git
bisect` would read it as an option.

### Caching

By default, a client asks Git for repository metadata on each call. Pass `cache=GitCache()`
to reuse `prefix()`, `cdup()`, `object_id_length()`, and `rev_parse`'s `git_path`, `git_dir`,
`git_common_dir` and `show_toplevel`. A cache miss can fill in other metadata in the same `git
rev-parse`.

```python
from git_client import (
    Git,
    GitCache,
)

cache = GitCache()
git = Git("path/to/repo", cache=cache)
git.prefix()  # asks Git and caches the metadata
git.read_only().object_id_length()  # uses the same cache
cache.clear()  # invalidate all clients sharing the cache
```

A cache keeps answers until it is cleared or discarded. A long-lived service can make a
fresh cache for each refresh and share it across the clients used during that refresh.
`GitCache.clear()` or `git.forget()` invalidates it during the refresh if a repository
or worktree moves. Entries are separated by the Git program, directory, and client
environment. Keep the process environment stable for the cache's lifetime.

`read_only()` and shallow copies share the cache. An explicit `object_id_length=` always
takes precedence over cached data.

A client can't be pickled or deep-copied: both raise `TypeError`, since it holds a lock and
the git processes it has in flight, and neither of those crosses. A shallow copy is fine, and
shares them, as `read_only()` does. Every client is thread-safe, so share one across threads
as it is; in another process, make one of the same arguments.

### Reading only

A tool that only reads can show that it does with a `ReadOnlyGit`, which takes the same
arguments as `Git` and offers the library's fixed read operations: `var`, `prefix()`, `cdup()`
and `object_id_length()`, and the functions that take one: `rev_parse`, `for_each_ref`,
`config_list`, `config_get`, `config_get_colorbool`, `stripspace`, `rev_list`, `reflog`,
`diff_tree`, `patch_id`, `ls_tree`, `status`, `worktree_list`, `repository_state`,
`in_progress`, the `*_in_progress` of each operation, and `CatFile`. The functions that
write take a `Git`, so a type checker flags a write given a `ReadOnlyGit`, and neither client
runs a command line of the caller's: the library doesn't try to tell from a command line
whether git would write (that's git's to decide, and it has no read-only mode to ask), it
just doesn't take one. `Git` extends it, so a function that only reads takes a
`ReadOnlyGit` and is given either.

```python
reader = ReadOnlyGit("path/to/repo", env_var="MY_TOOL_GIT")
rev_parse(reader, "HEAD")
for_each_ref(reader, "refs/heads/")
with CatFile(reader) as cat_file:
    cat_file.resolve(Upstream("main"))
```

A tool with a `Git` for the commands that write gives the paths that only read its
`read_only()`: a `ReadOnlyGit` (not a `Git`) with the client's settings as they are then,
which shares what git told the client about where things are (`prefix()`, `cdup()`,
`object_id_length()`, and `rev_parse`'s `git_path`, `git_dir` and `git_common_dir`; see
"Caching"). To time or count every process a client starts, the library's reads' too, give
it a `PerformanceRecorder` (see "Performance"), which its `read_only()` shares.

```python
git = Git("path/to/repo")
for_each_ref(git.read_only(), "refs/heads/")
```

A `ReadOnlyGit`'s git gets `GIT_NO_LAZY_FETCH=1`, so in a partial clone a missing object isn't
fetched (git before 2.45 ignores it, but for the security releases 2.39.4 to 2.44.1):
`rev_parse` and `CatFile` take it as a name that names nothing (None, and `verify` and `read`
raise `UnknownRevisionError`). It also gets `-c core.fsmonitor=false` before each command but
`config --list`, so no `core.fsmonitor` hook runs as git reads the index for a name such as `:path`.
Its diffs and `blame` run no textconv (the program a `diff.<driver>.textconv` names), nor an
external diff, and its `status` runs no filter driver's program (see "Status and worktrees"),
but for a submodule's own; `ls_remote` runs what the config names to reach a remote (e.g.
`core.sshCommand`; see `docs/issues.md`).
They keep its reads from writing; they aren't a promise that git writes nothing: the tool's
environment reaches git as it is (e.g. `GIT_TRACE*`, which write where they name).

#### Backends: libgit2 or git

A client's `backend` says what answers its reads. By default, `Backend.SMART`, libgit2 answers
in-process wherever it answers as git does, and where it wouldn't (a case the library detects:
replace refs, a shallow or partial clone, SHA-256, reftable, an environment libgit2 can't be
given) or the call uses syntax libgit2 reads unlike git (e.g. `@{push}`), git answers
instead, one process for the call. Each read's docstring says what it costs. `Backend.GIT` runs git
for every read, as a `FakeGit` does; `Backend.LIBGIT2` never falls back, raising `NeedsGitError`
(saying why) where libgit2 can't answer as git would, so a tool sees every such place. A read, or
a mode of one, with no libgit2 path yet (e.g. `merge_base`'s `fork_point`) runs git whatever the
backend. Writes are git processes whatever it says, but one: libgit2 sets and unsets keys of the
repository's own config (`Git.write_configs`, no `file` or scope but `local`) where it writes
them as git does; where it wouldn't (a key with several values, an include in the file, a key
or value the two take or write differently, the file's permissions not libgit2's, a symbolic
link, its lock held, an environment libgit2 can't be given), `git config` makes the change
(`Backend.LIBGIT2` raises `NeedsGitError`). Adds, section renames and writes to another file or
scope are `git config`'s whatever the backend. From a linked worktree, finding the file takes
one `git rev-parse` per call (pygit2 gives no common directory).

```python
from git_client import Backend, NeedsGitError, Push, Upstream

git = Git("path/to/repo")  # Backend.SMART
rev_parse(git, "HEAD", Upstream("main"))  # in-process
rev_parse(git, Push("main"))  # one git process: libgit2 doesn't read @{push} as git does
strict = Git("path/to/repo", backend=Backend.LIBGIT2)
try:
    rev_parse(strict, Push("main"))
except NeedsGitError as error:
    print(error.reason)  # "libgit2 doesn't read 'main@{push}' as git does"
```

So far libgit2 answers `rev_parse` (names of refs and ids, `@`, `@{u}`, `@{<n>}` of HEAD, `^`, `~`,
`^{<type>}` and `<rev>:<path>`; full ref names; the git directory, the common one where there are no
linked worktrees, and the worktree's top where no worktree's own config sets `core.worktree`; but
not `git_path`), `CatFile` (names in that syntax that git warns nothing of), `merge_base`
(`is_ancestor`, `independent`, and two commits where one is the other's ancestor or they share no
history; not `fork_point`, `octopus` or more commits), the walks of `rev_list(count=True)`,
`diff_tree` and `patch_id` (one include, a revision, and any excludes, in git's default order,
maybe `first_parent` and `merges`: not `topo_order`, more includes, a `SymmetricDifference`, or a
filter by date, author or path; where a commit is dated before its parent, git's walk stops
excluding by a heuristic libgit2 applies a little differently, accepted as insignificant),
`ls_tree` without paths, `config_list`, and `config_get` without a type (a config that includes others, or
sets `extensions.worktreeConfig`, is git's), and `object_id_length()` (a SHA-256 repository's is
git's); the rest is git's (e.g. FETCH_HEAD, `@{push}`, and
`reflog` and `worktree_list` so far). It reads `foo` as a ref even where a lowercase file `.git/foo`
exists, which git would read first: a difference accepted as insignificant. With `Backend.LIBGIT2`,
`NeedsGitError` also comes where libgit2 finds nothing and git may (`@{u}` of a branch with no
upstream, `@{<n>}` past the reflog's start), and outside a repository. In-process answers aren't
kept in a `GitCache`, but for `object_id_length()`'s, and what one holds is used first. Once a `CatFile` starts its process, that
answers every request after it, until it closes or exits. A `CatFile` looks for replace refs once,
as its process reads them once: a replace ref made after its first in-process answer is seen once
it's closed. Each in-process read opens the repository afresh (once for all of a call's names), so
it sees what git wrote before it. libgit2 reads only the process's environment, and `HOME`,
`XDG_CONFIG_HOME` and the like once, as it starts: a client whose settings set a variable that
changes what git reads (`GIT_DIR`, `GIT_CONFIG_GLOBAL`, `HOME`, ...), or a process whose `HOME`
changed since, has git answer. The library notes `HOME` as its first in-process read starts: if the
tool imported `pygit2` itself and changed `HOME` before that, the change goes unseen. A timeout
bounds git processes only. In-process reads start no process; `git_calls` sees each git process,
fallbacks included, and a `PerformanceRecorder` each read.

### Performance recording

Give a `Git` or `ReadOnlyGit` a `PerformanceRecorder` to collect a timeline in memory.
Share it with other clients to include work across repositories or threads. `read_only()`
carries the recorder forward.

```python
from git_client import (
    Git,
    PerformanceRecorder,
)

recording = PerformanceRecorder()
git = Git("path/to/repo", performance=recording)
reader = git.read_only()
rev_parse(reader, "HEAD")
status(git)

for event in recording.events:
    if event.end is not None:
        print(event.kind, event.name, event.end - event.start)
```

Each snapshot is ordered by start time. Timestamps are in monotonic seconds on the same
clock as `time.monotonic()`. Events include the recording thread ID. The default timeline covers:

- `read` records a public typed read that consults Git or pygit2. Cache hits and
  other answers computed entirely in memory produce no events. A read that invokes Git also
  produces separate subprocess or CatFile work events.
- `process` records a Git launch with its command arguments and PID. A failed launch has
  no PID. The end time and return code are filled in when the client observes its exit,
  such as by waiting or polling. Subprocess input, output and environment data are excluded.
- `process_work` records CatFile's request, content transfer and shutdown intervals. Use
  these intervals for CatFile wall time, since its persistent process can wait idle between
  requests.

Use `PerformanceRecorder(detailed=True)` to include these additional spans:

- `plan` records inclusive execution, graph ordering and client binding, expansion,
  validation, actual round selection, schedule prediction, and report calculation.
- `callback` measures the Map callback, before any returned nodes are expanded.
- `native` measures libgit2 attempts, including attempts that fall back to Git.
  A native attempt can contain a subprocess probe.

To compare categories, subtract the union of nested work intervals from the enclosing
category on the same thread. When reporting wall time across threads, use the union
of occupied intervals or report overlapping time separately.

Count process events with a PID to count Git launches. When totaling elapsed time, take the
union of intervals so overlapping processes or a read and its subprocess count the shared
time once. Copies of a client within a process share its recorder. Unpickling one starts
with an empty recorder.

### Plans

A `Plan` runs many typed operations in as few git processes as it can, and gives what running
them one at a time, in the order they were added, would give. A tool adds nodes, each a typed
function's call as an object (`RevParse("main")` for `rev_parse(git, "main")`), then runs them
with `execute()`. The nodes are in `git_client.plan`; `git_client` exports `Plan` and what a
caller catches or reads of one (`ExecutionException`, `PlanState`, `PlanError`,
`NotExecuted`, `OperationStopped`, `ConflictingPushes`, `CostReport`). Some nodes have names
that mean something else in `git_client` (`ConfigValue`, `Push`, `Reflog`, `IsAncestor`,
`ForkPoint`, `Merge`, `Commit`, `Status`, `InProgress`, `RepositoryState`): import them from
`git_client.plan`.

```python
from git_client import ConfigSet, Git
from git_client.plan import ConfigValue, Plan, WriteConfig

with Plan(Git("path/to/repo")) as plan:
    # Keys as git config --get takes them, None if not set. A round's ConfigValues are one
    # config_list: in-process under Backend.SMART, one git under Backend.GIT.
    remote = plan.add(ConfigValue("branch.main.remote"))
    # Read as a type (config_get(type=...)): one git a type, whatever the backend.
    sign = plan.add(ConfigValue("commit.gpgsign").as_bool())
    # A write (one git config each), then a read that sees it: the reads above run first.
    plan.add(WriteConfig(ConfigSet("example.key", "value")))
    written = plan.add(ConfigValue("example.key"))
    plan.execute()
    print(remote.get(), sign.get(), written.get())  # origin False value
```

**Nodes are futures.** `plan.add(node)` gives the node back; once the plan has run it, `get()`
gives its result (before then, or if it failed, it raises `NotExecuted`, chained from its
error), and `done` and `error` say which. A node's arguments may be other nodes, whose results
aren't known yet, and `Map(fn, *nodes)` computes a value in Python from theirs: the plan runs
a node after the nodes it reads.

**A node belongs to one plan.** `plan.add(node)` claims the node, and everything it reads, and
an `ErrorBoundary`'s body: giving any of them to a second plan raises a `PlanError`. A plan
resumes its own nodes within its run, so a node another plan had answered would be a barrier it
never asked again, handing back the first plan's answer as its own, and one another plan had
failed would simply be run a second time. Build a fresh node for each plan's reads — two equal
nodes of one class are one group, so there's nothing to gain by sharing one — and pass
`Value(node.get())` to carry an answer from one plan to the next. A `Value` runs in no plan and
passes freely between them. Note that `add` claims whether or not the plan ever runs, and
there's no way to release a node: a plan built and abandoned leaves its nodes unusable.

**Conditions and loops.** A `Map`'s function may return a node, or a list (or tuple) of nodes,
`[]` for none: the plan adds them in the Map's place, runs them with the rest (batched with
their round's nodes of their kind), and the Map's result is that node's, or a list of theirs;
one that fails fails the Map. So a node can depend on what a read found, and a Map that
returns another Map loops (ending with a `Value`). Until a Map has run, what it adds isn't
known: by default it may add only reads, so reads after it may still run before it, and writes
wait for it (a write it adds fails, before it runs); `Map(fn, ..., adds_writes=True)` may add
any node, and nothing that reads or writes runs before it.

```python
from git_client import CommitPatches, Git, Revisions
from git_client.plan import IsAncestor, Map, PatchId, Plan, Value


def patches_unless_landed(landed: bool, branch: str) -> list[PatchId]:
    # A read to add where the branch hasn't landed on main, none where it has.
    return [] if landed else [PatchId(CommitPatches(Revisions(branch, exclude="main")))]


plan = Plan(Git("path/to/repo"))
patches = [
    plan.add(Map(patches_unless_landed, IsAncestor(branch, "main"), Value(branch)))
    for branch in ("a", "b")
]
print(plan)
# Prints:
# Plan (predicted)
#   IsAncestor a main
#   IsAncestor b main
#   Map patches_unless_landed(<IsAncestor a main>, a)  (it may add reads)
#   Map patches_unless_landed(<IsAncestor b main>, b)  (it may add reads)
plan.execute()
# The PatchIds the Maps add, of the branches that haven't landed, run as one git patch-id;
# print(plan) shows each beneath its Map ("Map patches_unless_landed(False, b): 1 node: ok").
print([len(node.get()) for node in patches])  # [0, 0]: both have landed
```

**How it saves processes.** Each node declares what it reads and writes (refs, config, the
worktree, objects, ...). A node runs before its place in the order only where no node before
it that hasn't run writes what it reads, or touches what it writes: so reads run as early as
they can, and a round's nodes of one kind that git can batch run as one git (a round's
`RevParse`s as one `rev_parse`, its `UpdateRef`s as one `git update-ref`, its pushes to one
remote as one `git push`), or in-process where libgit2 answers (see "Backends"). Writes that
git can't batch, the porcelain's, run one git each, in order, with their hooks. A write that
must wait for a node it doesn't read takes `after=[node]`; `plan.sequence(a, b, c)` adds
writes each after the one before. `Plan(git, optimize=False)` runs every node alone, in
order: the same results, in more processes.

`Plan(git, restore_checkout=True)` attempts to restore the checkout of the plan's Git
client after each real execution, including on failure. It returns to the starting
branch at its current tip, or to the starting commit if HEAD was detached. Restoration
uses an ordinary switch when needed. If execution and restoration both fail, an
exception group carries both failures. Plan results describe the nodes as they ran.
When retrying a failed plan, reestablish the checkout the pending nodes expect if they
depend on a switch that already ran.

```python
from git_client import Git, Upstream
from git_client.plan import ForEachRef, Plan, Push, RevParse, SymbolicRef

with Plan(Git("path/to/repo")) as plan:
    # A round's names are one rev_parse (in-process under Backend.SMART).
    tip = plan.add(RevParse("main"))
    current = plan.add(RevParse("HEAD", symbolic_full_name=True))
    upstream = plan.add(RevParse(Upstream("main"), symbolic_full_name=True))
    # A round's lists with the same filters are one for-each-ref, each given its patterns'.
    branches = plan.add(ForEachRef("refs/heads/", track=True))
    merged = plan.add(ForEachRef("refs/heads/", merged="main"))
    # As git symbolic-ref reads it: None if not symbolic.
    default = plan.add(SymbolicRef("refs/remotes/origin/HEAD", short=True))
    # A round's pushes to one remote are one git push, each branch done or failed alone
    # (atomic=True: all or nothing). Its result: the ref it left at the remote (pushed), what
    # git reported of that ref at each URL (destinations), and the whole push's report (result).
    pushes = [plan.add(Push("origin", name)) for name in ("a", "b")]
    plan.execute()
    print(current.get(), list(branches.get()))  # refs/heads/main ['refs/heads/a', ...]
    print([p.get().pushed for p in pushes])
    # Prints:
    # ['refs/heads/a', 'refs/heads/b']
```

**Failures.** A read that fails (a read node, or a `Map`) fails alone: the nodes that need its
result (as an argument, `after=` it, or through a `Map`) don't run, and every other node runs
as it would without it, writes too, though in program order a raising read would have stopped
the program before them. So a read of each of many branches, one of them gone, still answers
for the others. A write that fails halts the plan: nothing more starts; so does a `PlanError`,
a bug in the plan itself. Either way, as the run ends `execute()` raises `ExecutionException`,
chained from the error of the first node that failed in order (`node`), with where the plan
stands (`state`, a `PlanState`: what `ran`, `failed`,
didn't run, `not_run`, or was `interrupted`, and what ran that can't be undone,
`irreversible`, e.g. a push); `plan.state()` says the same at any time, and `str(plan)` shows
each node left as `not run, needs <the read>`. Nodes git ran as one
fail together where git fails them together. A write git stops part-way (a conflict in a
rebase, merge, cherry-pick or revert) fails with `OperationStopped`, whose `stopped` is the
operation, left for the caller to go on with or abort. A Ctrl-C stops the gits the plan runs,
and leaves their nodes `interrupted`: what they did is unknown. Two pushes of one branch that
differ, with nothing between them that could change it, raise `ConflictingPushes` before
anything runs.

**One run.** A plan runs for real once: a second `execute()` raises a `PlanError`, and so does
a dry run after a real one. Resuming a plan was what assumed nobody else had written the
repository meanwhile, and it ran what was left as if nothing had changed since. Build the plan
you want, run it, and make a fresh plan of fresh nodes for whatever is left; to have a failure
tried again in the one run, name the errors with a `Retry`. Dry runs don't count: dry-run as
often as you like, adding nodes between, before the one real run. A plan still assumes nobody
else writes the repository while it runs (a tool holds a lock), and nothing tells it whether an
interrupted write landed: `state.interrupted` and `state.irreversible` say what to look at.

```python
from git_client import CreateBranch, CurrentBranch, Git
from git_client.plan import (
    Commit,
    ExecutionException,
    OperationStopped,
    Plan,
    Rebase,
    Status,
    Switch,
)

with Plan(Git("path/to/repo")) as plan:
    # One git each, in order, with their hooks; a read runs before one only where it reads
    # nothing the write changes. Use WithGit to select another worktree for a group of nodes.
    plan.add(Switch(create=CreateBranch("planned", "main")))
    made = plan.add(Commit("An empty commit", allow_empty=True))
    rebased = plan.add(Rebase("main", CurrentBranch()))  # planned, as switched to above
    status = plan.add(Status())
    plan.add(Switch("main"))
    try:
        plan.execute()
    except ExecutionException as failed:
        # A conflict fails its node, halting the plan; the stopped rebase is the caller's.
        if isinstance(failed.__cause__, OperationStopped):
            failed.__cause__.stopped.abort()
        raise
    print(rebased.get().head == made.get(), status.get().entries)  # True (what changed)
```

**HEAD as it is then.** `CurrentBranch()` and `Head()` name HEAD as it is when the node given
one runs, so in a plan each is a node of its own: given to a node (in any argument, e.g.
`Upstream(CurrentBranch())` or `Reset`'s default `Head()`), it's a `ReadHead`, a read of HEAD
placed just before that node, so after every write of HEAD before it (a `Switch`, `Reset`,
`Rebase`, `Commit`, ...) and before every one after it, as running the plan line by line
would read it. It resolves `CurrentBranch()` to the branch's full ref (`refs/heads/feat`; its
bare name in an `Upstream` or `Push`, and as `Push`'s update or `Rebase`'s branch), failing
with `DetachedHeadError` where HEAD is detached (a read, so alone), and `Head()` to HEAD's
commit id; but a `CreateBranch` at `Head()` goes to git as "HEAD", which git reads as it does
no start point (`branch.autoSetupMerge` tracking HEAD's branch), the node reading HEAD itself.
So `plan.add(Switch("feat")); plan.add(Push("origin", CurrentBranch()))` pushes
feat, whatever switches later. A round's reads of HEAD share one read (in-process under
`Backend.SMART`). `Rebase(Upstream(CurrentBranch()), CurrentBranch())` is git's own form, as for
`rebase`, once its reads are done.

**Hooks.** A plan takes hooks to be well behaved (`safe_hooks=True`, the default): a hook may
change the worktree or index, or refuse its operation, but makes no commit of its own and
touches no unrelated ref or config, and a batched command runs each hook as the commands one
at a time would. A tool that wants hooks out of the way passes `no_verify` where a node takes
it (`Commit`, `Push`). With `Plan(git, safe_hooks=False)`, no node moves past one whose git
can run a hook.

**Costs, threads and the debug log.** `plan.report()` is a `CostReport`: what the nodes weigh
each alone in order (`initial`) and as the plan runs them (`optimized`: an estimate before
`execute()`), in nanoseconds for this system and the client's backend (an in-process read
starts no process), and their `ratio` and `saved`. A plan that optimizes to more than its
`initial` warns with `PlanCostWarning` (a bug of the library's: a test suite can make it an
error with `filterwarnings`). A round's groups that start a git and don't
conflict run in threads where overlapping them saves more than the threads cost; each round
ends with its gits. A round with a node that shows its output (below) runs in the calling
thread.

**Live output.** The writes whose functions take `inherit_output` take it too (`Switch`,
`Reset`, `Merge`, `CherryPick`, `Revert`, `Rebase`, `Commit`, `Sequence`, `Fetch`, `Push`):
git's output, and its input for prompts, are then the tool's terminal as it runs, so the user
sees its progress and its hooks' output live, and a hook can ask a question (on /dev/tty).
`CherryPick` and `Rebase` also accept `stdout=` with `inherit_output=True`, for example
`stdout=sys.stderr` when the tool writes JSON to stdout.
`Merge` accepts `quiet=False` to retain Git's diagnostics in captured errors, or `quiet=True`
to suppress progress with live output. Its default uses `--quiet` only with captured output.
Such a node runs as a git of its own, never batched with another, in the calling thread, and
its round runs no group in a thread, so nothing else has the terminal and Ctrl-C reaches git
as from a shell. Its result is its function's, read from the repository (a push's report from
its captured stdout, so the terminal shows no ref lines), and so is its failure: a plain
`GitError` where git's message went to the terminal. A dry run captures its output.

`Fetch` also takes `stdout=` with `inherit_output=True`. For example, pass `sys.stderr`
to keep the tool's stdout available for JSON.

```python
from git_client import CurrentBranch, Git
from git_client.plan import Fetch, Plan, Rebase

plan = Plan(Git("path/to/repo"))
plan.add(Fetch("origin", inherit_output=True))  # git's progress, as it fetches
rebased = plan.add(Rebase("origin/main", CurrentBranch(), inherit_output=True))
print(plan)
# Prints:
# Plan (predicted)
#   Fetch origin (output shown)
#   ReadHead CurrentBranch()
#   Rebase <ReadHead CurrentBranch()> onto origin/main (output shown)  (alone: its inputs haven't run)
plan.execute()  # each in the calling thread, alone
``` `with Plan(git) as plan:` logs at debug level (the
`git_client.plan.running` logger), as the block ends, the reads that ran but whose results
nothing used: work to drop from the tool.

**Choosing a Git client for part of a plan.** Add `WithGit(git, nodes)` from
`git_client.plan` to run those nodes, their implicit inputs and their Map expansions
with that client. Nested scopes may select another client. To reuse an input from
another scope, add the input explicitly to its owning scope and pass it to the nodes
that need it. Ready nodes can batch across scopes using the same Git object.
Distinct clients keep their work in program order, including when linked worktrees
share refs.

**Handling failures.** Use `node.on_failure(callback)` to attach a callback to any
node, including one inside a boundary. The callback receives the exception. Return
`True` to accept it and continue independent work. The error is available in
`plan.state().handled`, and nodes that need the failed result stay blocked. Use
callbacks for decisions or reporting and express Git operations as nodes.

Use `ErrorBoundary(nodes).on_failure(callback)` to contain failures while letting the
enclosing Plan proceed. Reordering and batching follow the enclosing Plan's settings
within the body. The boundary runs between the work before it and the work after it.
The optional callback receives the body's `ExecutionException` before the next outer
node runs.
`boundary.get()` returns the body's `PlanState`, including failures and skipped
nodes. Put operations that should still run, such as restoring a checkout, after
the boundary. A dry run displays the body and skips running it.

**Retrying.** `Retry(nodes, on=ConfigLockedError)` runs its body again where every failure is an
error you named, up to `attempts` runs in all (2 by default, so one retry). The body resumes, so
a retry runs the nodes that failed and those that didn't run, never what succeeded. Errors to
retry are required, by `on` or by a `policy`, and a Plan retries nothing of its own: which errors
are safe to run again is yours to say, since only you know what your nodes leave behind when they
fail. `wait` leaves time between attempts — `linear_backoff(0.5)`, `exponential_backoff(0.5,
maximum=5)`, or your own callable of the attempts made so far, typed `Wait`, which must give a
number of seconds no longer than `LONGEST_WAIT` (a day) — and `RetryPolicy(on, attempts, wait)`
is the three as one object to settle once and reuse. The library ships no policy of its own: lock
contention, the case that would want one, is already retried below a Plan (git waits
`core.configLockTimeout`, and `write_configs` retries with its own backoff before raising at
all). Naming an error says that a node of this body failing with it changed nothing a second run
would repeat — a `GitTimeoutError` from a `Commit` is not such an error, as the commit may have
landed. An interrupt (Ctrl-C) ends the body's run as the `KeyboardInterrupt` itself, which
`Retry` doesn't catch, so nothing is retried then; nor is a `PlanError`. A dry run skips a
`Retry` and reports that it would run, leaving its body untouched. `Retry` doesn't contain the
failure it gives up on, which then fails the node and halts the Plan around it;
`ErrorBoundary([Retry(nodes, on=...)])` does both.

```python
from git_client import ConfigLockedError, ConfigSet, Git
from git_client.plan import Plan, Retry, WriteConfig

with Plan(Git("path/to/repo")) as plan:
    # Another process holding the config lock is a refusal that changed nothing, so running
    # the write again is safe; a tool says so by naming the error.
    written = plan.add(
        Retry([WriteConfig(ConfigSet("example.name", "value"))], on=ConfigLockedError)
    )
    plan.execute()

print(written.get().failed)
# Prints:
# {}
```

**Plugin reads.** External read nodes can subclass `Node` and declare the `Resource`s
they access. The [plugin node plan](docs/plugin-plan-nodes.md) describes the supported
hooks and the GitHub pilot, which batches pull-request and default-branch lookups
through a transport supplied by the caller.

**GitHub writes.** `git_client.plan.github` also has the two pull-request writes, through the
same transport: `CreatePullRequest(github, github.repository_id(), base=..., head=...,
title=...)` and `UpdatePullRequest(github, pull_request, base=..., title=..., body=...)`,
which is GitHub's one `updatePullRequest` mutation, so it retargets a pull request and
rewrites its description together. Each gives back the pull request as GitHub left it.

Putting them in the plan is what buys the ordering: a read of pull request 43 runs before an
update of 42, their resources being disjoint, while a read of 42 after that update waits for
it. Order a creation behind the push that publishes its head branch yourself, with
`after=(push,)` — GitHub refuses a head it can't see, and nothing about a push's resources
says which branch it publishes. A dry run skips both and reports that they would run, since
GitHub offers no dry run to ask. A round's writes of one class for one client share a request,
an alias each, as its reads do — so opening a stack of pull requests is one round trip rather
than one each, though a plan that interleaves creations and retargets pays a request for each
run of one kind — and they run in the calling thread, serially with git. Batching writes has a
cost the reads don't: a document's mutations run one after another, so where one fails the ones
before it have been made. Each node is therefore given its own alias's answer rather than the
group failing whole, and the chunks after a failure aren't sent at all.

`UpdatePullRequest` takes the pull request as a node, not a number, because GitHub's mutation
names it by node id while the resource it writes needs its number: a `pull_request(...)` read
or a `CreatePullRequest` gives you both.

**Your own selections.** About ten of git-stack's reads ask for fields `GitHubQueries`
doesn't decode, so `github.select(fields, decode, number=...)` reads a selection of your own,
batched with that client's other reads in the same request: a field of the repository by
default, the fields of one pull request with `number=`, or a field of the query itself with
`root=True`. Three things follow from the selection being your text in a shared document: it
must be one field (`"a { b }"`, not `"a b"`, since an alias names one field); a selection
GitHub refuses fails every read in that request, not just yours; and there are no variables —
write what you need into `fields`, and mind that GitHub reads it as query text. Since the
library doesn't read your text, it orders the read as one of every field of that repository
(`number=` narrows it to that pull request): it batches with the round's reads as any read
does, but never runs ahead of a write of this plan's that it might be asking about.

**GitHub stacks.** GitHub's stacks of pull requests have no GraphQL, so they take a second
transport: `GitHubQueries(request, owner, repo, rest=call)`, where `call(method, path, body)`
answers the HTTP status and the decoded JSON rather than raising. The status is an answer
there, not only a failure. `github.pull_request_stack(number)` reads the stack a pull request
is in, or None; `CreateStack(github, numbers)` links pull requests into one;
`AddToStack(github, stack, numbers)` and `Unstack(github, stack)` change one that exists.

A repository with no stacked pull requests answers 404 to `CreateStack`, which gives back
`StackLink(stack=None)` rather than failing — whether the feature is there is a fact about the
repository, so ask once and carry on either way. `AddToStack` and `Unstack` act on a stack that
was there, so every refusal fails the node and carries GitHub's message, 404 included. None of
them batches, and all of them write the repository's stacks as a collection, so a read of any
pull request's stack waits for a write of any: that is what lets an unstack sit between a
plan's other writes rather than needing a run of its own.

**Seeing the schedule.** `str(plan)` (`print(plan)`) shows, before `execute()`, what the plan
would run, chosen by the code that chooses it as it runs: each group of nodes run as one is a
`Batch`, with what it runs; groups run at once in threads are under `Parallel`; a node whose
git takes the terminal says `(output shown)`; a node whose
arguments come from another's result shows that node as a placeholder (`<RevParse HEAD>`),
till it has run, then its result, and runs alone in the prediction, as what it touches isn't
known yet. After, it shows what
ran, each node with its outcome (`ok`, `failed: <error>`, `not run` or `interrupted`). A Map
that hasn't run says it may add nodes (`(it may add reads)`), whatever follows it shown as if
it adds none; once it has, how many it added, each beneath it (`Map f(...): 1 node: ok`).
Describing a plan runs nothing.

```python
from git_client import Git
from git_client.plan import Plan, Push

plan = Plan(Git("path/to/repo"))
for name in ("a", "b"):
    plan.add(Push("origin", name))
plan.add(Push("upstream", "main", atomic=True))
print(plan)
# Prints:
# Plan (predicted)
#   Batch: git push origin
#     Push a to origin
#     Push b to origin
#   Push main to upstream --atomic
plan.execute()
print(plan)
# Prints:
# Plan
#   Batch: git push origin
#     Push a to origin: ok
#     Push b to origin: ok
#   Push main to upstream --atomic: ok
```

**Dry runs.** `plan.execute(dry_run=True)` runs, in the same rounds and batches, what changes
nothing (the reads, `Map`s), and none of the writes, nor any hook: each would run
(`PlanState.would_run`), but a `Fetch`, which runs `fetch(dry_run=True)`: its result is
then what it would do (git 2.41 or newer; before, it would run). A read after a write it may
read answers as if the write had run where the write says exactly what it would do: a
`Fetch`'s dry run its refs' new ids (a pruned ref gone), a `Switch` or `Reset` where HEAD
would point and at which commit, a `Commit`, `Merge`, `CherryPick`, `Revert` or `Rebase`
which branch HEAD would be on (not its new commit); such a read shows `ok (as after <the
write>)`, and a real run reads it again. Any other such read, or one needing what a write
gives, isn't run (it would answer for the repository before the write): it's left unknown. A
Map whose inputs it knows runs, and what it adds joins the
dry run (its reads run, its writes would). So a tool
can read what the plan's reads answered, add the writes they decide, dry-run again, and show
its user the plan, each write with the values it would be given. Running it for real, or dry
again, doesn't make the reads again: so nothing else should write the repository in between
(a tool that waits for its user makes a fresh plan).

```python
from git_client import Git
from git_client.plan import ConfigValue, Plan, Push

plan = Plan(Git("path/to/repo"))
remote_of = {name: plan.add(ConfigValue(f"branch.{name}.remote")) for name in ("main", "a")}
plan.execute(dry_run=True)
for name, node in remote_of.items():
    if (remote := node.get()) is not None:  # a read decides what the plan writes
        plan.add(Push(remote, name))
plan.execute(dry_run=True)
print(plan)
# Prints:
# Plan (dry run)
#   Batch: in-process
#     ConfigValue branch.main.remote: ok
#     ConfigValue branch.a.remote: ok
#   Push main to origin: would run
plan.execute()  # the push alone
```

Its nodes, each a typed function of the same name (or the one it names) as an object, run in
a round with others of their kind in one git where git batches it:

| Family | Nodes | Typed function |
| --- | --- | --- |
| Config | `ConfigList`, `ConfigValue` (`.as_bool()`, `.as_int()`, `.as_type()`: a `TypedConfig`), `ConfigColorbool`, `WriteConfig` | `config_list`, `config_get`, `config_get_colorbool`, `Git.write_configs` |
| Refs | `RevParse`, `RepositoryPath`, `ForEachRef`, `SymbolicRef`, `CheckRefFormat`, `Var` | `rev_parse`, `for_each_ref`, `symbolic_ref`, `check_ref_format`, `Git.var` |
| History | `IsAncestor`, `MergeBases`, `Independent`, `ForkPoint`, `RevList`, `RevCount`, `Reflog`, `PatchId` | `merge_base`, `rev_list`, `reflog`, `patch_id` |
| Trees and objects | `DiffTree`, `LsTree`, `MergeTree`, `ReadObject`, `ApplyPatches`, `CompareReplayedTrees` | `diff_tree`, `ls_tree`, `merge_tree`, `CatFile`; `read_tree`, `apply`, `write_tree` |
| Ref writes | `UpdateRef`, `VerifyRefs`, `RefTransaction`, `BranchCreate`, `BranchMove`, `BranchDelete`, `BranchSetUpstream`, `SymbolicRefWrite` | `update_ref`, `ref_transaction`, `branch`, `symbolic_ref` |
| Remotes | `Fetch`, `LsRemote`, `Remote`, `Push` | `fetch`, `ls_remote`, `remote`, `push` |
| Porcelain | `Switch`, `Reset`, `Merge`, `CherryPick`, `Revert`, `Rebase`, `Commit`, `Sequence` | `switch`, `reset`, `merge`, `cherry_pick`, `revert`, `rebase`, `commit`, `sequence` |
| Worktrees | `Status`, `InProgress`, `RebaseInProgress` (and the other `*InProgress`), `RepositoryState`, `WorktreeList`, `WorktreeAdd`, `WorktreeRemove` | `status`, `in_progress`, `rebase_in_progress`, ..., `repository_state`, `worktree_list`, `worktree_add`, `worktree_remove` |

What each node costs, by the client's backend (see "Backends"), from each node's class and the
typed function it calls: "in-process" starts no git; "git" starts the processes it names,
"a round's" being the nodes of one round the plan runs as one group (see "How it saves
processes"). Where a node marked † meets a case libgit2 would read unlike git (replace refs, a
shallow or partial clone, SHA-256, reftable, an environment libgit2 can't be given, or syntax
it reads otherwise, e.g. `@{push}`), git answers instead, as the † says. `Backend.LIBGIT2`
answers as `Backend.SMART` does, but raises `NeedsGitError` where † would run git. A plan's
description (`Batch: in-process`) and `plan.report()` take libgit2 to answer where it may: a
fallback isn't foreseen.

| Node | `Backend.SMART` (the default) | `Backend.GIT` |
| --- | --- | --- |
| `Map`, `Value` | in-process | in-process |
| `ErrorBoundary` | its body's nodes, each as this table says, optimized within their own plan using the enclosing plan's setting; it starts no git itself, but the enclosing plan weighs it as one git start, not its body | the same |
| `Retry` | its body's nodes, as `ErrorBoundary`'s, once for the first attempt and again for each retry: what failed and what didn't run, never what succeeded | the same |
| `ConfigList` | in-process; † one `git config --list` per node | one `git config --list` per node |
| `ConfigValue` | in-process, a round's in one `config_list`; † one `git config --list` for the round (also for a config with includes or `extensions.worktreeConfig`) | one `git config --list` a round |
| `TypedConfig` (`.as_bool()`, ...) | git: one `git config --get` a round's of one type | the same |
| `ConfigColorbool` | git: one `git config --get-colorbool` a round's of one key and `stdout_is_tty` (git takes one key) | the same |
| `WriteConfig` | in-process for a set or unset of the repository's own config, a round's of one scope in one `write_configs`, in order († one `git config`; in a linked worktree, one `git rev-parse` for where the config is); any other change one `git config` each (again while the file is locked) | one `git config` each (again while the file is locked) |
| `RevParse` | in-process, a round's of one `symbolic_full_name` together; † one `git cat-file --batch-check` for all their names (one more after each name git exits on), or with `symbolic_full_name`, one `git rev-parse` a name | one `git cat-file --batch-check` a round (as †); with `symbolic_full_name`, one `git rev-parse` a name (each name once, as the plan weighs it) |
| `RepositoryPath` | in-process; † one `git rev-parse` a round's of one `which` (also `git_common_dir` with linked worktrees, `show_toplevel` where a worktree's config sets `core.worktree`); `git_path`, git: one `git rev-parse --git-path` a round's | one `git rev-parse` a round's of one `which` |
| `ForEachRef` | git: one `git for-each-ref` a round's of the same patterns and options (`merged=` and the other filters too) | the same |
| `SymbolicRef` | git: one `git symbolic-ref` a round's of one ref and `short` | the same |
| `CheckRefFormat` | git: one `git check-ref-format` a round's of one name | the same |
| `Var` | git: one `git var` a round's of one name | the same |
| `IsAncestor` | in-process, each alone; † one `git merge-base --is-ancestor` | one `git merge-base` each |
| `MergeBases` | in-process for two commits, each alone; † one `git merge-base` (also where their merge base is neither commit), as always for three or more, or `octopus` | one `git merge-base` each |
| `Independent` | in-process, each alone; † one `git merge-base --independent` | one `git merge-base` each |
| `ForkPoint` | git: one `git merge-base --fork-point` each | the same |
| `RevList` | git: a round's in one group: in-process walks where libgit2 walks as git does (one include, any excludes, git's default order), and one `git rev-list` for all their commits; one `git rev-list` each other (also where libgit2 can't answer exactly) | one `git rev-list` each |
| `RevCount` | in-process where libgit2 walks as git does (one include, any excludes, git's default order), each alone; † one `git rev-list --count` (as always for other walks) | one `git rev-list --count` each |
| `Reflog` | git: one `git log --walk-reflogs` a round | the same |
| `PatchId` | one `git patch-id` per round, one `git diff-tree` per patch setting for distinct diffs and commits from libgit2 or batched full-diff walks, a `git log` per distinct batched walk, and `git log -p` per remaining Git walk. Explicit diff names and the object format are usually in-process | the same, with Git walking every spec and one `git cat-file` for explicit diff names and `git rev-parse` for the object format when needed |
| `DiffTree` | git: one `git diff-tree --stdin` a round's of the same options, whose names a CatFile resolves in-process († one `git cat-file`), and their `MergeBase`s' merge bases († one `git rev-parse`) | one `git diff-tree`, one `git cat-file`, and one `git rev-parse` for `MergeBase`s |
| `MergeTree` | git: one `git merge-tree --stdin` a round (one more after each pair git can't merge; one each on git 2.38), whose names (not full ids) a CatFile resolves in-process († one `git cat-file`) | the same, and one `git cat-file` where there are names |
| `LsTree` | in-process without paths, each alone († one `git ls-tree`); with paths, one `git ls-tree` each | one `git ls-tree` each |
| `ReadObject` | in-process, a round's through one CatFile; † one `git cat-file --batch-command` from the first name libgit2 leaves to git | one `git cat-file --batch-command` a round |
| `ApplyPatches` | git: one `git read-tree` each, then for each patch a `git apply` and a `git write-tree`, and one `git rev-parse` for where the top of the worktree is (none where the client's cache knows it); each alone, several in threads | the same |
| `CompareReplayedTrees` | git: one `git read-tree` per replay, one shared `git diff-tree` per replay step, then an apply and tree comparison for each pair reached | the same, with revision and tree lookups through git |
| `UpdateRef` | git: one `git update-ref --stdin` a round's of one `message` (where git refuses it, one more each) | the same |
| `VerifyRefs` | git: one `git update-ref --stdin` a round (where git refuses it, one more each) | the same |
| `RefTransaction` | git: one `git update-ref --no-deref --stdin` per node | the same |
| `BranchCreate`, `BranchMove`, `BranchSetUpstream`, `SymbolicRefWrite` | git: one `git branch` (or `git symbolic-ref`) each | the same |
| `BranchDelete` | git: one `git branch -d` (or `-D`) a round's of one `force` (where git deletes not all, one more each, after a read of their branches, in-process) | the same, the read a `git cat-file` |
| `Fetch` | git: one `git fetch --multiple` a round's run of fetches with the same options (one each with refspecs, `write_fetch_head` or a URL); a dry run one `git remote` more each | the same |
| `LsRemote` | git: one `git ls-remote` a round's of one remote and arguments | the same |
| `Remote` | git: one `git remote` for each name and kind of URL, or one to list them | the same |
| `Push` | git: one `git push` a round's to one remote with one `atomic`; and, where it may let pushes to two remotes run together, a read of the remotes' refspecs, in-process († one `git config --list`) | the same, the read a `git config --list` where it pays |
| `Switch`, `Reset`, `Commit` | git: one each, and its function's read of what it did, in-process (†) | one each, and one `git` for that read |
| `Merge`, `CherryPick`, `Revert`, `Rebase`, `Sequence` | git: one each, and its function's reads of what it did, before and after, in-process (†) | one each, and about two `git`s for those reads (the function's docstring says which) |
| `WorktreeAdd`, `WorktreeRemove` | git: one `git worktree` each | the same |
| `Status` | git: one `git status` a round's of the same options | the same |
| `InProgress` | git: one `git status` a round | the same |
| `RebaseInProgress`, `MergeInProgress`, `CherryPickInProgress`, `RevertInProgress`, `AmInProgress`, `BisectInProgress` | in-process, a round's of one class together; † one `git status` (also where libgit2's one state can't tell, e.g. a merge during a rebase) | one `git status` a round's of one class |
| `RepositoryState` | in-process (libgit2's own answer) | in-process |
| `WorktreeList` | git: one `git worktree list` a round | the same |

```python
from git_client import CommitPatches, Git, Revisions, TreePath
from git_client.plan import IsAncestor, PatchId, Plan, ReadObject, Reflog, RevCount

with Plan(Git("path/to/repo")) as plan:
    # In-process under Backend.SMART (libgit2's), one git merge-base each under Backend.GIT.
    merged = [plan.add(IsAncestor(name, "main")) for name in ("a", "b")]
    # A round's reflogs are one git log --walk-reflogs, its patch ids one git patch-id, its
    # ReadObjects one CatFile.
    logs = [plan.add(Reflog(f"refs/heads/{name}")) for name in ("a", "b")]
    ids = plan.add(PatchId(CommitPatches(Revisions("main"))))
    ahead = plan.add(RevCount(Revisions("a", exclude="main")))
    readme = plan.add(ReadObject(TreePath("main", "README.md")))
    plan.execute()
    print([m.get() for m in merged], ahead.get(), readme.get() is not None)  # [True, True] 0 True
```

`ApplyPatches(tree, patches, three_way=)` replays patches in a temporary index of its own,
which it makes as it starts and removes as it ends (`read_tree`, then `apply(cached=True)` and
`write_tree` for each patch, as in a `with TemporaryIndex(git)` block), and gives the tree
after each: to tell whether a branch's commits are a rebased copy of others, without a
worktree. A patch that doesn't apply is its result (`failed`: the `PatchFailedError`, or
with `three_way` the `ConflictError`), not a failure, and the patches after it aren't
applied. It changes no ref, index or worktree of the repository (it writes only objects, and
with `core.splitIndex=true` git's `sharedindex.*` files in the git directory), so a dry run
runs it, and a `Map` may add it. Each runs its own gits; those of several run at
once, in threads, and their patches, `DiffTree`s, as one git.

`CompareReplayedTrees(tree, pairs)` takes ordered `(source, expected)` commit pairs.
It applies each source's full binary patch three-way in a temporary index and compares the
result with the expected commit's tree before reading the next patch. A different tree or a
`PatchFailedError` yields False. A `ConflictError` or another Git error fails the node.
Comparisons ready together share a binary patch read at each step.

```python
from git_client import Git, Patch, Peel
from git_client.plan import ApplyPatches, DiffTree, Plan, RevParse

plan = Plan(Git("path/to/repo"))
# main's commit's patch (every file's, binary ones too), replayed onto an empty tree.
patch = DiffTree("main", output=Patch(binary=True))
replayed = plan.add(ApplyPatches(None, [patch], three_way=True))
tree = plan.add(RevParse(Peel("main", "tree")))
print(plan)
# Prints:
# Plan (predicted)
#   DiffTree main
#   RevParse main^{tree}
#   ApplyPatches 1 patch onto an empty tree --3way
plan.execute()
print(replayed.get().trees == (tree.get(),), replayed.get().failed)  # True None
```

```python
from git_client import CreateBranch, Git, RefUpdate, SetUpstream
from git_client.plan import (
    BranchCreate,
    BranchDelete,
    BranchSetUpstream,
    Map,
    Plan,
    RevParse,
    SymbolicRefWrite,
    UpdateRef,
    VerifyRefs,
)

with Plan(Git("path/to/repo")) as plan:
    tip = plan.add(RevParse("main"))
    # A git each: git creates, renames or sets the upstream of one branch a process.
    plan.add(BranchCreate(CreateBranch("plan-made", "main", track=False)))
    plan.add(BranchSetUpstream(SetUpstream("plan-made", "origin/main")))
    # A check that refs are where they should be (a ref transaction prepared, then aborted),
    # and updates only once it passed. A round's UpdateRefs are one git update-ref, but each
    # node is all or nothing alone: where git refuses the round's, each runs again alone.
    checked = plan.add(VerifyRefs(Map(lambda id: {"refs/heads/plan-made": id}, tip)))
    for name in ("spare", "extra"):
        update = Map(lambda id, name=name: RefUpdate(f"refs/heads/{name}", id), tip)
        plan.add(UpdateRef(update, message="made by a plan", after=[checked]))
    # A round's forced deletes are one git branch -D, each giving what its branch pointed at.
    deleted = [plan.add(BranchDelete(name, force=True)) for name in ("spare", "extra")]
    # A plan takes only refs named HEAD to be symbolic: HEAD, or a remote's, under its refs.
    plan.add(SymbolicRefWrite("refs/remotes/origin/HEAD", "refs/remotes/origin/main"))
    plan.execute()
    print([node.get() == tip.get() for node in deleted])  # [True, True]
```

Use `RefTransaction(refs, update=RefUpdate(target, new, old))` from `git_client.plan`
when the verified refs must stay locked through the update. `refs` maps full refnames
to their expected revisions. Give the target's expectation in `old` alone. None in
`refs` or an all-zero `old` requires the ref to resolve to no object ID. A dangling
symbolic ref does for git older than 2.52; git 2.52 and newer refuse it ("dangling symref
already exists"), as the symbolic ref itself exists. Without an update, the transaction
prepares and aborts.

```python
from git_client import Git
from git_client.plan import Fetch, LsRemote, Plan, Remote, RevParse

with Plan(Git("path/to/repo")) as plan:
    # What a remote has (one git ls-remote a remote), and remotes' URLs: before the fetches.
    heads = plan.add(LsRemote("origin", heads=True))
    urls = plan.add(Remote("origin", "upstream"))
    # A round's fetches with the same options are one git fetch of their remotes, in the
    # order added; one that fails fails alone. They leave FETCH_HEAD as it was unless
    # write_fetch_head=True. A read of what they fetched waits for them.
    for name in ("origin", "upstream"):
        plan.add(Fetch(name, prune=True))
    fetched = plan.add(RevParse("refs/remotes/upstream/main"))
    plan.execute()
    print(list(heads.get().refs), urls.get()["upstream"].fetch, fetched.get() is not None)
    # ['refs/heads/main'] ('../../../origin.git',) True
```

Node classes of a tool's own aren't supported yet: what a node class implements (`batch_key`,
`reads`, `writes`, `execute_group`, ...) and the `Plan` methods it calls (`set_result`,
`fail`, ...) are the library's own, and may change in any release. `docs/plan.md` has the
plan's design and rules, and `docs/issues.md` what it assumes.

### Errors

A function raises a `GitError` when git fails, with its `command`, `returncode`, `stderr`
and, where the function read it, `stdout`. For the failures a tool may want to handle, the library reads what git
said and raises a subclass:

| Error | When |
| --- | --- |
| `NotARepositoryError` | There's no repository at the client's directory, or no such directory. |
| `UnknownRevisionError` | A revision (a commit, ref or object id) names nothing (from `CatFile`, its `reason` is git's, or "" if it gave none). |
| `WrongTypeError` | A name names an object of the wrong type, e.g. a tree where git wants a commit (its `expected` and `found` types). |
| `CorruptObjectError` | An object git read is damaged (e.g. a corrupt loose object): not taken for one that isn't there. |
| `ConfigLockedError` | Another process has the config file locked. `Git.write_configs` retries when Git gives `File exists` as the reason. |
| `MissingObjectError` | A partial clone lacks an object git needs, and couldn't fetch it. The promisor remote couldn't be reached or lacks it (its `stderr` says why): where that raised `RemoteError` before, so catch both. From git 2.39: older git doesn't say which object it couldn't fetch, so its failure raises what it says instead (e.g. `RemoteError`). |
| `RemoteError` | A remote can't be reached or read from, or has no such repository. |
| `FetchRejectedError` | `fetch` had one or more refs rejected, e.g. not a fast-forward without `force`: its `result` is the `FetchResult`, the refs git updated included (git 2.41 and newer, and not with `inherit_output`; elsewhere a plain `GitError`). |
| `PushRejectedError` | `push` had one or more updates rejected (or, with `dry_run`, would have), e.g. not a fast-forward: its `result` is the `PushResult`, the updates git made included. |
| `ConflictError` | A rebase, merge, cherry-pick or revert stopped on a conflict, or `apply`'s three-way merge left one. |
| `PatchFailedError` | `apply`'s patch doesn't apply (nothing was changed). |
| `EmptyCherryPickError` | A cherry-pick stopped because the commit it applies makes no change. |
| `OperationInProgressError` | git refused to start because a merge, cherry-pick, revert, rebase or `git am` hasn't finished (its `operation`). |
| `UnmergedPathsError` | git refused to start because the index has unmerged paths, which a stopped operation leaves, or something that's no operation (e.g. `git stash pop`). |

Each is a `GitError`, so an `except GitError` before an `except PushRejectedError` (or any
other above) takes it first: catch the subclass first. `PushRejectedError` stays a
`GitError`, as a rejected push is git failing; a tool that handles a rejection apart puts its
clause first:

```python
from git_client import Git, GitError, PushRejectedError, PushUpdate, push

try:
    push(Git("path/to/repo"), "origin", [PushUpdate("refs/heads/a", "a")])
except PushRejectedError as rejected:  # first: a GitError too
    print(rejected.result.destinations)  # what git did and refused, at each URL
except GitError as error:  # anything else git failed at
    print(error)
```

Any other failure is a plain `GitError`. Where git's exit status answers a yes-or-no
question (`merge_base(is_ancestor=...)`, `check_ref_format`), the function returns a bool,
False for git's no (exit status 1), and raises for any other failure.

When git gives no answer, every call raises a `NoAnswerError`, which isn't a `GitError`, so
`except GitError` never takes "git didn't answer" for "git said no" (catch
`(GitError, NoAnswerError)` for both):

| Error | When |
| --- | --- |
| `GitTimeoutError` | git ran past its timeout, and was stopped. |
| `NotStartedError` | Git did not start, for example because the client is stopping. |
| `ArgumentListTooLongError` | A `NotStartedError` for an argument list that the OS refused to launch. |

History walks move literal path filters to standard input when the process approaches its
OS argument budget. Paths containing line breaks stay in the argument list so Git receives
the exact names. Git still walks the complete filter set in one process. Plan batches
that combine independently runnable nodes, such as non-atomic pushes, can split at node
boundaries when a launch is too large. Git runs its normal hooks for each invocation.
Explicit atomic push groups and individual transactions remain intact.

It has a `GitError`'s attributes, its `returncode` None. An error's message starts
`git <command> failed (<status>):`, then its `stderr`. The status is git's exit status or,
without one, `timed out` for a `GitTimeoutError`, `not started` for a `NotStartedError` and
`no exit status` otherwise (e.g. a tool's own `GitError` for a command it refused).

A parameter typed `Sequence` takes a sequence: a list, a tuple, or anything else that can be
read again. Where the library reads one more than once — to check it and then to give it to
git, or to count git's answers against it — an iterable that isn't a sequence (a generator,
a set, a `map` object) raises `TypeError` before git starts, naming the parameter and saying
to pass `list(...)` of it. A second read would find such an iterable empty, and the call
would quietly do less than it was asked: `rebase` would stop at none of its `stop_at`
commits, `blame` would give no lines and `fetch` would fetch the default remote. Which
parameters the library happens to read twice is its own business and changes with it, so a
tool that holds an iterator passes `list(...)` of it to any `Sequence` parameter. A parameter
typed `Iterable` (`push`'s `updates`, `update_ref`'s, `fetch`'s `refspecs`) is read once and
takes any iterable.

## Testing a tool that uses it

`git_client.testing` is a pytest plugin. Load it in your top `conftest.py`
(`pytest_plugins = ["git_client.testing"]`) or with `-p git_client.testing`:

- **Every test's git gets a config of its own** (automatic; `git_config` is its file): an
  identity, `main` as the first branch, no background maintenance (which would otherwise start
  a process after each commit), and no global ignore or attributes file. What a test writes
  there (`git config --global`) no other test sees. The user's and the system's config don't
  reach it, nor do git's variables that would win over it (those `git rev-parse
  --local-env-vars` lists, e.g. `GIT_DIR` and `GIT_INDEX_FILE`, and `GIT_ENVIRONMENT_VARIABLES`,
  e.g. `GIT_AUTHOR_NAME` and `GIT_TEMPLATE_DIR`, which a git hook running the tests would pass
  on, or `GIT_DEFAULT_HASH`, which would make sha256 repositories), for the whole session,
  session fixtures included. git gets
  `GIT_EDITOR=true` instead of the user's editor (`GIT_SEQUENCE_EDITOR` is cleared, so
  `rebase -i` uses it too), `GIT_ALLOW_PROTOCOL=file` (no network) and
  `GIT_TERMINAL_PROMPT=0` (no asking for a password; `GIT_ASKPASS` and `SSH_ASKPASS` are
  cleared, so no program asks either): see `GIT_SETTINGS`. And git looks for a repository no
  higher than a directory made in pytest's temporary directory or Python's
  (`tempfile.gettempdir()`), even if one of them is in a repository (e.g. a `--basetemp` or
  `TMPDIR` in your project), so a test that runs git in a directory that isn't a repository
  gets `NotARepositoryError`, rather than the repository around it. A test that needs
  another protocol widens `GIT_ALLOW_PROTOCOL` in a fixture of its own:

  ```python
  @pytest.fixture
  def ssh_remotes(monkeypatch: pytest.MonkeyPatch) -> None:
      monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")  # and GIT_SSH_COMMAND, a fake ssh
  ```

  To add config entries, override the session-scoped `git_config_text` fixture:

  ```python
  @pytest.fixture(scope="session")
  def git_config_text() -> str:
      return TEST_GIT_CONFIG + "[commit]\n\tgpgSign = false\n"
  ```
- **Repositories built once per session, copied for each test** (`repo_templates`), under
  the session's config rather than the config of the test that asks first, and without
  git's sample hooks (`hooks/*.sample`), which every copy would copy: building takes many
  git processes, and one more per repository, to read its remotes' URLs (`git config
  --get-regexp`); copying takes none for a repository without remotes. One with remotes
  takes a `git config` for each remote's `url` or `pushurl` that points inside the template
  (a path, or a `file://` URL), to point it at the copy's (for a key with several values,
  one to clear it and one per value). Submodules and linked worktrees aren't repointed, nor a
  repository git can't read (e.g. a bad config line), which is copied as it is. A copy's
  index keeps the template's stat data: the first command that refreshes the index (`git
  status`, `git diff`) makes it match the copy's files, but until then plumbing that doesn't
  (`git diff-index HEAD`, `git diff-files`) reports every file as modified, so a test of a
  tool that uses it runs `git update-index -q --refresh` first. A name is one template for
  the session (in each xdist worker), whichever module asks: `build` calls `make` only for a
  name not yet built and never compares one `make` with another, so two tests that each build
  a name their own way share whichever built it first, and fail under some orders alone. Give
  each template a name of its own; a fixture that builds templates for many modules can put
  the test's module in it (`request.module.__name__`).

  ```python
  def make_origin_and_clone(directory: Path) -> None:
      # e.g. git init --bare origin.git, git clone origin.git clone, a first commit
      ...


  @pytest.fixture
  def clone(repo_templates: RepoTemplates, tmp_path: Path) -> Git:
      repo_templates.build("origin-and-clone", make_origin_and_clone)
      return Git(repo_templates.copy("origin-and-clone", tmp_path / "repos") / "clone")
  ```
- **`real_git()`**: git itself, from `git --exec-path`, rather than a wrapper or launcher that
  starts another process for each. The plugin runs it for its own git (repointing a copy's
  remotes), but your tool runs `find_git`'s: point your tool's variable at it in your top
  `conftest.py`, at import, before anything calls `find_git`, which caches its answer:

  ```python
  os.environ["MY_TOOL_GIT"] = real_git()
  ```
- **`git_calls`**: each git process any client (a `Git`, a `ReadOnlyGit`, or a subclass of
  either) starts during the test, while real git runs, to count a tool's processes or check
  the ones it starts. It leaves out the plugin's own, building and copying templates, whatever
  order the fixtures come in. Each is a `GitCall`: git's arguments as the client was given
  them, as a list (equal to a plain list of them), in `directory` the client's directory,
  which git ran in, and in `program` the git it ran, e.g. to check that your tool's variable
  is honored:

  ```python
  def test_status_takes_one_process(clone: Git, git_calls: list[GitCall]) -> None:
      status(clone)  # your code
      assert git_calls == [["status", "--porcelain=v2"]]


  def test_status_runs_my_tools_git(clone: Git, git_calls: list[GitCall]) -> None:
      status(Git(clone.directory, env_var="MY_TOOL_GIT"))  # as your tool makes its client
      assert git_calls[0].program == os.environ["MY_TOOL_GIT"]
  ```
- **`outside_any_repository`**: runs a test from an empty temporary directory, where git
  finds no repository, so a git run without a directory (a `Git()` your code forgot to give
  one) fails rather than change the repository the tests were started in. To run every test
  that way, ask for it from an autouse fixture in your top `conftest.py`:

  ```python
  @pytest.fixture(autouse=True)
  def _outside_any_repository(outside_any_repository: Path) -> None:
      pass
  ```
- **`fresh_find_git`**: `find_git` caches its answer for the whole process; a test that
  changes what it would find (PATH, or your tool's variable) asks for this fixture, which
  clears the cache before and after it.
- **`FakeGit`**, for unit tests of the git commands your code runs, without a process: give it
  responses, run your code with it, and check what it ran. Assert the commands where they're
  the behavior (what's pushed, deleted or rewritten); otherwise give realistic output and
  assert the result. Leave what a command does end to end to tests on real git.

  ```python
  git = FakeGit()
  git.respond(["-c", "core.abbrev=no", "push", "--porcelain"])  # what push runs
  publish(git)  # your code: push(git, "origin", [PushUpdate("refs/heads/main", "main")])
  assert git.commands[-1][-2:] == ["origin", "main:refs/heads/main"]
  ```

  Earlier responses win, so a command run twice gets the same answer, unless the first is
  given `once=True`: it answers the next such command alone, and a later response the ones
  after (e.g. a write's read of HEAD before git runs, then after: see "Porcelain writes").

  For code that only reads, give it the fake's `read_only()`: a `ReadOnlyGit` that answers
  from the fake's responses and records in its `calls`, and offers no public way to run a
  command of the caller's.

  If your code takes your own subclass of `Git`, fake it with a class that puts yours first,
  so `FakeGit` stands where `Git` was beneath it: your methods run over its fake processes,
  which stand in for every process the client would start. Your constructor's arguments reach
  `FakeGit`'s, which are `Git`'s, but it runs `program`, or `"git"` if that's `None`,
  without looking for one (it ignores `env_var`):

  ```python
  class MyGit(Git):  # your tool's
      def author(self) -> str | None:
          return self.var("GIT_AUTHOR_IDENT")


  class FakeMyGit(MyGit, FakeGit):
      pass


  git = FakeMyGit()
  git.respond(["var", "GIT_AUTHOR_IDENT"], stdout="A U Thor <a@example.com> 1 +0000\n")
  assert git.author() == "A U Thor <a@example.com> 1 +0000"
  ```
- **A plan's failure**, for your code that handles one, without making a plan fail: build the
  `ExecutionException` a plan would raise, of any node (it needn't have run) and a
  `PlanState` that says it failed, chained from its error as a plan's is.

  ```python
  from git_client import GitError
  from git_client.plan import ExecutionException, PlanState, RevParse


  def what_to_tell(failed: ExecutionException) -> str:  # your tool's
      return f"{failed.node} failed: {failed.__cause__}"


  node = RevParse("main")
  error = GitError(["rev-parse"], 128, "fatal: bad revision 'main'")
  state = PlanState(ran=(), failed={node: error}, not_run=())
  failed = ExecutionException(node, [node], state)
  assert what_to_tell(failed) == "RevParse main failed: " + str(error)
  ```

## Development

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), clone the repository,
then run `dev.py install`:

```sh
git clone https://github.com/benekastah/py-git-client
cd py-git-client
python3 dev.py install
```

It sets up `.venv` with the package (editable) and the dev tools, and makes the clone use the
git hooks in `git_hooks/`. On Windows, run `dev.py` with `py` (`py dev.py install`).

It won't install a clone in a temporary directory (the system's, `/tmp` or `/var/tmp`): there,
run `python3 dev.py venv` and `git config core.hooksPath git_hooks` instead.

`dev.py` runs the same way on Linux, macOS and Windows:

```sh
python3 dev.py check       # every check: static, then tests (even if static failed)
python3 dev.py static      # Ruff's formatter and linter, and basedpyright in strict mode
python3 dev.py tests       # the tests, in parallel (arguments go to pytest, e.g. -k name)
python3 dev.py coverage    # the tests under coverage.py, and the lines they don't run
```

If the formatting check fails, `.venv/bin/ruff format` formats the code;
`.venv/bin/ruff check --fix` fixes what it can of the linter's findings. The pre-commit hook
does both for the files you commit, and the pre-push hook runs the static checks
(`dev.py static`) before every push.

Dependencies are locked in `uv.lock`. `dev.py` installs from it with uv, and updates it when
`pyproject.toml`'s dependencies change, and says so when it does; commit both. Without uv,
`dev.py` installs with pip, which doesn't read the lock.

### Releasing

Versions are 0.Y.Z (0.1.0 follows 0.0.2: its API changed throughout). `main` always carries the next version to release, in `pyproject.toml`;
PRs never change it themselves. Release whenever a change should reach git-stack,
git-recommit or move-forward (a change that could break one is simply released as the next
patch version; see PROJECT_AGENTS.md). Once CI has passed on `main`'s latest commit, release its
version:

```sh
python3 dev.py release 0.1.0
```

It needs git, uv and gh (logged in). Every one of origin's fetch and push URLs, after git's
URL rewriting (`insteadOf`, `pushInsteadOf`), must name the same github.com repository. After fetching
origin, it refuses unless the version is `pyproject.toml`'s on `origin/main`, neither its tag nor the
next version's branch (`start-X.Y.Z+1`) exists yet, locally or on origin, the version's
section of CHANGELOG.md on `origin/main` is dated and not empty, and every GitHub
Actions run of the "CI passed" check succeeded on `origin/main`'s latest commit (if one is
still running, wait and run it again). Then it tags that commit (not your checkout's)
`vX.Y.Z`, pushes the tag, publishes it as a GitHub release whose notes are that
CHANGELOG.md section, and, in a temporary worktree, opens a PR moving `main` to the next
patch version (`start-X.Y.Z+1`). That PR merges like any other, once CI passes. If anything
stops it after the tag is pushed, the command says how to finish by hand.

So before releasing, date the version's section of CHANGELOG.md (`## X.Y.Z (unreleased)`)
in a PR of its own; and add the next version's section to the PR the command opens.

### CI and dependencies

CI (`.github/workflows/ci.yml`) runs the static checks once, on Linux, and the tests on Linux,
macOS and Windows, with the oldest and newest Python py-git-client supports, for every pull
request into `main` and every push to it (a stacked pull request gets CI once it targets
`main` and is pushed), along with this project's own jobs, in
`.github/workflows/project.yml`: the tests on Linux with git 2.36, the oldest supported, which
it builds once and caches. Each job has a time limit of at most 5 minutes: on a system
where the tests take longer, they run in several jobs (shards), as many as the Copier answers'
`test_shards_linux`, `test_shards_macos` or `test_shards_windows` say (AGENTS.md says how to
change one). It installs from `uv.lock` and fails if it's out of date. A coverage job puts the
lines and branches the tests don't run in its summary; set `fail_under` in
`[tool.coverage.report]` to make CI fail below a total. Dependabot proposes new versions of the
dependencies and of the actions the workflows and the setup action use, weekly, each a week
after its release.

Coverage runs only on Linux, so code that only runs on macOS or Windows counts as missed there.
Once `fail_under` is set, mark such a branch `# pragma: no cover`, and give it a test that runs on
its own system.

### Updating from the template

This project was made from [python-template](https://github.com/benekastah/python-template)
with [Copier](https://copier.readthedocs.io/). To bring in the template's later changes:

```sh
uvx copier update --defaults
```

It merges them with your changes, marking conflicts as git does. It never changes this
README, PROJECT_AGENTS.md, `docs/issues.md`, `docs/roadmap.md` or
`.github/workflows/project.yml` once written (though it writes one again if it's gone):
they're this project's own. `dev.py`, AGENTS.md, CLAUDE.md, `.github/workflows/ci.yml`,
`.github/workflows/cancel.yml` and `.github/actions/setup` are the template's: add commands
and install steps in `dev_project.py` instead (see `dev.py`'s docstring), this project's own
rules for agents in PROJECT_AGENTS.md, and CI jobs in `project.yml`. A Dependabot bump to an
action in `ci.yml` or `.github/actions/setup` can conflict with the template's: keep the
newer version.
