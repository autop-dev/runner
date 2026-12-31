"""`git` as seen inside a job: a commit names only the job's identity, then
the real `git` runs.

`git commit --amend` (and `-C`/`-c`) keeps the reused commit's author even
when `GIT_AUTHOR_*` is set (git-commit(1)), and `--author` overrides it, so
either would still name someone else. A commit loses every `--author` and,
when it reuses an earlier commit, gains `--reset-author`: the author is the
job's identity from `job_env` (spec 027 S2.1). Long options are matched the
way git's parse-options matches them (a unique prefix, `--reuse=HEAD`), and an
alias is expanded first (`git -c alias.ci=commit ci --amend`). A `!` alias
passes through: git runs its command with git's exec path ahead of PATH, and
`job_env` makes that a per-job exec path whose `git` is this shim, as it is
for a hook. Every other invocation passes through unchanged. The job's PATH
puts a shim named `git` first; it execs the real binary straight away for the
builtins in `BUILTINS` other than `WRAPPED` and runs this module otherwise.

`am`, `cherry-pick` and `rebase` (`REPLAY`) keep each source commit's author
(a patch's `From:`) over `GIT_AUTHOR_*` and have no option to reset it; so
does a `git commit` that concludes a conflicted cherry-pick. When one of them
(or a commit) succeeds and no replay is left unfinished, `reattribute` gives
the job's identity, as author, to every commit it made (one HEAD or a branch
reaches that no ref or HEAD reached before it began; a replay paused on a
conflict records that set as `_BASE`) that names the job's identity as
committer and someone else as author, and moves HEAD and the branches and
tags on them, an annotated tag (and each tag it names) rewritten to name
the new commit (spec 027 SC-003). Until then those commits still name their
source author, so a `git push` is refused while a replay is unfinished (a
`rebase --exec`, a paused cherry-pick) and while a rewrite that failed has
not been redone: `_BASE` stays, the command fails, and each push retries the
rewrite first. `_BASE` is written before the command runs, so a rewrite that
fails always leaves it; when it cannot be written the command does not run.
A rewritten commit stays in the object store under its source author (a
cherry-pick prints its SHA), so the rewrite first records each one it
replaces in `_SUPERSEDED`, and a push is refused while HEAD, a local ref
outside `refs/remotes/` or any of its arguments naming a commit reaches one.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import pathlib
import shlex
import subprocess
import sys
from collections.abc import Callable

from autop_runner.credentials import push_refs
from autop_runner.credentials.broker import request_push_refs
from autop_runner.credentials.refusal_log import append_refusal

# git's own options that take their value as the next argument.
_GLOBAL_VALUED = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--attr-source",
    }
)
# Builtins other than `commit`: git runs a builtin before an alias of the same
# name, so these are never looked up, and the shim skips Python for them.
BUILTINS = frozenset(
    {
        "add",
        "am",
        "apply",
        "blame",
        "branch",
        "cat-file",
        "check-ignore",
        "checkout",
        "cherry-pick",
        "clean",
        "clone",
        "config",
        "describe",
        "diff",
        "diff-index",
        "diff-tree",
        "fetch",
        "for-each-ref",
        "format-patch",
        "grep",
        "hash-object",
        "init",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge",
        "merge-base",
        "mv",
        "pull",
        "push",
        "rebase",
        "reflog",
        "remote",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "show",
        "show-ref",
        "stash",
        "status",
        "switch",
        "symbolic-ref",
        "tag",
        "update-ref",
        "version",
        "worktree",
    }
)
# `git commit` long options (git 2.47) by the value they take: "next" (the
# next argument unless `=` is attached), "attached" (only with `=`) or none.
_COMMIT_LONG: dict[str, str | None] = {
    **dict.fromkeys(
        (
            "author",
            "cleanup",
            "date",
            "file",
            "fixup",
            "message",
            "pathspec-from-file",
            "reedit-message",
            "reuse-message",
            "squash",
            "template",
            "trailer",
        ),
        "next",
    ),
    "gpg-sign": "attached",
    "untracked-files": "attached",
    **dict.fromkeys(
        (
            "ahead-behind",
            "all",
            "allow-empty",
            "allow-empty-message",
            "amend",
            "branch",
            "dry-run",
            "edit",
            "include",
            "interactive",
            "long",
            "null",
            "only",
            "patch",
            "pathspec-file-nul",
            "porcelain",
            "post-rewrite",
            "quiet",
            "reset-author",
            "short",
            "signoff",
            "status",
            "verbose",
            "verify",
        )
    ),
}
_NEGATED = {f"no-{name}" for name in _COMMIT_LONG}
_LONG_NAMES = sorted({*_COMMIT_LONG, *_NEGATED})
_REUSE = frozenset({"reuse-message", "reedit-message"})
# Builtins that replay a commit or patch under its original author.
REPLAY = frozenset({"am", "cherry-pick", "rebase"})
# Builtins the shim runs through this module: a replay, and a push it refuses
# while a replay is unfinished.
WRAPPED = REPLAY | {"push"}
# State an unfinished replay leaves; its `--continue` re-attributes.
_PAUSED = ("rebase-merge", "rebase-apply", "sequencer", "CHERRY_PICK_HEAD")
# The commits that existed before an unfinished replay began, or before the
# operation whose commits could not yet be re-attributed.
_BASE = "autop-replay-base"
# The commits a rewrite replaced, which a push must not reach.
_SUPERSEDED = "autop-superseded"
# The lines that begin a signature appended to a tag's message.
_TAG_SIGNATURES = (
    b"-----BEGIN PGP SIGNATURE-----",
    b"-----BEGIN PGP MESSAGE-----",
    b"-----BEGIN SSH SIGNATURE-----",
    b"-----BEGIN SIGNED MESSAGE-----",
)
_ALIAS_DEPTH = 16


def _long(arg: str) -> tuple[str | None, bool]:
    """The `git commit` option `--name[=value]` resolves to (exact, else a
    unique prefix; None when unknown or ambiguous) and whether `=` is set."""
    name, eq, _ = arg[2:].partition("=")
    if name in _COMMIT_LONG or name in _NEGATED:
        return name, bool(eq)
    matches = [n for n in _LONG_NAMES if n.startswith(name)] if name else []
    return (matches[0] if len(matches) == 1 else None), bool(eq)


def _commit_opts(opts: list[str]) -> tuple[bool, list[str]]:
    """Whether a `git commit` with `opts` reuses an earlier commit, and
    `opts` without any author or `--no-reset-author` option."""
    reuse = amend = False
    kept: list[str] = []
    rest = iter(opts)
    for arg in rest:
        if arg == "--":
            kept += [arg, *rest]
            break
        if arg.startswith("--"):
            name, eq = _long(arg)
            value = []
            if not eq and _COMMIT_LONG.get(name or "") == "next":
                value = list(itertools.islice(rest, 1))
            if name in _REUSE:
                reuse = True
            elif name == "amend":
                amend = True
            elif name == "no-amend":
                amend = False
            elif name in ("no-reuse-message", "no-reedit-message"):
                reuse = False
            if name not in ("author", "no-author", "no-reset-author"):
                kept += [arg, *value]
            continue
        kept.append(arg)
        if arg.startswith("-") and len(arg) > 1:
            for j, flag in enumerate(arg[1:], 1):
                reuse = reuse or flag in "Cc"
                if flag in "mFCct":  # the value is the rest or the next arg
                    if j == len(arg) - 1:
                        kept += itertools.islice(rest, 1)
                    break
                if flag in "uS":  # an optional value, attached only
                    break
    return reuse or amend, kept


def _command(args: list[str]) -> int:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GLOBAL_VALUED else 1
    return i


def _no_alias(_globals: list[str], _name: str) -> str | None:
    return None


def _expand(
    args: list[str], alias: Callable[[list[str], str], str | None]
) -> tuple[list[str], int]:
    """`args` with aliases expanded and the index of the git command they run;
    `args` and `len(args)` when that is unknown (a `!` alias, an undefined or
    unparseable one, a loop)."""
    out = args
    for _ in range(_ALIAS_DEPTH):
        i = _command(out)
        if i >= len(out) or out[i] == "commit" or out[i] in BUILTINS:
            return out, i
        value = alias(out[:i], out[i])
        if not value or value.startswith("!"):
            break
        try:
            out = [*out[:i], *shlex.split(value), *out[i + 1 :]]
        except ValueError:
            break
    return args, len(args)


def rewrite(
    args: list[str], alias: Callable[[list[str], str], str | None] = _no_alias
) -> list[str]:
    """`args` as the commit they run (aliases expanded) without `--author`,
    with `--reset-author` right after `commit` when that commit reuses an
    earlier one; `args` unchanged when they do not run `git commit`.
    `alias(globals, name)` is the value of `alias.<name>` or None."""
    return _rewrite(args, *_expand(args, alias))


def _rewrite(args: list[str], out: list[str], i: int) -> list[str]:
    if i >= len(out) or out[i] != "commit":
        return args
    reuse, opts = _commit_opts(out[i + 1 :])
    head = [*out[: i + 1], "--reset-author"] if reuse else out[: i + 1]
    new = [*head, *opts]
    return args if new == out else new


def _locating(globals_: list[str]) -> list[str]:
    """The options in `globals_` that pick the repository or its config."""
    out: list[str] = []
    rest = iter(globals_)
    for arg in rest:
        if arg in _GLOBAL_VALUED:
            out += [arg, *itertools.islice(rest, 1)]
        elif arg == "--bare" or arg.startswith(
            ("--git-dir=", "--work-tree=", "--namespace=", "--config-env=")
        ):
            out.append(arg)
    return out


def _ident(field: bytes) -> bytes:
    """`Name <email>` of an `author`/`committer` header line."""
    return field.partition(b" ")[2].rsplit(b" ", 2)[0]


def _restamp(raw: bytes, me: bytes, mapped: dict[bytes, bytes]) -> bytes:
    """Commit object `raw` with its parents as `mapped` and, when it names
    `me` as committer and someone else as author, `me` as author (the date
    kept); a changed commit loses its now invalid signature."""
    head, sep, message = raw.partition(b"\n\n")
    fields: list[bytes] = []
    for line in head.split(b"\n"):
        if line.startswith(b" ") and fields:
            fields[-1] += b"\n" + line
        else:
            fields.append(line)
    committer = next((f for f in fields if f.startswith(b"committer ")), b"")
    out = []
    for field in fields:
        if field.startswith(b"parent "):
            field = b"parent " + mapped.get(field[7:], field[7:])
        elif (
            field.startswith(b"author ")
            and _ident(committer) == me
            and _ident(field) != me
        ):
            field = b" ".join([b"author", me, *field.rsplit(b" ", 2)[1:]])
        out.append(field)
    if out == fields:
        return raw
    out = [f for f in out if not f.startswith((b"gpgsig ", b"gpgsig-sha256 "))]
    return b"\n".join(out) + sep + message


def _retag(raw: bytes, mapped: dict[bytes, bytes]) -> bytes:
    """Tag object `raw` naming the commit `mapped` gives for its object; a
    changed tag loses its now invalid signature."""
    head, sep, message = raw.partition(b"\n\n")
    fields = head.split(b"\n")
    target = fields[0][len(b"object ") :]
    if not fields[0].startswith(b"object ") or target not in mapped:
        return raw
    fields = [b"object " + mapped[target], *fields[1:]]
    fields = [f for f in fields if not f.startswith((b"gpgsig ", b"gpgsig-sha256 "))]
    lines = message.splitlines(keepends=True)
    for n, line in enumerate(lines):
        if line.startswith(_TAG_SIGNATURES):
            message = b"".join(lines[:n])
            break
    return b"\n".join(fields) + sep + message


Git = Callable[..., bytes | None]


def _runner(real: str, globals_: list[str]) -> Git:
    """`git(*args, data=)`: the real `git` on the repository `globals_` pick,
    its stdout, or None when it fails."""
    loc = _locating(globals_)

    def git(*args: str, data: bytes | None = None) -> bytes | None:
        done = subprocess.run(
            [real, *loc, *args], input=data, capture_output=True, check=False
        )
        return done.stdout if done.returncode == 0 else None

    return git


def _paths(git: Git) -> list[str] | None:
    """The absolute paths of `_PAUSED` and then `_BASE` in the repository."""
    out = git(
        "rev-parse",
        "--path-format=absolute",
        *(arg for name in (*_PAUSED, _BASE) for arg in ("--git-path", name)),
    )
    return None if out is None else out.decode().splitlines()


def _guarded(paths: list[str]) -> bool | None:
    """Whether `_BASE` (the push guard) exists: False only when it is
    confirmed missing, None when it cannot be inspected."""
    try:
        os.lstat(paths[-1])
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return None
    return True


def _paused(paths: list[str]) -> bool:
    return any(os.path.lexists(p) for p in paths[: len(_PAUSED)])


def _refs(git: Git) -> list[tuple[str, str]] | None:
    """`(sha, refname)` of every ref that names a commit (or a tag of one)."""
    tags = _tagged(git)
    return None if tags is None else [(sha, name) for sha, name, _ in tags]


def _tagged(git: Git) -> list[tuple[str, str, str]] | None:
    """`(sha, refname, commit)` of every ref that names a commit (or a tag of
    one, or a tag of a tag of one), `commit` the commit it names."""
    out = git("for-each-ref", "--format=%(objectname) %(objecttype) %(refname)")
    if out is None:
        return None
    rows = [line.split(" ", 2) for line in out.decode().splitlines()]
    tags = [sha for sha, kind, _ in rows if kind == "tag"]
    peeled = {}
    if tags:
        got = git(
            "cat-file",
            "--batch-check=%(objectname) %(objecttype)",
            data="".join(f"{sha}^{{}}\n" for sha in tags).encode(),
        )
        lines = None if got is None else got.decode().splitlines()
        if lines is None or len(lines) != len(tags):
            return None
        for sha, line in zip(tags, lines, strict=True):
            obj, _, kind = line.partition(" ")
            if kind == "commit":
                peeled[sha] = obj
    return [
        (sha, name, sha if kind == "commit" else peeled[sha])
        for sha, kind, name in rows
        if kind == "commit" or sha in peeled
    ]


def _branch(git: Git) -> str:
    return (git("symbolic-ref", "-q", "HEAD") or b"").strip().decode()


def baseline(git: Git) -> tuple[list[str], bool] | None:
    """The commits that existed before an operation, and whether it resumes
    an unfinished replay: then those recorded when the replay began (every
    ref's but the branch being replayed onto when none were); else those
    recorded by an earlier operation whose rewrite failed, or every ref's and
    HEAD's. None when any of these, or a recorded guard, cannot be read."""
    paths, refs = _paths(git), _refs(git)
    if paths is None or refs is None:
        return None
    paused = _paused(paths)
    try:
        return pathlib.Path(paths[-1]).read_text().split(), paused
    except FileNotFoundError:
        if paused:
            branch = _branch(git)
            return [sha for sha, name in refs if name != branch], True
    except (OSError, ValueError):
        return None
    tip = (git("rev-parse", "--verify", "-q", "HEAD") or b"").strip().decode()
    return [*(sha for sha, _ in refs), *([tip] if tip else [])], False


def _record(paths: list[str], base: list[str]) -> bool:
    """Write `base` as `_BASE` (the push guard) whole or not at all: a failed
    write leaves any earlier one in place. False when it failed."""
    tmp = paths[-1] + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write("".join(f"{sha}\n" for sha in base))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, paths[-1])
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False
    return True


