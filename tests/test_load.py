"""Load samples (control spec 028 US8/US9): scripted readers and a fake
`run`; no subprocess, no network."""

import logging
import pathlib
import subprocess
from collections import namedtuple

import httpx
import pytest

from autop_runner import load
from autop_runner.client import PlaneClient, PlaneError
from tests.fakeplane import CREDENTIAL, FakePlane

Usage = namedtuple("Usage", "total used free")
MEMINFO = (
    "MemTotal:       16384000 kB\nMemFree:  1000 kB\nMemAvailable:    6291456 kB\n"
)
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               10000.
Pages active:                            200000.
Pages inactive:                           20000.
Pages speculative:                         3000.
Pages throttled:                              0.
"""
DOCKER_DF = (
    '{"Active":"3","Reclaimable":"15.2GB (77%)","Size":"19.7GB",'
    '"TotalCount":"10","Type":"Images"}\n'
    '{"Active":"1","Reclaimable":"0B (0%)","Size":"12.5kB",'
    '"TotalCount":"1","Type":"Containers"}\n'
    '{"Active":"2","Reclaimable":"1.2MB (50%)","Size":"2.4MB",'
    '"TotalCount":"2","Type":"Local Volumes"}\n'
    '{"Active":"0","Reclaimable":"8.2GB","Size":"8.2GB",'
    '"TotalCount":"40","Type":"Build Cache"}\n'
)


class Run:
    """`run` answering each command by its first word."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        answer = self.answers[argv[0]]
        if isinstance(answer, BaseException):
            raise answer
        code, out = answer if isinstance(answer, tuple) else (0, answer)
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")


def test_sample_reads_loadavg_cores_meminfo_and_disks(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO)
    sample = load.sample(
        {"state": tmp_path / "state", "repos": tmp_path / "repos"},
        meminfo=meminfo,
        loadavg=lambda: (1.834, 1.0, 0.5),
        cpu_count=lambda: 8,
        disk_usage=lambda path: Usage(500, 300, 200 if path.name == "state" else 100),
    )
    assert sample["at"].endswith("+00:00")
    assert sample["cpu"] == {"load1": 1.83, "cores": 8}
    assert sample["mem"] == {"total": 16384000 * 1024, "available": 6291456 * 1024}
    assert sample["disk"] == {
        "state": {"total": 500, "free": 200},
        "repos": {"total": 500, "free": 100},
    }


def test_sample_without_meminfo_has_null_mem_and_skips_a_missing_path(tmp_path):
    def usage(path):
        if path.name == "gone":
            raise FileNotFoundError(path)
        if "\0" in str(path):
            raise ValueError("embedded null byte")
        return Usage(10, 5, 5)

    def no_loadavg():
        raise OSError("unavailable")

    def no_cpu_count():
        raise OSError("unavailable")

    sample = load.sample(
        {"home": tmp_path, "repos": tmp_path / "gone", "odd": tmp_path / "a\0b"},
        meminfo=tmp_path / "missing",
        loadavg=no_loadavg,
        cpu_count=no_cpu_count,
        disk_usage=usage,
    )
    assert sample["mem"] is None
    assert sample["cpu"] == {"load1": 0.0, "cores": 1}
    assert sample["disk"] == {"home": {"total": 10, "free": 5}}
    # A given reader replaces /proc/meminfo.
    assert load.sample({}, mem=lambda: {"total": 1, "available": 0})["mem"] == {
        "total": 1,
        "available": 0,
    }


def test_runner_disks_per_execution_mode(tmp_path):
    state, repos = tmp_path / "state", tmp_path / "repos"
    assert load.runner_disks("container", state, repos) == {
        "engine": pathlib.Path("/"),
        "state": state,
        "repos": repos,
    }
    assert load.runner_disks("direct-host", state, repos) == {
        "state": state,
        "repos": repos,
    }
    assert load.runner_disks("direct-host", None, None) == {}


