import fcntl
import json
import subprocess
import threading

import pytest

from autop_runner.setup import hygiene
from autop_runner.setup.layout import layout


def done(argv, code=0, out="", err=""):
    return subprocess.CompletedProcess(argv, code, out, err)


def image(image_id, tag, digest, size="2GB"):
    return json.dumps(
        {
            "ID": image_id,
            "Repository": hygiene.IMAGE,
            "Tag": tag,
            "Digest": digest,
            "Size": size,
        }
    )


def inspected(image_id, digest, *, tags=None, size=2_000_000_000):
    return json.dumps(
        {
            "Id": image_id,
            "RepoTags": tags or [],
            "RepoDigests": [f"{hygiene.IMAGE}@{digest}"],
            "Size": size,
        }
    )


def docker_df(images, containers):
    return "\n".join(
        [
            json.dumps({"Type": "Images", "Size": images}),
            json.dumps({"Type": "Containers", "Size": containers}),
        ]
    )


def planned(tmp_path, rows, previous=None, pinned=None, containers=""):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True, exist_ok=True)
    spot.compose.write_text(f"services:\n  runner:\n    image: {pinned}\n")

    def run(argv, **_kwargs):
        if argv[1:3] == ["image", "ls"]:
            return done(argv, out="\n".join(rows))
        return done(argv, out=containers)

    return hygiene.plan(spot, {"previous": {"image": previous}}, run=run)


def test_plan_keeps_the_pinned_and_previous_images_and_removes_the_rest(tmp_path):
    ids = [digit * 64 for digit in "1234"]
    digests = [f"sha256:{digit * 64}" for digit in "abcd"]
    work = planned(
        tmp_path,
        [image(ids[n][:12], f"0.2.{n}", digests[n]) for n in range(4)],
        previous=f"{hygiene.IMAGE}:0.2.0",
        pinned=f"sha256:{ids[3]}",
    )
    assert [(item.tag, reason) for item, reason in work.keep] == [
        ("0.2.0", "previous"),
        ("0.2.3", "pinned"),
    ]
    assert [item.tag for item in work.remove] == ["0.2.1", "0.2.2"]

    local = planned(
        tmp_path,
        [image(ids[1][:12], "local", digests[1])],
        pinned=f"{hygiene.IMAGE}@{digests[1]}",
    )
    assert [(item.tag, reason) for item, reason in local.keep] == [("local", "pinned")]


def test_plan_resolves_quoted_compose_image_references(tmp_path):
    image_id = "1" * 12
    digest = "sha256:" + "a" * 64
    rows = [image(image_id, "0.2.2", digest)]
    for quote in ('"', "'"):
        work = planned(
            tmp_path,
            rows,
            pinned=f"{quote}{hygiene.IMAGE}@{digest}{quote}",
        )
        assert [(item.id, reason) for item, reason in work.keep] == [
            (image_id, "pinned")
        ]
        assert work.remove == []
        assert work.prune_dangling


def test_plan_fails_closed_when_compose_file_is_missing_or_unreadable(tmp_path):
    row = image("1" * 12, "0.2.2", "sha256:" + "a" * 64)
    for name in ("missing", "unreadable"):
        spot = layout("container", home=tmp_path / name)
        spot.host_state.mkdir(parents=True)
        if name == "unreadable":
            spot.compose.mkdir()
        argvs = []

        def run(argv, _argvs=argvs, **_kwargs):
            _argvs.append(argv)
            return done(argv, out=row if argv[1:3] == ["image", "ls"] else "")

        work = hygiene.plan(spot, {}, run=run)
        assert work.remove == []
        assert [(item.tag, reason) for item, reason in work.keep] == [
            ("0.2.2", "current image unresolved")
        ]
        assert not work.prune_dangling
        argvs.clear()
        hygiene.apply(work, run=run)
        assert argvs == []


