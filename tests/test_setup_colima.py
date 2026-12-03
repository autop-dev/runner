import json
import pathlib
import subprocess

import pytest

from autop_runner.setup import colima

HOME = pathlib.Path("/Users/alice")
ROOT = HOME / "autop"

DEFAULTS_EXCERPT = """\
# Number of CPUs to be allocated to the virtual machine.
# Default: 2
cpu: 2

# Size of the disk in GiB to be allocated to the virtual machine.
disk: 100

# Size of the memory in GiB to be allocated to the virtual machine.
# Default: 2
memory: 2
vmType: vz  # vz on macOS 13+
mountType: virtiofs

# Colima default behaviour: $HOME is mounted writable.
# mounts:
#   - location: ~/secret
#     writable: true
mounts: []

kubernetes:
  enabled: false
"""


def _write(tmp_path, text):
    path = tmp_path / ".colima" / "default" / "colima.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def _ok(stdout):
    return lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=stdout)


def test_profiles_parse_the_ndjson_of_colima_list():
    lines = [
        {
            "name": "default",
            "status": "Running",
            "cpus": 2,
            "memory": 2147483648,
            "disk": 107374182400,
            "arch": "aarch64",
        },
        {
            "name": "work",
            "status": "Stopped",
            "cpus": 4,
            "memory": 8589934592,
            "disk": 64424509440,
        },
    ]
    out = "\n".join(json.dumps(line) for line in lines) + "\nnot json\n"
    assert colima.profiles(_ok(out)) == [
        colima.Profile("default", "Running", 2, 2147483648, 107374182400),
        colima.Profile("work", "Stopped", 4, 8589934592, 64424509440),
    ]
    failed = lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, stdout="")  # noqa: E731
    assert colima.profiles(failed) == []


@pytest.mark.parametrize(
    ("endpoint", "profile"),
    [
        ("unix:///Users/alice/.colima/default/docker.sock", "default"),
        ("unix:///Users/alice/.colima/work/docker.sock", "work"),
        ("unix:///Users/alice/.colima/docker.sock", "default"),  # legacy socket
        ("unix:///var/run/docker.sock", None),
    ],
)
def test_the_profile_comes_from_the_socket(endpoint, profile):
    assert colima.profile_for(endpoint) == profile


def test_the_config_path_sits_beside_the_profiles_socket():
    sock = "unix:///Users/alice/.colima/work/docker.sock"
    assert colima.config_path("work", endpoint=sock) == pathlib.Path(
        "/Users/alice/.colima/work/colima.yaml"
    )
    legacy = "unix:///Users/alice/.colima/docker.sock"
    assert colima.config_path("default", endpoint=legacy) == pathlib.Path(
        "/Users/alice/.colima/default/colima.yaml"
    )


TMP_COLIMA = colima.Mount(pathlib.Path("/tmp/colima"), writable=True)


def test_the_defaults_file_means_the_home_directory_writable(tmp_path):
    config = colima.read_config(_write(tmp_path, DEFAULTS_EXCERPT))
    assert config.mounts == (colima.Mount(tmp_path, writable=True), TMP_COLIMA)
    assert not config.explicit
    assert (config.cpu, config.memory) == (2, 2)
    assert (config.vm_type, config.mount_type) == ("vz", "virtiofs")


def test_an_absent_config_means_the_home_directory(tmp_path):
    path = tmp_path / ".colima" / "default" / "colima.yaml"
    config = colima.read_config(path)
    assert config.mounts == (colima.Mount(tmp_path, writable=True), TMP_COLIMA)
    assert not config.explicit
    work = colima.read_config(tmp_path / ".colima" / "work" / "colima.yaml")
    assert work.mounts[1] == colima.Mount(pathlib.Path("/tmp/colima-work"), True)


def test_a_tab_separated_inline_comment_is_ignored(tmp_path):
    text = (
        "cpu: 4\t# four\n"
        "mounts:\n"
        "  - location: ~/Projects\t# code\n"
        "    writable: true\t# keep it writable\n"
    )
    config = colima.read_config(_write(tmp_path, text))
    assert config.mounts == (colima.Mount(tmp_path / "Projects", writable=True),)
    assert config.cpu == 4
    assert config.exact


