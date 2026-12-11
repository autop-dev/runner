import io
import json
import os
import stat
import subprocess

import pytest

from autop_runner.setup import container
from autop_runner.setup.layout import layout
from tests.probe_sh import run_on_host

DIGEST = "sha256:" + "b" * 64


def test_shared_install_drain_uses_runtime_mounts_and_fixed_grace(tmp_path):
    cid = "a" * 64
    mounts = [
        {"Type": "bind", "Source": str(tmp_path), "Destination": "/home/autop/.autop"}
    ]
    run = Recorder((0, cid), (0, json.dumps(mounts)), (0, cid))
    container.drain_shared_install(tmp_path, run=run)
    assert run.argvs[-1] == ["docker", "stop", "--time", "3900", cid]
    assert all("compose" not in argv for argv in run.argvs)


def test_shared_install_matches_canonical_state_path(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(state, target_is_directory=True)
    cid = "a" * 64
    mounts = [
        {"Type": "bind", "Source": str(state), "Destination": "/home/autop/.autop"}
    ]
    run = Recorder((0, cid), (0, json.dumps(mounts)), (0, cid))
    container.drain_shared_install(alias, run=run)
    assert run.argvs[-1] == ["docker", "stop", "--time", "3900", cid]


@pytest.mark.parametrize(
    "discovery,mounts",
    [
        ("bad", "[]"),
        ("a" * 64 + "\n" + "b" * 64, "[]"),
        ("a" * 64, "not json"),
        ("a" * 64, "[]"),
        (
            "a" * 64,
            '[{"Type":"bind","Source":"/another/home","Destination":"/home/autop/.autop"}]',
        ),
    ],
)
def test_shared_install_refuses_ambiguous_or_foreign_containers(
    tmp_path, discovery, mounts
):
    run = Recorder((0, discovery), (0, mounts))
    with pytest.raises(container.DockerFailed):
        container.drain_shared_install(tmp_path, run=run)
    assert all("stop" not in argv for argv in run.argvs)


def test_shared_install_propagates_failed_discovery_and_stop(tmp_path):
    cid = "a" * 64
    mounts = json.dumps(
        [{"Type": "bind", "Source": str(tmp_path), "Destination": "/home/autop/.autop"}]
    )
    for run in [
        Recorder((1, "unavailable")),
        Recorder((0, cid), (0, mounts), (1, "failed")),
    ]:
        with pytest.raises(container.DockerFailed):
            container.drain_shared_install(tmp_path, run=run)


class Recorder:
    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        code, out = self.results.pop(0) if self.results else (0, "")
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    @property
    def argvs(self):
        return [c["argv"] for c in self.calls]


def test_resolve_digest_pulls_then_reads_the_repo_digest():
    run = Recorder((0, ""), (0, f"ghcr.io/autop-dev/runner@{DIGEST}\n"))
    ref = container.resolve_digest("ghcr.io/autop-dev/runner:0.1.0", run=run)
    assert ref == f"ghcr.io/autop-dev/runner@{DIGEST}"
    assert run.argvs[0] == ["docker", "pull", "ghcr.io/autop-dev/runner:0.1.0"]
    assert run.argvs[1][:3] == ["docker", "image", "inspect"]


def test_resolve_digest_explains_a_failed_pull():
    run = Recorder((1, ""))
    with pytest.raises(container.DockerFailed, match="docker pull"):
        container.resolve_digest("ghcr.io/autop-dev/runner:0.1.0", run=run)


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


def test_resolve_digest_streams_the_pull_to_a_terminal():
    run = Recorder((0, ""), (0, f"ghcr.io/autop-dev/runner@{DIGEST}\n"))
    stream = FakeTerminal()
    ref = container.resolve_digest(
        "ghcr.io/autop-dev/runner:0.1.0", run=run, stream=stream
    )
    assert ref == f"ghcr.io/autop-dev/runner@{DIGEST}"
    pull, inspect = run.calls
    assert pull["argv"] == ["docker", "pull", "ghcr.io/autop-dev/runner:0.1.0"]
    assert pull["stdout"] is stream
    assert pull["stderr"] == subprocess.PIPE
    assert "capture_output" not in pull
    assert inspect["capture_output"] is True
    assert "stdout" not in inspect


def test_a_streamed_pull_failure_reports_stderr():
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=None,
            stderr="Pulling...\nError response from daemon: manifest unknown\n",
        )

    with pytest.raises(
        container.DockerFailed,
        match="docker pull failed: Error response from daemon: manifest unknown",
    ):
        container.resolve_digest(
            "ghcr.io/autop-dev/runner:9.9.9", run=run, stream=FakeTerminal()
        )