def test_apply_runs_the_filtered_commands_and_measures_the_freed_bytes():
    old = hygiene.Image("1" * 12, "0.2.0", "sha256:" + "a" * 64, 2_000_000_000)
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["system", "df"]:
            snapshot = (
                docker_df("6GB", "1GB")
                if sum(item[1:3] == ["system", "df"] for item in argvs) == 1
                else docker_df("4.8GB", "800MB")
            )
            return done(argv, out=snapshot)
        if argv[1:3] == ["image", "prune"]:
            return done(argv, out="Deleted: sha256:abc\nTotal reclaimed space: 1.2GB\n")
        return done(argv)

    result = hygiene.apply(hygiene.Plan([old], [], ["c" * 12]), run=run)
    assert result.freed == 1_400_000_000
    assert argvs == [
        ["docker", "system", "df", "--format", "{{json .}}"],
        ["docker", "image", "rm", "1" * 12],
        [
            "docker",
            "image",
            "prune",
            "-f",
            "--filter",
            "dangling=true",
            "--filter",
            f"label={hygiene.LABEL}",
        ],
        ["docker", "container", "rm", "c" * 12],
        ["docker", "system", "df", "--format", "{{json .}}"],
    ]
    assert all(hygiene.argv_allowed(argv) for argv in argvs)


def test_an_image_in_use_is_kept_with_dockers_reason():
    old = hygiene.Image("1" * 12, "0.2.0", "sha256:" + "a" * 64, 2)

    def run(argv, **_kwargs):
        if argv[1:3] == ["image", "rm"] and argv[-1] == old.id:
            return done(
                argv, 1, err="conflict: image is being used by running container xyz\n"
            )
        return done(argv, out="Total reclaimed space: 0B\n")

    result = hygiene.apply(hygiene.Plan([old], [], []), run=run)
    assert result.freed == 0
    assert result.failed == [old.id]
    assert result.kept == [
        "0.2.0: conflict: image is being used by running container xyz"
    ]


def test_dangling_prune_guards_the_previous_image_by_id():
    previous = hygiene.Image("1" * 12, "0.2.1", "sha256:" + "a" * 64, 2)
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["image", "prune"]:
            return done(argv, out="Deleted: sha256:other\nTotal reclaimed space: 1GB\n")
        return done(argv)

    result = hygiene.apply(hygiene.Plan([], [(previous, "previous")], []), run=run)
    guard = f"{hygiene.IMAGE}:autop-hygiene-protected-{previous.id}"
    assert argvs == [
        ["docker", "image", "tag", previous.id, guard],
        [
            "docker",
            "image",
            "prune",
            "-f",
            "--filter",
            "dangling=true",
            "--filter",
            f"label={hygiene.LABEL}",
        ],
        ["docker", "image", "rm", guard],
    ]
    assert result.removed == ["Deleted: sha256:other"]
    assert result.kept == ["0.2.1: previous"]
    assert result.failed == []
    assert all(hygiene.argv_allowed(argv) for argv in argvs)


def test_digest_only_current_and_previous_are_kept_while_other_dangling_is_pruned(
    tmp_path,
):
    current_id, previous_id = "1" * 64, "2" * 64
    current_digest = "sha256:" + "a" * 64
    previous_digest = "sha256:" + "b" * 64
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{current_digest}\n"
    )
    guarded = set()
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["image", "ls"]:
            return done(
                argv,
                out="\n".join(
                    [
                        image(current_id, "<none>", current_digest),
                        image(previous_id, "<none>", previous_digest),
                    ]
                ),
            )
        if argv[1:3] == ["image", "inspect"]:
            return done(argv, out=inspected(previous_id, previous_digest))
        if argv[1:3] == ["image", "tag"]:
            guarded.add(argv[3])
            return done(argv)
        if argv[1:3] == ["image", "prune"]:
            assert guarded == {current_id, previous_id}
            return done(
                argv,
                out="Deleted: sha256:unrelated\nTotal reclaimed space: 1GB\n",
            )
        return done(argv)

    work = hygiene.plan(
        spot,
        {"previous": {"image": f"{hygiene.IMAGE}@{previous_digest}"}},
        run=run,
    )
    assert work.guard_anchor is None
    assert work.prune_dangling

    result = hygiene.apply(work, run=run)
    assert guarded == {current_id, previous_id}
    assert result.removed == ["Deleted: sha256:unrelated"]
    assert not [argv for argv in argvs if argv[1:3] == ["image", "rm"]]


