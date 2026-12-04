"""Per-repository Flutter SDK selection and mobile job environment."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import tomllib

from autop_runner import gitenv
from autop_runner.config import MobileProfile

FLUTTER_REPOSITORY = "https://github.com/flutter/flutter.git"
INSTALL_TIMEOUT_SECONDS = 900
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")

log = logging.getLogger("autop.runner.flutter_sdk")


def _read(path: pathlib.Path) -> str | None:
    try:
        return path.read_text() if path.is_file() else None
    except (OSError, UnicodeDecodeError):
        return None


def _candidates(cwd: pathlib.Path):
    text = _read(cwd / ".fvmrc")
    if text is not None:
        try:
            value = json.loads(text).get("flutter")
        except (ValueError, AttributeError):
            value = None
        if isinstance(value, str):
            yield value, ".fvmrc"
    for name in ("mise.toml",):
        text = _read(cwd / name)
        if text is None:
            continue
        try:
            tools = tomllib.loads(text).get("tools", {})
        except tomllib.TOMLDecodeError:
            break
        value = tools.get("flutter") if isinstance(tools, dict) else None
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, dict):
            value = value.get("version")
        if isinstance(value, str):
            yield value, name
        break
    for line in (_read(cwd / ".tool-versions") or "").splitlines():
        words = line.split("#", 1)[0].split()
        if len(words) >= 2 and words[0] == "flutter":
            yield words[1], ".tool-versions"
            break


def declared(cwd: pathlib.Path) -> str | None:
    """Return the first plain Flutter version declared by the repository."""
    for raw, source in _candidates(cwd):
        if _VERSION.fullmatch(raw):
            return raw
        log.info("flutter: ignoring %r from %s; expected N.N.N", raw, source)
    return None


def ensure(
    version: str, root: pathlib.Path, *, run=subprocess.run
) -> pathlib.Path | None:
    """Return an installed official Flutter SDK, or ``None`` on failure."""
    if not _VERSION.fullmatch(version):
        return None
    parent = root / "flutter"
    destination = parent / version
    if (destination / "bin/flutter").is_file():
        gitenv.refuse_unsafe_local_config(destination)
        return destination
    temporary: pathlib.Path | None = None
    options = {
        "capture_output": True,
        "text": True,
        "check": True,
        "timeout": INSTALL_TIMEOUT_SECONDS,
        "env": gitenv.runner_git_env(),
    }
    try:
        parent.mkdir(parents=True, exist_ok=True)
        temporary = pathlib.Path(tempfile.mkdtemp(prefix=f".{version}-", dir=parent))
        run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                version,
                FLUTTER_REPOSITORY,
                str(temporary),
            ],
            **options,
        )
        gitenv.refuse_unsafe_local_config(temporary)
        run(
            [str(temporary / "bin/flutter"), "--version", "--suppress-analytics"],
            **options,
        )
        os.replace(temporary, destination)
        return destination
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        log.warning("flutter: install %s failed: %s", version, detail)
        return None
    finally:
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)


def job_env(
    profile: MobileProfile,
    cwd: pathlib.Path,
    env: dict,
    root: pathlib.Path,
    *,
    run=subprocess.run,
) -> dict:
    """Build the mobile environment for one job, without mutating ``env``."""
    requested = declared(cwd)
    sdk = ensure(requested, root, run=run) if requested else None
    if sdk is None and requested != profile.flutter:
        sdk = ensure(profile.flutter, root, run=run)
    paths = [] if sdk is None else [str(sdk / "bin")]
    paths.extend(
        str(profile.android_home / suffix)
        for suffix in ("platform-tools", "emulator", "cmdline-tools/latest/bin")
    )
    return {
        **env,
        "PATH": os.pathsep.join([*paths, env.get("PATH", "")]),
        "ANDROID_HOME": str(profile.android_home),
        "ANDROID_SDK_ROOT": str(profile.android_home),
        "JAVA_HOME": str(profile.java_home),
    }
