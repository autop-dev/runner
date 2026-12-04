"""The one git environment scrub every `git` subprocess starts from.

`git -C <path> ...` is supposed to operate on `<path>`, but an inherited
`GIT_DIR` (or `GIT_WORK_TREE`, `GIT_COMMON_DIR`, ...) overrides `-C`
entirely: every git call would silently act on whichever repository the
parent process's environment names -- discovery would report one origin for
every clone, and a flow would commit, fetch or push in the wrong repository.
Confirmed by reproduction: with `GIT_DIR` pointing at clone A,
`git -C <clone B> remote get-url origin` answers A's origin. A runner started
from a git hook, or from a shell inside another checkout, inherits exactly
that. `GIT_CONFIG` and every per-invocation `GIT_CONFIG_*` override (count,
key/value pairs, `GIT_CONFIG_PARAMETERS`, global/system file overrides) can
re-point hooks, credential helpers and remotes, so they go too; callers that
need config overrides (the job's credential helper) add their own afterwards.
Inherited `GIT_AUTHOR_*` and `GIT_COMMITTER_*` go as well: the plane names the
identity a job commits as (spec 027), and the machine's never leaks into one.

Used by read-only inspection (`config.git_read_env`) and by the job
environment every flow runs with (`credentials.env.job_env`).
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import stat
import tempfile
import threading
from collections.abc import Mapping
from typing import Any

RUNNER_CREDENTIAL_KEYS = frozenset({"AUTOP_RUNNER_TOKEN", "AUTOP_ENROLL_TOKEN"})
RUNNER_GITCONFIG: pathlib.Path | None = None
_config_dir: tempfile.TemporaryDirectory | None = None
_config_lock = threading.RLock()
HARDENING = (("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"))
_LFS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.required": "true",
}
INSPECTION_FAILED = "inspection failed"
_SECTION = re.compile(
    r"^\[\s*([A-Za-z0-9][A-Za-z0-9.-]*)"
    r'(?:\s+"((?:\\.|[^"\\])*)")?\s*\]\s*(?:[#;].*)?$'
)
_VARIABLE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)(?:\s*=\s*(.*))?$")

GIT_LOCATION_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG",
    }
)
GIT_IDENTITY_PREFIXES = ("GIT_AUTHOR_", "GIT_COMMITTER_")


def scrub(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of `env` without `GIT_LOCATION_KEYS`, any `GIT_CONFIG_*` and
    any `GIT_IDENTITY_PREFIXES` key, with credential prompting disabled
    (`GIT_TERMINAL_PROMPT=0`)."""
    out = {
        k: v
        for k, v in env.items()
        if k not in GIT_LOCATION_KEYS
        and not k.startswith(("GIT_CONFIG_", *GIT_IDENTITY_PREFIXES))
    }
    out["GIT_TERMINAL_PROMPT"] = "0"
    return out


def _private_config(path: pathlib.Path) -> None:
    for item, mode in ((path.parent, 0o700), (path, 0o600)):
        info = item.lstat()
        expected_type = stat.S_ISDIR if item == path.parent else stat.S_ISREG
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode
            or not expected_type(info.st_mode)
        ):
            raise ValueError("runner git configuration is not private")


