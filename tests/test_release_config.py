"""The facts the installer depends on: one declared version, an uploadable
package, and a release workflow that labels the image the way the wizard pulls
it, starts on a version push to main (never on a CI run, control C80), and
keeps repository read access in every job.

The workflow's guards are GitHub expressions, evaluated here over a `github`
and `needs` context; its decisive shell steps run under bash with `git`, `gh`,
`curl`, `pip`, `docker` and `sleep` replaced by local fakes (no network); the
release queue's `gh --jq` filter runs under the real `jq`, a page at a time."""

import importlib.metadata
import json
import pathlib
import re
import shutil
import subprocess
import sys
import textwrap

import pytest

import autop_runner
from autop_runner.setup import wizard

ROOT = pathlib.Path(__file__).resolve().parent.parent
PYPROJECT = (ROOT / "pyproject.toml").read_text()
RELEASE = (ROOT / ".github" / "workflows" / "release.yml").read_text()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _nested(lines: list[str], start: int) -> list[str]:
    """The YAML lines nested under `lines[start]` (comments and blanks kept)."""
    body = []
    for line in lines[start + 1 :]:
        if (
            line.strip()
            and not line.lstrip().startswith("#")
            and _indent(line) <= _indent(lines[start])
        ):
            break
        body.append(line)
    return body


LINES = RELEASE.splitlines()
SHA = "cafe1234"


def _job(name: str) -> list[str]:
    return _nested(LINES, LINES.index(f"  {name}:"))


def _jobs() -> list[str]:
    return [
        line.strip(" :")
        for line in _nested(LINES, LINES.index("jobs:"))
        if re.fullmatch(r"  [\w-]+:", line)
    ]


def _key(block: list[str], key: str, indent: int) -> str | None:
    """`key`'s value at `indent` in `block`, a `>-` scalar folded to one line."""
    for i, line in enumerate(block):
        if _indent(line) == indent and line.strip().removeprefix("- ").startswith(
            f"{key}:"
        ):
            value = line.split(":", 1)[1].split(" #", 1)[0].strip()
            if value == ">-":
                return " ".join(b.strip() for b in _nested(block, i))
            return value
    return None


def _steps(job: list[str]) -> list[list[str]]:
    steps: list[list[str]] = []
    for line in job:
        if line.startswith("      - "):
            steps.append([])
        if steps:
            steps[-1].append(line)
    return steps


def _expr(text: str, **context: str) -> object:
    """Evaluate a GitHub Actions expression; absent properties are ''."""
    text = text.strip().removeprefix("${{").removesuffix("}}")
    text = re.sub(r"\b((?:github|needs|matrix|steps)(?:\.\w+)+)", r"ctx('\1')", text)
    text = text.replace("&&", " and ").replace("||", " or ")
    text = text.replace("format(", "fmt(")
    scope = {
        "false": False,
        "true": True,
        "ctx": lambda path: context.get(path, ""),
        "fmt": lambda pattern, *args: pattern.format(*args),
    }
    return eval(text, {"__builtins__": {}}, scope)


def _event(name: str, ref: str, **more: object) -> dict[str, object]:
    return {"github.event_name": name, "github.ref": ref, "github.run_id": "42", **more}


PUSH_MAIN = _event("push", "refs/heads/main")
PULL_REQUEST = _event(
    "pull_request", "refs/pull/7/merge", **{"github.event.pull_request.draft": False}
)
DRAFT_PULL_REQUEST = {**PULL_REQUEST, "github.event.pull_request.draft": True}
DISPATCH_MAIN = _event("workflow_dispatch", "refs/heads/main")
RELEASES = {"push to main": PUSH_MAIN, "dispatch on main": DISPATCH_MAIN}
NOT_RELEASES = {
    "push off main": _event("push", "refs/heads/feature"),
    "dispatch off main": _event("workflow_dispatch", "refs/heads/feature"),
    "draft pull request": DRAFT_PULL_REQUEST,
    # The old trigger: a CI run finishing on main no longer releases anything.
    "ci run on main": _event(
        "workflow_run",
        "refs/heads/main",
        **{
            "github.event.workflow_run.conclusion": "success",
            "github.event.workflow_run.event": "push",
            "github.event.workflow_run.head_branch": "main",
        },
    ),
    "another trigger on main": _event("schedule", "refs/heads/main"),
}