def test_concurrent_hygiene_passes_serialize_planning_and_execution(
    tmp_path, monkeypatch
):
    spot = layout("container", home=tmp_path)
    first_applying = threading.Event()
    release_first = threading.Event()
    second_planned = threading.Event()
    events = []

    def fake_plan(*_args, **_kwargs):
        name = threading.current_thread().name
        events.append(f"{name}:plan")
        if name == "second":
            second_planned.set()
        return hygiene.Plan([], [], [])

    def fake_apply(*_args, **_kwargs):
        name = threading.current_thread().name
        events.append(f"{name}:apply-start")
        if name == "first":
            first_applying.set()
            assert release_first.wait(2)
        events.append(f"{name}:apply-end")
        return hygiene.Result([], 0, [], [])

    monkeypatch.setattr(hygiene, "plan", fake_plan)
    monkeypatch.setattr(hygiene, "apply", fake_apply)
    first = threading.Thread(target=hygiene.run_pass, args=(spot,), name="first")
    second = threading.Thread(target=hygiene.run_pass, args=(spot,), name="second")
    first.start()
    assert first_applying.wait(2)
    second.start()
    assert not second_planned.wait(0.1)
    release_first.set()
    first.join(2)
    second.join(2)
    assert not first.is_alive() and not second.is_alive()
    assert events == [
        "first:plan",
        "first:apply-start",
        "first:apply-end",
        "second:plan",
        "second:apply-start",
        "second:apply-end",
    ]