def test_enroll_passes_the_token_on_stdin_and_never_in_argv(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    run = Recorder((0, "enrolled runner r-1\n"))
    container.enroll(spot, "autop_enroll_SECRET", url="https://api.autop.test", run=run)
    call = run.calls[0]
    assert call["argv"] == [
        "docker",
        "compose",
        "-f",
        str(spot.compose),
        "run",
        "--rm",
        "-T",
        "runner",
        "runner",
        "enroll",
        "--url",
        "https://api.autop.test",
        "--token-stdin",
    ]
    assert call["input"] == "autop_enroll_SECRET\n"
    assert "autop_enroll_SECRET" not in " ".join(call["argv"])
    assert "AUTOP_ENROLL_TOKEN" not in (call.get("env") or {})


def test_a_failure_reports_the_childs_own_line_not_composes_progress(tmp_path):
    """`docker compose` writes its progress to stderr, so a non-empty stderr
    says nothing about what failed: the child's own diagnostic is on stdout,
    and reporting ' Container … Created' names a *success* line as the cause."""
    spot = layout("container", root=tmp_path / ".autop")

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="enroll: cannot reach Autop: ConnectError\n",
            stderr=(
                " Container autop-runner-runner-c1c872aeacb6  Creating\n"
                " Container autop-runner-runner-c1c872aeacb6  Created\n"
            ),
        )

    with pytest.raises(container.DockerFailed) as caught:
        container.enroll(spot, "autop_enroll_x", url="https://api.autop.test", run=run)
    message = str(caught.value)
    assert message.startswith("enrollment failed:")
    assert "cannot reach Autop" in message
    assert "Created" not in message


def test_a_failure_with_only_a_stderr_diagnostic_still_surfaces_it(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr=(
                " Container autop-runner-runner-c1c872aeacb6  Creating\n"
                "Error response from daemon: no such image\n"
            ),
        )

    with pytest.raises(container.DockerFailed) as caught:
        container.up(spot, run=run)
    assert "no such image" in str(caught.value)


