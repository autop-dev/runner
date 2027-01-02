"""Protocol client for `/api/runner/v1` (the plane's side is `atc/api/runner_v1.py`).

Outbound HTTPS only (D2): the runner dials the plane; nothing dials the runner.
Every failure maps to a typed exception so the worker can decide without
parsing strings:

* `Unauthorized` — credential unknown/revoked: stop; re-enroll.
* `Incompatible` — disjoint protocol ranges (426): drain and exit.
* `StaleLease(reason)` — this attempt no longer owns its job: stop the work,
  send nothing further for it.
* `SequenceGap(expected)` — resend events from `expected`.
* `Refused(reason)` — the plane's 422: a tenancy rule refused the request
  (for a publishing token: a paused project, unverified org ownership, a
  repo outside the project, an uncovered repo). `reason` is the plane's
  tenant-facing sentence, non-secret by construction (`atc.db.Rejected`).
* `PlaneUnavailable` — network error or 5xx: retry with backoff. Every call is
  safe to retry: claims carry a request id the plane replays, terminal reports
  replay to the same answer, events are idempotent by sequence.

The credential is sent only in the Authorization header and never appears in
an exception message or `repr`.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable
from typing import Any

import httpx

from autop_runner import __version__
from autop_runner.protocol import PROTOCOL_MAX, PROTOCOL_MIN

BUILD_TAG = f"autop-runner/{__version__}"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class PlaneError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class Unauthorized(PlaneError):
    pass


class Incompatible(PlaneError):
    def __init__(self, plane_min: int, plane_max: int):
        super().__init__(
            f"protocol {PROTOCOL_MIN}..{PROTOCOL_MAX} is incompatible with the "
            f"plane's {plane_min}..{plane_max}; "
            + (
                "the plane is older than this runner: upgrade the plane first"
                if plane_max < PROTOCOL_MIN
                else "upgrade autop-runner"
            )
        )
        self.plane_min, self.plane_max = plane_min, plane_max


class ProfileMismatch(Incompatible):
    def __init__(self, runner_profile: str, plane_profile: object):
        PlaneError.__init__(
            self,
            f"runner profile {runner_profile!r} does not match plane profile {plane_profile!r}",
        )


class StaleLease(PlaneError):
    def __init__(self, reason: str):
        super().__init__(f"lease is {reason}")
        self.reason = reason


class SequenceGap(PlaneError):
    def __init__(self, expected: int):
        super().__init__(f"plane expects event sequence {expected}")
        self.expected = expected


class PlaneUnavailable(PlaneError):
    pass


class Refused(PlaneError):
    def __init__(self, reason: str):
        super().__init__(f"Autop refused: {reason}")
        self.reason = reason


def _refusal_reason(response: httpx.Response) -> str:
    """The 422 body's `detail` (a `Rejected` message), bounded; never raw
    bytes the plane did not mean to show."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return " ".join(str(detail).split())[:200] if isinstance(detail, str) else ""