def settle(git: Git, base: list[str]) -> bool:
    """After an operation that started from `base`: while a replay is
    unfinished keep `base` for the one that finishes it; otherwise
    `reattribute` the commits it made, keeping `base` (which refuses a push)
    until that succeeds. False when it failed."""
    paths = _paths(git)
    if paths is None:
        return False
    if _paused(paths):
        guarded = _guarded(paths)
        return guarded is not None and (guarded or _record(paths, base))
    if not reattribute(git, base):
        _record(paths, base)
        return False
    with contextlib.suppress(OSError):
        os.unlink(paths[-1])
    return True


def _superseded_path(git: Git) -> str | None:
    out = git("rev-parse", "--path-format=absolute", "--git-path", _SUPERSEDED)
    return None if out is None else out.decode().strip()


def _supersede(git: Git, shas: list[bytes]) -> bool:
    """Add `shas` to `_SUPERSEDED`. False when that failed."""
    path = _superseded_path(git)
    if path is None:
        return False
    try:
        with open(path, "ab") as f:
            f.write(b"".join(sha + b"\n" for sha in shas))
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        return False
    return True


def _is_sha(text: str) -> bool:
    return len(text) in (40, 64) and all(c in "0123456789abcdef" for c in text)


def _sources(args: list[str]) -> list[str]:
    """What each argument of a `git push` could send: a refspec's source
    (before its last `:`, without a leading `+` or `^`), HEAD, and the
    repository and option values too, since an extra name only widens the
    check."""
    out = ["HEAD"]
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            out += rest
            break
        if not arg.startswith("-"):
            out.append(arg)
    return [
        src
        for arg in out
        if (src := (arg.rpartition(":")[0] if ":" in arg else arg).lstrip("+^"))
        and "\n" not in src
    ]