def test_explicit_mounts_expand_tilde_and_read_writable(tmp_path):
    text = (
        "cpu: 4\n"
        "mounts:\n"
        "  - location: ~/Projects\n"
        "    writable: true\n"
        "  # a comment between entries\n"
        "  - location: /Volumes/data\n"
        "    writable: false\n"
        "- location: '~'\n"
        "memory: 8\n"
    )
    config = colima.read_config(_write(tmp_path, text))
    assert config.mounts == (
        colima.Mount(tmp_path / "Projects", writable=True),
        colima.Mount(pathlib.Path("/Volumes/data"), writable=False),
        colima.Mount(tmp_path, writable=False),
    )
    assert config.explicit
    assert (config.cpu, config.memory) == (4, 8)


def test_covering_finds_the_mount_that_contains_a_path():
    mounts = (colima.Mount(HOME / "Projects", True), colima.Mount(pathlib.Path("/x")))
    assert colima.covering(mounts, HOME / "Projects" / "autop") == mounts[0]
    assert colima.covering(mounts, HOME / "Projects") == mounts[0]
    assert colima.covering(mounts, HOME / "ProjectsX") is None
    assert colima.covering(mounts, ROOT) is None


def _config(*mounts, explicit=True):
    return colima.ColimaConfig(tuple(mounts), explicit=explicit, home=HOME)


def test_an_uncovered_root_is_proposed_as_a_writable_mount_never_tilde():
    config = _config(colima.Mount(HOME / "Projects", writable=True))
    proposal = colima.propose(
        config, home=ROOT, state=ROOT / "runner", repos_dir=ROOT / "repos"
    )
    assert proposal.add_mounts == (ROOT,)
    assert proposal.home_inside == HOME / "Projects" / "autop"
    argv = colima.start_argv("default", colima.restart_mounts(config, proposal))
    assert argv == [
        "colima",
        "start",
        "-p",
        "default",
        "--mount",
        f"{HOME}/Projects:w",
        "--mount",
        f"{ROOT}:w",
    ]
    assert f"{HOME}:w" not in argv


def test_a_root_at_or_above_tilde_is_never_proposed():
    config = _config(colima.Mount(HOME / "Projects", writable=True))
    proposal = colima.propose(
        config, home=HOME, state=HOME / "runner", repos_dir=HOME / "repos"
    )
    assert proposal.add_mounts == ()


def test_a_read_only_cover_still_needs_the_writable_mount():
    config = _config(colima.Mount(HOME, writable=False))
    proposal = colima.propose(
        config, home=ROOT, state=ROOT / "runner", repos_dir=ROOT / "repos"
    )
    assert proposal.add_mounts == (ROOT,)
    assert proposal.home_inside is None  # no writable mount at all


def test_a_clones_directory_outside_the_root_is_a_second_mount():
    clones = pathlib.Path("/Volumes/data/clones")
    proposal = colima.propose(
        _config(), home=ROOT, state=ROOT / "runner", repos_dir=clones
    )
    assert proposal.add_mounts == (ROOT, clones)


def test_the_implicit_mounts_are_kept_when_mounts_are_added(tmp_path):
    # `mounts: []`: Colima shares ~ and /tmp/colima; a `--mount` list
    # replaces both, so a restart with an addition repeats each of them.
    config = colima.read_config(_write(tmp_path, "mounts: []\n"))
    root = tmp_path / "autop"
    clones = pathlib.Path("/Volumes/data/clones")
    proposal = colima.propose(
        config, home=root, state=root / "runner", repos_dir=clones
    )
    assert proposal.add_mounts == (clones,)  # the root is under ~ already
    assert colima.restart_mounts(config, proposal) == [
        colima.Mount(tmp_path, True),
        TMP_COLIMA,
        colima.Mount(clones, True),
    ]
    assert colima.restart_mounts(config, None) == []  # Colima keeps its default


def test_a_path_with_a_space_is_refused_naming_lima():
    space = HOME / "My Projects" / "autop"
    with pytest.raises(
        ValueError, match=r"Lima .* cannot mount a path that contains a space"
    ):
        colima.propose(
            _config(), home=space, state=space / "runner", repos_dir=space / "repos"
        )


def test_stop_and_start_argv_exact_flags_and_order():
    assert colima.stop_argv("work") == ["colima", "stop", "-p", "work"]
    mounts = [colima.Mount(HOME / "Projects", True), colima.Mount(pathlib.Path("/ro"))]
    assert colima.start_argv("work", mounts, cpu=7, memory=12, vm="vz") == [
        "colima",
        "start",
        "-p",
        "work",
        "--mount",
        f"{HOME}/Projects:w",
        "--mount",
        "/ro",
        "--cpu",
        "7",
        "--memory",
        "12",
        "--vm-type",
        "vz",
    ]
    assert colima.start_argv("default") == ["colima", "start", "-p", "default"]


