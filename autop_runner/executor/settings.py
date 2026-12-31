"""Runtime constants the core read from `config.py`, as `AUTOP_*` variables.

Names follow D19 (customer-facing `AUTOP_*`); defaults are the core's. Read
once per `RuntimeSettings.from_env()` so tests can build several.

Deliberately *absent*: anything that reads a provider credential. The core's
`config.runtime_env` re-projected provider keys (and, for the DeepSeek
backend, copied `DEEPSEEK_API_KEY` into `ANTHROPIC_AUTH_TOKEN`); the runner
never reads, copies or proxies provider credentials (FR-023), so the agent CLI
inherits the customer's environment as-is and uses its own login. Non-native
backends are therefore not supported yet (D34).
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import threading
from collections.abc import Mapping

from autop_runner.config import MobileProfile
from autop_runner.isolation import SHARED, Isolation, current

# Hard denials, verbatim from the core's config.DISALLOWED_TOOLS (take
# precedence over allow): never merge, force-push, touch secrets/auth, make
# arbitrary API mutations, or defer work past the run's end.
_GH_API_MUTATION_VERBS = (
    "POST",
    "post",
    "PATCH",
    "patch",
    "PUT",
    "put",
    "DELETE",
    "delete",
)
_GH_API_MUTATION_DENIALS = tuple(
    f"Bash(gh api * {flag}{sep}{verb}*)"
    for verb in _GH_API_MUTATION_VERBS
    for flag, sep in (("-X", " "), ("-X", ""), ("--method", " "), ("--method", "="))
)
# `claude -p` has no re-invocation: a backgrounded wait ends the process and the
# work is lost (the core's 2026-08-04 incident), so the affordances are removed.
_DEFERRED_COMPLETION_DENIALS = (
    "Monitor",
    "ScheduleWakeup",
    "PushNotification",
    "TaskCreate",
    "TaskUpdate",
    "TaskGet",
    "TaskList",
    "TaskOutput",
    "TaskStop",
)
DEFAULT_DISALLOWED_TOOLS = (
    "Bash(gh pr merge:*),Bash(gh secret:*),Bash(gh auth:*),Bash(gh api graphql*),"
    + ",".join(_GH_API_MUTATION_DENIALS)
    + ","
    "Bash(git push --force:*),Bash(git push -f:*),Bash(git push origin main:*),"
    + ",".join(_DEFERRED_COMPLETION_DENIALS)
)
SOLO_GH_DENIAL = "Bash(gh:*)"


def solo_allowed_tools(tools: str) -> str:
    return ",".join(tool for tool in tools.split(",") if not tool.startswith("Bash(gh"))


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "")
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value >= minimum else default


def _clamped(
    env: Mapping[str, str], name: str, default: int, low: int, high: int
) -> int:
    """A set value clamped into [low, high]; an unset or non-integer one is
    the default."""
    raw = env.get(name, "")
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return max(low, min(value, high))


@dataclasses.dataclass(frozen=True)
class RuntimeSettings:
    state_dir: pathlib.Path
    isolation: Isolation = SHARED
    claude_bin: str = "claude"
    prompt_transport: str = "stdin"  # "argv" is the core's legacy escape hatch
    job_timeout_seconds: int = 60 * 60
    disallowed_tools: str = DEFAULT_DISALLOWED_TOOLS
    tool_output_max_bytes: int = 16_384
    tool_output_head_bytes: int = 4_096
    dependency_install_idle_timeout_seconds: int = 300
    # Core a7a5bd3 (#502): a runtime-reported shell command silent this long is
    # killed as `phase_stall` (the core's PHASE_STALL_TIMEOUT_SECONDS).
    phase_stall_timeout_seconds: int = 300
    provider_bins: Mapping[str, str] = dataclasses.field(default_factory=dict)
    # Core 307aa9d: the review input cap is this margin below the runtime's
    # 1,048,576 UTF-16-unit turn limit; kept positive (a zero margin turns
    # prompt framing drift into a hard turn/start failure).
    review_input_safety_margin_chars: int = 65_536
    # Core 3ad2da6 (#510): the review-runtime startup-fault classifier's
    # ceiling and its one retry's backoff (clamped to 60 s when used).
    review_runtime_startup_max_seconds: int = 10
    review_runtime_startup_retry_backoff_seconds: int = 3
    # Emergency opt-out for the built-in pre-review path. US2 records the
    # switch while retaining the custom path; later stories consult it.
    pre_review_builtin: bool = True
    # Spec 306 / D94: a worktree untouched this long, with no live job, is
    # stalled — removed when everything in it is on GitHub, preserved to an
    # `attempt-preserve/…` branch first when it is not.
    reap_idle_days: int = 7
    # Spec 029 (FR-005): each configured runtime's login is probed this often
    # while it passes, and this often while it fails; at most 24 h, and a value
    # below 60 s falls back to the default.
    agent_probe_interval_seconds: int = 3600
    agent_probe_failed_interval_seconds: int = 300
    # Spec 087: shared with the worker so device leases use the latest mobile
    # capability report instead of probing independently. US4: direct-host
    # mobile jobs share one OS-locked device slot per worker lane; a publishing
    # run that starts before any report arrives stores one probe result in
    # this process-local cache (the lock makes concurrent first claims a
    # single probe).
    mobile: MobileProfile | None = None
    mobile_device_slots: int = 1
    mobile_capabilities: list[tuple[str, ...]] = dataclasses.field(
        default_factory=list, compare=False, repr=False
    )
    mobile_probe_lock: threading.Lock = dataclasses.field(
        default_factory=threading.Lock, compare=False, repr=False
    )
    profile: str = "cloud"

    @property
    def review_startup(self):
        from autop_runner.executor.review_runtime import StartupRetry

        return StartupRetry(
            max_seconds=self.review_runtime_startup_max_seconds,
            backoff_seconds=self.review_runtime_startup_retry_backoff_seconds,
        )

    @property
    def review_input_max_chars(self) -> int:
        from autop_runner.executor.review_coverage import input_max_chars

        return input_max_chars(self.review_input_safety_margin_chars)

    @property
    def runs_dir(self) -> pathlib.Path:
        return self.state_dir / "runs"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RuntimeSettings:
        env = os.environ if env is None else env
        profile = env.get("AUTOP_PROFILE", "cloud")
        if profile not in {"cloud", "solo"}:
            raise ValueError(
                f"unknown AUTOP_PROFILE {profile!r}; expected cloud or solo"
            )
        state = pathlib.Path(env.get("AUTOP_STATE", "~/.autop")).expanduser()
        return cls(
            state_dir=state,
            profile=profile,
            isolation=current(),
            claude_bin=env.get("AUTOP_CLAUDE_BIN", "claude"),
            prompt_transport=env.get("AUTOP_PROMPT_TRANSPORT", "stdin").lower(),
            job_timeout_seconds=_int(env, "AUTOP_JOB_TIMEOUT", 60 * 60, minimum=1),
            disallowed_tools=env.get(
                "AUTOP_DISALLOWED_TOOLS", DEFAULT_DISALLOWED_TOOLS
            ),
            tool_output_max_bytes=_int(env, "AUTOP_TOOL_OUTPUT_MAX_BYTES", 16_384),
            tool_output_head_bytes=_int(env, "AUTOP_TOOL_OUTPUT_HEAD_BYTES", 4_096),
            dependency_install_idle_timeout_seconds=_int(
                env, "AUTOP_DEPENDENCY_INSTALL_IDLE_TIMEOUT_SECONDS", 300, minimum=1
            ),
            phase_stall_timeout_seconds=_int(
                env, "AUTOP_PHASE_STALL_TIMEOUT_SECONDS", 300, minimum=1
            ),
            review_input_safety_margin_chars=_int(
                env, "AUTOP_REVIEW_INPUT_SAFETY_MARGIN_CHARS", 65_536, minimum=1
            ),
            review_runtime_startup_max_seconds=_int(
                env, "AUTOP_REVIEW_RUNTIME_STARTUP_MAX_SECONDS", 10, minimum=1
            ),
            review_runtime_startup_retry_backoff_seconds=_int(
                env, "AUTOP_REVIEW_RUNTIME_STARTUP_RETRY_BACKOFF_SECONDS", 3
            ),
            pre_review_builtin=env.get("AUTOP_PRE_REVIEW_BUILTIN", "") != "0",
            reap_idle_days=_int(env, "AUTOP_REAP_IDLE_DAYS", 7, minimum=1),
            agent_probe_interval_seconds=_clamped(
                env, "AUTOP_AGENT_PROBE_INTERVAL_SECONDS", 3600, 60, 86400
            ),
            agent_probe_failed_interval_seconds=_clamped(
                env, "AUTOP_AGENT_PROBE_FAILED_INTERVAL_SECONDS", 300, 60, 86400
            ),
            provider_bins={
                p: env[f"AUTOP_{p.upper()}_BIN"]
                for p in ("codex", "gemini", "kimi")
                if env.get(f"AUTOP_{p.upper()}_BIN")
            },
        )