def published(git: Git, args: list[str]) -> list[str] | None:
    """The commits in `_SUPERSEDED` that a `git push` of `args` could send:
    those HEAD, a local ref outside `refs/remotes/` or a commit an argument
    names reaches. None when that cannot be checked."""
    path = _superseded_path(git)
    if path is None:
        return None
    try:
        recorded = pathlib.Path(path).read_text().split()
    except (FileNotFoundError, NotADirectoryError):
        return []
    except (OSError, ValueError):
        return None
    recorded = sorted({sha for sha in recorded if _is_sha(sha)})
    names = [
        *(f"{sha}\n" for sha in recorded),
        *(f"{s}^{{commit}}\n" for s in _sources(args)),
    ]
    got = git(
        "cat-file",
        "--batch-check=%(objecttype) %(objectname)",
        data="".join(names).encode(),
    )
    lines = None if got is None else got.decode().splitlines()
    refs = _tagged(git)
    if lines is None or len(lines) != len(names) or refs is None:
        return None
    found = [line.partition(" ") for line in lines]
    kept = [
        sha
        for sha, (kind, _, _) in zip(recorded, found[: len(recorded)], strict=True)
        if kind == "commit"
    ]
    if not kept:
        return []
    named = [obj for kind, _, obj in found[len(recorded) :] if kind == "commit"]
    tips = [
        *(obj for obj in named if _is_sha(obj)),
        *(commit for _, name, commit in refs if not name.startswith("refs/remotes/")),
    ]
    clean = git(
        "for-each-ref",
        "--format=%(objectname)",
        *(f"--no-contains={sha}" for sha in kept),
        "refs/remotes/",
    )
    if clean is None:
        return None
    listed = git(
        "rev-list",
        "--stdin",
        data="".join(
            [*(f"{t}\n" for t in tips), *(f"^{s}\n" for s in clean.decode().split())]
        ).encode(),
    )
    if listed is None:
        return None
    reached = set(listed.decode().split())
    return [sha for sha in kept if sha in reached]