@pytest.mark.parametrize(
    "state",
    [
        "unreadable",
        "{",
        "[]",
        "null",
        '{"previous": []}',
        '{"previous": {}}',
        '{"previous": {"image": null}}',
        '{"previous": {"image": "invalid"}}',
        "\udcff",
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_invalid_helper_protection_prevents_all_cleanup(tmp_path, state, dry_run):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(f"image: {hygiene.IMAGE}:0.2.2\n")
    record = spot.host_state / "helper.json"
    if state == "unreadable":
        record.mkdir()
    else:
        record.write_bytes(state.encode("utf-8", errors="surrogateescape"))
    calls, plans, logs = [], [], []

    def run(argv, **_kwargs):
        calls.append(argv)
        return done(argv)

    work, result = hygiene.run_pass(
        spot, run=run, dry_run=dry_run, on_plan=plans.append, log=logs.append
    )
    assert calls == []
    assert work.remove == [] and work.containers == []
    assert not work.prune_dangling
    assert "protection state unavailable" in work.prune_skip_reason
    assert plans == [work]
    assert logs
    if dry_run:
        assert result is None
    else:
        assert result.removed == [] and result.freed == 0
        assert result.failed == [work.prune_skip_reason]


@pytest.mark.parametrize("record", [None, {}, {"previous": None}])
def test_install_without_previous_record_can_still_clean(tmp_path, record):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(f"image: {hygiene.IMAGE}:0.2.2\n")
    if record is not None:
        (spot.host_state / "helper.json").write_text(json.dumps(record))
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        rows = [image("1" * 12, "0.2.1", "<none>"), image("2" * 12, "0.2.2", "<none>")]
        return done(argv, out="\n".join(rows) if argv[1:3] == ["image", "ls"] else "")

    work, result = hygiene.run_pass(spot, run=run)
    assert [item.tag for item in work.remove] == ["0.2.1"]
    assert result.failed == []
    assert ["docker", "image", "rm", "1" * 12] in calls


def test_cleanup_holds_upgrade_lock_through_planning_and_deletion(tmp_path):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(f"image: {hygiene.IMAGE}:0.2.2\n")
    lock_path = spot.host_state / hygiene.UPGRADE_LOCK
    lock_path.write_text("12345\n")  # a finished wizard's stale PID
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        for name in (hygiene.UPGRADE_LOCK, hygiene.HELPER_LOCK):
            with (
                (spot.host_state / name).open() as probe,
                pytest.raises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert lock_path.read_text() == ""
        rows = [image("1" * 12, "0.2.1", "<none>"), image("2" * 12, "0.2.2", "<none>")]
        return done(argv, out="\n".join(rows) if argv[1:3] == ["image", "ls"] else "")

    _, result = hygiene.run_pass(spot, run=run)
    assert result.failed == []
    assert ["docker", "image", "rm", "1" * 12] in calls
    with lock_path.open() as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_cleanup_skips_a_wizard_that_outlived_its_helper(tmp_path):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    lock_path = spot.host_state / hygiene.UPGRADE_LOCK
    lock_path.write_text("12345\n")

    def run(argv, **_kwargs):
        pytest.fail(f"cleanup must not run Docker while a wizard owns the lock: {argv}")

    with lock_path.open() as wizard:
        fcntl.flock(wizard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        work, result = hygiene.run_pass(spot, run=run)
        assert result.failed
        assert not work.remove and not work.prune_dangling
        assert lock_path.read_text() == "12345\n"


def test_waiting_pass_loads_the_completed_upgrades_snapshot_under_the_lock(
    tmp_path, monkeypatch
):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    older = f"{hygiene.IMAGE}@sha256:{'a' * 64}"
    old = f"{hygiene.IMAGE}@sha256:{'b' * 64}"
    new = f"{hygiene.IMAGE}@sha256:{'c' * 64}"
    spot.compose.write_text(f"services:\n  runner:\n    image: {old}\n")
    (spot.host_state / "helper.json").write_text(
        json.dumps({"previous": {"image": older}})
    )
    first_planned = threading.Event()
    finish_upgrade = threading.Event()
    cleanup_planned = threading.Event()
    snapshots = {}

    def fake_plan(_spot, record, **_kwargs):
        name = threading.current_thread().name
        snapshots[name] = (record, hygiene._pinned(spot))
        if name == "upgrade":
            first_planned.set()
            assert finish_upgrade.wait(2)
        else:
            cleanup_planned.set()
        return hygiene.Plan([], [], [])

    monkeypatch.setattr(hygiene, "plan", fake_plan)
    upgrade = threading.Thread(
        target=hygiene.run_pass,
        args=(spot,),
        kwargs={"dry_run": True},
        name="upgrade",
    )
    cleanup = threading.Thread(
        target=hygiene.run_pass,
        args=(spot,),
        kwargs={"dry_run": True},
        name="cleanup",
    )
    upgrade.start()
    assert first_planned.wait(2)
    cleanup.start()
    assert not cleanup_planned.wait(0.1)

    spot.compose.write_text(f"services:\n  runner:\n    image: {new}\n")
    (spot.host_state / "helper.json").write_text(
        json.dumps({"previous": {"image": old}})
    )
    finish_upgrade.set()
    upgrade.join(2)
    cleanup.join(2)

    assert not upgrade.is_alive() and not cleanup.is_alive()
    assert snapshots["cleanup"] == ({"previous": {"image": old}}, new)


def test_plan_and_apply_protect_a_recorded_previous_image_missing_from_filtered_ls(
    tmp_path,
):
    previous_id = "1" * 64
    current_id = "2" * 64
    previous_digest = "sha256:" + "a" * 64
    current_digest = "sha256:" + "b" * 64
    previous_ref = f"{hygiene.IMAGE}@{previous_digest}"
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{current_digest}\n"
    )
    argvs = []
    guards = {}
    present = {previous_id, current_id}
    real_tags = {previous_id: set(), current_id: {"0.2.2"}}

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["image", "ls"]:
            return done(argv, out=image(current_id, "0.2.2", current_digest))
        if argv[1:3] == ["image", "inspect"]:
            return done(argv, out=inspected(previous_id, previous_digest))
        if argv[1:3] == ["image", "tag"]:
            guard = argv[4]
            guards[guard] = argv[3]
            return done(argv)
        if argv[1:3] == ["image", "prune"]:
            assert previous_id in guards.values()
            return done(argv, out="Deleted: sha256:other\nTotal reclaimed space: 1GB\n")
        if argv[1:3] == ["image", "rm"] and argv[3].startswith(
            f"{hygiene.IMAGE}:autop-hygiene-protected-"
        ):
            owner = guards.pop(argv[3])
            if not real_tags[owner]:
                present.remove(owner)
            return done(argv)
        return done(argv)

    work = hygiene.plan(spot, {"previous": {"image": previous_ref}}, run=run)
    assert [(item.id, reason) for item, reason in work.keep] == [
        (current_id, "pinned"),
        (previous_id, "previous"),
    ]

    result = hygiene.apply(work, run=run)
    assert previous_id in present
    assert guards == {}
    assert result.failed == []
    assert [argv[1:3] for argv in argvs].count(["image", "inspect"]) == 1
    assert [argv[1:3] for argv in argvs].count(["image", "prune"]) == 1


def test_plan_skips_dangling_prune_when_previous_image_inspection_fails(tmp_path):
    previous_digest = "sha256:" + "a" * 64
    current_id = "2" * 64
    current_digest = "sha256:" + "b" * 64
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{current_digest}\n"
    )
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["image", "ls"]:
            return done(argv, out=image(current_id, "0.2.2", current_digest))
        if argv[1:3] == ["image", "inspect"]:
            return done(argv, code=1, err="image metadata is unavailable")
        return done(argv)

    work = hygiene.plan(
        spot,
        {"previous": {"image": f"{hygiene.IMAGE}@{previous_digest}"}},
        run=run,
    )
    assert not work.prune_dangling

    hygiene.apply(work, run=run)
    assert [argv[1:3] for argv in argvs].count(["image", "inspect"]) == 1
    assert [argv[1:3] for argv in argvs].count(["image", "prune"]) == 0


def test_next_pass_safely_cleans_a_protection_tag_left_by_interruption(tmp_path):
    previous_id = "1" * 64
    current_id = "2" * 64
    previous_digest = "sha256:" + "a" * 64
    current_digest = "sha256:" + "b" * 64
    previous_ref = f"{hygiene.IMAGE}@{previous_digest}"
    guard = f"autop-hygiene-protected-{previous_id[:12]}"
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{current_digest}\n"
    )
    tags = {previous_id: set(), current_id: {"0.2.2"}}
    interrupted = True

    def run(argv, **_kwargs):
        nonlocal interrupted
        if argv[1:3] == ["image", "ls"]:
            rows = [
                image(image_id, tag, "<none>" if tag == guard else current_digest)
                for image_id, image_tags in tags.items()
                for tag in sorted(image_tags)
            ]
            return done(argv, out="\n".join(rows))
        if argv[1:3] == ["image", "inspect"]:
            return done(
                argv,
                out=inspected(
                    previous_id,
                    previous_digest,
                    tags=[f"{hygiene.IMAGE}:{tag}" for tag in tags[previous_id]],
                ),
            )
        if argv[1:3] == ["image", "tag"]:
            target = argv[4].removeprefix(f"{hygiene.IMAGE}:")
            for image_tags in tags.values():
                image_tags.discard(target)
            tags[argv[3]].add(target)
            return done(argv)
        if argv[1:3] == ["image", "prune"]:
            if interrupted:
                interrupted = False
                raise RuntimeError("helper stopped during prune")
            return done(argv, out="Total reclaimed space: 0B\n")
        if argv[1:3] == ["image", "rm"]:
            target = argv[3].removeprefix(f"{hygiene.IMAGE}:")
            owner = next(
                image_id for image_id, values in tags.items() if target in values
            )
            tags[owner].remove(target)
            if not tags[owner]:
                del tags[owner]
            return done(argv)
        return done(argv)

    first = hygiene.plan(spot, {"previous": {"image": previous_ref}}, run=run)
    try:
        hygiene.apply(first, run=run)
    except RuntimeError as exc:
        assert str(exc) == "helper stopped during prune"
    else:
        raise AssertionError("the simulated hygiene pass did not stop")
    assert tags[previous_id] == {guard}

    second = hygiene.plan(spot, {"previous": {"image": previous_ref}}, run=run)
    assert [(item.id, reason) for item, reason in second.keep] == [
        (previous_id, "previous"),
        (current_id, "pinned"),
    ]
    result = hygiene.apply(second, run=run)
    assert result.failed == []
    assert previous_id in tags
    assert tags[previous_id] == set()
    assert tags[current_id] == {"0.2.2"}


def test_successive_upgrades_remove_temporary_tags_before_an_image_becomes_old(
    tmp_path,
):
    ids = {
        version: digit * 64
        for version, digit in [("0.2.1", "1"), ("0.2.2", "2"), ("0.2.3", "3")]
    }
    digests = {
        version: f"sha256:{digit * 64}"
        for version, digit in [("0.2.1", "a"), ("0.2.2", "b"), ("0.2.3", "c")]
    }
    tags = {ids["0.2.1"]: {"0.2.1"}, ids["0.2.2"]: {"0.2.2"}}
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)

    def version_for(image_id):
        return next(version for version, value in ids.items() if value == image_id)

    def run(argv, **_kwargs):
        if argv[1:3] == ["image", "ls"]:
            rows = [
                image(image_id, tag, digests[version_for(image_id)])
                for image_id, image_tags in tags.items()
                for tag in sorted(image_tags)
                if not tag.startswith("autop-hygiene-protected-")
            ]
            return done(argv, out="\n".join(rows))
        if argv[1:3] == ["image", "inspect"]:
            digest = argv[3].rsplit("@", 1)[-1]
            image_id = next(
                value for version, value in ids.items() if digests[version] == digest
            )
            image_tags = [f"{hygiene.IMAGE}:{tag}" for tag in tags[image_id]]
            return done(argv, out=inspected(image_id, digest, tags=image_tags))
        if argv[1:3] == ["image", "tag"]:
            target = argv[4].removeprefix(f"{hygiene.IMAGE}:")
            for image_tags in tags.values():
                image_tags.discard(target)
            tags[argv[3]].add(target)
            return done(argv)
        if argv[1:3] == ["image", "rm"]:
            target = argv[3]
            if target.startswith(f"{hygiene.IMAGE}:"):
                guard = target.removeprefix(f"{hygiene.IMAGE}:")
                owner = next(
                    image_id for image_id, values in tags.items() if guard in values
                )
                tags[owner].remove(guard)
                return done(argv, out=f"Untagged: {target}\n")
            if len(tags[target]) > 1:
                return done(
                    argv,
                    1,
                    err="conflict: image is referenced in multiple repositories\n",
                )
            del tags[target]
            return done(argv, out=f"Deleted: {target}\n")
        if argv[1:3] == ["image", "prune"]:
            return done(argv, out="Total reclaimed space: 0B\n")
        return done(argv)

    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{digests['0.2.2']}\n"
    )
    first = hygiene.plan(
        spot,
        {"previous": {"image": f"{hygiene.IMAGE}@{digests['0.2.1']}"}},
        run=run,
    )
    assert hygiene.apply(first, run=run).failed == []
    assert all(
        not tag.startswith("autop-hygiene-protected-")
        for image_tags in tags.values()
        for tag in image_tags
    )

    tags[ids["0.2.3"]] = {"0.2.3"}
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{digests['0.2.3']}\n"
    )
    second = hygiene.plan(
        spot,
        {"previous": {"image": f"{hygiene.IMAGE}@{digests['0.2.2']}"}},
        run=run,
    )
    result = hygiene.apply(second, run=run)
    assert result.failed == []
    assert ids["0.2.1"] not in tags


