"""`gh` as seen inside a job: fetch the job's token, then exec the real `gh`.

The job's PATH puts a shim named `gh` first; the shim runs this module, which
asks the broker for a token and execs the real binary with `GH_TOKEN` set and
every other GitHub credential variable removed — so `gh` acts as the Coder App
for the job's repository and nothing else. No token → exit 4 without running
`gh` unless the broker allows repository-scoped Solo reads using the local login.
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import unquote, urlsplit

from autop_runner.credentials.broker import request_token
from autop_runner.credentials.git_helper import normalize_gh_repo, normalize_repo
from autop_runner.credentials.refusal_log import append_refusal
from autop_runner.forge.host import CREDENTIAL_HOST

ENV_SOCKET = "AUTOP_TOKEN_SOCKET"
ENV_REAL_GH = "AUTOP_REAL_GH"
_STRIP = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_PAT",
    "GH_HOST",
)


def _target_repo(argv: list[str]) -> str:
    for index, arg in enumerate(argv):
        if arg in {"-R", "--repo"}:
            return normalize_gh_repo(argv[index + 1]) if index + 1 < len(argv) else ""
        if arg.startswith("--repo="):
            return normalize_gh_repo(arg.partition("=")[2])
        if arg.startswith("-R") and len(arg) > 2:
            return normalize_gh_repo(arg[2:])
    args = _subcommand(argv)
    if args[:2] == ["repo", "view"]:
        rest = iter(args[2:])
        for arg in rest:
            if arg in {"--branch", "-b", "--json", "--jq", "-q", "--template", "-t"}:
                next(rest, None)
            elif arg == "--":
                return normalize_gh_repo(next(rest, ""))
            elif not arg.startswith("-"):
                return normalize_gh_repo(arg)
    if args[:1] == ["api"]:
        for arg in args[1:]:
            match = re.fullmatch(r"/?repos/([^/]+/[^/]+)(?:/.*)?", arg)
            if match:
                return normalize_repo(match.group(1))
    return ""


def _deferred_api_allowed(args: list[str], *, read_only: bool = False) -> bool:
    """Read-only API calls plus the existing human-task dependency handoff.

    `read_only` drops the handoff: the authoring chat writes nothing, links
    included (spec 042 S6.2).
    """
    method, explicit, fields = "GET", False, False
    endpoint = ""
    values = {
        "--method",
        "-X",
        "--field",
        "--raw-field",
        "-f",
        "-F",
        "--input",
        "--header",
        "-H",
        "--jq",
        "-q",
        "--template",
        "-t",
        "--hostname",
        "--cache",
        "--preview",
        "-p",
    }
    flags = {"--paginate", "--slurp", "--silent", "--include", "-i", "--verbose"}
    rest = list(args[1:])
    while rest:
        arg = rest.pop(0)
        if arg in flags:
            continue
        flag, sep, value = arg.partition("=")
        if (
            not sep
            and arg[:2] in {"-X", "-f", "-F", "-H", "-q", "-t", "-p"}
            and len(arg) > 2
        ):
            flag, sep, value = arg[:2], "=", arg[2:]
        if flag in values:
            if not sep:
                if not rest:
                    return False
                value = rest.pop(0)
            if flag in {"--method", "-X"}:
                method, explicit = value.upper(), True
            elif flag in {"--field", "--raw-field", "-f", "-F", "--input"}:
                fields = True
        elif arg.startswith("-") or endpoint:
            return False
        else:
            endpoint = arg
    if not endpoint or endpoint.strip("/") == "graphql":
        return False
    if not explicit and fields:
        method = "POST"
    if method == "GET":
        return True
    if read_only:
        return False
    # Only this mutation is needed by the human-task contract. Match the
    # actual endpoint, never a field/header value that happens to look like it.
    return method == "POST" and bool(
        re.fullmatch(
            r"/?repos/[^/]+/[^/]+/issues/\d+/dependencies/blocked_by", endpoint
        )
    )


def _subcommand(argv: list[str]) -> list[str]:
    """The argv after gh's own leading flags (`-R owner/repo` and the like)."""
    args = list(argv)
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag in {"-R", "--repo", "--hostname"} and args:
            args.pop(0)
    return args


