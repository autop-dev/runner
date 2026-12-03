import copy
import json
import re
from pathlib import Path

import pytest

from autop_runner.executor import audit_findings
from autop_runner.executor.audit_findings import (
    MAX_EXCERPT,
    MAX_FINDINGS,
    MAX_REPORT,
    counts,
    fingerprint,
    mask,
    render_report,
    validate,
)

FIXTURES = Path(__file__).parent / "fixtures" / "audit"
ALLOWED = ["acme/api", "acme/acme-autopilot"]
SECRET = "ghp_" + "T" * 36
FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}")


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def accepted(document, allowed=ALLOWED):
    result = validate(document, allowed)
    assert not isinstance(result, str), result
    return result


def test_valid_document_is_accepted_and_normalised():
    findings, summary, dropped = accepted(load("valid.json"))
    assert dropped == 0
    assert summary.startswith("Two credential findings")
    # Highest severity first, document order within a level.
    assert [f["id"] for f in findings] == ["f1", "f3", "f2"]
    assert counts(findings) == {"S1": 1, "S2": 1, "S3": 1, "S4": 0}
    for finding in findings:
        assert set(finding) == set(audit_findings.REQUIRED) | {"fingerprint"}
        assert FINGERPRINT.fullmatch(finding["fingerprint"])
    # The text form validates the same way the parsed form does.
    assert validate((FIXTURES / "valid.json").read_text(), ALLOWED) == (
        findings,
        summary,
        dropped,
    )

    document = load("valid.json")
    raw = document["findings"][0]
    raw.update(
        repo="Acme/API",
        category="Secrets-And-Credentials",
        severity="s1",
        confidence="HIGH",
        path="config\\settings.py",
        evidence="see " * 100,
        recommendation="Rotate it. " * 200,
    )
    (first, *_), _, _ = accepted(document)
    assert first["repo"] == "acme/api"  # the packet's spelling
    assert first["category"] == "secrets-and-credentials"
    assert first["severity"] == "S1"
    assert first["confidence"] == "high"
    assert first["path"] == "config/settings.py"
    assert len(first["evidence"]) <= MAX_EXCERPT
    assert len(first["recommendation"]) <= audit_findings.MAX_RECOMMENDATION
    assert first["fingerprint"] == findings[0]["fingerprint"]


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("not_object.json", "document: not a JSON object"),
        ("no_findings.json", "document: missing required key findings"),
        ("missing_key.json", "findings[1] (id f2): missing required key rule"),
        ("bad_category.json", "findings[2] (id f3): category must be one of"),
        ("bad_severity.json", "findings[1] (id f2): severity must be one of S1"),
        ("bad_confidence.json", "findings[0] (id f1): confidence must be one of"),
        ("foreign_repo.json", "findings[2] (id f3): repo is not a repository"),
        ("dot_path.json", "findings[1] (id f2): path must be"),
        ("nul_path.json", "findings[0] (id f1): path must be"),
        ("bad_line.json", "findings[2] (id f3): line must be a positive integer"),
        ("bad_version.json", "document: version must be 1"),
        ("long_summary.json", "document: summary must be a string of at most 2000"),
        ("duplicate_id.json", "findings[2]: id duplicates findings[0]"),
    ],
)
def test_each_constraint_is_rejected_with_index_and_name(fixture, expected):
    reason = validate(load(fixture), ALLOWED)
    assert isinstance(reason, str)
    assert reason.startswith(expected), reason


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"line": True}, "line must be"),
        ({"line": "12"}, "line must be"),
        ({"path": "/etc/passwd"}, "path must be"),
        ({"path": "a/./b"}, "path must be"),
        ({"path": "a\\..\\b"}, "path must be"),
        ({"path": "x" * 513}, "path must be"),
        ({"rule": "Hardcoded_Secret"}, "rule must be"),
        ({"title": "short"}, "title must be"),
        ({"title": "t" * 121}, "title must be"),
        ({"recommendation": "fix it"}, "recommendation must be"),
        ({"id": "-leading"}, "id must match"),
        ({"evidence": None}, "evidence must be a string"),
        ({"extra": 1}, "unknown keys extra"),
        ({"Extra-Key!": 1}, "unknown keys (1)"),
    ],
)
def test_each_finding_constraint_is_rejected(change, expected):
    document = load("valid.json")
    document["findings"][0].update(change)
    reason = validate(document, ALLOWED)
    assert isinstance(reason, str) and reason.startswith("findings[0]")
    assert expected in reason, reason
    # The failing value is never echoed back.
    assert "-leading" not in reason and "Extra-Key" not in reason


