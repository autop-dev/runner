"""The remote refs a job's `git push` may write.

`AUTOP_PUSH_REFS` was introduced for the authoring chat's
`authoring/<session id>` branch (spec 042 S6.2). Branch-bearing execution jobs
now receive the same broker-held single-ref allowance (runner #203), so an
agent cannot publish work from a branch other than the job branch.

The git shim calls `refused` before any other push check. Only a refspec that
names its fully qualified destination counts: `src:dst` with `dst` under
`refs/`. An unqualified `dst` is refused because git resolves it against the
remote's refs first (an existing remote tag `authoring/s1` makes
`HEAD:authoring/s1` write `refs/tags/authoring/s1`). Anything whose destination
git would choose itself is refused too: no refspec (the configured default),
a source-only refspec (mapped through `remote.<name>.push`),
`--all`/`--branches`/`--mirror`/`--tags`/`--follow-tags`, a submodule push, a
pattern. Options are read only in their exact spellings: git also accepts any
unique abbreviation (`--push-opt origin` makes `origin` the push option's
value), so an option this parser does not know, abbreviated or not, refuses
the push rather than being guessed at; so does an unknown letter in a bundle
of short options (`-fo origin`). The repository is always
the first positional, as in git's `push.c` (`--repo` names it only when there
is none). The shim also runs the push with
`push.followTags=false` and `push.recurseSubmodules=no`, so repository config
cannot add tags or submodule refs.

A qualified `dst` is still matched against the remote's refs: with no
`refs/heads/authoring/s1` there, an existing `refs/tags/refs/heads/authoring/s1`
is what `HEAD:refs/heads/authoring/s1` writes (git's `refname_match`). So the
shim then dry-runs the push (`--dry-run --porcelain`), and `resolved_refused`
checks each remote ref git resolved; `--no-dry-run` and `--no-porcelain` are
refused, since they would turn that dry run into a push.

An ordinary branch-bearing job has one broker-held `refs/heads/<branch>`
allowance. When symbolic HEAD is exactly that ref, the wrapper may first turn
`HEAD`, the branch's short name, or an omitted refspec into the explicit
`HEAD:refs/heads/<branch>` form. This qualification is not available to the
environment-held authoring allowance or a runner-owned scoped push.

The repository is pinned too, by the job's broker (`push_repo`): the
first positional must be a configured remote whose every push URL, as git
resolves it (`remote get-url --push --all`, with `insteadOf` and
`pushInsteadOf` applied under the caller's own `-c`s), is
`https://github.com/<control repository>`. A path or URL on the command line,
or a remote pointing at another clone, is refused (spec 042 FR-038).
The one exception is a push whose every resolved URL is a local path inside
the runner-owned scratch directory named by the broker; it skips only these
ref, repository and dry-run resolution checks.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from autop_runner import gitenv
from autop_runner.forge.host import push_url

# `git push`'s options (builtin/push.c), exact spellings only. A valued one
# takes `--name=value` or the next argument; an optional-valued one only
# `--name=value`.
_VALUED = {"--push-option", "--receive-pack", "--exec", "--repo"}
_FLAGS = {
    "--verbose", "--quiet", "--delete", "--dry-run", "--porcelain", "--force",
    "--force-if-includes", "--thin", "--set-upstream", "--progress", "--prune",
    "--no-verify", "--verify", "--atomic", "--ipv4", "--ipv6",
}  # fmt: skip
_OPTIONAL = {"--force-with-lease", "--signed"}
# Not `--dry-run`/`--porcelain`: their negations would undo the shim's dry run.
_NEGATABLE = (_FLAGS - {"--dry-run", "--porcelain"}) | _OPTIONAL | _VALUED
_NEGATABLE |= {"--recurse-submodules"}
_SHORT_FLAGS = set("vqdnfu46")


def _local_path(url: str) -> str:
    if url.startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc or parsed.query or parsed.fragment:
            return ""
        url = unquote(parsed.path)
    return url if os.path.isabs(url) else ""


def inside_scratch(urls: list[str], scratch: str) -> bool:
    """Whether every push URL is a local path within `scratch` by real path."""
    if not urls or not scratch:
        return False
    # The broker supplies the real path captured when it created the directory.
    # Do not resolve it again: an agent replacing that path with a symlink must
    # not retarget the allowance.
    root = os.path.abspath(scratch)
    for url in urls:
        try:
            path = _local_path(url)
            if not path or os.path.commonpath((root, os.path.realpath(path))) != root:
                return False
        except (OSError, ValueError):
            return False
    return True


def _long(name: str, value: str | None) -> str | None:
    """How git reads `--name[=value]`: "flag", "valued" (the value is the next
    argument) or None for anything this check does not read the way git does
    (an abbreviation, a bulk flag, a submodule push)."""
    if value is None and (name in _FLAGS or name in _OPTIONAL):
        return "flag"
    if name in _VALUED or name in _OPTIONAL:
        return "flag" if value is not None else "valued"
    if name == "--recurse-submodules" and value in {"no", "check"}:
        return "flag"
    if value is None and name.startswith("--no-") and f"--{name[5:]}" in _NEGATABLE:
        return "flag"
    return None


def _short(arg: str) -> str | None:
    """How git reads a bundle of short options: "flag", "valued" (`-o`'s
    value is the next argument) or None for a letter this check does not know."""
    for i, letter in enumerate(arg[1:], 1):
        if letter == "o":
            return "flag" if arg[i + 1 :] else "valued"
        if letter not in _SHORT_FLAGS:
            return None
    return "flag"


def _positionals(args: list[str]) -> list[str] | None:
    """The positionals of `git push <args>`, or None for a push whose
    destination git, not the command line, would choose, or whose options
    this check cannot read exactly as git does."""
    read = _read(args)
    return None if read is None else read[0]


def _read_positions(
    args: list[str],
) -> tuple[list[tuple[int, str]], int, bool] | None:
    """The indexed positionals, option-ending index, and `--repo` presence."""
    positional: list[tuple[int, str]] = []
    repo_option = False
    n = 0
    while n < len(args):
        index = n
        arg = args[n]
        n += 1
        if arg == "--":
            return [*positional, *enumerate(args[n:], n)], n - 1, repo_option
        if arg == "-" or not arg.startswith("-"):
            positional.append((index, arg))
            continue
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            kind = _long(name, value if eq else None)
            repo_option = repo_option or name == "--repo"
        else:
            kind = _short(arg)
        if kind is None:
            return None
        if kind == "valued":
            if n == len(args):
                return None
            n += 1
    return positional, len(args), repo_option


def _read(args: list[str]) -> tuple[list[str], int] | None:
    """`_positionals`, and the index of the `--` that ends git's options
    (`len(args)` when there is none)."""
    read = _read_positions(args)
    return None if read is None else ([value for _, value in read[0]], read[1])


def qualify_job_branch(
    args: list[str], allowed: str, head: str, default_remote: str | None
) -> list[str]:
    """Qualify a safe job-branch shorthand, otherwise return `args` unchanged.

    `head` and the sole allowance must be the same full branch ref. The only
    accepted sources are `HEAD` and that branch's short name. With no
    repository positional, `default_remote` makes an otherwise bare push
    explicit so the appended refspec cannot be mistaken for the repository.
    """
    refs = sorted(set(allowed.replace(",", " ").split()))
    prefix = "refs/heads/"
    if len(refs) != 1 or not refs[0].startswith(prefix) or refs[0] == prefix:
        return args
    if head != refs[0]:
        return args
    read = _read_positions(args)
    if read is None:
        return args
    positional, _, repo_option = read
    qualified = f"HEAD:{refs[0]}"
    if not positional:
        return (
            [*args, default_remote, qualified]
            if default_remote and not repo_option
            else args
        )
    if len(positional) == 1:
        return [*args, qualified]
    if len(positional) != 2:
        return args
    index, source = positional[1]
    branch = refs[0].removeprefix(prefix)
    if source not in {"HEAD", branch}:
        return args
    out = list(args)
    out[index] = qualified
    return out


def repository(args: list[str]) -> str | None:
    """The repository `git push <args>` names: its first positional."""
    positional = _positionals(args)
    return positional[0] if positional else None


def repo_refused(remote: str | None, urls: list[str] | None, repo: str) -> str | None:
    """The one-line refusal when the push to `remote` (whose push URLs git
    resolved to `urls`) could reach a repository other than `repo`, else None."""
    if os.path.isabs(repo):
        try:
            if urls and all(
                gitenv.local_git_directory(_local_path(url)) == Path(repo)
                for url in urls
            ):
                return None
        except (OSError, ValueError):
            pass
        return f"autop: this job may push only to its Solo Git directory ({repo})\n"
    want = push_url(repo).lower()
    if (
        remote
        and urls
        and all(
            u.strip().rstrip("/").removesuffix(".git").lower() == want for u in urls
        )
    ):
        return None
    return (
        f"autop: this job may push only to {want}, "
        "through a remote whose every push URL it is\n"
    )


def destinations(args: list[str]) -> list[str] | None:
    """The remote ref each refspec of `git push <args>` writes, or None when
    git, not the command line, would choose one."""
    positional = _positionals(args)
    if positional is None:
        return None
    out: list[str] = []
    for spec in positional[1:]:
        _, colon, dst = spec.lstrip("+").partition(":")
        if not colon or not dst or "*" in spec or "\n" in spec:
            return None
        if not dst.startswith("refs/"):  # git would match it to a remote ref
            return None
        out.append(dst)
    return out or None


def refused(args: list[str], allowed: str) -> str | None:
    """The one-line refusal when `git push <args>` could write a remote ref
    outside `allowed` (whitespace- or comma-separated), else None."""
    refs = sorted(set(allowed.replace(",", " ").split()))
    rule = f"autop: this job may push only to {', '.join(refs)}"
    dests = destinations(args)
    if dests is None:
        return f"{rule}; name it as HEAD:refs/heads/<branch>\n"
    foreign = [d for d in dests if d not in refs]
    return f"{rule}, not {', '.join(foreign)}\n" if foreign else None


def dry_run(args: list[str]) -> list[str] | None:
    """`git push <args>` as the dry run that resolves its destinations: the
    shim's options come after every option of the caller's (a `-q` would
    silence the porcelain output), before its `--`."""
    read = _read(args)
    if read is None:
        return None
    end = read[1]
    ours = ["--dry-run", "--porcelain", "--no-quiet", "--no-verify"]
    return [*args[:end], *ours, *args[end:]]


def local_receive_pack(args: list[str]) -> list[str]:
    """Use the built-in receive program for a pinned local transport."""
    read = _read(args)
    assert read is not None  # The ref fence has already parsed these arguments.
    end = read[1]
    return [*args[:end], "--receive-pack=git-receive-pack", *args[end:]]


def resolved_refused(porcelain: str, allowed: str) -> str | None:
    """The one-line refusal when the remote refs a dry run of the push
    resolved (`git push --dry-run --porcelain`'s output) are not all in
    `allowed`, or when it resolved none, else None."""
    refs = sorted(set(allowed.replace(",", " ").split()))
    rule = f"autop: this job may push only to {', '.join(refs)}"
    dests = [
        fields[1].rpartition(":")[2]
        for fields in (line.split("\t") for line in porcelain.splitlines())
        if len(fields) >= 3 and len(fields[0]) == 1
    ]
    if not dests:
        return f"{rule}; git resolved no destination for this push\n"
    foreign = sorted({d for d in dests if d not in refs})
    if foreign:
        return f"{rule}, not {', '.join(foreign)}, which git matched it to\n"
    return None