_PR_READS = {"view", "list", "diff", "checks", "status"}

# Only known options are forwarded. In particular, list search expressions
# can widen a GitHub search beyond the repository selected by GH_REPO.
_SOLO_READS = {
    "api": ("--paginate --slurp --silent --include -i", "--preview -p"),
    "issue list": ("", "--state -s"),
    "issue view": ("--comments -c", ""),
    "label list": ("", "--order --sort"),
    "pr checks": ("--required --watch --fail-fast", "--interval -i"),
    "pr diff": ("--name-only --patch", "--color --exclude -e"),
    "pr list": ("", "--state -s --base -B --head -H"),
    "pr view": ("--comments -c", ""),
    "release list": ("--exclude-drafts --exclude-pre-releases", "--order -O"),
    "release view": ("", ""),
    "repo view": ("", "--branch -b"),
    "run list": ("--all -a", "--branch -b --status -s --event -e --commit -c"),
    "run view": ("--log --log-failed --exit-status -v", "--job -j --attempt -a"),
    "workflow list": ("--all -a", ""),
    "workflow view": ("--yaml -y", "--ref -r"),
}


def _solo_path(path: str) -> bool:
    return (
        path.isprintable()
        and not any(char in path for char in r"\?#{}%;")
        and not {".", ".."}.intersection(path.split("/"))
    )


def _solo_read_args(argv: list[str], repo: str) -> list[str] | None:
    """Validate a closed argv grammar and drop redundant target selectors."""
    api = argv[:1] == ["api"]
    command = argv[: 1 if api else 2]
    name = " ".join(command)
    if name not in _SOLO_READS or (not api and len(command) != 2):
        return None
    switches, options = (set(flags.split()) for flags in _SOLO_READS[name])
    listing = name.endswith(" list")
    if listing:
        options.update(("--limit", "-L"))
    if name not in {"pr diff", "workflow view"}:
        options.update(("--jq", "-q", "--template", "-t"))
        if not api:
            options.add("--json")
    same_repo = {repo.casefold(), f"{CREDENTIAL_HOST}/{repo.casefold()}"}
    selectors = (
        {"--hostname": {CREDENTIAL_HOST}, "--method": {"get"}, "-X": {"get"}}
        if api
        else dict.fromkeys(("--repo", "-R"), same_repo)
    )
    options.update(selectors)
    args, target = list(command), ""
    rest = iter(argv[len(command) :])
    for arg in rest:
        flag, eq, value = arg.partition("=")
        if not eq and len(arg) > 2 and arg[:2] in options:
            flag, eq, value = arg[:2], "=", arg[2:]
        if flag in options:
            value = value if eq else next(rest, "")
            if not value:
                return None
            if flag in selectors:
                if value.casefold() not in selectors[flag]:
                    return None
            else:
                if flag in {"--job", "-j"} and not re.fullmatch(r"[0-9]+", value):
                    return None
                args.append(f"{flag}={value}")
        elif flag in switches and (not eq or value in {"true", "false"}):
            args.append(arg)
        elif not arg or arg.startswith("-") or target or listing:
            return None
        else:
            target = arg
    if name == "repo view":
        same_repo.add(f"https://{CREDENTIAL_HOST}/{repo.casefold()}")
        if target and target.casefold() not in same_repo:
            return None
        # gh repo view otherwise uses the checkout's remote on some versions.
        return [*args, f"{CREDENTIAL_HOST}/{repo}"]
    if not target:
        return None if api else args
    if api:
        endpoint = target.removeprefix("/")
        path = endpoint.partition("?")[0]
        if not (
            endpoint.isprintable()
            and not set("#{}").intersection(endpoint)
            and path.casefold().startswith(f"repos/{repo}/".casefold())
            and _solo_path(unquote(path))
        ):
            return None
        return [*args, endpoint]
    if command[0] in {"pr", "issue"}:
        kind = "pull" if command[0] == "pr" else "issues"
        scope = re.escape(repo)
        number = re.fullmatch(
            rf"(?:#|{scope}#|https://{re.escape(CREDENTIAL_HOST)}/{scope}/{kind}/)?([0-9]+)",
            target,
            re.IGNORECASE | re.ASCII,
        )
        if number:
            return [*args, number[1]]
        if command[0] == "issue":
            return None
    if name == "run view" and not re.fullmatch(r"[0-9]+", target):
        return None
    return [*args, target] if _solo_path(target) and ":" not in target else None