def test_the_client_posts_a_load_sample_and_accepts_the_204():
    plane = FakePlane()
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    assert client.load("host", {"cpu": {"load1": 0.5, "cores": 2}}) is None
    assert plane.loads == [
        {"source": "host", "sample": {"cpu": {"load1": 0.5, "cores": 2}}}
    ]

    # Only `/load` reads a 204 as an answer: anywhere else it is an error.
    def handler(request):
        return httpx.Response(204)

    empty = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=httpx.MockTransport(handler)
    )
    assert empty.load("host", {}) is None
    with pytest.raises(PlaneError, match="204"):
        empty.control_report("started")


def test_darwin_mem_from_sysctl_and_vm_stat(tmp_path):
    run = Run({"sysctl": "17179869184\n", "vm_stat": VM_STAT})
    assert load.darwin_mem(run) == {
        "total": 17179869184,
        "available": (10000 + 20000 + 3000) * 16384,
    }
    assert [argv for argv, _ in run.calls] == [
        ["sysctl", "-n", "hw.memsize"],
        ["vm_stat"],
    ]
    assert all(kwargs["timeout"] == load.DARWIN_SECONDS for _, kwargs in run.calls)
    assert load.host_mem("Darwin", run) == load.darwin_mem(run)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO)
    assert load.host_mem("Linux", run, meminfo=meminfo)["total"] == 16384000 * 1024

    for answers in (
        {"sysctl": "not a number", "vm_stat": VM_STAT},
        {"sysctl": "1", "vm_stat": VM_STAT.replace("page size of 16384", "pages")},
        {"sysctl": "1", "vm_stat": VM_STAT.replace("Pages speculative", "Pages x")},
        {"sysctl": "1", "vm_stat": "Pages free: lots.\n(page size of 4096 bytes)"},
        {"sysctl": (1, ""), "vm_stat": VM_STAT},
        {"sysctl": subprocess.TimeoutExpired("sysctl", 5), "vm_stat": VM_STAT},
        {"sysctl": FileNotFoundError("sysctl"), "vm_stat": VM_STAT},
    ):
        assert load.darwin_mem(Run(answers)) is None


def test_parse_docker_size_table():
    for text, size in (
        ("19.7GB", 19_700_000_000),
        ("8.2GB (50%)", 8_200_000_000),
        ("1.2MB", 1_200_000),
        ("0B", 0),
        ("12.5kB", 12_500),
        ("3TB", 3_000_000_000_000),
        (" 512B ", 512),
    ):
        assert load.parse_docker_size(text) == size, text
    for text in ("", "N/A", "GB", "12.5 parsecs"):
        try:
            load.parse_docker_size(text)
        except ValueError:
            continue
        raise AssertionError(f"{text!r} parsed")


def test_docker_df_parses_the_four_types_and_tolerates_failure(caplog):
    run = Run({"docker": DOCKER_DF})
    assert load.docker_df(run) == {
        "images": {"size": 19_700_000_000, "reclaimable": 15_200_000_000},
        "containers": {"size": 12_500, "reclaimable": 0},
        "volumes": {"size": 2_400_000, "reclaimable": 1_200_000},
        "build_cache": {"size": 8_200_000_000, "reclaimable": 8_200_000_000},
    }
    [(argv, kwargs)] = run.calls
    assert argv == ["docker", "system", "df", "--format", "{{json .}}"]
    assert kwargs["timeout"] == 20

    caplog.set_level(logging.WARNING, logger="autop.load")
    for answer, kind in (
        (subprocess.TimeoutExpired("docker", 20), "TimeoutExpired"),
        (FileNotFoundError("docker"), "FileNotFoundError"),
        ((1, "Cannot connect to the Docker daemon"), "CalledProcessError"),
        ("not json", "JSONDecodeError"),
        ("", "ValueError"),
        ('{"Type":"Images","Size":"lots","Reclaimable":"0B"}', "ValueError"),
        ('{"Type":"Images"}', "KeyError"),
        ("[1, 2]", "AttributeError"),
    ):
        assert load.docker_df(Run({"docker": answer})) is None, answer
        assert f"docker system df failed ({kind})" in caplog.text
