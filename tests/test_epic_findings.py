import json
import pathlib
import subprocess

import pytest

from autop_runner.executor import ci_verdict, epic_findings

EPIC = "example-shop/shop-api#422"
ALLOWED = {"example-shop/shop-web": "example-shop/shop-web"}
FINDING = {
    "repo": "example-shop/shop-web",
    "key": "booking-fallback-operation-id",
    "title": "Booking fallback uses a mismatched operation id",
    "problem": "The fallback sends the wrong operation id.",
    "evidence": "A stale token reaches GET /operations/X and returns 404.",
    "repairs": "story shop-web#301",
}


def _doc(*findings):
    return {"version": 1, "findings": list(findings or (FINDING,))}


def _changed(**values):
    return FINDING | values


BIG = _changed(
    key="large-0",
    title="t" * epic_findings.LIMITS["title"],
    problem="p" * epic_findings.LIMITS["problem"],
    evidence="e" * epic_findings.LIMITS["evidence"],
    repairs="r" * epic_findings.LIMITS["repairs"],
)


@pytest.mark.parametrize(
    "rule, doc, expected",
    [
        ("V1", [], "not a findings document"),
        ("V2", {"version": True, "findings": [FINDING]}, "unsupported version"),
        (
            "V3a",
            {"version": 1, "findings": ["not an object"]},
            "findings must be a list of 1 to 10",
        ),
        (
            "V3b",
            _doc(*(FINDING | {"key": f"finding-{index}"} for index in range(11))),
            "findings must be a list of 1 to 10",
        ),
        (
            "V4",
            _doc({k: v for k, v in FINDING.items() if k != "repairs"}),
            "finding 1 does not have exactly evidence, key, problem, repairs, repo, title",
        ),
        (
            "V5",
            _doc(_changed(problem=" \t")),
            "finding 1 has an empty or non-text field",
        ),
        (
            "V6",
            _doc(_changed(repo="example-shop/other")),
            "finding 1 targets a repository outside the release set",
        ),
        (
            "V7",
            _doc(_changed(key="Not_Kebab")),
            "finding 1 has an invalid key",
        ),
        ("V8", _doc(_changed(problem="p" * 3_000)), "valid"),
        ("V9", _doc(), "valid"),
        ("V10a", _doc(FINDING, FINDING.copy()), "one"),
        (
            "V10b",
            _doc(FINDING, _changed(title="Different title")),
            "finding 2 repeats a fingerprint with different content",
        ),
        (
            "V11",
            _doc(*(BIG | {"key": f"large-{index}"} for index in range(10))),
            "the findings exceed 32768 bytes",
        ),
    ],
)
def test_validation_table(rule, doc, expected):
    result = epic_findings.validate(doc, ALLOWED, EPIC)
    if expected == "valid":
        assert isinstance(result, list), (rule, result)
        if rule == "V8":
            assert len(result[0]["problem"]) == epic_findings.LIMITS["problem"]
        if rule == "V9":
            assert result[0]["fingerprint"] == "9baa6e7ca286e2fa"
    elif expected == "one":
        assert isinstance(result, list) and len(result) == 1
    else:
        assert result == expected, rule


def test_fingerprint_matches_the_contract_literal():
    assert (
        epic_findings.fingerprint(
            EPIC,
            "example-shop/shop-web",
            "booking-fallback-operation-id",
        )
        == "9baa6e7ca286e2fa"
    )


def test_a_token_shaped_key_is_redacted_before_validation():
    secret = "sk-proj-" + "a" * 24
    assert epic_findings.KEY_RE.fullmatch(secret)

    assert epic_findings.validate(_doc(_changed(key=secret)), ALLOWED, EPIC) == (
        "finding 1 has an invalid key"
    )


def _write(wt: pathlib.Path, doc) -> pathlib.Path:
    target = epic_findings.ci_verdict.path(wt, epic_findings.FILE)
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(doc))
    return target


def test_the_file_is_redacted_bounded_and_removed(tmp_path):
    secret = "ghp_" + "A" * 36
    target = _write(
        tmp_path,
        _doc(
            _changed(
                title=f"Token {secret}",
                problem="p" * 3_000,
                evidence=f"reproduced with {secret}",
                repairs=f"inspect {secret}",
            )
        ),
    )

    findings, note = epic_findings.read(tmp_path, ALLOWED, EPIC)

    assert note == "" and findings is not None
    assert len(findings[0]["problem"]) == epic_findings.LIMITS["problem"]
    assert secret not in json.dumps(findings)
    assert json.dumps(findings).count("[redacted]") == 3
    assert not target.exists()


def test_a_tracked_oversized_or_foreign_repo_file_is_invalid(tmp_path):
    tracked = tmp_path / "tracked"
    tracked.mkdir()
    subprocess.run(["git", "init", "-q", tracked], check=True)
    target = _write(tracked, _doc())
    subprocess.run(["git", "-C", tracked, "add", "-f", epic_findings.FILE], check=True)
    assert epic_findings.read(tracked, ALLOWED, EPIC) == (
        None,
        "invalid: tracked by the repository",
    )
    assert target.exists()

    oversized = tmp_path / "oversized"
    oversized.mkdir()
    target = epic_findings.ci_verdict.path(oversized, epic_findings.FILE)
    target.parent.mkdir()
    target.write_text(" " * (ci_verdict.MAX_BYTES + 1))
    assert epic_findings.read(oversized, ALLOWED, EPIC) == (
        None,
        "invalid: not a JSON object",
    )
    assert not target.exists()

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _write(foreign, _doc(_changed(repo="example-shop/other")))
    assert epic_findings.read(foreign, ALLOWED, EPIC) == (
        None,
        "invalid: finding 1 targets a repository outside the release set",
    )