def _step_script(name: str) -> str:
    """The `run: |` body of the step whose first line is `name`."""
    start = next(i for i, line in enumerate(LINES) if line.strip() == name)
    run = next(i for i in range(start, len(LINES)) if LINES[i].strip() == "run: |")
    return textwrap.dedent("\n".join(_nested(LINES, run))) + "\n"


def _run_step(tmp_path, name: str, env: dict[str, str], cwd=ROOT, **fakes: str):
    """Run step `name` under bash; fakes are sh bodies for commands on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for python in ("python", "python3"):
        fakes.setdefault(python, f'exec "{sys.executable}" "$@"')
    for command, body in fakes.items():
        (bin_dir / command).write_text("#!/bin/sh\n" + textwrap.dedent(body))
        (bin_dir / command).chmod(0o755)
    output, summary = tmp_path / "output", tmp_path / "summary"
    output.write_text("")
    summary.write_text("")
    proc = subprocess.run(
        ["bash", "-c", _step_script(name)],
        cwd=cwd,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_REPOSITORY": "autop-dev/runner",
            "RUNNER_TEMP": str(tmp_path),
            "LOG": str(tmp_path / "calls"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text().splitlines() if "=" in line
    )
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return proc, outputs, summary.read_text(), calls


LOGGED = 'echo "$0 $*" >> "$LOG"\n'
V = autop_runner.__version__
MINE = "2026-10-08T10:00:00Z"
EARLIER, LATER = "2026-10-08T09:00:00Z", "2026-10-08T11:00:00Z"


def _probe(tmp_path, event: str, tag="", ls_rc=0):
    """Run `prepare`'s probe as run 42 for `event`: the tag lookup answers
    `tag` and exits `ls_rc`; every `gh` call is logged (there must be none)."""
    git = f"""
case "$1" in
  rev-parse) echo {SHA} ;;
  ls-remote) printf '%s' "$TAG"; exit {ls_rc} ;;
esac
"""
    gh = LOGGED + "exit 0\n"
    env = {"EVENT": event, "GH_TOKEN": "t", "GITHUB_RUN_ID": "42", "TAG": tag}
    return _run_step(tmp_path, "- id: probe", env, git=git, gh=gh)


def _slept(tmp_path) -> int:
    return len((tmp_path / "slept").read_text().splitlines())


def _queue_gh(tmp_path, jq, runs, clear_after, gh_rc, cases) -> str:
    """A `gh` fake: this run (42) started at MINE; `runs` are the unfinished
    release runs, newest first and 100 to a page, which all finish after
    `clear_after` sleeps; `cases` are further `case "$2"` arms."""
    (tmp_path / "runs.json").write_text(json.dumps(list(runs)))
    return f"""
echo "$0 $*" >> "$LOG"
[ {gh_rc} = 0 ] || exit {gh_rc}
case "$2" in
  */actions/runs/42) echo {MINE}; exit 0 ;;
  {cases}
esac
url=$2; paginate=; filter=
while [ $# -gt 0 ]; do
  case "$1" in --paginate) paginate=1 ;; --jq) filter=$2 ;; esac
  shift
