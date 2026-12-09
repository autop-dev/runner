"""`autop issue`: argv and decisions against a scripted `gh`, never live I/O."""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from autop_runner import cli, issues

FIELDS = {
    "fields": [
        {"id": "F_S", "name": "Status", "options": [{"id": "O_T", "name": "Todo"}]},
        {"id": "F_P", "name": "Priority", "options": [{"id": "O_P2", "name": "P2"}]},
        {"id": "F_T", "name": "Title"},
    ]
}

HUMAN_EVIDENCE = """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""


class FakeGh:
    """Answers `gh` by argv prefix; records every call; nothing is executed."""

    def __init__(
        self,
        fail: str | None = None,
        fields=FIELDS,
        project_id="PVT_1",
        item_add_error: str | None = None,
        cards=None,
    ):
        self.calls: list[list[str]] = []
        self.fail = fail
        self.fields = fields
        self.project_id = project_id
        self.item_add_error = item_add_error
        self.cards = cards or []
        self.bodies: list[str] = []

    def __call__(self, argv):
        argv = list(argv)
        assert argv[0] == "gh"
        self.calls.append(argv)
        joined = " ".join(argv)
        if self.fail and self.fail in joined:
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 422: nope\n")
        out = ""
        if argv[1:3] == ["project", "view"]:
            out = json.dumps({"id": self.project_id})
        elif argv[1:3] == ["project", "field-list"]:
            out = json.dumps(self.fields)
        elif argv[1:3] == ["project", "item-add"]:
            if self.item_add_error:
                return subprocess.CompletedProcess(argv, 1, "", self.item_add_error)
            out = json.dumps({"id": "PVTI_9"})
        elif argv[1:3] == ["api", "graphql"]:
            out = json.dumps(
                {
                    "data": {
                        "repository": {"issue": {"projectItems": {"nodes": self.cards}}}
                    }
                }
            )
        elif argv[1:3] == ["issue", "create"]:
            self.bodies.append(
                pathlib.Path(argv[argv.index("--body-file") + 1]).read_text()
            )
            out = "https://github.com/acme/app/issues/42\n"
        elif argv[1] == "api" and "--jq" in argv:
            out = str(1000 + int(argv[2].rsplit("/", 1)[1])) + "\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    def find(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[1 : 1 + len(prefix)] == list(prefix)]


def req(**kw) -> issues.NewIssue:
    base = {
        "repo": "acme/app",
        "title": "Add export",
        "body": "## Problem\nx\n",
        "priority": "P2",
        "board": ("acme", 7),
    }
    base.update(kw)
    return issues.NewIssue(**base)


def run_add(fake: FakeGh, **kw) -> issues.Ref:
    return issues.add(issues.Gh(fake), req(**kw), out=lambda *_: None)


def run_cli_add(monkeypatch, fake: FakeGh, body: pathlib.Path, *extra: str) -> int:
    monkeypatch.setattr(issues, "_default_run", fake)
    return cli.main(
        [
            "issue",
            "add",
            "--board",
            "acme/7",
            "--repo",
            "acme/app",
            "--title",
            "Add export",
            "--body-file",
            str(body),
            "--priority",
            "P2",
            *extra,
        ]
    )


def body_for_final_size(size: int, *, prefix: str = "body:", spec: str | None = None):
    base = prefix.rstrip("\n")
    base_size = len(issues.compose_body(base, spec, (), "acme/app").encode())
    assert base_size <= size
    return base + "x" * (size - base_size)


def test_add_creates_labels_boards_and_sets_todo_and_priority():
    fake = FakeGh()
    ref = run_add(fake)
    assert ref == issues.Ref("acme/app", 42)
    (create,) = fake.find("issue", "create")
    labels = [create[i + 1] for i, a in enumerate(create) if a == "--label"]
    assert labels == ["autop", "P2"]
    assert fake.find("project", "item-add")[0][-3:] == [
        "https://github.com/acme/app/issues/42",
        "--format",
        "json",
    ]
    edits = fake.find("project", "item-edit")
    assert [e[e.index("--field-id") + 1] for e in edits] == ["F_S", "F_P"]
    assert [e[-1] for e in edits] == ["O_T", "O_P2"]
    assert all(e[e.index("--project-id") + 1] == "PVT_1" for e in edits)


def test_add_assigns_me_by_default():
    fake = FakeGh()

    run_add(fake)

    (create,) = fake.find("issue", "create")
    assert create[create.index("--assignee") + 1] == "@me"


@pytest.mark.parametrize(
    ("logins", "expected"),
    [(("@me",), "@me"), (("@me", "@carol"), "@me,carol"), (("me",), "me")],
)
def test_explicit_assignee_preserves_me_sentinel(
    monkeypatch, tmp_path, logins, expected
):
    body = tmp_path / "body.md"
    body.write_text("Issue body")
    fake = FakeGh()
    flags = [part for login in logins for part in ("--assignee", login)]

    assert run_cli_add(monkeypatch, fake, body, *flags) == 0

    (create,) = fake.find("issue", "create")
    assert create[create.index("--assignee") + 1] == expected


def test_assignee_flags_replace_or_drop_the_default(monkeypatch, tmp_path):
    body = tmp_path / "body.md"
    body.write_text("Issue body")
    assigned = FakeGh()
    assert (
        run_cli_add(
            monkeypatch, assigned, body, "--assignee", "bob", "--assignee", "@carol"
        )
        == 0
    )
    (create,) = assigned.find("issue", "create")
    assert create[create.index("--assignee") + 1] == "bob,carol"
    assert "@me" not in create

    unassigned = FakeGh()
    assert run_cli_add(monkeypatch, unassigned, body, "--no-assignee") == 0
    (create,) = unassigned.find("issue", "create")
    assert "--assignee" not in create


@pytest.mark.parametrize(
    "flags",
    [
        ("--assignee", "bob", "--no-assignee"),
        ("--assignee", "bad login"),
        ("--assignee", "acme/team"),
        ("--assignee", "bob-"),
        ("--assignee", "bob--carol"),
        ("--assignee", "@@me"),
    ],
)
def test_exclusive_or_invalid_assignee_flags_refused_before_gh(
    monkeypatch, tmp_path, flags
):
    body = tmp_path / "body.md"
    body.write_text("Issue body")
    fake = FakeGh()

    assert run_cli_add(monkeypatch, fake, body, *flags) == 1
    assert fake.calls == []


def test_epic_and_human_labels():
    fake = FakeGh()
    run_add(fake, epic=True, human=True, body=HUMAN_EVIDENCE)
    # Created if missing, never recoloured by filing.
    assert {c[3] for c in fake.find("label", "create")} == {
        "autop",
        "P2",
        "epic",
        "human-task",
    }
    assert not fake.find("label", "edit")
    (create,) = fake.find("issue", "create")
    labels = [create[i + 1] for i, a in enumerate(create) if a == "--label"]
    assert labels == ["autop", "P2", "epic", "human-task"]


def test_spec_and_blockers_are_appended_to_the_body_once():
    fake = FakeGh()
    spec = "acme/app-autopilot@" + "a" * 40 + ":specs/001-x/spec.md#user-story-2"
    run_add(
        fake,
        spec=spec,
        body="## Depends on\n#5\n\nBlocked-by: #5\n",
        blocked_by=("#5", "acme/lib#9"),
    )
    body = fake.bodies[0]
    assert body.count("Blocked-by: #5") == 1
    assert "Blocked-by: acme/lib#9" in body
    assert f"Spec: {spec}" in body


def test_add_refuses_a_body_over_the_story_ceiling_before_any_write():
    fake = FakeGh()
    spec = "acme/control@" + "a" * 40 + ":specs/067-x/spec.md#user-story-2"
    body = body_for_final_size(4097, prefix="private body marker:", spec=spec)

    with pytest.raises(issues.IssueError) as caught:
        run_add(fake, body=body, spec=spec)

    message = str(caught.value)
    assert "4097" in message
    assert "4096" in message
    assert "Keep the issue a short brief and the detail in the pinned spec" in message
    assert body not in message
    assert "private body marker" not in message
    assert fake.calls == []


@pytest.mark.parametrize(
    ("human", "prefix"),
    [(False, "story body:"), (True, HUMAN_EVIDENCE)],
)
def test_add_files_a_body_at_the_ceiling(human, prefix):
    fake = FakeGh()
    body = body_for_final_size(4096, prefix=prefix)

    run_add(fake, body=body, human=human)

    assert len(fake.bodies[0].encode()) == 4096


def test_add_applies_the_epic_ceiling():
    fake = FakeGh()
    run_add(fake, epic=True, body=body_for_final_size(6144, prefix="epic body:"))
    assert len(fake.bodies[0].encode()) == 6144

    refused = FakeGh()
    oversized = body_for_final_size(6145, prefix="oversized epic marker:")
    with pytest.raises(issues.IssueError) as caught:
        run_add(refused, epic=True, body=oversized)
    assert "6145" in str(caught.value)
    assert "6144" in str(caught.value)
    assert oversized not in str(caught.value)
    assert "oversized epic marker" not in str(caught.value)
    assert refused.calls == []


def test_parent_and_blockers_become_native_links():
    fake = FakeGh()
    run_add(fake, parent="#3", blocked_by=("acme/lib#9",))
    posts = [c for c in fake.calls if c[1:4] == ["api", "-X", "POST"]]
    assert posts == [
        [
            "gh",
            "api",
            "-X",
            "POST",
            "repos/acme/app/issues/3/sub_issues",
            "-F",
            "sub_issue_id=1042",
        ],
        [
            "gh",
            "api",
            "-X",
            "POST",
            "repos/acme/app/issues/42/dependencies/blocked_by",
            "-F",
            "issue_id=1009",
        ],
    ]


@pytest.mark.parametrize(
    "kw, needle",
    [
        ({"repo": "other/app"}, "one organisation"),
        ({"parent": "other/app#1"}, "one organisation"),
        ({"blocked_by": ("other/x#1",)}, "one organisation"),
        ({"spec": "other/c@" + "a" * 40 + ":s.md#user-story-1"}, "one organisation"),
        ({"spec": "acme/c@abc:s.md#user-story-1"}, "--spec must look like"),
        ({"priority": "P5"}, "priority must be"),
        ({"blocked_by": ("nonsense",)}, "not an issue reference"),
    ],
)
def test_refusals_file_nothing(kw, needle):
    fake = FakeGh()
    with pytest.raises(issues.IssueError, match=needle):
        run_add(fake, **kw)
    assert not fake.find("issue", "create")


def test_invisible_board_or_missing_todo_refuses_before_filing():
    fake = FakeGh(project_id="")
    with pytest.raises(issues.IssueError, match="not visible"):
        run_add(fake)
    fake = FakeGh(fields={"fields": [{"id": "F", "name": "Status", "options": []}]})
    with pytest.raises(issues.IssueError, match="Todo"):
        run_add(fake)
    assert not fake.find("issue", "create")


def test_missing_parent_refuses_before_filing():
    fake = FakeGh(fail="repos/acme/app/issues/3 --jq")
    with pytest.raises(issues.IssueError):
        run_add(fake, parent="#3")
    assert not fake.find("issue", "create")


def test_failure_after_create_names_the_filed_issue():
    fake = FakeGh(fail="project item-add")
    with pytest.raises(issues.IssueError, match=r"issues/42 was filed, but adding"):
        run_add(fake)


def card(item_id="PVTI_EXISTING", project_id="PVT_1", status=None):
    return {
        "id": item_id,
        "project": {"id": project_id},
        "fieldValueByName": None if status is None else {"name": status},
    }


def existing_card_fake(**kw):
    return FakeGh(
        item_add_error=(
            "GraphQL: Content already exists in this project (addProjectV2ItemById)\n"
        ),
        **kw,
    )


def test_existing_card_without_status_is_set_todo_and_linked():
    fake = existing_card_fake(cards=[card()])
    output = []

    ref = issues.add(
        issues.Gh(fake),
        req(parent="#3", blocked_by=("acme/lib#9",)),
        out=output.append,
    )

    assert ref == issues.Ref("acme/app", 42)
    edits = fake.find("project", "item-edit")
    assert [edit[edit.index("--field-id") + 1] for edit in edits] == ["F_S", "F_P"]
    assert all(edit[edit.index("--id") + 1] == "PVTI_EXISTING" for edit in edits)
    assert "  board acme/7: Status=Todo, labels autop, P2" in output
    assert "  sub-issue of acme/app#3" in output
    assert "  blocked by acme/lib#9" in output


def test_existing_todo_card_is_not_edited_for_status():
    fake = existing_card_fake(cards=[card(status="Todo")])

    run_add(fake, parent="#3", blocked_by=("#5",))

    edits = fake.find("project", "item-edit")
    assert [edit[edit.index("--field-id") + 1] for edit in edits] == ["F_P"]
    assert fake.find("api", "-X", "POST")


def test_existing_card_in_progress_keeps_its_status_with_a_note():
    fake = existing_card_fake(cards=[card(status="In Progress")])
    output = []

    issues.add(issues.Gh(fake), req(blocked_by=("#5",)), out=output.append)

    edits = fake.find("project", "item-edit")
    assert [edit[edit.index("--field-id") + 1] for edit in edits] == ["F_P"]
    assert (
        "  note: card already on the board with Status=In Progress; left as is"
        in output
    )
    assert "  board acme/7: Status=In Progress, labels autop, P2" in output
    assert "  blocked by acme/app#5" in output


def test_existing_card_is_chosen_by_project_id():
    fake = existing_card_fake(
        cards=[
            card("PVTI_OTHER", "PVT_OTHER", "Todo"),
            card("PVTI_TARGET", "PVT_1", "In Progress"),
        ]
    )

    run_add(fake)

    (priority_edit,) = fake.find("project", "item-edit")
    assert priority_edit[priority_edit.index("--id") + 1] == "PVTI_TARGET"


@pytest.mark.parametrize("lookup", ["missing", "unreadable"])
def test_existing_card_not_found_or_unreadable_names_the_filed_issue(lookup):
    fake = existing_card_fake(
        cards=[] if lookup == "missing" else [card()],
        fail="api graphql" if lookup == "unreadable" else None,
    )

    with pytest.raises(issues.IssueError) as caught:
        run_add(fake)

    message = str(caught.value)
    assert "https://github.com/acme/app/issues/42 was filed" in message
    assert "adding it to the board failed" in message
    assert "Content already exists in this project" in message
    assert fake.calls[-1][1:3] == ["api", "graphql"]


def test_existing_card_without_status_field_preserves_filed_issue_error():
    card_without_status_field = card()
    del card_without_status_field["fieldValueByName"]
    fake = existing_card_fake(cards=[card_without_status_field])

    with pytest.raises(issues.IssueError) as caught:
        run_add(fake)

    message = str(caught.value)
    assert "https://github.com/acme/app/issues/42 was filed" in message
    assert "adding it to the board failed" in message
    assert "Content already exists in this project" in message
    assert fake.calls[-1][1:3] == ["api", "graphql"]


def test_other_item_add_failure_makes_no_lookup():
    fake = FakeGh(item_add_error="GraphQL: service unavailable\n")

    with pytest.raises(issues.IssueError, match="service unavailable"):
        run_add(fake)

    assert fake.calls[-1][1:3] == ["project", "item-add"]
    assert not fake.find("api", "graphql")


def test_successful_item_add_argv_includes_default_assignee():
    fake = FakeGh()

    run_add(fake)

    create = fake.find("issue", "create")[0]
    body_path = create[create.index("--body-file") + 1]
    assert fake.calls == [
        ["gh", "project", "view", "7", "--owner", "acme", "--format", "json"],
        [
            "gh",
            "project",
            "field-list",
            "7",
            "--owner",
            "acme",
            "--format",
            "json",
        ],
        [
            "gh",
            "label",
            "create",
            "autop",
            "--repo",
            "acme/app",
            "--color",
            "1d76db",
            "--description",
            "Worked by Autop / eligible for CI auto-fix",
        ],
        [
            "gh",
            "label",
            "create",
            "P2",
            "--repo",
            "acme/app",
            "--color",
            "fbca04",
            "--description",
            "Medium / features",
        ],
        [
            "gh",
            "issue",
            "create",
            "--repo",
            "acme/app",
            "--title",
            "Add export",
            "--body-file",
            body_path,
            "--assignee",
            "@me",
            "--label",
            "autop",
            "--label",
            "P2",
        ],
        [
            "gh",
            "project",
            "item-add",
            "7",
            "--owner",
            "acme",
            "--url",
            "https://github.com/acme/app/issues/42",
            "--format",
            "json",
        ],
        [
            "gh",
            "project",
            "item-edit",
            "--project-id",
            "PVT_1",
            "--id",
            "PVTI_9",
            "--field-id",
            "F_S",
            "--single-select-option-id",
            "O_T",
        ],
        [
            "gh",
            "project",
            "item-edit",
            "--project-id",
            "PVT_1",
            "--id",
            "PVTI_9",
            "--field-id",
            "F_P",
            "--single-select-option-id",
            "O_P2",
        ],
    ]
    assert not fake.find("api", "graphql")


def test_no_priority_field_is_only_a_note():
    fields = {"fields": [FIELDS["fields"][0]]}
    fake = FakeGh(fields=fields)
    run_add(fake)
    assert len(fake.find("project", "item-edit")) == 1


def test_link_and_subs():
    fake = FakeGh()
    gh = issues.Gh(fake)
    issues.link(gh, "acme/app#8", "#3", ["#5"], out=lambda *_: None)
    assert fake.calls[-1][4] == "repos/acme/app/issues/8/dependencies/blocked_by"
    with pytest.raises(issues.IssueError, match="nothing to link"):
        issues.link(gh, "acme/app#8", None, [], out=lambda *_: None)

    def pages(argv):
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                [
                    [
                        {
                            "repository_url": "https://api.github.com/repos/acme/app",
                            "number": 4,
                        }
                    ],
                    [
                        {
                            "repository_url": "https://api.github.com/repos/acme/lib",
                            "number": 5,
                        }
                    ],
                ]
            ),
            "",
        )

    assert issues.sub_issues(issues.Gh(pages), "acme/app#3") == [
        "acme/app#4",
        "acme/lib#5",
    ]


def test_labels_create_then_edit_fallback():
    seen = []

    def run(argv):
        seen.append(argv[2])
        return subprocess.CompletedProcess(argv, 0 if argv[2] == "edit" else 1, "", "")

    issues.ensure_labels(issues.Gh(run), ["acme/app"], out=lambda *_: None)
    assert seen.count("create") == len(issues.LABELS) == seen.count("edit")


def test_labels_include_release_ready():
    assert (
        "release-ready",
        "0e8a16",
        "Approved and held for its epic's release; no longer blocks",
    ) in issues.LABELS


@pytest.mark.parametrize(
    "text, want",
    [
        ("acme/7", ("acme", 7)),
        ("https://github.com/orgs/acme/projects/7", ("acme", 7)),
        ("https://github.com/orgs/acme/projects/7/views/2", ("acme", 7)),
    ],
)
def test_parse_board(text, want):
    assert issues.parse_board(text) == want


def test_parse_ref_forms():
    assert issues.parse_ref("https://github.com/a/b/issues/3") == issues.Ref("a/b", 3)
    assert issues.parse_ref("#3", "a/b") == issues.Ref("a/b", 3)
    assert issues.parse_ref("a/b#3") == issues.Ref("a/b", 3)


def test_cli_dispatch_reports_errors(monkeypatch, tmp_path, capsys):
    body = tmp_path / "b.md"
    body.write_text("x")
    monkeypatch.setattr(issues, "_default_run", FakeGh(project_id=""))
    rc = cli.main(
        [
            "issue",
            "add",
            "--board",
            "acme/7",
            "--repo",
            "acme/app",
            "--title",
            "t",
            "--body-file",
            str(body),
            "--priority",
            "P1",
        ]
    )
    assert rc == 1
    assert "not visible" in capsys.readouterr().err


def test_human_without_evidence_refuses_before_any_github_call():
    fake = FakeGh()
    with pytest.raises(issues.IssueError, match="Human intervention"):
        run_add(fake, human=True, body="Sync generated types after acme/web#1313")
    assert fake.calls == []


def test_automated_dependency_does_not_add_human_labels():
    fake = FakeGh()
    run_add(fake, blocked_by=("acme/lib#9",))
    (create,) = fake.find("issue", "create")
    assert "human-task" not in create
    assert "needs-human" not in create