def test_up_starts_detached(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    run = Recorder((0, ""))
    container.up(spot, run=run)
    assert run.argvs[0][-2:] == ["up", "-d"]


STARTED = "2026-10-08T10:00:00.123456789Z"


def _compose_logs(*current, history=None, started=STARTED):
    """`ps` and `inspect` name the container's current start; `logs --since`
    answers from `current` in turn (the last repeats), plain `logs` from
    `history` — every life's lines."""
    pending = list(current)
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if "ps" in argv:
            out = "c0ffee\n" if started else ""
        elif argv[:2] == ["docker", "inspect"]:
            out = f"{started}\n"
        elif "--since" in argv:
            out = pending.pop(0) if len(pending) > 1 else pending[0]
        else:
            out = history if history is not None else pending[-1]
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    run.calls = calls
    return run


def test_wait_registered_returns_the_line_and_gives_up_politely(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    late = _compose_logs(
        "starting\n",
        "starting\nregistered: repos=['autop-dev/atc-alpha'] runtimes=['claude']\n",
    )
    slept: list[float] = []
    line = container.wait_registered(
        spot, run=late, sleep=slept.append, timeout=10, clock=iter([0, 1, 2]).__next__
    )
    assert "repos=['autop-dev/atc-alpha']" in line
    assert slept == [2.0]
    assert ["docker", "inspect", "--format", "{{.State.StartedAt}}", "c0ffee"] in (
        late.calls
    )
    assert late.calls[-1][-3:] == ["--no-color", "--since", STARTED]

    never = _compose_logs("starting\n")
    with pytest.raises(container.NotRegistered):
        container.wait_registered(
            never_spot := spot,
            run=never,
            sleep=lambda _s: None,
            timeout=4,
            clock=iter([0, 1, 2, 3, 4, 5]).__next__,
        )
    assert never_spot is spot


def test_stop_is_a_drain(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    run = Recorder((0, ""))
    container.stop(spot, run=run)
    assert run.argvs[0][-1] == "stop"


def test_local_image_id_inspects_the_tag_and_returns_the_id():
    run = Recorder((0, f"{DIGEST}\n"))
    assert container.local_image_id("autop/runner:local", run=run) == DIGEST
    assert run.argvs[0] == [
        "docker",
        "image",
        "inspect",
        "autop/runner:local",
        "--format",
        "{{.Id}}",
    ]


def test_local_image_id_refuses_an_answer_that_is_not_an_id():
    run = Recorder((0, "<no value>\n"))
    with pytest.raises(container.DockerFailed, match="no image id"):
        container.local_image_id("autop/runner:local", run=run)


def test_build_tags_a_local_image(tmp_path):
    run = Recorder((0, ""))
    container.build("autop/runner:local", context=tmp_path, run=run)
    assert run.argvs[0][:2] == ["docker", "build"]
    assert "autop/runner:local" in run.argvs[0]


PROBE_REF = f"ghcr.io/autop-dev/runner@{DIGEST}"


def _probe(tmp_path, run):
    spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    return spot, container.probe(
        spot,
        PROBE_REF,
        tmp_path / "repos",
        uid=501,
        gid=20,
        markers=(".autop-probe-aaaa", ".autop-probe-bbbb"),
        run=run,
    )


def test_probe_runs_the_pinned_image_as_the_compose_user_with_two_mounts_and_no_env(
    tmp_path,
):
    run = Recorder((0, "OK state\n"))
    spot, _ = _probe(tmp_path, run)
    (call,) = run.calls
    argv = call["argv"]
    assert argv[: argv.index("-c")] == [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--user",
        "501:20",
        "--group-add",
        "0",
        "--entrypoint",
        "sh",
        "-v",
        f"{spot.state}:/probe/state",
        "-v",
        f"{tmp_path / 'repos'}:/probe/repos",
        PROBE_REF,
    ]
    assert argv[argv.index("-c") + 1] == container.PROBE_SCRIPT
    assert argv[-3:] == ["sh", ".autop-probe-aaaa", ".autop-probe-bbbb"]
    assert argv.count("-v") == 2 and "-e" not in argv and "--env" not in argv
    assert "env" not in call and "input" not in call
    # The marker names reach the script only as positionals.
    assert ".autop-probe" not in container.PROBE_SCRIPT
    assert "gitconfig" not in container.PROBE_SCRIPT  # no identity check (027)


def test_probe_returns_the_scripts_lines(tmp_path):
    out = "OK state\nOK-W state\n\nMISSING repos\n"
    _, lines = _probe(tmp_path, Recorder((0, out)))
    assert lines == ["OK state", "OK-W state", "MISSING repos"]


def test_agent_mount_probe_runs_as_the_agent_without_credentials_or_root_group(
    tmp_path,
):
    source = tmp_path / "agent-probe"
    run = Recorder((0, "OK agent\n"))
    lines = container.agent_mount_probe(
        source,
        PROBE_REF,
        uid=501,
        gid=20,
        marker=".autop-probe-agent",
        run=run,
    )
    (call,) = run.calls
    argv = call["argv"]
    assert lines == ["OK agent"]
    assert argv[argv.index("--user") + 1] == "1001:20"
    assert "--group-add" not in argv
    assert argv[argv.index("-v") + 1] == f"{source}:/probe/agent"
    assert argv[argv.index("-c") + 1] == container.AGENT_MOUNT_PROBE_SCRIPT
    assert "--env" not in argv and "-e" not in argv


def test_a_denied_mount_surfaces_dockers_stderr(tmp_path):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            125,
            stdout="",
            stderr="docker: Error response from daemon: Mounts denied: "
            "The path /x is not shared from the host and is not known to Docker.\n",
        )

    with pytest.raises(container.DockerFailed, match="Mounts denied: The path /x"):
        _probe(tmp_path, run)


def test_dockers_help_hint_does_not_hide_the_denied_mount(tmp_path):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            125,
            stdout="",
            stderr="docker: Error response from daemon: Mounts denied: \n"
            "The path /x is not shared from the host.\n"
            "See 'docker run --help'.\n",
        )

    with pytest.raises(container.DockerFailed) as caught:
        _probe(tmp_path, run)
    assert "Mounts denied" in str(caught.value)
    assert "--help" not in str(caught.value)


# ── PROBE_SCRIPT itself, executed against disposable directories ──────────────

MARKERS = (".autop-probe-aaaa", ".autop-probe-bbbb")
as_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads and writes through any mode"
)


