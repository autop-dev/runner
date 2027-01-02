"""The environment a job's subprocesses (git, gh, the agent CLI) run with.

* `AUTOP_TOKEN_SOCKET` — the broker; the only credential-related value set.
* git: `GIT_CONFIG_COUNT/KEY_n/VALUE_n` (git ≥ 2.31) first *clear* every
  inherited credential helper (an OS keychain could otherwise answer with the
  customer's own identity), then install ours; prompts are disabled.
* gh: a per-job bin dir with a `gh` shim is prepended to PATH, and the real
  binary is recorded for the wrapper.
* Every git location/config override is removed first (`gitenv.scrub`).
* git identity: `GIT_AUTHOR_*`/`GIT_COMMITTER_*` name and email come from the
  claim reply's `git_identity` (spec 027); git's environment precedence makes
  them win over every gitconfig, and the scrub drops any inherited ones. A
  `git` shim in the same bin dir drops `--author` from a commit and adds
  `--reset-author` to one that reuses an earlier one (`--amend`, `-C`, `-c`),
  whose author git keeps; aliases are expanded first, and a replay (`am`,
  `cherry-pick`, `rebase`) is re-attributed when it finishes, and a push
  refused until it has (`git_wrapper`).
  git puts its exec path ahead of PATH for a hook, a `!` alias and every git
  it starts itself, so `GIT_EXEC_PATH` is a per-job copy of the real one (a
  link per entry) whose `git` is the same shim.
* Every credential-shaped variable the runner inherited is removed; provider
  CLI login state is untouched (the CLI reads its own files, D-A/FR-023).
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import shlex
import shutil
import site
import subprocess
import sys
from collections.abc import Mapping
from functools import cache

from autop_runner import gitenv
from autop_runner.credentials import gh_refuse, git_wrapper
from autop_runner.credentials.broker import TokenBroker
from autop_runner.forge.host import CREDENTIAL_URL

FORGE_GIT_DIR = "AUTOP_FORGE_GIT_DIR"
STRIPPED = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_PAT",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "AUTOP_RUNNER_TOKEN",
        "AUTOP_ENROLL_TOKEN",
        "AUTOP_RUNNER_PUSH_SCOPE",
        FORGE_GIT_DIR,
        "GIT_ASKPASS",
        "SSH_ASKPASS",
    }
)


@cache
def _is_site_dir(path: str) -> bool:
    """Whether `path` is a site directory of the shims' interpreter."""
    sites = (*site.getsitepackages(), site.getusersitepackages())
    return os.path.realpath(path) in {os.path.realpath(entry) for entry in sites}


@cache
def _exec_path(real_git: str) -> str | None:
    """The real `git`'s compiled-in exec path, or None when it reports none."""
    done = subprocess.run(
        [real_git, "--exec-path"],
        env=gitenv.runner_git_env({"PATH": os.path.dirname(real_git)}),
        capture_output=True,
        text=True,
        check=False,
    )
    path = done.stdout.strip()
    return path if done.returncode == 0 and os.path.isdir(path) else None


def _link_exec_path(core: pathlib.Path, real: str, *, separate: bool = False) -> None:
    """Link every entry of exec path `real` into `core` except `git`."""
    core.mkdir(mode=0o750 if separate else 0o700, exist_ok=True)
    core.chmod(0o750 if separate else 0o700)
    for entry in pathlib.Path(real).iterdir():
        if entry.name != "git":
            with contextlib.suppress(FileExistsError):
                (core / entry.name).symlink_to(entry)


def scrubbed(base: Mapping[str, str]) -> dict[str, str]:
    """`base` without repo-redirecting variables (an inherited GIT_DIR would
    send every flow's git to one repository) and without credentials. The
    login probe (spec 029) runs its CLI with exactly this."""
    return {
        k: v
        for k, v in gitenv.scrub(dict(base)).items()
        if k not in STRIPPED and not k.startswith("AUTOPILOT_")
    }


def agent_env(base: Mapping[str, str]) -> dict[str, str]:
    """Keep the job's broker environment while dropping runner routing data."""
    env = dict(base)
    env.pop(FORGE_GIT_DIR, None)
    return env