done
status=${{url#*status=}}; status=${{status%%&*}}
[ $(($(wc -l < "$SLEPT"))) -lt {clear_after} ] || echo '[]' > "$RUNS"
pages=$({jq} -c --arg s "$status" '[.[] | select(.status == $s)]
  | range(0; length; 100) as $i | {{workflow_runs: .[$i:$i + 100]}}' "$RUNS")
[ -n "$paginate" ] || pages=$(printf '%s\\n' "$pages" | head -n 1)
printf '%s\\n' "$pages" | while read -r page; do
  [ -z "$page" ] || printf '%s' "$page" | {jq} "$filter"
done
"""


def test_installed_version_is_the_declared_version():
    assert importlib.metadata.version("autop-runner") == autop_runner.__version__


def test_pyproject_declares_a_dynamic_version():
    assert 'dynamic = ["version"]' in PYPROJECT
    assert 'attr = "autop_runner.__version__"' in PYPROJECT
    project = PYPROJECT.split("[project]\n", 1)[1].split("\n[", 1)[0]
    assert 'version = "' not in project


def test_pyproject_has_no_do_not_upload_classifier():
    assert "Private ::" not in PYPROJECT


def test_release_labels_the_image_the_way_the_wizard_pulls_it():
    assert (
        "IMAGE: ghcr.io/autop-dev/runner:${{ needs.prepare.outputs.version }}"
        in RELEASE
    )
    assert 'imagetools create -t "$IMAGE" -t ghcr.io/autop-dev/runner:latest' in RELEASE
    assert "ghcr.io/autop-dev/runner:latest" in RELEASE
    assert "github.ref_name" not in RELEASE
    assert wizard.DEFAULT_IMAGE == "ghcr.io/autop-dev/runner"


def _trigger(name: str) -> str:
    lines = RELEASE.splitlines()
    on = _nested(lines, lines.index("on:"))
    return "\n".join(_nested(on, on.index(f"  {name}:")))


def test_release_starts_on_a_version_push_to_main_not_on_ci():
    lines = RELEASE.splitlines()
    on = _nested(lines, lines.index("on:"))
    triggers = [line.strip(" :") for line in on if re.fullmatch(r"  [\w-]+:", line)]
    assert triggers == ["push", "workflow_dispatch", "pull_request"]
    push = _trigger("push")
    assert re.search(r"^\s+branches: \[main\]$", push, re.MULTILINE)
    # The version is declared in one place; a push that changes it releases.
    paths = re.search(r"^\s+paths: (\[.*\])$", push, re.MULTILINE).group(1)
    assert '"autop_runner/__init__.py"' in paths
    # The PR dry run covers exactly the paths whose push to main releases.
    assert f"paths: {paths}" in _trigger("pull_request")
    assert not re.search(r"^\s+workflow_run:", RELEASE, re.MULTILINE)
    assert "workflows: [CI]" not in RELEASE
    assert not any(line.strip().startswith("tags:") for line in on)


def test_a_release_never_looks_up_or_waits_for_ci():
    # main runs no CI (control C80): the PR's head passed ci.yml, so nothing
    # in the release asks whether CI ran on the commit it publishes.
    assert "workflows/ci.yml" not in RELEASE and "CI has not succeeded" not in RELEASE
    assert "GH_TOKEN" not in "\n".join(_steps(_job("prepare"))[1])


def test_every_release_job_keeps_repository_read_access():
    lines = RELEASE.splitlines()
    blocks = [i for i, line in enumerate(lines) if line.strip() == "permissions:"]
    jobs = [
        line
        for line in _nested(lines, lines.index("jobs:"))
        if re.fullmatch(r"  [\w-]+:", line)
    ]
    assert len(jobs) >= 6 and len(blocks) == len(jobs) + 1  # top level + one per job
    for i in blocks:
        body = _nested(lines, i)
        assert any(b.strip().startswith("contents:") for b in body), (
            f"line {i + 1}: {body}"
        )


def test_no_release_run_can_be_cancelled_by_a_newer_pending_run():
    # A concurrency group keeps one pending run and cancels it for the next;
    # on the release path that would drop a version bump, so none is used.
    assert "concurrency:" not in RELEASE


def _run(id, started, status="in_progress", event="push"):
    return {"id": id, "run_started_at": started, "status": status, "event": event}


QUEUED = ("manifest", "publish", "tag")  # every job publishing under a name
BUILDS = ("image", "wheel")  # every job building what is published
QUEUE = "name: Wait for older releases, then look the tag up again"
QUEUE_STEP = _steps(_job("prepare"))[-1]


def _queues(job: str, **context: str) -> object:
    """Whether the queue step runs in `job` given `context`."""
    return _expr(_key(QUEUE_STEP, "if", 8), **{"github.job": job, **context})


def _queue(tmp_path, runs=(), clear_after=99, refs=(), ref_rc=0, gh_rc=0):
    """Run the queue step as run 42, whose current attempt started at MINE;
    `runs` are the unfinished release runs, newest first and 100 to a page,
    which all finish after `clear_after` sleeps; `refs` are the (ref, sha)
    pairs the tag lookup's prefix match returns."""
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is not installed")
    (tmp_path / "slept").write_text("")
    answer = json.dumps([{"ref": r, "object": {"sha": sha}} for r, sha in refs])
    refs_arm = (
        f"*/git/matching-refs/tags/v{V}) [ {ref_rc} = 0 ] || exit {ref_rc}; "
        f"printf '%s' '{answer}' | {jq} -r \"$4\"; exit ;;"
    )
    gh = _queue_gh(tmp_path, jq, runs, clear_after, gh_rc, refs_arm)
    env = {
        "GH_TOKEN": "t",
        "GITHUB_RUN_ID": "42",
        "VERSION": V,
        "TURNS": "3",
        "RUNS": str(tmp_path / "runs.json"),
        "SLEPT": str(tmp_path / "slept"),
    }
    proc, outputs, summary, calls = _run_step(
        tmp_path, QUEUE, env, gh=gh, sleep='echo >> "$SLEPT"'
    )
    return proc, outputs, summary, calls, _slept(tmp_path)


@pytest.mark.parametrize("status", ["queued", "waiting", "in_progress"])
@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_a_release_waits_for_every_older_unfinished_release_run(
    tmp_path, status, event
):
    runs = [_run(41, EARLIER, status, event)]
    proc, outputs, _, calls, slept = _queue(tmp_path, runs, clear_after=2)
    assert proc.returncode == 0, proc.stderr
    assert slept == 2 and outputs == {"release": "true"}
    last = calls.rstrip().splitlines()[-1]  # the tag is looked up after the wait
    assert f"/gh api repos/autop-dev/runner/git/matching-refs/tags/v{V} --jq" in last


def test_the_queue_reads_every_page_of_unfinished_runs(tmp_path):
    # Newest first, as the API lists them: the older run is on the second page.
    runs = [_run(100 + n, LATER) for n in range(100)] + [_run(41, EARLIER)]
    proc, outputs, _, calls, slept = _queue(tmp_path, runs, clear_after=2)
    assert proc.returncode == 0, proc.stderr
    assert slept == 2 and outputs["release"] == "true"
    assert "release.yml/runs?status=in_progress&per_page=100 --paginate" in calls


def test_a_rerun_of_an_old_run_queues_behind_a_newer_run_already_going(tmp_path):
    # Order is by when the current attempt started, so run 41's re-run (after
    # run 50 started) waits for run 50, and run 50 never waits for it.
    runs = [_run(50, EARLIER)]
    proc, outputs, _, _, slept = _queue(tmp_path, runs, clear_after=1)
    assert proc.returncode == 0 and slept == 1 and outputs["release"] == "true"


def test_a_release_does_not_wait_for_newer_runs_pr_dry_runs_or_itself(tmp_path):
    runs = [
        _run(43, LATER),
        _run(30, LATER),  # a re-run of an older run, started after this one
        _run(41, EARLIER, event="pull_request"),
        _run(42, MINE),
    ]
    proc, outputs, _, _, slept = _queue(tmp_path, runs)
    assert proc.returncode == 0, proc.stderr
    assert slept == 0 and outputs["release"] == "true"


def test_a_version_an_older_run_released_meanwhile_is_not_published_again(tmp_path):
    runs = [_run(41, EARLIER)]
    refs = [(f"refs/tags/v{V}", "beef5678")]
    proc, outputs, summary, _, slept = _queue(tmp_path, runs, clear_after=1, refs=refs)
    assert proc.returncode == 0, proc.stderr
    assert slept == 1 and "release" not in outputs
    assert f"v{V} was already released from beef5678; nothing more to do." in summary
    release = _key(_job("prepare"), "release", 6)
    assert _expr(release, **{"steps.queue.outputs.release": ""}) is False
    for job in _jobs()[1:]:
        guard = _key(_job(job), "if", 4)
        assert not _expr(
            guard, **PUSH_MAIN, **{"needs.prepare.outputs.release": "false"}
        )


@pytest.mark.parametrize(
    "gh_rc, ref_rc", [(0, 0), (1, 0), (0, 1)], ids=["never-clear", "gh-fails", "tag"]
)
def test_the_queue_fails_closed(tmp_path, gh_rc, ref_rc):
    runs = [] if ref_rc else [_run(41, EARLIER)]
    proc, outputs, _, _, slept = _queue(tmp_path, runs, gh_rc=gh_rc, ref_rc=ref_rc)
    assert proc.returncode == 1 and "release" not in outputs
    if ref_rc:
        assert slept == 0 and f"Could not look up tag v{V}" in proc.stdout
    else:
        assert slept == 2 and "Older release runs are still unfinished" in proc.stdout
    for job in ("prepare", *QUEUED, *BUILDS):
        assert "timeout-minutes: 350" in "\n".join(_job(job)), job


def test_prepare_admits_only_a_push_or_dispatch_on_main_and_ready_prs():
    guard = _key(_job("prepare"), "if", 4)
    for name, github in {**RELEASES, "pull request": PULL_REQUEST}.items():
        assert _expr(guard, **github), name
    for name, github in NOT_RELEASES.items():
        assert not _expr(guard, **github), name
    for job in _jobs()[1:]:  # nothing runs unless prepare did
        assert "prepare" in _key(_job(job), "needs", 4), job


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_the_release_builds_and_tags_the_commit_it_started_on(tmp_path, event):
    proc, outputs, summary, calls = _probe(tmp_path, event)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"version": V, "sha": SHA, "queue": "true"}
    assert summary == "" and calls == ""  # no CI lookup, no gh call at all
    assert _queues("prepare", **{"steps.probe.outputs.queue": "true"})
    prepare = "\n".join(_job("prepare"))
    assert 'ref: "${{ github.sha }}"' in prepare
    assert "release: ${{ steps.queue.outputs.release == 'true' }}" in prepare
    for job in ("image", "wheel"):
        assert 'ref: "${{ needs.prepare.outputs.sha }}"' in "\n".join(_job(job)), job
    assert "SHA: ${{ needs.prepare.outputs.sha }}" in "\n".join(_job("tag"))
    wheel = (
        "path: dist/autop_runner-${{ needs.prepare.outputs.version }}-py3-none-any.whl"
    )
    assert wheel in "\n".join(_job("wheel"))


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_an_existing_tag_ends_the_run_with_nothing_built(tmp_path, event):
    # Every merge touching a release path (pyproject.toml, the Dockerfile)
    # starts a run; one whose version is already tagged builds nothing.
    tag = f"{SHA}\trefs/tags/v{V}\n"
    proc, outputs, summary, calls = _probe(tmp_path, event, tag=tag)
    assert proc.returncode == 0, proc.stderr
    assert "queue" not in outputs and calls == ""
    assert not _queues("prepare")
    assert f"v{V} already released; nothing to do." in summary
    for job in _jobs()[1:]:
        guard = _key(_job(job), "if", 4)
        assert not _expr(
            guard, **PUSH_MAIN, **{"needs.prepare.outputs.release": "false"}
        )


def test_a_dispatch_releases_only_from_main():
    guard = _key(_job("prepare"), "if", 4)
    assert _expr(guard, **DISPATCH_MAIN)
    for ref in ("refs/heads/feature", "refs/heads/epic/x", "refs/tags/v1.2.3"):
        assert not _expr(guard, **_event("workflow_dispatch", ref)), ref
    # Nothing downstream runs once prepare is skipped: every job needs it.
    for job in _jobs()[1:]:
        assert "prepare" in _key(_job(job), "needs", 4), job


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "pull_request"])
def test_a_failed_tag_lookup_fails_closed(tmp_path, event):
    proc, outputs, _, calls = _probe(tmp_path, event, ls_rc=128)
    assert proc.returncode == 1
    assert f"Could not look up tag v{V}" in proc.stdout
    assert "queue" not in outputs and calls == ""