def check_url(url: str) -> str:
    """HTTPS required (FR-008), except loopback for local development."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return url.rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS:
        return url.rstrip("/")
    raise ValueError("AUTOP_URL must be https:// (http:// only for localhost)")


class PlaneClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20,
        read: float | None = None,
        trace: Callable[[str, dict[str, Any]], None] | None = None,
        profile: str = "cloud",
    ):
        self.url = check_url(url)
        self._token = token
        self._profile = profile
        # The read default leaves long-poll headroom; a caller with a deadline
        # (the helper's reports) bounds it too.
        read = timeout + 70 if read is None else read
        # `trace` sees each request's connection events (httpcore's trace
        # extension): the helper fences its requests at a deadline with it.
        hooks = [] if trace is None else [lambda r: r.extensions.update(trace=trace)]
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(timeout, read=read),
            headers={"User-Agent": BUILD_TAG},
            follow_redirects=False,
            event_hooks={"request": hooks},
        )

    def __repr__(self) -> str:
        return f"PlaneClient(url={self.url!r})"

    @property
    def token(self) -> str:
        return self._token

    def close(self) -> None:
        self._http.close()

    def _post(
        self, path: str, body: dict[str, Any], *, empty: bool = False
    ) -> dict[str, Any]:
        """`empty`: the route answers 204, read as `{}`; any other route's 204
        is an error."""
        try:
            r = self._http.post(
                f"{self.url}/api/runner/v1{path}",
                json=body,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as exc:
            raise PlaneUnavailable(f"cannot reach Autop: {type(exc).__name__}") from exc
        if r.status_code == 200:
            return r.json()
        if r.status_code == 204 and empty:
            return {}
        if r.status_code == 401:
            raise Unauthorized("the runner credential was rejected; re-enroll")
        if r.status_code == 426:
            data = r.json()
            raise Incompatible(int(data["plane_min"]), int(data["plane_max"]))
        if r.status_code == 409:
            data = r.json()
            if data.get("detail") == "stale_lease":
                raise StaleLease(str(data.get("reason")))
            if data.get("detail") == "sequence_gap":
                raise SequenceGap(int(data["expected_sequence"]))
        if r.status_code == 422:
            reason = _refusal_reason(r)
            if reason:
                raise Refused(reason)
        if r.status_code >= 500 or r.status_code == 429:
            raise PlaneUnavailable(f"Autop answered {r.status_code} for {path}")
        raise PlaneError(
            f"Autop answered {r.status_code} for {path}", status=r.status_code
        )

    def _get_json(self, path: str) -> dict[str, Any] | None:
        """GET for the installer's reads. `None` means the plane does not have
        the route (a plane older than protocol 2), which is a fallback, not an
        error."""
        try:
            r = self._http.get(
                f"{self.url}/api/runner/v1{path}",
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as exc:
            raise PlaneUnavailable(f"cannot reach Autop: {type(exc).__name__}") from exc
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code == 401:
            raise Unauthorized("the token was rejected (used, expired or revoked)")
        if r.status_code == 426:
            data = r.json()
            raise Incompatible(int(data["plane_min"]), int(data["plane_max"]))
        if r.status_code >= 500 or r.status_code == 429:
            raise PlaneUnavailable(f"Autop answered {r.status_code} for {path}")
        raise PlaneError(f"Autop answered {r.status_code} for {path}")

    # ── calls ────────────────────────────────────────────────────────────────

    def enrollment(self) -> dict[str, Any] | None:
        """The runner's configured policy behind an enrollment token, without
        consuming it (D70). `None` when the plane predates protocol 2."""
        return self._get_json("/enrollment")

    def register(self, report: dict[str, Any]) -> dict[str, Any]:
        """Register (or refresh). With an enrollment token, the response carries
        the new credential once; the client switches to it immediately."""
        body = {
            "protocol_min": PROTOCOL_MIN,
            "protocol_max": PROTOCOL_MAX,
            "build_tag": BUILD_TAG,
            **report,
        }
        data = self._post("/register", body)
        plane_profile = data.get("profile", "cloud")
        if plane_profile != self._profile:
            raise ProfileMismatch(self._profile, plane_profile)
        credential = data.pop("credential", None)
        if credential:
            self._token = credential
            data["enrolled"] = True
        return data

    def claim(
        self, *, wait_seconds: int, request_id: str, kinds: list[str] | None = None
    ) -> dict[str, Any]:
        return self._post(
            "/claim",
            {
                "protocol_min": PROTOCOL_MIN,
                "protocol_max": PROTOCOL_MAX,
                "wait_seconds": wait_seconds,
                **({"kinds": kinds} if kinds is not None else {}),
                "request_id": request_id,
                "build_tag": BUILD_TAG,
            },
        )

    def control_state(self) -> dict[str, Any]:
        """The plane's control record and its `actionable` flag; a plane
        without the route has no record."""
        return self._get_json("/control") or {"state": None}

    def control_report(self, state: str, **detail: Any) -> dict[str, Any]:
        """Report a control state; the reply is the plane's record."""
        return self._post("/control", {"state": state, **detail})

    def load(self, source: str, sample: dict[str, Any]) -> None:
        """Post a load sample (`runner` or `host`); the plane answers 204."""
        self._post("/load", {"source": source, "sample": sample}, empty=True)

    def _lease(self, job: dict[str, Any], path: str, **extra: Any) -> dict[str, Any]:
        body = {"attempt_id": job["attempt_id"], "epoch": job["epoch"], **extra}
        return self._post(f"/jobs/{job['job_id']}/{path}", body)

    def heartbeat(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._lease(job, "heartbeat")

    def events(self, job: dict[str, Any], events: list[dict[str, Any]]) -> int:
        return int(self._lease(job, "events", events=events)["next_sequence"])

    def forge(
        self, job: dict[str, Any], op: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Use the job's repository through the lease-bound Solo route."""
        return self._lease(job, "forge", op=op, args=args)

    def publishing_token(
        self,
        job: dict[str, Any],
        *,
        audit_repo: str | None = None,
        read_repo: str | None = None,
    ) -> dict[str, Any]:
        """A fresh Coder token for the job's repo under the current epoch (D-A)."""
        return self._lease(
            job,
            "token",
            **({"audit_repo": audit_repo} if audit_repo else {}),
            **({"read_repo": read_repo} if read_repo else {}),
        )

    def finish(
        self,
        job: dict[str, Any],
        outcome: str,
        detail: dict[str, Any],
        *,
        retryable: bool = False,
        effect_free: bool = False,
    ) -> str:
        path = {"succeeded": "complete", "failed": "fail", "abandoned": "abandon"}[
            outcome
        ]
        data = self._lease(
            job, path, outcome=detail, retryable=retryable, effect_free=effect_free
        )
        return str(data["job_state"])
