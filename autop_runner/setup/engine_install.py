"""A machine with no running container engine: what is there, what to run.

The facts (`situation`, Homebrew and its prefix, the macOS version, Docker
Desktop) and the argv the wizard runs on consent — `brew install colima docker
docker-compose`, then `colima start` with the root writable, never `~`. The
Compose plugin link is done here in Python. On Linux and without Homebrew it
only *prints*: installing Docker there needs `sudo`, which the wizard never
runs, so nothing this module returns as an argv starts with `sudo`.
"""

from __future__ import annotations

import os
import pathlib
import shlex
import subprocess
from collections.abc import Callable

from autop_runner.setup import colima, preflight

FORMULAE = ["colima", "docker", "docker-compose"]
DOCKER_DESKTOP = pathlib.Path("/Applications/Docker.app")
OS_RELEASE = pathlib.Path("/etc/os-release")
PLUGIN = "opt/docker-compose/bin/docker-compose"


def situation(
    *,
    which: Callable[[str], str | None],
    run: Callable[..., subprocess.CompletedProcess],
) -> str:
    """`no-cli`, `no-daemon` or `ok`."""
    if not preflight.docker_cli(which):
        return "no-cli"
    server = preflight._command(
        run, ["docker", "version", "--format", "{{.Server.Version}}"]
    )
    return "ok" if server and server.strip() else "no-daemon"


def engine_installed(which: Callable[[str], str | None]) -> bool:
    """Docker Engine, not only its CLI: `docker-ce-cli` alone has no `dockerd`
    and no service to enable."""
    return preflight.docker_cli(which) and which("dockerd") is not None


def homebrew(which: Callable[[str], str | None]) -> pathlib.Path | None:
    found = which("brew")
    return pathlib.Path(found) if found else None


def brew_prefix(run: Callable[..., subprocess.CompletedProcess]) -> pathlib.Path | None:
    """`/opt/homebrew` on Apple Silicon, `/usr/local` on Intel: asked, not
    assumed (FR-044)."""
    prefix = preflight._command(run, ["brew", "--prefix"])
    return pathlib.Path(prefix.strip()) if prefix and prefix.strip() else None


def macos_major(mac_ver: Callable[[], tuple]) -> int:
    """`platform.mac_ver()[0]` is `"14.5"`; 0 when it says nothing."""
    release = mac_ver()[0] or ""
    head = release.split(".")[0]
    return int(head) if head.isdigit() else 0


def docker_desktop_installed(path: pathlib.Path = DOCKER_DESKTOP) -> bool:
    return path.is_dir()


def launch_docker_desktop_argv() -> list[str]:
    return ["open", "-a", "Docker"]


def macos_plan(
    *,
    home: pathlib.Path,
    cpu: int | None,
    memory: int | None,
    macos_major: int,
    profile: str = "default",
) -> list[list[str]]:
    """Install, then start the profile (the default unless the Docker context
    names another) with only the root mounted. `vz`/`virtiofs` need macOS 13;
    older keeps Colima's default VM type."""
    vz = macos_major >= 13
    start = colima.start_argv(
        profile,
        [colima.Mount(home, writable=True)],
        cpu=cpu,
        memory=memory,
        vm="vz" if vz else None,
        mount_type="virtiofs" if vz else None,
    )
    return [["brew", "install", *FORMULAE], start]


def docker_config_dir() -> pathlib.Path:
    """Where the Docker CLI looks for `cli-plugins`: `$DOCKER_CONFIG`, as the
    CLI itself reads it, else `~/.docker`."""
    return pathlib.Path(
        os.environ.get("DOCKER_CONFIG") or pathlib.Path.home() / ".docker"
    )


def manual_commands(plan: list[list[str]]) -> list[str]:
    """The plan as lines to paste, the plugin link between install and start.
    As `link_compose_plugin` does: a file already there is moved aside out of
    the plugin directory, never deleted, and a link (dangling or older) is
    replaced by Homebrew's. Under `$DOCKER_CONFIG` when it is set."""
    install, *rest = plan
    custom = os.environ.get("DOCKER_CONFIG")
    docker = shlex.quote(custom) if custom else "~/.docker"
    plugin = f"{docker}/cli-plugins/docker-compose"
    link = [
        f"mkdir -p {docker}/cli-plugins",
        f"if [ -e {plugin} ] && [ ! -L {plugin} ]; then "
        f"mv {plugin} {docker}/docker-compose.old.$(date +%s); fi",
        f'ln -sfn "$(brew --prefix)/{PLUGIN}" {plugin}',
    ]
    return [shlex.join(install), *link, *(shlex.join(argv) for argv in rest)]