def test_a_pull_request_builds_both_images_and_the_wheel_and_publishes_nothing(
    tmp_path,
):
    proc, outputs, summary, calls = _probe(tmp_path, "pull_request")
    assert proc.returncode == 0 and "queue" not in outputs
    assert "nothing is published" in summary and calls == ""
    assert not _queues("prepare")
    pr = {**PULL_REQUEST, "needs.prepare.outputs.release": "false"}
    built = {job for job in _jobs()[1:] if _expr(_key(_job(job), "if", 4), **pr)}
    assert built == {"image", "wheel"}
    image = _job("image")
    assert "{platform: linux/arm64, arch: arm64, runner: ubuntu-24.04-arm}" in (
        "\n".join(image)
    )
    assert "push=${{ steps.queue.outputs.release == 'true' }}" in "\n".join(image)
    for job in BUILDS:
        assert not _queues(job, **PULL_REQUEST), job
    for step in _steps(image):
        if "docker/login-action" in step[0] or "upload-artifact" in "\n".join(step):
            assert not _expr(_key(step, "if", 8) or _key(step, "if", 6), **pr)
    wheel = "\n".join(_job("wheel"))
    assert "environment:" not in wheel and "id-token" not in wheel
    assert "gh-action-pypi-publish" not in wheel and "login-action" not in wheel