def write_runner_gitconfig(repos_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Use private ephemeral storage, never bind-mounted state or TMPDIR."""
    global RUNNER_GITCONFIG, _config_dir
    with _config_lock:
        # /tmp is container-local even on Docker Desktop. Resolve macOS's
        # /tmp symlink, then verify every ancestor is controlled by root.
        root = pathlib.Path("/tmp").resolve()
        for parent in (root, *root.parents):
            info = parent.stat()
            if info.st_uid != 0 or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise ValueError("runner git configuration needs a trusted /tmp")
        private = tempfile.TemporaryDirectory(prefix="autop-git-", dir=root)
        path = pathlib.Path(private.name) / "runner.gitconfig"
        _write_config(path, repos_dir)
        _private_config(path)
        _config_dir = private
        RUNNER_GITCONFIG = path
        return path


def _write_config(path: pathlib.Path, repos_dir: pathlib.Path | None) -> None:
    lines = []
    if repos_dir is not None:
        # Git's /* suffix includes clones and sibling worktrees below the
        # configured checkout root; trusting the root alone does not.
        root = str(repos_dir.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        root = root.replace("\n", "\\n").replace("\t", "\\t")
        lines.extend(("[safe]", f'\tdirectory = "{root}"', f'\tdirectory = "{root}/*"'))
    if shutil.which("git-lfs"):
        lines.extend(
            (
                '[filter "lfs"]',
                "\tclean = git-lfs clean -- %f",
                "\tsmudge = git-lfs smudge -- %f",
                "\tprocess = git-lfs filter-process",
                "\trequired = true",
            )
        )
    text = "\n".join(lines) + ("\n" if lines else "")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)


def runner_git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Harden a runner-account git environment without losing job helpers."""
    source = dict(os.environ if base is None else base)
    try:
        count = int(source.get("GIT_CONFIG_COUNT", "0"))
    except (TypeError, ValueError):
        count = 0
    # Only job environments created by credentials.env may carry trusted
    # command-scope entries (the broker helper). Ambient GIT_CONFIG_* is
    # attacker-controlled inheritance and scrubbed rather than replayed.
    existing = (
        [
            (source.get(f"GIT_CONFIG_KEY_{n}"), source.get(f"GIT_CONFIG_VALUE_{n}"))
            for n in range(max(0, count))
        ]
        if source.get("AUTOP_TOKEN_SOCKET")
        else []
    )
    env = scrub(source)
    if source.get("AUTOP_TOKEN_SOCKET"):
        for key, value in source.items():
            if key.startswith(GIT_IDENTITY_PREFIXES):
                env[key] = value
    for key in RUNNER_CREDENTIAL_KEYS:
        env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    with _config_lock:
        if RUNNER_GITCONFIG is None:
            write_runner_gitconfig()
        assert RUNNER_GITCONFIG is not None
        _private_config(RUNNER_GITCONFIG)
        env["GIT_CONFIG_GLOBAL"] = str(RUNNER_GITCONFIG)
    config = [(k, v) for k, v in existing if k is not None and v is not None]
    config.extend(HARDENING)
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for n, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    return env


def _unsafe(key: str, value: str) -> bool:
    key = key.lower()
    if key.startswith("filter.lfs."):
        return key not in _LFS or value != _LFS[key]
    if key.startswith("alias."):
        return value.lstrip().startswith("!")
    if key in {"protocol.allow", "protocol.ext.allow"}:
        return True
    exact = {
        "core.fsmonitor",
        "core.hookspath",
        "core.sshcommand",
        "core.gitproxy",
        "core.askpass",
        "core.editor",
        "core.pager",
        "sequence.editor",
        "diff.external",
        "gpg.program",
        "uploadpack.packobjectshook",
    }
    if key in exact:
        return True
    parts = key.split(".")
    return (
        key.startswith(("credential.", "include.", "includeif.", "filter."))
        or (
            len(parts) >= 3
            and parts[0] == "remote"
            and parts[-1] in {"uploadpack", "receivepack"}
        )
        or (
            len(parts) >= 3
            and parts[0] == "remote"
            and parts[-1] == "vcs"
            and value.lower() == "ext"
        )
        or (
            len(parts) >= 3
            and parts[0] == "remote"
            and parts[-1] in {"url", "pushurl"}
            and value.lower().startswith("ext::")
        )
        or (
            len(parts) >= 3
            and parts[0] == "url"
            and parts[-1] in {"insteadof", "pushinsteadof"}
            and parts[1].lower().startswith("ext::")
        )
        or (
            len(parts) >= 3
            and parts[0] == "diff"
            and parts[-1] in {"textconv", "command"}
        )
        or (len(parts) >= 3 and parts[0] == "merge" and parts[-1] == "driver")
        or (len(parts) >= 3 and parts[0] == "gpg" and parts[-1] == "program")
    )


def _decode_value(raw: str) -> str:
    out: list[str] = []
    quoted = False
    escaped = False
    escapes = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
    for char in raw.strip():
        if escaped:
            if char not in escapes:
                raise ValueError("invalid git config escape")
            out.append(escapes[char])
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and char in "#;":
            break
        else:
            out.append(char)
    if escaped or quoted:
        raise ValueError("unterminated git config value")
    return "".join(out).rstrip()


def _entries(text: str) -> list[tuple[str, str]]:
    logical: list[str] = []
    pending = ""
    # Git recognizes LF and CRLF only. Bare CR and Unicode line separators
    # remain value content; splitting on them can invent a different section.
    for physical in text.replace("\r\n", "\n").split("\n"):
        line = pending + physical
        # Comments end at the physical newline, even when their text ends in
        # a backslash. Scan the accumulated value so quotes spanning a real
        # continuation still protect literal comment characters.
        quoted = escaped = False
        for index, char in enumerate(line):
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted and char in "#;":
                line = line[:index]
                break
        trailing = len(line) - len(line.rstrip("\\"))
        if trailing % 2:
            pending = line[:-1]
            continue
        logical.append(line)
        pending = ""
    if pending:
        raise ValueError("unterminated git config continuation")

    section: tuple[str, str | None] | None = None
    entries: list[tuple[str, str]] = []
    for raw_line in logical:
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        match = _SECTION.fullmatch(line)
        if match:
            # In subsection names a backslash quotes the next character
            # literally (e.g. \t becomes t), unlike value escape decoding.
            subsection = (
                re.sub(r"\\(.)", r"\1", match.group(2))
                if match.group(2) is not None
                else None
            )
            section = (match.group(1), subsection)
            continue
        if section is None:
            raise ValueError("git config variable outside section")
        match = _VARIABLE.fullmatch(line)
        if not match:
            raise ValueError("invalid git config variable")
        name, raw_value = match.groups()
        prefix = section[0]
        if section[1] is not None:
            prefix += f".{section[1]}"
        value = raw_value if raw_value is not None else "true"
        entries.append((f"{prefix}.{name}", _decode_value(value)))
    return entries


def _read_text(path: pathlib.Path) -> str:
    # Universal-newline decoding would turn a bare CR into an invented LF
    # before _entries can apply Git's physical-line rules.
    return path.read_text(encoding="utf-8", newline="")


def _optional_config(path: pathlib.Path) -> list[tuple[str, str]]:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISREG(mode):
        raise OSError(f"git config is not a regular file: {path}")
    return _entries(_read_text(path))


def _git_dirs(path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    marker = path / ".git"
    mode = marker.stat().st_mode
    if stat.S_ISDIR(mode):
        git_dir = marker
    elif stat.S_ISREG(mode):
        line = _read_text(marker).strip()
        if not line.lower().startswith("gitdir:"):
            raise ValueError("invalid gitdir file")
        target = line.split(":", 1)[1].strip()
        if not target or "\n" in target or "\0" in target:
            raise ValueError("invalid gitdir path")
        git_dir = pathlib.Path(target)
        if not git_dir.is_absolute():
            git_dir = marker.parent / git_dir
    else:
        raise OSError(".git is not a file or directory")
    if not stat.S_ISDIR(git_dir.stat().st_mode):
        raise OSError("gitdir is not a directory")

    common_dir = git_dir
    try:
        common_mode = (git_dir / "commondir").stat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(common_mode):
            raise OSError("commondir is not a regular file")
        target = _read_text(git_dir / "commondir").strip()
        if not target or "\n" in target or "\0" in target:
            raise ValueError("invalid commondir path")
        common_dir = pathlib.Path(target)
        if not common_dir.is_absolute():
            common_dir = git_dir / common_dir
        if not stat.S_ISDIR(common_dir.stat().st_mode):
            raise OSError("common git directory is not a directory")
    return common_dir, git_dir


def unsafe_local_config(path: pathlib.Path) -> str | None:
    """Inspect config without Git; return the first unsafe key or failure marker."""
    path = pathlib.Path(path)
    try:
        (path / ".git").stat()
    except FileNotFoundError:
        return None
    except OSError:
        return INSPECTION_FAILED
    try:
        common_dir, git_dir = _git_dirs(path)
    except (OSError, UnicodeError, ValueError):
        return INSPECTION_FAILED
    try:
        for config_path in (common_dir / "config", git_dir / "config.worktree"):
            for key, value in _optional_config(config_path):
                if _unsafe(key, value):
                    return key
    except (OSError, UnicodeError, ValueError):
        return INSPECTION_FAILED
    return None


class UnsafeRepositoryConfig(RuntimeError):
    def __init__(self, key: str):
        self.key = key
        super().__init__(f"unsafe repository configuration: {key}")


def refuse_unsafe_local_config(path: pathlib.Path) -> None:
    key = unsafe_local_config(path)
    if key is not None:
        raise UnsafeRepositoryConfig(key)


def identity(job: Mapping[str, Any]) -> tuple[str, str] | None:
    """The claim reply's `git_identity` as (name, email) when both are
    non-empty strings, else None (spec 027)."""
    ident = job.get("git_identity")
    if not isinstance(ident, dict):
        return None
    name, email = ident.get("name"), ident.get("email")
    if isinstance(name, str) and name and isinstance(email, str) and email:
        return name, email
    return None


def shared_repository_config(separate: bool) -> list[tuple[str, str]]:
    """Git's group-write policy for repositories shared with the agent account."""
    return [("core.sharedRepository", "group")] if separate else []