def link_compose_plugin(
    prefix: pathlib.Path,
    docker_dir: pathlib.Path | None = None,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> pathlib.Path:
    """Homebrew's `docker-compose` is a plugin the CLI finds only under
    `cli-plugins` in its configuration directory (`$DOCKER_CONFIG`, else
    `~/.docker`), ahead of every other plugin directory. A plugin
    from another install, file or link, is kept only when it answers a
    version preflight accepts; a stale (dangling) or older link is replaced,
    and an older file is moved aside to `docker-compose.old` there, out
    of the plugin directory, so the CLI finds Homebrew's. An earlier backup
    is never overwritten: a later one takes `docker-compose.old.1`, `.2`, …."""
    docker = docker_dir or docker_config_dir()
    plugins = docker / "cli-plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    link = plugins / "docker-compose"
    if link.exists():
        found = preflight._command(run, [str(link), "version", "--short"])
        if found is not None and preflight._version(found) >= preflight.MIN_COMPOSE:
            return link
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        backup = docker / "docker-compose.old"
        n = 0
        while backup.exists() or backup.is_symlink():
            n += 1
            backup = docker / f"docker-compose.old.{n}"
        link.rename(backup)
    link.symlink_to(prefix / PLUGIN)
    return link


def homebrew_hint() -> list[str]:
    return [
        "Homebrew is not installed. Install it (https://brew.sh):",
        '  /bin/bash -c "$(curl -fsSL '
        'https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"',
        "then install and start Colima (open source, installed with Homebrew):",
    ]


def _os_release(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def linux_commands(os_release_text: str, *, installed: bool = False) -> list[str]:
    """Docker Engine for the detected family (skipped when the engine is
    already `installed` and only the daemon is down), the group and the enable lines.
    Printed for the operator; the wizard runs none of them."""
    fields = _os_release(os_release_text)
    family = {fields.get("ID", ""), *fields.get("ID_LIKE", "").split()}
    if family & {"debian", "ubuntu"}:
        distro = "ubuntu" if "ubuntu" in family else "debian"
        repo = f"https://download.docker.com/linux/{distro}"
        install = [
            "sudo apt-get update",
            "sudo apt-get install -y ca-certificates curl",
            "sudo install -m 0755 -d /etc/apt/keyrings",
            f"sudo curl -fsSL {repo}/gpg -o /etc/apt/keyrings/docker.asc",
            "sudo chmod a+r /etc/apt/keyrings/docker.asc",
            'echo "deb [arch=$(dpkg --print-architecture) '
            f"signed-by=/etc/apt/keyrings/docker.asc] {repo} "
            '$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}") '
            'stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null',
            "sudo apt-get update",
            "sudo apt-get install -y docker-ce docker-ce-cli containerd.io "
            "docker-buildx-plugin docker-compose-plugin",
        ]
    elif family & {"fedora", "rhel", "centos"}:
        # Fedora's dnf5 spells the repository option differently from dnf4.
        # RHEL clones name `rhel` (or are CentOS); Fedora derivatives do not.
        ident, like = fields.get("ID", ""), fields.get("ID_LIKE", "").split()
        distro = (
            "centos"
            if ident == "centos"
            else "rhel"
            if ident == "rhel" or "rhel" in like
            else "fedora"
        )
        repo = f"https://download.docker.com/linux/{distro}/docker-ce.repo"
        dnf4 = f"sudo dnf config-manager --add-repo {repo}"
        dnf5 = f"sudo dnf config-manager addrepo --from-repofile={repo}"
        version = fields.get("VERSION_ID", "")
        if distro != "fedora":
            add = dnf4
        elif ident == "fedora" and version.isdigit():
            # Fedora 41 made dnf5 the `dnf`.
            add = dnf5 if int(version) >= 41 else dnf4
        else:
            # A derivative's version says nothing about its dnf: ask it.
            add = f"if dnf --version | grep -q '^dnf5'; then {dnf5}; else {dnf4}; fi"
        install = [
            "sudo dnf -y install dnf-plugins-core",
            add,
            "sudo dnf install -y docker-ce docker-ce-cli containerd.io "
            "docker-buildx-plugin docker-compose-plugin",
        ]
    else:
        install = [
            "# Install Docker Engine and its Compose plugin for your distribution:",
            "# https://docs.docker.com/engine/install/",
        ]
    return [
        *([] if installed else install),
        "sudo usermod -aG docker $USER",
        "sudo systemctl enable --now docker",
        "# then log out and back in so the docker group applies",
    ]