def test_successive_digest_only_upgrades_use_one_guard_for_realistic_docker_ids(
    tmp_path,
):
    full_ids = {
        version: f"sha256:{digit * 64}"
        for version, digit in [("0.2.1", "1"), ("0.2.2", "2"), ("0.2.3", "3")]
    }
    short_ids = {version: image_id[7:19] for version, image_id in full_ids.items()}
    digests = {
        version: f"sha256:{digit * 64}"
        for version, digit in [("0.2.1", "a"), ("0.2.2", "b"), ("0.2.3", "c")]
    }
    tags = {short_ids["0.2.1"]: set(), short_ids["0.2.2"]: set()}
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)

    def version_for_short(image_id):
        return next(
            version for version, value in short_ids.items() if value == image_id
        )

    def run(argv, **_kwargs):
        if argv[1:3] == ["image", "ls"]:
            rows = []
            for image_id, image_tags in tags.items():
                version = version_for_short(image_id)
                if image_tags:
                    rows.extend(
                        image(image_id, tag, "<none>") for tag in sorted(image_tags)
                    )
                else:
                    rows.append(image(image_id, "<none>", digests[version]))
            return done(argv, out="\n".join(rows))
        if argv[1:3] == ["image", "inspect"]:
            digest = argv[3].rsplit("@", 1)[-1]
            version = next(
                version for version, value in digests.items() if value == digest
            )
            image_id = short_ids[version]
            image_tags = [f"{hygiene.IMAGE}:{tag}" for tag in tags[image_id]]
            return done(
                argv,
                out=inspected(full_ids[version], digest, tags=image_tags),
            )
        if argv[1:3] == ["image", "tag"]:
            source = argv[3].removeprefix("sha256:")[:12]
            target = argv[4].removeprefix(f"{hygiene.IMAGE}:")
            for image_tags in tags.values():
                image_tags.discard(target)
            tags[source].add(target)
            return done(argv)
        if argv[1:3] == ["image", "rm"]:
            target = argv[3]
            if target.startswith(f"{hygiene.IMAGE}:"):
                guard = target.removeprefix(f"{hygiene.IMAGE}:")
                owner = next(
                    image_id for image_id, values in tags.items() if guard in values
                )
                tags[owner].remove(guard)
                return done(argv, out=f"Untagged: {target}\n")
            image_id = target.removeprefix("sha256:")[:12]
            if len(tags[image_id]) > 1:
                return done(argv, 1, err="conflict: multiple tags\n")
            del tags[image_id]
            return done(argv, out=f"Deleted: {target}\n")
        if argv[1:3] == ["image", "prune"]:
            return done(argv, out="Total reclaimed space: 0B\n")
        return done(argv)

    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{digests['0.2.2']}\n"
    )
    (spot.host_state / "helper.json").write_text(
        json.dumps({"previous": {"image": f"{hygiene.IMAGE}@{digests['0.2.1']}"}})
    )
    assert hygiene.run_pass(spot, run=run)[1].failed == []
    for version in ("0.2.1", "0.2.2"):
        assert tags[short_ids[version]] == {
            f"autop-hygiene-protected-{short_ids[version]}"
        }

    tags[short_ids["0.2.3"]] = set()
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}@{digests['0.2.3']}\n"
    )
    (spot.host_state / "helper.json").write_text(
        json.dumps({"previous": {"image": f"{hygiene.IMAGE}@{digests['0.2.2']}"}})
    )
    result = hygiene.run_pass(spot, run=run)[1]

    assert result.failed == []
    assert short_ids["0.2.1"] not in tags
    assert tags[short_ids["0.2.2"]] == {f"autop-hygiene-protected-{short_ids['0.2.2']}"}