@pytest.mark.parametrize(
    ("jobs", "cpus", "mem", "want"),
    [
        (1, 10, 24, (3, 4)),
        (5, 10, 24, (7, 12)),
        (12, 10, 24, (10, 12)),  # capped by the host
        (5, 4, 8, (4, 4)),
    ],
)
def test_recommend(jobs, cpus, mem, want):
    assert colima.recommend(jobs, host_cpus=cpus, host_mem_gib=mem) == want


@pytest.mark.parametrize(
    ("listing", "started"),
    [
        ("Name   Status  User File\ncolima started alice ~/Library/...\n", True),
        ("Name   Status  User File\ncolima none\n", False),
        ("Name   Status  User File\npostgresql started alice\n", False),
    ],
)
def test_brew_service_started(listing, started):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=listing)

    assert colima.brew_service_started(run) is started
    assert calls == [["brew", "services", "list"]]
    assert colima.autostart_argv() == ["brew", "services", "start", "colima"]


def test_installed_asks_which():
    assert colima.installed(lambda name: "/opt/homebrew/bin/colima")
    assert not colima.installed(lambda name: None)


@pytest.mark.parametrize(
    "text",
    [
        "mounts: [{location: ~/src, writable: true}]\n",
        "mounts:\n  - location: /data\n    mountPoint: /mnt/data\n    writable: true\n",
    ],
)
def test_a_config_the_parser_cannot_repeat_exactly_is_not_restartable(tmp_path, text):
    assert not colima.read_config(_write(tmp_path, text)).exact


def test_a_missing_config_is_not_restartable(tmp_path):
    path = tmp_path / ".colima" / "default" / "colima.yaml"
    assert not colima.read_config(path).exact
    assert colima.read_config(_write(tmp_path, "mounts: []\n")).exact


def test_a_writable_mount_covers_even_after_a_read_only_parent():
    config = _config(
        colima.Mount(HOME, writable=False), colima.Mount(HOME / "Projects", True)
    )
    root = HOME / "Projects" / "autop"
    proposal = colima.propose(
        config, home=root, state=root / "runner", repos_dir=root / "repos"
    )
    assert proposal.add_mounts == ()


def test_a_read_only_mount_shadows_its_writable_parent():
    # Lima shares the most specific mount: `~/Projects` read-only wins over a
    # writable `~` for a root under it, so the root itself is added.
    config = _config(
        colima.Mount(HOME, writable=True), colima.Mount(HOME / "Projects", False)
    )
    root = HOME / "Projects" / "autop"
    proposal = colima.propose(
        config, home=root, state=root / "runner", repos_dir=root / "repos"
    )
    assert proposal.add_mounts == (root,)
    assert colima.restart_mounts(config, proposal)[-1] == colima.Mount(root, True)


def test_home_inside_is_not_offered_under_a_read_only_nested_mount():
    config = _config(
        colima.Mount(HOME / "Projects", writable=True),
        colima.Mount(HOME / "Projects" / "autop", False),
    )
    proposal = colima.propose(
        config, home=ROOT, state=ROOT / "runner", repos_dir=ROOT / "repos"
    )
    assert proposal.home_inside is None


@pytest.mark.parametrize(
    "entry",
    [
        "  - location: &projects /Users/alice/Projects\n    writable: true\n",
        "  - location: *projects\n    writable: true\n",
        "  - location: !!str /Users/alice/Projects\n    writable: true\n",
        "  - location: /Users/alice/Projects\n    writable: !!bool true\n",
        "  - &entry\n    location: /Users/alice/Projects\n",
        "  - <<: *entry\n",
    ],
)
def test_an_anchor_alias_or_tag_is_not_restartable(tmp_path, entry):
    assert not colima.read_config(_write(tmp_path, "mounts:\n" + entry)).exact


@pytest.mark.parametrize(
    "location",
    [
        r'"/Volumes/data\u002darchive"',  # an escape YAML would decode
        r'"/Volumes/data\\archive"',
        "'/Volumes/it''s'",  # a doubled quote YAML would collapse
        '"/Volumes/data #1"',  # a `#` the comment split cut out
        '/Volumes/data"',
    ],
)
def test_a_quoted_location_the_parser_cannot_decode_is_not_restartable(
    tmp_path, location
):
    text = f"mounts:\n  - location: {location}\n    writable: true\n"
    assert not colima.read_config(_write(tmp_path, text)).exact