def test_document_constraints_are_rejected():
    assert validate("[not json", ALLOWED) == "document: not valid JSON"
    deep = "[" * 200_000 + "]" * 200_000
    assert validate(deep, ALLOWED) == "document: not valid JSON"
    document = load("valid.json")
    document["version"] = True
    assert validate(document, ALLOWED) == "document: version must be 1"
    document = load("valid.json")
    document["findings"] = {}
    assert validate(document, ALLOWED) == "document: findings must be an array"
    document = load("valid.json")
    document["notes"] = "x"
    assert validate(document, ALLOWED) == "document: unknown keys notes"
    document = load("valid.json")
    document["findings"].append("f4")
    assert validate(document, ALLOWED) == "findings[3]: is not an object"


def test_cap_keeps_200_by_severity_then_order():
    template = load("valid.json")["findings"][0]
    document = load("valid.json")
    document["findings"] = []
    for index in range(250):
        severity = "S4" if index < 60 else "S1" if index < 120 else "S3"
        document["findings"].append(
            dict(template, id=f"f{index}", path=f"src/m{index}.py", severity=severity)
        )
    # Same repository, category, rule and path as f60: both are kept.
    document["findings"].append(
        dict(template, id="dup", path="src/m60.py", severity="S1", line=99)
    )
    findings, _, dropped = accepted(document)
    assert len(findings) == MAX_FINDINGS
    expected = [f"f{i}" for i in range(60, 120)] + ["dup"]
    expected += [f"f{i}" for i in [*range(120, 250), *range(9)]]
    assert [f["id"] for f in findings] == expected
    assert dropped == 51  # past the cap
    assert counts(findings) == {"S1": 61, "S2": 0, "S3": 130, "S4": 9}


def test_shared_fingerprint_keeps_both_and_the_report_lists_both():
    document = load("valid.json")
    template = document["findings"][0]
    document["findings"] = [
        dict(template, id="a", severity="S3", title="The first of a shared pair"),
        dict(template, id="b", line=40, title="The second of a shared pair"),
    ]
    findings, summary, dropped = accepted(document)
    # Highest severity first; the plane drops the second before filing.
    assert dropped == 0 and [f["id"] for f in findings] == ["b", "a"]
    assert findings[0]["fingerprint"] == findings[1]["fingerprint"]
    report = render_report("Acme", "2026-10-10", findings, summary, "S2", dropped)
    assert "The first of a shared pair" in report
    assert "The second of a shared pair" in report
    assert report.splitlines()[2] == (
        "S1 1 · S2 0 · S3 1 · S4 0 · 2 findings · 0 dropped"
    )


def test_fingerprint_ignores_line_title_excerpt_and_recommendation():
    first = load("valid.json")
    second = copy.deepcopy(first)
    second["findings"][0].update(
        id="other",
        line=99,
        title="The settings module carries a credential",
        evidence="KEY = …",
        recommendation="Use the platform's secret manager instead.",
    )
    one, _, _ = accepted(first)
    two, _, _ = accepted(second)
    assert one[0]["fingerprint"] == two[0]["fingerprint"]
    assert one[0]["fingerprint"] == fingerprint(
        "acme/api", "secrets-and-credentials", "hardcoded-secret", "config/settings.py"
    )
    # Normalised inputs: case of repository and category, separators of path.
    assert one[0]["fingerprint"] == fingerprint(
        "Acme/API", "SECRETS-AND-CREDENTIALS", "hardcoded-secret", "config\\settings.py"
    )
    assert (
        fingerprint(*base_of(one[0])[:3], "config//settings.py/")
        == (one[0]["fingerprint"])
    )
    # Repository, category, rule and path each change it.
    base = ("acme/api", "secrets-and-credentials", "hardcoded-secret", "a.py")
    variants = {
        fingerprint(*base),
        fingerprint("acme/acme-autopilot", *base[1:]),
        fingerprint(base[0], "data-exposure-and-logging", *base[2:]),
        fingerprint(*base[:2], "token-in-log", base[3]),
        fingerprint(*base[:3], "b.py"),
    }
    assert len(variants) == 5