# What the authoring chat may run (spec 042 S6.2): reads only, as an
# allowlist, so a card, label, release or alias cannot become a filing path.
# None means every subcommand of a read-only command.
_AUTHORING_READS: dict[str, set[str] | None] = {
    "issue": {"view", "list", "status"},
    "pr": _PR_READS,
    "repo": {"view", "list"},
    "label": {"list"},
    "project": {"view", "list", "item-list", "field-list"},
    "release": {"view", "list"},
    "run": {"view", "list"},
    "workflow": {"view", "list"},
    "search": None,
    "status": None,
}


def _authoring_allowed(args: list[str]) -> bool:
    if args[:1] == ["api"]:
        return _deferred_api_allowed(args, read_only=True)
    if not args or args[0] not in _AUTHORING_READS:
        return False
    reads = _AUTHORING_READS[args[0]]
    return reads is None or (len(args) > 1 and args[1] in reads)


def _operation(argv: list[str]) -> str:
    return " ".join(["gh", *_subcommand(argv)[:2]])[:60]


def _refuse(message: str, code: int, argv: list[str]) -> int:
    append_refusal("credential-gh", _operation(argv), message)
    print(message, file=sys.stderr)
    return code


def _refuse_filing(argv: list[str]) -> int:
    # Spec 042 S6.2: the authoring chat reads GitHub but never files; the
    # plane files issues, cards and links after the person confirms.
    return _refuse(
        "autop: filing is done by the plane after you confirm in the console",
        2,
        argv,
    )