def _batch(git: Git, shas: list[bytes]) -> list[bytes] | None:
    """The content of each object in `shas`."""
    raw = git("cat-file", "--batch", data=b"".join(sha + b"\n" for sha in shas))
    if raw is None:
        return None
    out = []
    pos = 0
    for _ in shas:
        end = raw.index(b"\n", pos)
        header = raw[pos:end].split()
        if len(header) != 3:
            return None
        size = int(header[2])
        out.append(raw[end + 1 : end + 1 + size])
        pos = end + 2 + size
    return out


def _retags(git: Git, tag: bytes, mapped: dict[bytes, bytes]) -> bool:
    """Rewrite the annotated tag `tag`, and each tag it names in turn, to name
    what `mapped` gives, adding each new tag to `mapped`. False when any step
    failed."""
    chain = []
    while tag not in mapped:
        bodies = _batch(git, [tag])
        if bodies is None:
            return False
        chain.append((tag, bodies[0]))
        fields = bodies[0].partition(b"\n\n")[0].split(b"\n")
        if fields[1:2] != [b"type tag"]:
            break
        tag = fields[0][len(b"object ") :]
    for old, body in reversed(chain):
        written = git(
            "hash-object", "-t", "tag", "-w", "--stdin", data=_retag(body, mapped)
        )
        if written is None:
            return False
        mapped[old] = written.strip()
    return True