def test_credential_named_paths_keep_distinct_fingerprints():
    document = load("valid.json")
    template = document["findings"][0]
    other = "ghp_" + "U" * 36
    document["findings"] = [
        dict(template, id="a", path=f"config/{SECRET}.env"),
        dict(template, id="b", path=f"config/{other}.env"),
    ]
    findings, _, dropped = accepted(document)
    assert dropped == 0 and [f["id"] for f in findings] == ["a", "b"]
    assert [f["path"] for f in findings] == ["config/[redacted].env"] * 2
    assert findings[0]["fingerprint"] != findings[1]["fingerprint"]
    assert findings[0]["fingerprint"] == fingerprint(
        "acme/api",
        "secrets-and-credentials",
        "hardcoded-secret",
        f"config/{SECRET}.env",
    )
    assert SECRET not in json.dumps(findings) and other not in json.dumps(findings)


def base_of(finding):
    return finding["repo"], finding["category"], finding["rule"], finding["path"]


def test_model_fingerprint_is_overwritten():
    document = load("valid.json")
    document["findings"][0]["fingerprint"] = "sha256:" + "0" * 64
    findings, _, _ = accepted(document)
    assert findings[0]["fingerprint"] != "sha256:" + "0" * 64
    assert findings[0]["fingerprint"] == fingerprint(
        "acme/api", "secrets-and-credentials", "hardcoded-secret", "config/settings.py"
    )


def test_masking_replaces_credentials_and_opaque_runs_and_bounds_excerpt():
    document = load("token_excerpt.json")
    raw = document["findings"][0]
    assert SECRET in raw["evidence"] and len(raw["evidence"]) > MAX_EXCERPT
    findings, _, _ = accepted(document)
    finding = findings[0]
    shipped = json.dumps(findings)
    assert SECRET not in shipped and "TTTTTTTTTT" not in shipped
    assert "hunter2" not in shipped  # credential-shaped but short: redact_text
    assert "QWxhZGRpbjpvcGVuIHNlc2FtZQ==" not in shipped  # opaque run
    assert "[redacted]" in finding["evidence"]
    assert len(finding["evidence"]) <= MAX_EXCERPT
    assert finding["recommendation"] == (
        "Rotate the token, then replace … in the env with a secret reference."
    )
    # A schema-valid recommendation that is one opaque run masks to the mark.
    document = load("valid.json")
    document["findings"][0]["recommendation"] = "UseTheSecretManagerInsteadOfThis"
    findings, _, _ = accepted(document)
    assert findings[0]["recommendation"] == "…"
    # The order: redact_text, then the opaque-run rule, then the cut.
    assert mask("key " + "a1" * 10, 200) == "key …"
    assert mask("x" * 19, 200) == "x" * 19
    assert mask("short words " * 30, 50) == ("short words " * 30)[:49] + "…"
    assert len(mask("short words " * 30, 50)) == 50
    # Every other string is redacted at the source too.
    document = load("valid.json")
    document["summary"] = f"Found {SECRET} in settings."
    document["findings"][0]["title"] = f"Token {SECRET} committed"
    findings, summary, _ = accepted(document)
    assert SECRET not in summary and SECRET not in json.dumps(findings)
    # A long opaque run is masked in the title and the summary as in excerpts.
    document = load("valid.json")
    document["summary"] = "Rotate " + "a1" * 10 + " first."
    document["findings"][0]["title"] = "Key " + "a1" * 10 + " committed"
    findings, summary, _ = accepted(document)
    assert summary == "Rotate … first."
    assert findings[0]["title"] == "Key … committed"
    # Redaction can lengthen a short credential; the bounds still hold.
    document = load("valid.json")
    document["summary"] = "x" * 1987 + "https://u:p@h"
    _, summary, _ = accepted(document)
    assert len(summary) <= 2000 and "u:p" not in summary