def test_a_draft_pull_request_builds_nothing():
    # Autop's coder pushes many draft heads; the dry run waits for ready.
    assert not _expr(_key(_job("prepare"), "if", 4), **DRAFT_PULL_REQUEST)
    types = "types: [opened, synchronize, reopened, ready_for_review]"
    assert types in _trigger("pull_request")


def test_a_partial_release_is_safe_to_rerun():
    needs = {job: _key(_job(job), "needs", 4) for job in _jobs()}
    assert "image" in needs["manifest"]
    assert "manifest" in needs["publish"] and "wheel" in needs["publish"]
    assert "publish" in needs["tag"] and "tag" in needs["verify"]
    assert "skip-existing: true" in "\n".join(_job("publish"))
    uploads = [
        s for j in _jobs() for s in _steps(_job(j)) if "upload-artifact" in "\n".join(s)
    ]
    assert uploads and all("overwrite: true" in "\n".join(s) for s in uploads)


# "Re-run failed jobs" keeps the earlier attempt's `prepare`, so every job
# publishing under a name passes the queue itself, on every attempt.
PUBLISHING = {
    "manifest": ("download-artifact", "imagetools create"),
    "publish": ("gh-action-pypi-publish",),
    "tag": ("gh release create",),
}


def test_every_job_publishing_under_a_name_queues_before_publishing():
    assert QUEUE_STEP[0].strip() == "- &queue" and QUEUE in QUEUE_STEP[2]
    for job, marks in PUBLISHING.items():
        steps = _steps(_job(job))
        assert steps[0] == ["      - *queue"], job
        assert _queues(job) and "actions: read" in "\n".join(_job(job)), job
        gated = [s for s in steps[1:] if any(m in "\n".join(s) for m in marks)]
        assert len(gated) == len(marks), job
        for step in gated:  # nothing more is published once the tag exists
            guard = _key(step, "if", 8) or _key(step, "if", 6)
            assert _expr(guard, **{"steps.queue.outputs.release": "true"}), job
            assert not _expr(guard, **{"steps.queue.outputs.release": ""}), job


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
@pytest.mark.parametrize(
    "sha", ["beef5678", SHA], ids=["another-commit", "this-commit"]
)
def test_a_rerun_of_failed_builds_rechecks_the_tag_and_builds_nothing(
    tmp_path, event, sha
):
    # The earlier attempt's `prepare` still says release=true; the image and
    # wheel jobs queue again and, finding the tag, neither build nor push.
    refs = [(f"refs/tags/v{V}", sha)]
    proc, outputs, summary, _, _ = _queue(tmp_path, refs=refs)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "release" not in outputs and "nothing more to do." in summary
    github = PUSH_MAIN if event == "push" else DISPATCH_MAIN
    stale = {**github, "needs.prepare.outputs.release": "true"}
    queued = {**stale, "steps.queue.outputs.release": "true"}
    tagged = {**stale, "steps.queue.outputs.release": outputs.get("release", "")}
    push = "push=${{ steps.queue.outputs.release == 'true' }}"
    assert push in "\n".join(_job("image"))
    assert _expr(push.split("=", 1)[1], **queued) is True
    assert _expr(push.split("=", 1)[1], **tagged) is False
    for job in BUILDS:
        steps = _steps(_job(job))
        assert steps[0] == ["      - *queue"], job
        assert _expr(_key(_job(job), "if", 4), **stale), job
        assert _queues(job, **stale) and "actions: read" in "\n".join(_job(job)), job
        for step in steps[1:]:  # every build and push step waits for the queue
            guard = _key(step, "if", 8) or _key(step, "if", 6)
            assert guard and _expr(guard, **queued), (job, step[0])
            assert not _expr(guard, **tagged), (job, step[0])