def reattribute(git: Git, base: list[str]) -> bool:
    """Make the job's identity (`GIT_COMMITTER_IDENT`) the author of every
    commit HEAD, a branch or a tag reaches beyond `base` that it committed
    for someone else, rewriting them and moving HEAD and every branch or tag
    on one, an annotated tag (and each tag it names) rewritten to name the new
    commit (each ref with its old value checked). False when any step failed."""
    ident = git("var", "GIT_COMMITTER_IDENT")
    refs = _tagged(git)
    if ident is None or refs is None:
        return False
    me = ident.strip().rsplit(b" ", 2)[0]
    tip = (git("rev-parse", "--verify", "-q", "HEAD") or b"").strip().decode()
    branch = _branch(git)
    named = [
        (sha, name, commit)
        for sha, name, commit in refs
        if name.startswith(("refs/heads/", "refs/tags/")) and name != branch
    ]
    tips = [*([tip] if tip else []), *(commit for _, _, commit in named)]
    if not tips:
        return True
    listed = git(
        "rev-list",
        "--reverse",
        "--topo-order",
        "--stdin",
        data="".join([*(f"{t}\n" for t in tips), *(f"^{s}\n" for s in base)]).encode(),
    )
    if listed is None:
        return False
    shas = listed.split()
    if not shas:
        return True
    bodies = _batch(git, shas)
    if bodies is None:
        return False
    mapped: dict[bytes, bytes] = {}
    for sha, body in zip(shas, bodies, strict=True):
        new = _restamp(body, me, mapped)
        if new != body:
            written = git("hash-object", "-t", "commit", "-w", "--stdin", data=new)
            if written is None:
                return False
            mapped[sha] = written.strip()
    if not mapped:
        return True
    if not _supersede(git, list(mapped)):
        return False
    moved = [(tip, "HEAD", tip)] if tip else []
    moved += [
        (sha, name, commit) for sha, name, commit in named if commit.encode() in mapped
    ]
    for sha, _, commit in moved:
        if sha != commit and not _retags(git, sha.encode(), mapped):
            return False
    moves = [
        f"update {name} {mapped[sha.encode()].decode()} {sha}\n"
        for sha, name, commit in moved
        if commit.encode() in mapped
    ]
    if not moves:
        return True
    return (
        git(
            "update-ref",
            "-m",
            "autop: commit as the job's identity",
            "--stdin",
            data="".join(moves).encode(),
        )
        is not None
    )