def job_env(
    broker: TokenBroker, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    base = dict(os.environ if base is None else base)
    # Scrubbed first (the identity variables too); the job's identity and
    # our helper config are layered on top below.
    env = scrubbed(base)
    solo = gitenv.RUNNER_PROFILE == "solo"
    ident = gitenv.identity(broker.job or {})
    if ident is not None:
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = ident
    bin_dir = broker.dir / "bin"
    separate = bool(getattr(getattr(broker, "isolation", None), "separate", False))
    shim_mode = 0o750 if separate else 0o700
    bin_dir.mkdir(mode=shim_mode, exist_ok=True)
    bin_dir.chmod(shim_mode)
    python = shlex.quote(sys.executable)
    root = str(pathlib.Path(__file__).resolve().parents[2])
    # Git and gh run inside job checkouts. Never import their autop_runner
    # package in place of the runner that owns the credential broker.
    shim = bin_dir / "gh"
    if solo:
        env.pop("AUTOP_REAL_GH", None)
        env["GIT_ALLOW_PROTOCOL"] = "file"
    real_gh = (
        shutil.which("gh", path=base.get("PATH", ""))
        if not solo or broker.solo_gh_repo
        else None
    )
    script = (
        f'#!/bin/sh\nexec {python} -P -m autop_runner.credentials.gh_wrapper "$@"\n'
    )
    if solo:
        script = gh_refuse.SCRIPT
        if real_gh:
            # Bind the executable and the broker even if the agent changes
            # their environment variables. Import from the runner's own path.
            launch = shlex.quote(
                f"import sys; sys.path.insert(0, {root!r}); "
                "from autop_runner.credentials.gh_wrapper import main; sys.exit(main())"
            )
            script = (
                "#!/bin/sh\n"
                f"export AUTOP_TOKEN_SOCKET={shlex.quote(str(broker.socket_path))}\n"
                f"export AUTOP_REAL_GH={shlex.quote(os.path.abspath(real_gh))}\n"
                f'exec {python} -I -c {launch} "$@"\n'
            )
    shim.write_text(script)
    if real_gh:
        env["AUTOP_REAL_GH"] = real_gh
    shim.chmod(shim_mode)
    real_git = shutil.which("git", path=base.get("PATH", ""))
    if real_git:
        git = shlex.quote(real_git)
        wrapper = f"{python} -P -m autop_runner.credentials.git_wrapper {git}"
        builtins = "|".join(sorted(git_wrapper.BUILTINS - git_wrapper.WRAPPED))
        # The shim names the broker itself: a push asks it for the job's
        # allowance, which unsetting the variable cannot skip (spec 042 S6.2).
        sock = shlex.quote(str(broker.socket_path))
        text = (
            f"#!/bin/sh\nAUTOP_TOKEN_SOCKET={sock}; export AUTOP_TOKEN_SOCKET\n"
            f'case "$1" in {builtins}) exec {git} "$@" ;; esac\n'
            f'exec {wrapper} "$@"\n'
        )
        dirs = [bin_dir]
        real_exec = _exec_path(real_git)
        if real_exec:
            core = broker.dir / "git-core"
            _link_exec_path(core, real_exec, separate=separate)
            env["GIT_EXEC_PATH"] = str(core)
            dirs.append(core)
        for directory in dirs:
            shim = directory / "git"
            shim.write_text(text)
            shim.chmod(shim_mode)
    env["PATH"] = f"{bin_dir}{os.pathsep}{base.get('PATH', '')}"
    env["AUTOP_TOKEN_SOCKET"] = str(broker.socket_path)
    repository = (broker.job or {}).get("repo") or {}
    repo = broker.audit_repo or repository.get("full_name")
    env["AUTOP_JOB_REPO"] = repo if isinstance(repo, str) else ""
    if solo:
        git_dir = repository.get("git_dir")
        if isinstance(git_dir, str) and git_dir:
            env[FORGE_GIT_DIR] = git_dir
    # Keep routing metadata outside AUTOP_READ_REPO_<NAME> checkout variables.
    env["AUTOP_CREDENTIAL_READ_REPOS"] = ",".join(sorted(broker.read_repos))
    config = [("credential.helper", "")]  # clear inherited helpers (keychain, store)
    if not solo:
        helper = f"!{python} -P -m autop_runner.credentials.git_helper"
        config.extend(
            [
                (f"credential.{CREDENTIAL_URL}.helper", helper),
                (f"credential.{CREDENTIAL_URL}.useHttpPath", "true"),
            ]
        )
    config.extend(gitenv.shared_repository_config(separate))
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for n, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    # pip resolves "already satisfied" against PYTHONPATH, so exporting an
    # installed runner's site-packages left job venvs without httpx. A checkout
    # still needs its root because the git shim runs Python with -P.
    if not _is_site_dir(root):
        env["PYTHONPATH"] = os.pathsep.join(
            entry for entry in (root, env.get("PYTHONPATH")) if entry
        )
    return env