@pytest.mark.parametrize("job", ["publish", "tag"])
def test_a_rerun_after_another_run_tagged_downloads_no_wheel_it_never_built(
    tmp_path, job
):
    # The first attempt's wheel build failed, so no `wheel` artifact exists;
    # another run then tagged the version. The re-run's queue finds the tag,
    # the wheel job builds nothing, and publish and tag succeed without
    # downloading the absent artifact.
    refs = [(f"refs/tags/v{V}", "beef5678")]
    proc, outputs, summary, _, _ = _queue(tmp_path, refs=refs)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "release" not in outputs and "nothing more to do." in summary
    stale = {**PUSH_MAIN, "needs.prepare.outputs.release": "true"}
    queued = {**stale, "steps.queue.outputs.release": "true"}
    tagged = {**stale, "steps.queue.outputs.release": outputs.get("release", "")}
    assert _expr(_key(_job(job), "if", 4), **stale)
    steps = _steps(_job(job))
    assert steps[0] == ["      - *queue"]
    downloads = [s for s in steps if "download-artifact" in s[0]]
    assert len(downloads) == 1 and "name: wheel" in "\n".join(downloads[0])
    for step in steps[1:]:
        guard = _key(step, "if", 8) or _key(step, "if", 6)
        assert guard and _expr(guard, **queued), step[0]
        assert not _expr(guard, **tagged), step[0]


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_a_rerun_of_failed_jobs_waits_for_a_release_started_meanwhile(tmp_path, event):
    # Run 50 started after this run's first attempt, before its re-run.
    runs = [_run(50, EARLIER, event=event), _run(60, LATER)]
    proc, outputs, _, calls, slept = _queue(tmp_path, runs, clear_after=2)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert slept == 2 and outputs["release"] == "true"
    last = calls.rstrip().splitlines()[-1]  # the tag is looked up after the wait
    assert f"/gh api repos/autop-dev/runner/git/matching-refs/tags/v{V} --jq" in last