_UNSETTLED = (
    "autop: the commits this job made could not take the job's identity; "
    "pushing is refused until they do\n"
)


_UNCHECKED = (
    "autop: could not read the guard that keeps this job's commits from a "
    "push until they take the job's identity; the command did not run\n"
)


_SUPERSEDED_PUSH = (
    "autop: this push could publish {}, which a rewrite replaced to give it "
    "the job's identity; push the rewritten branch instead and delete any "
    "local branch or tag that still reaches it\n"
)


_UNGUARDED = (
    "autop: could not record the guard that keeps this job's commits from a "
    "push until they take the job's identity; the command did not run\n"
)


_NO_ALLOWANCE = (
    "autop: could not ask the runner which refs this job may push; "
    "the push did not run\n"
)


def _allowances(scope: str | None = None) -> tuple[list[str], str, str, bool] | None:
    """Each push allowance in force, `AUTOP_PUSH_REFS` and the job broker's,
    which the agent cannot unset or replace (spec 042 S6.2, #203), and the
    broker's one repository ("" for any), scratch root ("" for none), and
    whether ordinary job-branch shorthand may be qualified; None when the
    broker does not answer. The job's shim names the broker's socket itself,
    and git's credential helper asks the same one."""
    environment = os.environ.get("AUTOP_PUSH_REFS", "")
    allowed, repo, scratch = [environment], "", ""
    qualify = False
    socket_path = os.environ.get("AUTOP_TOKEN_SOCKET")
    if scope is None:
        scope = os.environ.get("AUTOP_RUNNER_PUSH_SCOPE", "")
    if socket_path:
        try:
            refs, repo, scratch, broker_shorthand = request_push_refs(
                socket_path, scope=scope
            )
        except (OSError, ValueError):
            return None
        allowed.append(refs)
        qualify = bool(refs and broker_shorthand and not environment and not scope)
    return [refs for refs in allowed if refs], repo, scratch, qualify


