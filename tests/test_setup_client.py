import json

import httpx
import pytest

from autop_runner.client import (
    Incompatible,
    PlaneClient,
    PlaneUnavailable,
    Unauthorized,
)
from autop_runner.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from tests.fakeplane import CREDENTIAL, ENROLL, FakePlane


def client(fake: FakePlane, token: str = ENROLL) -> PlaneClient:
    return PlaneClient("https://api.autop.test", token, transport=fake.transport())


def test_protocol_max_includes_review_before_pr_creation():
    assert 9 <= PROTOCOL_MIN <= PROTOCOL_MAX


def test_protocol_max_includes_cross_repo_epic_release():
    assert 11 <= PROTOCOL_MIN <= PROTOCOL_MAX


def test_enrollment_returns_the_offer_and_leaves_the_token_usable():
    fake = FakePlane()
    plane = client(fake)
    offer = plane.enrollment()
    assert offer["name"] == "macmini-1"
    assert offer["policy"]["repos"] == ["autop-dev/example"]
    assert plane.register({"name": "macmini-1"})["enrolled"] is True


def test_enrollment_is_none_against_a_plane_without_the_route():
    fake = FakePlane()
    fake.offer = None
    assert client(fake).enrollment() is None


def test_enrollment_rejects_a_credential():
    fake = FakePlane()
    with pytest.raises(Unauthorized):
        client(fake, CREDENTIAL).enrollment()


def test_control_state_and_report_hit_the_control_route():
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                request.headers["authorization"],
                json.loads(request.content) if request.content else None,
            )
        )
        return httpx.Response(200, json={"state": "waiting", "actionable": True})

    def plane(token: str) -> PlaneClient:
        return PlaneClient(
            "https://api.autop.test", token, transport=httpx.MockTransport(handle)
        )

    assert plane(CREDENTIAL).control_state() == {"state": "waiting", "actionable": True}
    assert plane(CREDENTIAL).control_report(
        "started", from_version="0.2.2", to_version="0.2.3"
    ) == {"state": "waiting", "actionable": True}
    assert seen == [
        ("GET", "/api/runner/v1/control", f"Bearer {CREDENTIAL}", None),
        (
            "POST",
            "/api/runner/v1/control",
            f"Bearer {CREDENTIAL}",
            {
                "state": "started",
                "from_version": "0.2.2",
                "to_version": "0.2.3",
            },
        ),
    ]


def test_control_state_falls_back_when_the_route_is_missing():
    transport = httpx.MockTransport(lambda _request: httpx.Response(404))
    plane = PlaneClient("https://api.autop.test", CREDENTIAL, transport=transport)
    assert plane.control_state() == {"state": None}


def test_fake_plane_serves_control_state_under_the_runner_credential():
    fake = FakePlane()
    fake.control_state = {"state": "waiting", "actionable": True}
    assert client(fake, CREDENTIAL).control_state() == fake.control_state
    with pytest.raises(Unauthorized):
        client(fake, "revoked").control_state()


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    ("status", "error"),
    [(401, Unauthorized), (426, Incompatible), (503, PlaneUnavailable)],
)
def test_control_calls_use_existing_error_mapping(method, status, error):
    def handle(_request: httpx.Request) -> httpx.Response:
        body = {"plane_min": 24, "plane_max": 25} if status == 426 else None
        return httpx.Response(status, json=body)

    plane = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=httpx.MockTransport(handle)
    )
    call = (
        plane.control_state
        if method == "get"
        else lambda: plane.control_report("waiting")
    )
    with pytest.raises(error):
        call()