def test_title_whitespace_counts_toward_its_length():
    document = load("valid.json")
    document["findings"][0]["title"] = "API  key"  # eight characters
    findings, _, _ = accepted(document)
    assert findings[0]["title"] == "API  key"


def test_path_opaque_segment_is_masked_and_keeps_its_fingerprint():
    planted = "Zq8xWv7Ut6Sr5Qp4On3Ml2Kj1Ih9Gf8Ed7Cb6Ba5"
    document = load("valid.json")
    template = document["findings"][0]
    document["findings"] = [
        dict(template, id="a", path=f"config/{planted}.env"),
        dict(template, id="b", path=f"config/{planted[::-1]}.env"),
        dict(template, id="c", path="src/" + "a1" * 10 + "/settings.py"),
    ]
    findings, _, _ = accepted(document)
    assert [f["path"] for f in findings] == [
        "config/….env",
        "config/….env",
        "src/…/settings.py",
    ]
    shipped = json.dumps(findings) + render_report(
        "Acme", "2026-10-10", findings, "", "S2", 0
    )
    assert planted not in shipped and planted[::-1] not in shipped
    # The fingerprint covers the path before masking: two findings stay two.
    assert findings[0]["fingerprint"] != findings[1]["fingerprint"]
    # A short segment, and the separators themselves, are kept.
    document["findings"] = [dict(template, id="d", path="a/b/" + "x" * 19 + ".py")]
    findings, _, _ = accepted(document)
    assert findings[0]["path"] == "a/b/" + "x" * 19 + ".py"


def test_path_userinfo_is_redacted_before_separators_collapse():
    document = load("valid.json")
    raw = "src/https://deploy:hunter2@git.example.com"
    document["findings"][0]["path"] = raw
    findings, summary, dropped = accepted(document)
    finding = findings[0]
    assert "hunter2" not in json.dumps(findings)
    assert finding["path"] == "src/https:/[redacted]@git.example.com"
    assert finding["fingerprint"] == fingerprint(
        "acme/api", "secrets-and-credentials", "hardcoded-secret", raw
    )
    report = render_report("Acme", "2026-10-10", findings, summary, "S2", dropped)
    assert "hunter2" not in report


def test_path_nul_hidden_in_url_userinfo_is_rejected():
    document = load("valid.json")
    document["findings"][0]["path"] = "src/https://deploy:hun\x00ter2@git.example.com"
    reason = validate(document, ALLOWED)
    assert isinstance(reason, str) and reason.startswith("findings[0]")
    assert "path must be" in reason and "hunter2" not in reason


def test_lone_surrogates_are_replaced_before_rendering():
    document = load("valid.json")
    document["summary"] = "Summary \ud800 here."
    document["findings"][0].update(
        path="config/\udc00.py",
        title="A lone \ud83d surrogate title",
        evidence="KEY = \udfff",
        recommendation="Fix \ud800 the thing.",
    )
    text = json.dumps(document)
    assert "\\ud800" in text  # the JSON escape a model can emit
    findings, summary, dropped = accepted(text)
    first = findings[0]
    assert first["path"] == "config/\ufffd.py"
    assert first["title"] == "A lone \ufffd surrogate title"
    assert first["evidence"] == "KEY = \ufffd"
    assert first["recommendation"] == "Fix \ufffd the thing."
    assert summary == "Summary \ufffd here."
    json.dumps(findings, ensure_ascii=False).encode()
    report = render_report("Acme", "2026-10-10", findings, summary, "S2", dropped)
    assert "`config/\ufffd.py`:12" in report.encode().decode()


