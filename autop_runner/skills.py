"""Explicit public skill distribution; jobs get their prompts from ATC.

Only install contacts Git. Managed copies retain the historical marker so
updates and the legacy name migration never replace a user's own directory.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess

from autop_runner import gitenv

REPOSITORY = "https://github.com/autop-dev/skills"
SOURCE = pathlib.Path("~/.autop/skills")
MARKER = ".autop-bundled"
TARGETS = {
    "claude": pathlib.Path("~/.claude/skills"),
    "agents": pathlib.Path("~/.agents/skills"),
}


def _git(*args: str) -> str:
    env = (
        gitenv.runner_repository_env(
            pathlib.Path(args[1]), status=args[2:3] == ("status",)
        )
        if args[:1] == ("-C",)
        else gitenv.runner_git_env()
    )
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode:
        # Git diagnostics can contain credential-bearing URLs from local config.
        raise ValueError(
            "skills Git operation failed; check the local checkout and ref"
        )
    return result.stdout.strip()


def _update(source: pathlib.Path, ref: str | None) -> None:
    if ref is not None and (not ref or ref.startswith("-")):
        raise ValueError("--ref must be a tag or commit")
    if source.is_symlink():
        raise ValueError("skills checkout must not be a symlink")
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--", REPOSITORY, str(source))
    else:
        if not (source / ".git").is_dir():
            raise ValueError("skills checkout exists but is not a Git clone")
        if _git("-C", str(source), "remote", "get-url", "origin") != REPOSITORY:
            raise ValueError(
                "skills checkout origin does not match the public repository"
            )
    if _git("-C", str(source), "status", "--porcelain"):
        raise ValueError(
            "skills checkout has local changes; preserve or commit them first"
        )
    if ref is not None:
        _git("-C", str(source), "fetch", "origin", ref)
        _git("-C", str(source), "checkout", "--detach", "FETCH_HEAD")
    else:
        # Returning from a pin follows main again without resetting any local commits.
        _git("-C", str(source), "checkout", "main")
        _git("-C", str(source), "pull", "--ff-only", "origin", "main")


def _managed(target: pathlib.Path) -> bool:
    return (
        not target.is_symlink()
        and target.is_dir()
        and (target / MARKER).is_file()
        and not (target / MARKER).is_symlink()
    )


def installed(dests: list[pathlib.Path]) -> list[str]:
    """Local managed copies, with no checkout read or network access."""
    return sorted(
        {
            p.parent.name
            for dest in dests
            for p in dest.expanduser().glob("*/SKILL.md")
            if _managed(p.parent)
        }
    )


def install(dests: list[pathlib.Path], out=print, *, ref: str | None = None) -> int:
    source = SOURCE.expanduser()
    try:
        _update(source, ref)
        found = sorted(p.parent for p in (source / "skills").glob("*/SKILL.md"))
        if not found:
            raise ValueError("skills checkout contains no skills/*/SKILL.md")
        # Do not follow repository symlinks into unrelated host files when copying.
        if (source / "skills").is_symlink() or any(
            p.is_symlink() for skill in found for p in [skill, *skill.rglob("*")]
        ):
            raise ValueError("skills checkout contains symlinks")
        rc = 0
        for dest in dests:
            dest = dest.expanduser()
            legacy = dest / "add-autop-issue"
            if _managed(legacy):
                shutil.rmtree(legacy)
                out(f"removed legacy skill → {legacy}")
            for skill in found:
                target = dest / skill.name
                if (target.exists() or target.is_symlink()) and not _managed(target):
                    out(f"skip {target}: exists and was not installed by autop")
                    rc = 1
                    continue
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(
                    skill, target, ignore=shutil.ignore_patterns("__pycache__")
                )
                (target / MARKER).write_text("installed by `autop skills install`\n")
                out(f"installed {skill.name} → {target}")
        return rc
    except (ValueError, gitenv.UnsafeRepositoryConfig) as exc:
        out(f"skills install failed: {exc}")
        return 1
    except OSError:
        # OS filenames can expose credential-bearing local paths.
        out("skills install failed; check Git and destination permissions")
        return 1


def main(args) -> int:
    if args.dest:
        dests = [args.dest]
    else:
        names = list(TARGETS) if args.target == "all" else [args.target]
        dests = [TARGETS[n] for n in names]
    if args.skills_command == "list":
        for name in installed(dests):
            print(name)
        return 0
    return install(dests, ref=args.ref)
