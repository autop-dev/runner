"""Publication uses machine holds, never prose or successful CLI exits."""

import subprocess

import pytest

from autop_runner.executor import implementation_hold
from autop_runner.executor.implementation_hold import UNKNOWN, reason


def test_hold_check_fails_closed_on_gh_failure(monkeypatch):
    failed = subprocess.CompletedProcess([], 1, "", "failure")
    monkeypatch.setattr(implementation_hold.forge, "api_get", lambda *a, **k: failed)
    assert implementation_hold.check("acme/app", 7, {}) == UNKNOWN


@pytest.mark.parametrize("label", ["needs-human", "blocked-on-question", "human-task"])
def test_a_hold_label_precedes_dependency_reads(label):
    def read(path, pages=False):
        assert not pages
        return {"state": "open", "labels": [{"name": label}]}

    assert label in reason(read, "acme/app", 7)


@pytest.mark.parametrize(
    "native,body,state,expected",
    [
        ([[{"state": "open", "labels": []}]], "", "closed", "open native"),
        ([[{"state": "closed"}]], "", "closed", ""),
        ([[]], "Blocked-by: #8", "open", "dependency acme/app#8"),
        ([[]], "Blocked-by: acme/control#8", "closed", ""),
        (None, "", "closed", UNKNOWN),
        ([[{}]], "", "closed", UNKNOWN),
        ([[]], "Blocked-by: #8", None, UNKNOWN),
        ([[]], "Blocked-by: other/private#8", "closed", UNKNOWN),
        ([[]], "Blocked: depends on #8", "open", ""),
    ],
)
def test_native_and_body_dependencies_fail_closed(native, body, state, expected):
    def read(path, pages=False):
        if pages:
            return native
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": body, "labels": []}
        assert path.startswith("repos/acme/")
        return {"state": state, "labels": []}

    result = reason(read, "acme/app", 7)
    assert expected in result if expected else result == ""


@pytest.mark.parametrize(
    "issue", [None, {}, {"state": "open", "labels": [{"name": {}}]}]
)
def test_unknown_or_malformed_issue_withholds_publication(issue):
    assert reason(lambda *a, **k: issue, "acme/app", 7) == UNKNOWN


@pytest.mark.parametrize("state", ["open", "closed"])
def test_native_cross_repo_state_does_not_require_a_wider_token(state):
    def read(path, pages=False):
        if pages:
            return [
                [
                    {
                        "state": state,
                        "labels": [],
                        "url": "https://api.github.com/repos/acme/private/issues/8",
                    }
                ]
            ]
        assert path == "repos/acme/app/issues/7", "private repo is outside job token"
        return {"state": "open", "body": "Blocked-by: ACME/private#8", "labels": []}

    assert reason(read, "acme/app", 7) == (
        "open native implementation dependency" if state == "open" else ""
    )


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://evil.example/repos/acme/private/issues/8",
        "https://api.github.com/repos/acme/other/issues/8",
        "https://api.github.com/repos/acme/private/issues/9",
        "https://api.github.com/repos/other/private/issues/8",
    ],
)
def test_unreadable_sibling_repo_dependency_is_left_to_the_plane(url):
    """An undeclared sibling is still unreadable; read_repos does not change
    the native dependency endpoint's fail-open compatibility behavior."""

    def read(path, pages=False):
        if pages:
            return [[{"state": "closed", "url": url}]]
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": "Blocked-by: acme/private#8"}
        return None

    assert reason(read, "acme/app", 7) == ""


def test_readable_open_sibling_repo_dependency_still_holds():
    def read(path, pages=False):
        if pages:
            return [[]]
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": "Blocked-by: acme/private#8"}
        return {"state": "open", "labels": []}

    assert (
        reason(read, "acme/app", 7) == "open implementation dependency acme/private#8"
    )


@pytest.mark.parametrize("ref", ["#8", "acme/app#8", "ACME/App#8"])
def test_unreadable_same_repo_dependency_still_fails_closed(ref):
    def read(path, pages=False):
        if pages:
            return [[]]
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": f"Blocked-by: {ref}"}
        return None

    assert reason(read, "acme/app", 7) == UNKNOWN


def test_later_native_pages_still_block_before_body_reuse():
    def read(path, pages=False):
        if pages:
            return [
                [
                    {
                        "state": "closed",
                        "url": "https://api.github.com/repos/acme/private/issues/8",
                    }
                ],
                [{"state": "open", "labels": []}],
            ]
        return {"state": "open", "body": "Blocked-by: acme/private#8"}

    assert reason(read, "acme/app", 7) == "open native implementation dependency"


def test_ready_native_dependency_is_not_a_hold():
    def read(path, pages=False):
        if pages:
            return [[{"state": "open", "labels": [{"name": "release-ready"}]}]]
        return {"state": "open", "body": "", "labels": []}

    assert reason(read, "acme/app", 7) == ""


def test_ready_same_repository_body_reference_is_not_a_hold():
    def read(path, pages=False):
        if pages:
            return [[]]
        if path == "repos/acme/app/issues/7":
            return {"state": "open", "body": "Blocked-by: #8", "labels": []}
        return {"state": "open", "labels": [{"name": "release-ready"}]}

    assert reason(read, "acme/app", 7) == ""


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ([], "open native implementation dependency"),
        (None, UNKNOWN),
        ({"name": "release-ready"}, UNKNOWN),
        ([{"name": None}], UNKNOWN),
    ],
)
def test_unlabelled_or_unreadable_labels_dependency_still_withholds(labels, expected):
    def read(path, pages=False):
        if pages:
            row = {"state": "open"}
            if labels is not None:
                row["labels"] = labels
            return [[row]]
        return {"state": "open", "body": "", "labels": []}

    assert reason(read, "acme/app", 7) == expected


def test_blocked_headline_reports_the_hold_without_inventing_an_agent_exit():
    from autop_runner.executor.outcome import RunOutcome

    outcome = RunOutcome(False, UNKNOWN, subtype="implementation_blocked")
    assert outcome.to_wire()["headline"] == UNKNOWN