def test_report_is_deterministic_and_bounded():
    findings, summary, dropped = accepted(load("valid.json"))
    report = render_report("Acme", "2026-10-10", findings, summary, "S2", dropped)
    assert report == render_report(
        "Acme", "2026-10-10", copy.deepcopy(findings), summary, "S2", dropped
    )
    lines = report.splitlines()
    assert lines[0] == "# Project audit: Acme — 2026-10-10"
    assert lines[2] == "S1 1 · S2 1 · S3 1 · S4 0 · 3 findings · 0 dropped"
    header = (
        "| Severity | Repository | Path and line | Title | Confidence | Fingerprint |"
    )
    covered = {f["category"] for f in findings}
    assert set(audit_findings.CATEGORIES) - covered  # an empty category exists
    for category in audit_findings.CATEGORIES:
        at = lines.index(f"## {category}")
        # One table per category, an empty category's included.
        assert lines[at + 1 : at + 4] == ["", header, "|---|---|---|---|---|---|"]
    assert "No findings." not in report
    row = (
        "| S1 | acme/api | `config/settings.py`:12 | A live API key is committed "
        f"to settings | high | `{findings[0]['fingerprint']}` |"
    )
    assert row in lines
    assert "| S3 | acme/acme-autopilot | `.github/workflows/ci.yml` |" in report
    assert lines.index("## Summary") > lines.index("## infrastructure-configuration")
    assert summary in lines
    assert lines[-1].startswith("Floor S2: findings at S2 or above are filed")

    # A model path cannot leave its code span to inject a live link.
    forged = dict(findings[0], path="a`[x](https://evil.example)")
    forged_report = render_report("Acme", "2026-10-10", [forged], "", "S2", 0)
    assert "| `` a`[x](https://evil.example) ``:12 |" in forged_report
    spaced = dict(findings[0], path="src/my  file|x.py")
    spaced_report = render_report("Acme", "2026-10-10", [spaced], "", "S2", 0)
    assert "| `src/my  file\\|x.py`:12 |" in spaced_report
    # Markdown strips one edge space from a code span: the pad keeps the
    # path's own, so `" src/file "` does not render as `src/file`.
    edged = dict(findings[0], path=" src/file ")
    edged_report = render_report("Acme", "2026-10-10", [edged], "", "S2", 0)
    assert "| `  src/file  `:12 |" in edged_report
    # A title's own `\|` stays one cell: its backslash is escaped too.
    slashed = dict(findings[0], title="a \\| b")
    slashed_report = render_report("Acme", "2026-10-10", [slashed], "", "S2", 0)
    slashed_row = (
        "| S1 | acme/api | `config/settings.py`:12 | a \\\\\\| b | high | "
        f"`{findings[0]['fingerprint']}` |"
    )
    assert slashed_row in slashed_report.splitlines()

    template = findings[0]
    many = [
        dict(template, path=f"{index:03d}/" + "p" * 500, title="t | " * 30)
        for index in range(MAX_FINDINGS)
    ]
    big = render_report("Acme", "2026-10-10", many, summary, "S2", 7)
    assert big == render_report("Acme", "2026-10-10", many, summary, "S2", 7)
    assert len(big.encode()) <= MAX_REPORT
    big_lines = big.splitlines()
    # The floor stays the closing line; the cut notice sits just above it.
    assert big_lines[-1].startswith("Floor S2: findings at S2 or above are filed")
    assert big_lines[-3] == (
        "_This report was cut at 64 KiB; the job outcome carries every finding._"
    )
    assert summary in big
    assert "\\|" in big  # a title cannot break the table
    # Cut on a row boundary: every table row is whole.
    rows = [line for line in big.splitlines() if line.startswith("| S1 ")]
    assert rows and all(row.endswith(" |") for row in rows)

    # A cut report still has one table per category, the later ones too.
    spread = [
        dict(many[index], category=audit_findings.CATEGORIES[index % 6])
        for index in range(MAX_FINDINGS)
    ]
    cut = render_report("Acme", "2026-10-10", spread, summary, "S2", 0)
    assert len(cut.encode()) <= MAX_REPORT
    cut_lines = cut.splitlines()
    assert cut_lines[-3] == (
        "_This report was cut at 64 KiB; the job outcome carries every finding._"
    )
    for category in audit_findings.CATEGORIES:
        at = cut_lines.index(f"## {category}")
        assert cut_lines[at + 1 : at + 4] == ["", header, "|---|---|---|---|---|---|"]
    assert cut_lines.index("## Summary") > cut_lines.index(
        "## infrastructure-configuration"
    )
    # Rows are kept in the findings' order while they fit: a prefix.
    kept = [line for line in cut_lines if line.startswith("| S1 ")]
    assert 0 < len(kept) < MAX_FINDINGS
    prefix = spread[: len(kept)]
    assert sorted(kept) == sorted(audit_findings._row(f) for f in prefix)