def _address_review_base_edit(args: list[str]) -> bool:
    """Whether argv changes a pull's base, which address_review never may."""
    if args[:2] == ["pr", "edit"]:
        value_options = {
            "--add-assignee",
            "--add-label",
            "--add-project",
            "--add-reviewer",
            "--body",
            "-b",
            "--body-file",
            "-F",
            "--milestone",
            "-m",
            "--remove-assignee",
            "--remove-label",
            "--remove-project",
            "--remove-reviewer",
            "--title",
            "-t",
            "--repo",
            "-R",
            "--hostname",
        }
        rest = list(args[2:])
        while rest:
            arg = rest.pop(0)
            if arg == "--":
                return False
            if arg in {"--base", "-B"} or arg.startswith(("--base=", "-B=")):
                return True
            if arg.startswith("-B") and len(arg) > 2:
                return True
            flag, sep, _ = arg.partition("=")
            if flag in value_options and not sep and rest:
                rest.pop(0)
        return False
    if args[:1] != ["api"]:
        return False
    method, endpoint, changes_base = "GET", "", False
    opaque_graphql_body = False
    body_values: list[str] = []
    values = {
        "--method",
        "-X",
        "--field",
        "--raw-field",
        "-f",
        "-F",
        "--input",
        "--header",
        "-H",
        "--jq",
        "-q",
        "--template",
        "-t",
        "--hostname",
        "--cache",
        "--preview",
        "-p",
    }
    rest = list(args[1:])
    while rest:
        arg = rest.pop(0)
        flag, sep, value = arg.partition("=")
        short = arg[1:] if arg.startswith("-") and not arg.startswith("--") else ""
        short = short.lstrip("i")
        if short[:1] in {"X", "f", "F", "H", "q", "t", "p"}:
            flag, value = f"-{short[0]}", short[1:].removeprefix("=")
            sep = "=" if value else ""
        if flag in values:
            if not sep:
                value = rest.pop(0) if rest else ""
            if flag in {"--method", "-X"}:
                method = value.upper()
            elif flag == "--input":
                # Request bodies may carry `base`, including through stdin.
                # Fail closed rather than consuming stdin before gh inherits it.
                changes_base = True
                opaque_graphql_body = True
            else:
                changes_base |= value.partition("=")[0] == "base"
                if flag in {"--field", "--raw-field", "-f", "-F"}:
                    body_values.append(value)
                    key, _, field_value = value.partition("=")
                    opaque_graphql_body |= key == "query" and field_value.startswith(
                        "@"
                    )
        elif not arg.startswith("-") and not endpoint:
            endpoint = arg
    endpoint = urlsplit(endpoint).path
    graphql_base_edit = endpoint.strip("/") == "graphql" and (
        opaque_graphql_body
        or (
            re.search(r"\bupdatePullRequest\b", "\n".join(body_values))
            and re.search(r"\bbaseRefName\b", "\n".join(body_values))
        )
    )
    return bool(graphql_base_edit) or (
        method == "PATCH"
        and changes_base
        and bool(re.fullmatch(r"/?repos/[^/]+/[^/]+/pulls/\d+", endpoint))
    )


def _refuse_base_edit(argv: list[str]) -> int:
    return _refuse(
        "Autop: changing a PR's base is not allowed; add 'Waits-on: #N' "
        "to the PR body instead",
        2,
        argv,
    )


def _job_branch(push_refs: object) -> str | None:
    """The one branch named by a broker push allowance.

    None means no allowance; an empty string means a malformed or multi-ref
    allowance. Branch-bearing jobs intentionally get one destination.
    """
    if push_refs is None or push_refs == "":
        return None
    if not isinstance(push_refs, str):
        return ""
    refs = set(push_refs.replace(",", " ").split())
    if len(refs) != 1:
        return ""
    ref = refs.pop()
    prefix = "refs/heads/"
    return ref[len(prefix) :] if ref.startswith(prefix) else ""


def _pr_create_args(args: list[str], branch: str | None) -> list[str] | None:
    """Pin `gh pr create`; None means its branch allowance cannot permit it."""
    command = _subcommand(args)
    if command[:2] != ["pr", "create"] or branch is None:
        return args
    if not branch:
        return None
    rest = command[2:]
    value_options = {
        "--assignee",
        "-a",
        "--attach",
        "--base",
        "-B",
        "--body",
        "-b",
        "--body-file",
        "-F",
        "--head",
        "-H",
        "--label",
        "-l",
        "--milestone",
        "-m",
        "--project",
        "-p",
        "--recover",
        "--repo",
        "-R",
        "--reviewer",
        "-r",
        "--template",
        "-T",
        "--title",
        "-t",
    }
    short_value_options = {flag for flag in value_options if len(flag) == 2}
    heads: list[str] = []
    command_offset = len(args) - len(command)
    argument_separator: int | None = None
    index = 0
    while index < len(rest):
        arg = rest[index]
        index += 1
        if arg == "--":
            argument_separator = command_offset + 2 + index - 1
            break
        flag, separator, value = arg.partition("=")
        if not separator and arg.startswith("-") and not arg.startswith("--"):
            for offset, short_name in enumerate(arg[1:], start=2):
                short_flag = f"-{short_name}"
                if short_flag not in short_value_options:
                    continue
                flag = short_flag
                value = arg[offset:].removeprefix("=")
                separator = "=" if value else ""
                break
        if flag in value_options:
            if not separator:
                if index == len(rest):
                    if flag in {"--head", "-H"}:
                        return None
                    break
                value = rest[index]
                index += 1
            if flag in {"--head", "-H"}:
                heads.append(value)
    if heads:
        return args if all(head == branch for head in heads) else None
    insertion = argument_separator if argument_separator is not None else len(args)
    return [*args[:insertion], f"--head={branch}", *args[insertion:]]