def test_dangling_prune_is_skipped_when_a_guard_tag_fails():
    previous = hygiene.Image("1" * 12, "0.2.1", "sha256:" + "a" * 64, 2)
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        return done(argv, code=1, err="tag failed")

    result = hygiene.apply(hygiene.Plan([], [(previous, "previous")], []), run=run)
    assert [argv[1:3] for argv in argvs] == [["image", "tag"]]
    assert result.failed == [
        f"{previous.id}: could not protect from dangling prune: tag failed"
    ]


def test_only_exited_autop_runner_containers_are_removed(tmp_path):
    spot = layout("container", home=tmp_path)
    spot.host_state.mkdir(parents=True)
    spot.compose.write_text(
        f"services:\n  runner:\n    image: {hygiene.IMAGE}:latest\n"
    )
    autop_ids = ["a" * 12, "b" * 12]
    other_id = "c" * 12
    expected_discovery = [
        "docker",
        "container",
        "ls",
        "-a",
        "--filter",
        f"label={hygiene.PROJECT}",
        "--filter",
        "status=exited",
        "--format",
        "{{.ID}}",
    ]
    argvs = []

    def run(argv, **_kwargs):
        argvs.append(argv)
        if argv[1:3] == ["image", "ls"]:
            return done(argv)
        if argv[1:3] == ["container", "ls"]:
            ids = autop_ids if argv == expected_discovery else [*autop_ids, other_id]
            return done(argv, out="\n".join(ids))
        if argv[1:3] == ["system", "df"]:
            return done(argv, out=docker_df("1GB", "1GB"))
        if argv[1:3] == ["image", "prune"]:
            return done(argv, out="Total reclaimed space: 0B\n")
        return done(argv)

    work = hygiene.plan(spot, {}, run=run)
    assert argvs[1] == expected_discovery
    assert work.containers == autop_ids
    hygiene.apply(work, run=run)
    removed = [argv[-1] for argv in argvs if argv[1:3] == ["container", "rm"]]
    assert removed == autop_ids
    assert other_id not in removed


def test_argv_allowed_rejects_every_broad_prune_and_sudo():
    rejected = [
        ["sudo", "docker", "image", "prune"],
        ["docker", "system", "prune"],
        ["docker", "volume", "prune"],
        ["docker", "builder", "prune"],
        ["docker", "network", "prune"],
        ["docker", "image", "prune", "-f"],
        ["docker", "container", "prune", "-f"],
        ["docker", "image", "rm", "-f", "1" * 12],
        ["docker", "image", "ls", "--filter", "reference=someone/else"],
        ["docker", "image", "tag", "1" * 12, "someone/else:protected"],
        ["docker", "image", "rm", f"{hygiene.IMAGE}:autop-hygiene-protected-no"],
        [
            "docker",
            "image",
            "inspect",
            "someone/else@sha256:" + "a" * 64,
            "--format",
            "{{json .}}",
        ],
    ]
    assert not any(hygiene.argv_allowed(argv) for argv in rejected)


def test_summary_bounds_the_kept_list():
    result = hygiene.Result([], 12, [f"image-{n}" for n in range(25)], [])
    report = hygiene.summary(result)
    assert report["removed"] == 0
    assert report["freed"] == 12
    assert report["kept"] == [f"image-{n}" for n in range(20)]