@pytest.mark.parametrize(
    "sha", ["beef5678", SHA], ids=["another-commit", "this-commit"]
)
def test_a_rerun_of_failed_jobs_after_the_tag_exists_succeeds_publishing_nothing(
    tmp_path, sha
):
    runs = [_run(50, EARLIER)]
    refs = [(f"refs/tags/v{V}", sha)]
    proc, outputs, summary, _, slept = _queue(tmp_path, runs, clear_after=1, refs=refs)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert slept == 1 and "release" not in outputs
    assert f"v{V} was already released from {sha}; nothing more to do." in summary


@pytest.mark.parametrize(
    "refs", [[], [(f"refs/tags/v{V}0", "beef5678")]], ids=["untagged", "longer-tag"]
)
def test_a_rerun_of_failed_jobs_continues_an_untagged_release(tmp_path, refs):
    proc, outputs, _, _, slept = _queue(tmp_path, refs=refs)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert slept == 0 and outputs == {"release": "true"}


TAG_STEP = "- name: Tag v<version> on the tested commit with a GitHub release"
URL = "https://github.com/autop-dev/runner/releases/tag/v1.2.3"
RELEASED = f"Released {URL}.\n"  # the step's `--jq` filter, run under the real jq
GH_RELEASES = (
    LOGGED
    + """
case "$*" in
  *"--json isDraft"*)
    case $(cat "$STATE") in draft) echo true ;; published) echo false ;; *) exit 1 ;; esac ;;
  "release create"*) echo draft > "$STATE"; echo "$5" > "$TARGET" ;;
  "release upload"*) exit "$UPLOAD_RC" ;;
  "release edit"*) echo published > "$STATE"; echo "$5" > "$TARGET" ;;
  *"--json url"*) printf '{"url": "%s"}' "$URL" | "$JQ" -r "$7" ;;
esac
"""
)


def _tag(tmp_path, upload_rc=0, sha=SHA):
    """Run the tag step; the release's target commit is in `tmp_path/target`."""
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is not installed")
    (tmp_path / "dist").mkdir(exist_ok=True)
    (tmp_path / "dist" / "autop_runner-1.2.3-py3-none-any.whl").touch()
    (tmp_path / "calls").unlink(missing_ok=True)
    env = {
        "VERSION": "1.2.3",
        "SHA": sha,
        "GH_TOKEN": "t",
        "STATE": str(tmp_path / "state"),
        "TARGET": str(tmp_path / "target"),
        "UPLOAD_RC": str(upload_rc),
        "JQ": jq,
        "URL": URL,
    }
    proc, _, summary, calls = _run_step(
        tmp_path, TAG_STEP, env, cwd=tmp_path, gh=GH_RELEASES
    )
    changes = [c for c in calls.splitlines() if c.split()[2] != "view"]
    return proc, summary, changes, (tmp_path / "state").read_text().strip()


@pytest.mark.parametrize(
    "state", ["", "draft", "published"], ids=["new", "draft-without-wheel", "released"]
)
def test_the_tag_is_created_once_with_the_wheel_on_the_tested_commit(tmp_path, state):
    (tmp_path / "state").write_text(state)
    proc, summary, changes, final = _tag(tmp_path)
    assert proc.returncode == 0, proc.stderr
    if state == "published":  # a re-run after the release: nothing moves
        assert changes == []
    else:  # the tag appears only when the draft, wheel attached, is published
        verbs = [c.split()[2] for c in changes]
        assert verbs == (["create"] if state == "" else []) + ["upload", "edit"]
        if state == "":
            assert f"v1.2.3 --target {SHA} --draft" in changes[0]
            assert "dist/" not in changes[0]
        assert (
            "v1.2.3 --clobber dist/autop_runner-1.2.3-py3-none-any.whl" in changes[-2]
        )
        assert changes[-1].endswith(f"v1.2.3 --target {SHA} --draft=false")
        assert (tmp_path / "target").read_text().strip() == SHA
    assert final == "published" and RELEASED in summary
    assert "GH_REPO: ${{ github.repository }}" in "\n".join(_job("tag"))


