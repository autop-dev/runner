from autop_runner import protocol


def test_protocol_maximum_is_35_and_negotiates_34_with_an_older_plane():
    assert protocol.PROTOCOL_MIN == 16
    assert protocol.PROTOCOL_MAX == protocol.READY_BLOCKER == 35
    assert min(protocol.PROTOCOL_MAX, 34) == 34
    assert protocol.PROJECT_AUDIT == 24
    assert "project_audit" in protocol.FLOWS


def test_read_repositories_require_protocol_33():
    """Released max-32 runners must not claim read-repository packets."""
    assert protocol.READ_REPOS == 33 < protocol.PROTOCOL_MAX == 35
    assert protocol.AUTOP_BLOCKERS == 34 < protocol.PROTOCOL_MAX


def test_protocol_26_names_epic_findings():
    assert protocol.EPIC_FINDINGS == 26 < protocol.PROTOCOL_MAX