@pytest.fixture
def root(tmp_path):
    """The two probed directories as the wizard leaves them: a 0600 marker in
    each."""
    spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    repos = tmp_path / "repos"
    for directory, marker in zip((spot.state, repos), MARKERS, strict=True):
        directory.mkdir(parents=True, mode=0o700)
        fd = os.open(directory / marker, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"autop root probe\n")
        os.close(fd)
    yield spot, repos
    for directory in (spot.state, repos):  # let pytest clean up after chmods
        directory.chmod(0o700)


def _run_script(spot, repos):
    return container.probe(
        spot,
        PROBE_REF,
        repos,
        uid=os.getuid(),
        gid=os.getgid(),
        markers=MARKERS,
        run=run_on_host,
    )


def test_the_script_reads_both_markers_and_writes_back(root):
    spot, repos = root
    assert _run_script(spot, repos) == [
        "OK state",
        "OK-W state",
        "OK repos",
        "OK-W repos",
    ]
    for directory, marker in zip((spot.state, repos), MARKERS, strict=True):
        written = directory / f"{marker}.w"
        assert written.is_file() and written.stat().st_uid == os.getuid()
        # The 0600 marker was read, not replaced.
        assert stat.S_IMODE((directory / marker).stat().st_mode) == 0o600


def test_the_script_reports_a_missing_marker_and_writes_nothing_there(root):
    # A phantom directory: the engine's own, without the wizard's marker.
    spot, repos = root
    (repos / MARKERS[1]).unlink()
    assert _run_script(spot, repos)[-1] == "MISSING repos"
    assert not (repos / f"{MARKERS[1]}.w").exists()


@as_root
def test_the_script_reports_a_private_marker_it_cannot_read(root):
    # A uid-mapping mount: the 0600 marker is there but not this user's.
    spot, repos = root
    (spot.state / MARKERS[0]).chmod(0o000)
    assert _run_script(spot, repos) == ["UNREADABLE state", "OK repos", "OK-W repos"]
    assert not (spot.state / f"{MARKERS[0]}.w").exists()


@as_root
def test_the_script_reports_a_directory_it_cannot_enter(root):
    spot, repos = root
    repos.chmod(0o600)
    assert _run_script(spot, repos)[-1] == "UNREADABLE repos"


@as_root
def test_the_script_reports_a_directory_it_cannot_write(root):
    spot, repos = root
    spot.state.chmod(0o500)
    assert _run_script(spot, repos)[:2] == ["OK state", "UNWRITABLE state"]
    assert not (spot.state / f"{MARKERS[0]}.w").exists()


