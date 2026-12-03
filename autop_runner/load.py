"""What a runner and its host helper report about the machine (control spec
028 US8/US9): load average and cores, memory, free space per disk label, and on
the host Docker's storage totals.

A sample is labels and numbers only — never a hostname, username, path, token
or environment value (FR-040). Every read tolerates failure: an unreadable
source is `None` or a missing label, never an exception, and every subprocess
is bounded by a timeout.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

MEMINFO = pathlib.Path("/proc/meminfo")
LOAD_INTERVAL_SECONDS = 30
DARWIN_SECONDS = 5
DOCKER_DF_SECONDS = 20
DOCKER_TYPES = {
    "Images": "images",
    "Containers": "containers",
    "Local Volumes": "volumes",
    "Build Cache": "build_cache",
}
# Docker prints sizes in decimal units (go-units `HumanSize`).
_UNITS = {"": 1, "k": 10**3, "m": 10**6, "g": 10**9, "t": 10**12, "p": 10**15}
_SIZE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([kKmMgGtTpP]?)B\b")
_PAGE_SIZE = re.compile(r"page size of ([0-9]+) bytes")
LOG = logging.getLogger("autop.load")


def linux_mem(meminfo: pathlib.Path = MEMINFO) -> dict | None:
    """`MemTotal` and `MemAvailable` in bytes; missing or unreadable → `None`."""
    try:
        fields = dict(
            line.split(":", 1)
            for line in meminfo.read_text().splitlines()
            if ":" in line
        )
        return {
            "total": int(fields["MemTotal"].split()[0]) * 1024,
            "available": int(fields["MemAvailable"].split()[0]) * 1024,
        }
    except (OSError, ValueError, KeyError, IndexError):
        return None


def _output(run: Callable[..., Any], argv: list[str], timeout: float) -> str:
    done = run(argv, capture_output=True, text=True, check=False, timeout=timeout)
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, argv[:2])
    return done.stdout or ""


def darwin_mem(run: Callable[..., Any] = subprocess.run) -> dict | None:
    """macOS: `hw.memsize`, and the free, inactive and speculative pages times
    `vm_stat`'s page size; any failure → `None`."""
    try:
        total = int(_output(run, ["sysctl", "-n", "hw.memsize"], DARWIN_SECONDS))
        text = _output(run, ["vm_stat"], DARWIN_SECONDS)
        page = int(_PAGE_SIZE.search(text).group(1))  # type: ignore[union-attr]
        pages = {
            name.strip(): value.strip().rstrip(".")
            for name, _, value in (line.partition(":") for line in text.splitlines())
        }
        free = sum(
            int(pages[f"Pages {kind}"]) for kind in ("free", "inactive", "speculative")
        )
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError):
        return None
    return {"total": total, "available": free * page}


def host_mem(
    system: str, run: Callable[..., Any] = subprocess.run, *, meminfo=MEMINFO
) -> dict | None:
    return darwin_mem(run) if system == "Darwin" else linux_mem(meminfo)


def sample(
    disks: Mapping[str, pathlib.Path],
    *,
    meminfo: pathlib.Path = MEMINFO,
    mem: Callable[[], dict | None] | None = None,
    loadavg: Callable[[], tuple[float, float, float]] = os.getloadavg,
    cpu_count: Callable[[], int | None] = os.cpu_count,
    disk_usage: Callable[[Any], Any] = shutil.disk_usage,
) -> dict:
    """One sample: `cpu`, `mem` (`/proc/meminfo` unless `mem` is given) and
    `disk` per label; a label whose path cannot be read is left out."""
    try:
        load1 = max(0.0, float(loadavg()[0]))
    except OSError:
        load1 = 0.0
    measured = {}
    for label, path in disks.items():
        try:
            usage = disk_usage(path)
        except (OSError, ValueError):
            continue
        measured[label] = {"total": int(usage.total), "free": int(usage.free)}
    try:
        cores = cpu_count() or 1
    except OSError:
        cores = 1
    return {
        "at": datetime.datetime.now(datetime.UTC).isoformat(),
        "cpu": {"load1": round(load1, 2), "cores": cores},
        "mem": mem() if mem is not None else linux_mem(meminfo),
        "disk": measured,
    }


def runner_disks(
    execution: str,
    state_dir: pathlib.Path | None,
    repos_dir: pathlib.Path | None,
) -> dict[str, pathlib.Path]:
    """Named mount points visible to the worker, without putting paths in
    the sample itself. The engine filesystem is meaningful only in the
    container execution mode."""
    disks = {"engine": pathlib.Path("/")} if execution == "container" else {}
    if state_dir is not None:
        disks["state"] = state_dir
    if repos_dir is not None:
        disks["repos"] = repos_dir
    return disks


def parse_docker_size(text: str) -> int:
    """`19.7GB`, `8.2GB (50%)`, `1.2MB`, `0B`, `12.5kB` → bytes."""
    match = _SIZE.match(text.strip())
    if match is None:
        raise ValueError("not a Docker size")
    return round(float(match.group(1)) * _UNITS[match.group(2).lower()])


def docker_df(run: Callable[..., Any] = subprocess.run) -> dict | None:
    """`docker system df` per type as `{"size", "reclaimable"}` bytes; a
    failing, slow or unreadable answer is `None`, logged by type."""
    argv = ["docker", "system", "df", "--format", "{{json .}}"]
    try:
        totals = {}
        for line in _output(run, argv, DOCKER_DF_SECONDS).splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            label = DOCKER_TYPES.get(row.get("Type"))
            if label is not None:
                totals[label] = {
                    "size": parse_docker_size(row["Size"]),
                    "reclaimable": parse_docker_size(row["Reclaimable"]),
                }
        if not totals:
            raise ValueError("no storage types")
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        LOG.warning("docker system df failed (%s)", type(exc).__name__)
        return None
    return totals