def _refuse_pr_head(branch: str, argv: list[str]) -> int:
    if branch:
        message = f"autop: this job may create a PR only from its job branch {branch}"
    else:
        message = "autop: this job's PR branch allowance is invalid"
    return _refuse(message, 2, argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if os.environ.get("AUTOP_DEFER_PR") == "1":
        # Every runtime uses this shim. During local pre-review only the
        # runner's separate environment may create or publish a PR.
        args = _subcommand(argv)
        if (args[:1] == ["pr"] and len(args) > 1 and args[1] not in _PR_READS) or (
            args[:1] == ["api"] and not _deferred_api_allowed(args)
        ):
            return _refuse(
                "autop: PR publication and API mutations are deferred "
                "until local pre-review passes",
                2,
                argv,
            )
    if os.environ.get("AUTOP_GH_MODE") == "authoring" and not _authoring_allowed(
        _subcommand(argv)
    ):
        return _refuse_filing(argv)  # before a token is minted
    real = os.environ.get(ENV_REAL_GH)
    socket_path = os.environ.get(ENV_SOCKET)
    if not real or not socket_path:
        return _refuse("autop: gh is only available inside a job", 4, argv)
    try:
        target = _target_repo(argv)
        reads = {
            name.casefold(): name
            for raw in os.environ.get("AUTOP_CREDENTIAL_READ_REPOS", "").split(",")
            if (name := normalize_repo(raw))
        }
        answer = request_token(socket_path, repo=reads.get(target.casefold()))
    except OSError as exc:
        return _refuse(
            f"autop: token broker unavailable: {type(exc).__name__}", 4, argv
        )
    if answer.get("gh_mode") == "solo-read":
        scoped = _solo_read_args(argv, answer["repo"])
        if scoped is None:
            return _refuse("autop: Solo gh only reads the recorded repository", 2, argv)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in (*_STRIP, "GH_DEBUG", "DEBUG")
        }
        env.update(
            GH_REPO=answer["repo"],
            GH_HOST=CREDENTIAL_HOST,
            GH_PROMPT_DISABLED="1",
            GH_NO_UPDATE_NOTIFIER="1",
            GH_TELEMETRY="false",
            GH_PAGER="cat",
        )
        os.execve(real, [real, *scoped], env)
        return 0  # unreachable
    if "token" not in answer:
        return _refuse(f"autop: no publishing token: {answer.get('error')}", 4, argv)
    if answer.get("job_kind") == "address_review" and _address_review_base_edit(
        _subcommand(argv)
    ):
        return _refuse_base_edit(argv)
    if answer.get("gh_mode") == "authoring" and not _authoring_allowed(
        _subcommand(argv)
    ):
        # The broker's mode holds when the environment no longer says it
        # (`env -u AUTOP_GH_MODE gh issue create`); the token is dropped.
        return _refuse_filing(argv)
    branch = _job_branch(answer.get("push_refs"))
    scoped_argv = _pr_create_args(argv, branch)
    if scoped_argv is None:
        return _refuse_pr_head(branch or "", argv)
    argv = scoped_argv
    env = {k: v for k, v in os.environ.items() if k not in _STRIP}
    env["GH_TOKEN"] = answer["token"]
    env["GH_PROMPT_DISABLED"] = "1"
    os.execve(real, [real, *argv], env)
    return 0  # unreachable


if __name__ == "__main__":
    sys.exit(main())