def test_a_plainly_quoted_location_is_repeated_exactly(tmp_path):
    text = (
        "mounts:\n"
        '  - location: "/Volumes/data-archive"\n'
        "    writable: 'true'\n"
        "  - location: '~/Projects'  # quoted\n"
        "    writable: true\n"
    )
    config = colima.read_config(_write(tmp_path, text))
    assert config.exact
    assert colima.start_argv("default", colima.restart_mounts(config, None)) == [
        "colima",
        "start",
        "-p",
        "default",
        "--mount",
        "/Volumes/data-archive:w",
        "--mount",
        f"{tmp_path / 'Projects'}:w",
    ]


@pytest.mark.parametrize("key", ["mounts :", '"mounts":', "'mounts' :"])
def test_a_spaced_or_quoted_mounts_key_is_still_the_mounts_list(tmp_path, key):
    # Read as absent, a restart would replace these with `~` and /tmp (S4.2).
    text = f"{key}\n  - location: /Volumes/data\n    writable: true\n"
    config = colima.read_config(_write(tmp_path, text))
    assert config.exact and config.explicit
    assert config.mounts == (colima.Mount(pathlib.Path("/Volumes/data"), True),)


@pytest.mark.parametrize(
    "key",
    [
        r'"mou\u006ets":',  # an escape YAML would decode to `mounts`
        "? mounts\n:",  # a complex key
        "&m mounts:",  # an anchored key
        "!!str mounts:",  # a tagged key
        "{mounts:",  # a flow mapping
    ],
)
def test_a_mounts_key_the_parser_cannot_decode_is_not_restartable(tmp_path, key):
    text = f"{key}\n  - location: /Volumes/data\n    writable: true\n"
    assert not colima.read_config(_write(tmp_path, text)).exact


def test_another_keys_unindented_sequence_keeps_the_parse_exact(tmp_path):
    text = (
        "provision:\n- mode: system\n  script: echo hi\n"
        "mounts:\n- location: /Volumes/data\n  writable: true\n"
    )
    config = colima.read_config(_write(tmp_path, text))
    assert config.exact
    assert config.mounts == (colima.Mount(pathlib.Path("/Volumes/data"), True),)


@pytest.mark.parametrize(
    ("endpoint", "profile"),
    [
        ("unix:///Users/alice/.colima/work/docker.sock", "work"),
        ("unix:///Users/alice/.colima/docker.sock", "default"),
        ("tcp://10.0.0.5:2375", None),  # a remote daemon only named colima
        ("ssh://alice@build-box/Users/alice/.colima/default/docker.sock", None),
        ("unix:///var/run/docker.sock", None),
    ],
)
def test_only_this_machines_colima_socket_names_a_restartable_profile(
    endpoint, profile
):
    home = pathlib.Path("/Users/alice/.colima")
    assert colima.local_profile(endpoint, home=home) == profile


def test_a_symlinked_socket_names_the_profile_it_points_at(tmp_path):
    target = tmp_path / ".colima" / "work" / "docker.sock"
    link = tmp_path / "docker.sock"
    link.symlink_to(target)
    assert colima.local_profile(f"unix://{link}", home=tmp_path / ".colima") == "work"


@pytest.mark.parametrize("socket", ["default/docker.sock", "docker.sock"])
def test_another_users_socket_of_the_same_profile_is_not_this_users(socket):
    # `colima stop -p default` stops this user's instance, not Bob's (FR-033).
    endpoint = f"unix:///Users/bob/.colima/{socket}"
    assert colima.local_profile(endpoint, home=pathlib.Path("/Users/bob/.colima"))
    assert (
        colima.local_profile(endpoint, home=pathlib.Path("/Users/alice/.colima"))
        is None
    )


def test_the_colima_home_is_colimas_own_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("COLIMA_HOME", str(tmp_path / "c"))
    assert colima.colima_home() == tmp_path / "c"
    monkeypatch.delenv("COLIMA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert colima.colima_home() == tmp_path / ".colima"


def test_an_indented_root_mapping_is_not_exact(tmp_path):
    # Valid YAML whose keys a column-0 parse skips: a restart from it would
    # replace the real mounts with Colima's defaults (FR-030).
    text = "  cpu: 2\n  mounts:\n    - location: /Volumes/data\n      writable: true\n"
    config = colima.read_config(_write(tmp_path, text))
    assert not config.exact