def _symbolic_head(git: Git) -> str | None:
    """The exact symbolic HEAD ref, or None for detached/unreadable HEAD."""
    out = git("symbolic-ref", "--quiet", "HEAD")
    if out is None:
        return None
    head = out.decode(errors="replace").rstrip("\n")
    return head if head.startswith("refs/heads/") and "\n" not in head else None


def _push_remote(git: Git, head: str) -> str | None:
    """The remote a bare push from `head` selects, when it is unambiguous."""
    branch = head.removeprefix("refs/heads/")
    for key in (
        f"branch.{branch}.pushRemote",
        "remote.pushDefault",
        f"branch.{branch}.remote",
    ):
        out = git("config", "--get", key)
        if out is not None:
            value = out.decode(errors="replace").rstrip("\n")
            return value if value and "\n" not in value else None
    out = git("remote")
    if out is None:
        return None
    remotes = [line for line in out.decode(errors="replace").splitlines() if line]
    if "origin" in remotes:
        return "origin"
    return remotes[0] if len(remotes) == 1 else None


def _push_urls(real: str, globals_: list[str], remote: str | None) -> list[str] | None:
    """Every URL `git push <remote>` would write to, resolved by git under the
    caller's own options, or None when `remote` is no configured remote."""
    if not remote or remote.startswith("-"):
        return None
    done = subprocess.run(
        [real, *globals_, "remote", "get-url", "--push", "--all", remote],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.splitlines() if done.returncode == 0 else None


def _literal_push_urls(
    real: str, globals_: list[str], target: str | None
) -> list[str] | None:
    """The effective push URL for a literal target, or None on config errors."""
    if not target:
        return None
    done = subprocess.run(
        [
            real,
            *globals_,
            "config",
            "--null",
            "--get-regexp",
            r"^url\..*\.(pushinsteadof|insteadof)$",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode not in {0, 1}:
        return None
    rules: dict[str, list[tuple[str, str]]] = {
        "pushinsteadof": [],
        "insteadof": [],
    }
    for record in done.stdout.split("\0"):
        if not record:
            continue
        key, separator, prefix = record.partition("\n")
        kind = key.rpartition(".")[2].lower()
        if not separator or kind not in rules:
            return None
        base = key[4 : -len(kind) - 1]
        rules[kind].append((prefix, base))
    for kind in ("pushinsteadof", "insteadof"):
        best: tuple[str, str] | None = None
        for prefix, base in rules[kind]:
            if target.startswith(prefix) and (
                best is None or len(prefix) > len(best[0])
            ):
                best = prefix, base
        if best is not None:
            prefix, base = best
            return [base + target[len(prefix) :]]
    return [target]


def _resolved(real: str, globals_: list[str], args: list[str]) -> tuple[str, str]:
    """`git push <args>` as a dry run under the same options: its porcelain
    output, naming each remote ref git resolved, and its stderr."""
    dry = push_refs.dry_run(args)
    if dry is None:
        return "", ""
    done = subprocess.run(
        [real, *globals_, "push", *dry],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout, done.stderr


def _alias(real: str) -> Callable[[list[str], str], str | None]:
    def lookup(globals_: list[str], name: str) -> str | None:
        done = subprocess.run(
            [real, *globals_, "config", "--get", f"alias.{name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip() if done.returncode == 0 else None

    return lookup


def main() -> None:
    real, *args = sys.argv[1:]
    out, i = _expand(args, _alias(real))
    if i >= len(out) or (out[i] != "commit" and out[i] not in WRAPPED):
        os.execv(real, [real, *args])
    git = _runner(real, out[:i])

    def deny(message: str, operation: str = "git push") -> None:
        append_refusal("credential-git", operation, message)
        sys.stderr.write(message)
        sys.exit(1)

    if out[i] == "push":
        allowance = _allowances()
        # A runner-only preservation capability authorizes this wrapper, not
        # the real git process or repository-controlled pre-push hooks.
        scope = os.environ.pop("AUTOP_RUNNER_PUSH_SCOPE", "")
        if allowance is None:
            deny(_NO_ALLOWANCE)
        allowed, repo, scratch, qualify = allowance
        push_args = out[i + 1 :]
        if qualify and len(allowed) == 1:
            head = _symbolic_head(git)
            remote = (
                _push_remote(git, head)
                if head == allowed[0] and push_refs.repository(push_args) is None
                else None
            )
            push_args = push_refs.qualify_job_branch(
                push_args, allowed[0], head or "", remote
            )
            out = [*out[: i + 1], *push_args]
        pin_push = bool(allowed)
        if scratch:
            remote = push_refs.repository(push_args)
            resolved = _push_urls(real, out[:i], remote)
            urls = (
                resolved
                if resolved is not None
                else _literal_push_urls(real, out[:i], remote)
            )
            if urls is not None and push_refs.inside_scratch(urls, scratch):
                allowed, repo = [], ""
        for refs in allowed:
            refused = push_refs.refused(push_args, refs)
            if refused:
                deny(refused)
        local = os.path.isabs(repo)
        if repo:
            remote = push_refs.repository(push_args)
            urls = _push_urls(real, out[:i], remote)
            if local and urls is None:
                urls = _literal_push_urls(real, out[:i], remote)
            refused = push_refs.repo_refused(remote, urls, repo)
            if refused:
                deny(refused)
            if local:
                os.environ["GIT_ALLOW_PROTOCOL"] = "file"
                push_args = push_refs.local_receive_pack(push_args)
                out = [*out[: i + 1], *push_args]
        if pin_push:  # after the caller's own `-c`s: the last one wins
            pins = ["-c", "push.followTags=false", "-c", "push.recurseSubmodules=no"]
            args = [*out[:i], *pins, *out[i:]]
        paths = _paths(git)
        if paths is None:
            deny(_UNCHECKED)
        if _paused(paths):
            deny(
                "autop: finish the rebase, cherry-pick or am before pushing; "
                "its commits take the job's identity only once it ends\n"
            )
        guarded = _guarded(paths)
        if guarded is None:
            deny(_UNCHECKED)
        if guarded:
            pending = baseline(git)
            if pending is None or not settle(git, pending[0]):
                deny(_UNSETTLED)
        reached = published(git, push_args)
        if reached is None:
            deny(_UNCHECKED)
        if reached:
            deny(_SUPERSEDED_PUSH.format(", ".join(reached)))
        if allowed:  # what git resolves each destination to (FR-038)
            porcelain, err = _resolved(real, [*out[:i], *pins], push_args)
            for refs in allowed:
                refused = push_refs.resolved_refused(porcelain, refs)
                if refused:
                    append_refusal("credential-git", "git push", refused)
                    sys.stderr.write(err + refused)
                    sys.exit(1)
        if local and _allowances(scope) != allowance:
            deny(_NO_ALLOWANCE)
        os.execv(real, [real, *args])
    start = baseline(git)
    paths = _paths(git)
    guarded = None if paths is None else _guarded(paths)
    if start is None or guarded is None:
        deny(_UNCHECKED, f"git {out[i]}")
    if not guarded and not _record(paths, start[0]):
        deny(_UNGUARDED, f"git {out[i]}")
    code = subprocess.call([real, *_rewrite(args, out, i)])
    if not settle(git, start[0]) and code == 0:
        append_refusal("credential-git", f"git {out[i]}", _UNSETTLED)
        sys.stderr.write(_UNSETTLED)
        code = 1
    sys.exit(128 - code if code < 0 else code)


if __name__ == "__main__":
    main()