def test_a_runner_that_cannot_see_its_state_is_named_at_the_deadline(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    stale = "error: config file not found: /home/autop/.autop/runner.json\n"
    # An earlier life's line does not end the wait: the new one registers.
    later = _compose_logs(stale, stale + "registered: repos=[] runtimes=[]\n")
    line = container.wait_registered(
        spot, run=later, sleep=lambda _s: None, timeout=90, clock=lambda: 0
    )
    assert line.startswith("registered:")
    never = _compose_logs(stale)
    with pytest.raises(container.NotRegistered, match="config file not found"):
        container.wait_registered(
            spot,
            run=never,
            sleep=lambda _s: None,
            timeout=1,
            clock=iter([0, 0, 1]).__next__,
        )


def test_an_earlier_lifes_registration_is_no_proof_for_the_current_start(tmp_path):
    # S3.10: the container registered once, and its current start cannot see
    # its state. Only the logs since that start count.
    spot = layout("container", root=tmp_path / ".autop")
    stale = "error: config file not found: /home/autop/.autop/runner.json\n"
    history = "registered: repos=[] runtimes=[]\n" + stale
    run = _compose_logs(stale, history=history)
    with pytest.raises(container.NotRegistered, match="config file not found"):
        container.wait_registered(
            spot,
            run=run,
            sleep=lambda _s: None,
            timeout=1,
            clock=iter([0, 0, 1]).__next__,
        )
    since = [argv for argv in run.calls if "--since" in argv]
    assert since and all(argv[-1] == STARTED for argv in since)


def test_an_earlier_lifes_missing_config_is_no_diagnosis_of_the_current_start(
    tmp_path,
):
    # FR-026: the history holds an old missing-config error, but the current
    # start's logs are clean; the timeout must not blame unseen state.
    spot = layout("container", root=tmp_path / ".autop")
    stale = "error: config file not found: /home/autop/.autop/runner.json\n"
    run = _compose_logs("starting\n", history=stale + "starting\n")
    with pytest.raises(container.NotRegistered, match="within 1s") as raised:
        container.wait_registered(
            spot,
            run=run,
            sleep=lambda _s: None,
            timeout=1,
            clock=iter([0, 0, 1]).__next__,
        )
    assert not container.UNSEEN.search(str(raised.value))
    logs = [argv for argv in run.calls if "logs" in argv]
    assert logs and all(argv[-2:] == ["--since", STARTED] for argv in logs)


def test_no_container_yet_reads_no_registration(tmp_path):
    spot = layout("container", root=tmp_path / ".autop")
    run = _compose_logs("registered: repos=[] runtimes=[]\n", started="")
    with pytest.raises(container.NotRegistered, match="within 1s"):
        container.wait_registered(
            spot,
            run=run,
            sleep=lambda _s: None,
            timeout=1,
            clock=iter([0, 0, 1]).__next__,
        )
    assert not any("logs" in argv for argv in run.calls)
    assert not any(argv[:2] == ["docker", "inspect"] for argv in run.calls)


def test_a_runner_json_line_without_not_found_is_kept_at_the_deadline(tmp_path):
    # Either diagnostic names the unseen state (FR-026), not only "not found".
    spot = layout("container", root=tmp_path / ".autop")
    denied = "error: cannot read /home/autop/.autop/runner.json: Permission denied\n"
    never = _compose_logs(denied)
    with pytest.raises(container.NotRegistered, match=r"runner\.json: Permission"):
        container.wait_registered(
            spot,
            run=never,
            sleep=lambda _s: None,
            timeout=1,
            clock=iter([0, 0, 1]).__next__,
        )


def test_compose_argv_is_the_rendered_file_alone_without_an_override(tmp_path):
    spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    assert container.compose_argv(spot, "up", "-d") == [
        "docker",
        "compose",
        "-f",
        str(spot.compose),
        "up",
        "-d",
    ]


def test_compose_argv_keeps_the_operators_sibling_override(tmp_path):
    # control C99: an explicit -f disables Compose's own override discovery, so
    # an upgrade's `up -d` would otherwise drop the test PostgreSQL sidecar.
    spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    spot.compose.parent.mkdir(parents=True)
    override = spot.compose.parent / "compose.override.yml"
    override.write_text("services: {}\n")
    assert container.compose_argv(spot, "up", "-d") == [
        "docker",
        "compose",
        "-f",
        str(spot.compose),
        "-f",
        str(override),
        "up",
        "-d",
    ]


def test_compose_argv_ignores_an_override_that_is_not_a_file(tmp_path):
    spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    (spot.compose.parent / "compose.override.yml").mkdir(parents=True)
    assert container.compose_argv(spot, "ps") == [
        "docker",
        "compose",
        "-f",
        str(spot.compose),
        "ps",
    ]