def test_a_failed_wheel_upload_leaves_no_tag_and_a_retry_finishes_it(tmp_path):
    (tmp_path / "state").write_text("")
    proc, summary, changes, final = _tag(tmp_path, upload_rc=1)
    assert proc.returncode == 1 and final == "draft"  # a draft has no tag
    assert [c.split()[2] for c in changes] == ["create", "upload"]
    assert "Released" not in summary
    # A full re-run finds no tag, so `prepare` releases again (see
    # test_the_release_builds_and_tags_the_commit_it_started_on); the tag job then
    # attaches the wheel to the existing draft and publishes it.
    proc, summary, changes, final = _tag(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert [c.split()[2] for c in changes] == ["upload", "edit"]
    assert final == "published" and RELEASED in summary


def test_a_draft_left_by_an_earlier_commit_is_tagged_on_the_retrying_commit(
    tmp_path,
):
    # A run of an earlier commit left a draft of this still untagged version;
    # the run of a later main commit attaches its own wheel and must tag its
    # own commit, not the draft's original target.
    (tmp_path / "state").write_text("")
    proc, _, _, final = _tag(tmp_path, upload_rc=1, sha="0ld0c0de")
    assert proc.returncode == 1 and final == "draft"
    assert (tmp_path / "target").read_text().strip() == "0ld0c0de"
    proc, summary, changes, final = _tag(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert [c.split()[2] for c in changes] == ["upload", "edit"]
    assert changes[-1].endswith(f"v1.2.3 --target {SHA} --draft=false")
    assert final == "published" and RELEASED in summary
    assert (tmp_path / "target").read_text().strip() == SHA


@pytest.mark.parametrize("rc", [0, 1])
def test_verify_downloads_the_released_wheel_from_the_index(tmp_path, rc):
    proc, _, _, calls = _run_step(
        tmp_path,
        "- name: The index serves autop-runner==<version>",
        {"VERSION": "1.2.3"},
        pip=LOGGED + f"exit {rc}",
        sleep="exit 0",
    )
    assert proc.returncode == rc
    assert "download autop-runner==1.2.3 --no-deps" in calls
    assert len(calls.splitlines()) == (1 if rc == 0 else 5)
    assert ("is not downloadable" in proc.stdout) == bool(rc)


@pytest.mark.parametrize("platforms", ["linux/amd64 linux/arm64", "linux/amd64"])
def test_verify_requires_both_architectures(tmp_path, platforms):
    proc, _, _, calls = _run_step(
        tmp_path,
        "- name: The manifest list carries both architectures",
        {"VERSION": "1.2.3"},
        docker=LOGGED + f"echo 'Platform: {platforms}'",
    )
    assert "buildx imagetools inspect ghcr.io/autop-dev/runner:1.2.3" in calls
    assert proc.returncode == (0 if "arm64" in platforms else 1)


@pytest.mark.parametrize(
    "token_rc, manifest_rc, public",
    [(0, 0, True), (0, 22, False), (22, 0, False)],
    ids=["public", "manifest-denied", "token-denied"],
)
def test_verify_fails_an_anonymous_denial_naming_the_human_task(
    tmp_path, token_rc, manifest_rc, public
):
    curl = f"""
case "$*" in
  *ghcr.io/token*) [ {token_rc} = 0 ] && echo '{{"token": "anon"}}'; exit {token_rc} ;;
  *) echo "$*" >> "$LOG"; exit {manifest_rc} ;;
esac
"""
    proc, _, summary, calls = _run_step(
        tmp_path,
        "- name: The image is pullable anonymously",
        {"VERSION": "1.2.3"},
        curl=curl,
    )
    assert proc.returncode == (0 if public else 1)
    if public:
        assert "ghcr.io/autop-dev/runner:1.2.3 is public." in summary
        assert "Authorization: Bearer anon" in calls
        assert calls.rstrip().endswith("/v2/autop-dev/runner/manifests/1.2.3")
    else:
        assert "make the package public" in proc.stdout
        assert "re-run this job" in proc.stdout
    assert "secrets." not in _step_script("- name: The image is pullable anonymously")
