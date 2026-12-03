"""Chat claims run while the regular concurrency slots are occupied."""

import threading

from autop_runner import protocol
from autop_runner.worker import Outcome, interactive_kinds
from tests.fakeplane import FakePlane
from tests.test_worker import client, worker


def test_reserved_chat_loop_answers_while_regular_job_is_running():
    plane = FakePlane(plane_range=(16, 23))
    regular = plane.add_job(kind="busy")
    chat = plane.add_job(kind="authoring_turn")
    running, answered = threading.Event(), threading.Event()

    def busy(session):
        running.set()
        assert answered.wait(5), "chat waited for the regular slot"
        return Outcome("succeeded")

    def respond(session):
        assert running.wait(5)
        answered.set()
        w.stop.set()
        return Outcome("succeeded")

    w = worker(plane, executors={"busy": busy, "authoring_turn": respond})
    assert w.run() == 0
    assert answered.is_set()
    assert all(
        plane.terminal[f"att-{job}"]["action"] == "complete" for job in (regular, chat)
    )
    assert any(
        body.get("kinds") == ["authoring_turn"]
        for path, body in plane.requests
        if path == "/claim"
    )


def test_filtered_claim_replays_its_own_request_and_never_takes_regular_work():
    plane = FakePlane(plane_range=(16, 23))
    plain = plane.add_job()
    chat = plane.add_job(kind="authoring_turn")
    c = client(plane)
    request = {
        "wait_seconds": 0,
        "request_id": "interactive-1",
        "kinds": ["authoring_turn"],
    }
    first = c.claim(**request)
    assert first["job"]["job_id"] == chat
    assert c.claim(**request) == first
    assert [job["job_id"] for job in plane.queue] == [plain]


def test_older_planes_receive_no_filtered_claims():
    plane = FakePlane(plane_range=(16, 22))
    plane.add_job(duration_seconds=0)
    assert worker(plane).run(max_jobs=1) == 0
    assert all("kinds" not in body for path, body in plane.requests if path == "/claim")


def test_finite_runs_leave_the_last_budget_token_for_regular_work():
    plane = FakePlane(plane_range=(16, 23))
    plane.add_job(duration_seconds=0)
    plane.add_job(duration_seconds=0)
    assert worker(plane).run(max_jobs=2) == 0
    assert len(plane.terminal) == 2
    assert all("kinds" not in body for path, body in plane.requests if path == "/claim")


def test_setup_turn_joins_the_interactive_lane_at_protocol_25():
    # Spec 044 S2.6: both interactive kinds at >= SETUP_TURN, one below it.
    assert protocol.SETUP_TURN == 25
    assert protocol.PROTOCOL_MAX >= protocol.SETUP_TURN
    assert "setup_turn" in protocol.FLOWS
    assert interactive_kinds(protocol.SETUP_TURN) == ("authoring_turn", "setup_turn")
    assert interactive_kinds(protocol.AUTHORING_TURN) == ("authoring_turn",)
    assert interactive_kinds(24) == ("authoring_turn",)


def test_interactive_lane_claims_both_kinds_on_a_setup_capable_plane():
    plane = FakePlane(plane_range=(16, 25))
    regular = plane.add_job(kind="busy")
    setup = plane.add_job(kind="setup_turn")
    running, answered = threading.Event(), threading.Event()

    def busy(session):
        running.set()
        assert answered.wait(5), "setup turn waited for the regular slot"
        return Outcome("succeeded")

    def respond(session):
        assert running.wait(5)
        answered.set()
        w.stop.set()
        return Outcome("succeeded")

    w = worker(plane, executors={"busy": busy, "setup_turn": respond})
    assert w.run() == 0
    assert all(
        plane.terminal[f"att-{job}"]["action"] == "complete" for job in (regular, setup)
    )
    assert any(
        body.get("kinds") == ["authoring_turn", "setup_turn"]
        for path, body in plane.requests
        if path == "/claim"
    )


def test_interactive_lane_never_names_setup_turn_to_an_older_plane():
    plane = FakePlane(plane_range=(16, 24))
    chat = plane.add_job(kind="authoring_turn")

    def respond(session):
        w.stop.set()
        return Outcome("succeeded")

    w = worker(plane, executors={"authoring_turn": respond})
    assert w.run() == 0
    assert plane.terminal[f"att-{chat}"]["action"] == "complete"
    assert all(
        body["kinds"] == ["authoring_turn"]
        for path, body in plane.requests
        if path == "/claim" and "kinds" in body
    )
