"""`autop` command line.

The customer-facing entrypoint. Runner operations live under `autop runner`;
authoring helpers are sibling groups: `autop issue` files
backlog work as the person's own `gh` login (`issues.py`), `autop skills`
installs the public Agent Skills (`skills.py`), and `autop agent` signs the
container runner's agent CLIs in and checks them (`setup/agentauth.py`).

* `setup`  — the interactive install: preflight, questions, files, enrollment,
  start (D67; the one-liner's `install.sh` ends in this command).
* `status` — local readiness and whether the direct-host runner process is
  alive, no network.
* `enroll`  — exchange the console's one-time token for the runner credential
  (saved 0600, never printed).
* `run`     — register and claim/execute until stopped; SIGTERM/SIGINT drain
  (finish current work, claim nothing new, exit).
* `drain`   — send that SIGTERM to the running `autop runner run`.

Execution mode (FR-026): `run` requires `AUTOP_EXECUTION`. The container
image sets `container` (the default install, deploy/Dockerfile). Running the
agents directly on the host needs the explicit `direct-host` opt-in and prints
why that is discouraged: the agent CLIs run with permission prompts skipped
(the core's `--dangerously-skip-permissions`, guarded by hooks and PATH
shims), and provider terms expect such runs to be confined.

Exit codes: 0 ok, 1 local configuration error, 4 credential rejected (re-enroll),
5 protocol incompatible (upgrade), 2 usage.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import pathlib
import platform
import signal
import subprocess
import sys
from dataclasses import asdict, replace

from autop_runner import __version__, credstore, gitenv, issues, skills
from autop_runner.client import Incompatible, PlaneClient, PlaneError, Unauthorized
from autop_runner.config import ConfigError, RunnerConfig, parse_test_postgres
from autop_runner.mobile import probe as mobile_probe
from autop_runner.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from autop_runner.setup import agentauth, hygiene, isolation_migrate, service
from autop_runner.setup.helper import Helper
from autop_runner.setup.layout import HOME, LEGACY_STATE, layout
from autop_runner.setup.wizard import Answers, run_setup
from autop_runner.worker import EXIT_INCOMPATIBLE, EXIT_UNAUTHORIZED, Worker

DEFAULT_CONFIG = pathlib.Path("~/.autop/runner.json").expanduser()
PID_FILE = pathlib.Path("~/.autop/runner.pid").expanduser()
# Left next to the credential for the host helper (control spec 028).
HELPER_FILE = "helper.json"
MARKER_FILE = "control-request.json"
ENV_ENROLL_TOKEN = "AUTOP_ENROLL_TOKEN"

# Customer-facing environment (secrets live only here, never in the config file).
ENV_URL = "AUTOP_URL"
ENV_RUNNER_ID = "AUTOP_RUNNER_ID"
ENV_RUNNER_TOKEN = "AUTOP_RUNNER_TOKEN"
ENV_EXECUTION = "AUTOP_EXECUTION"
EXECUTION_MODES = ("container", "direct-host")

DIRECT_HOST_WARNING = (
    "WARNING: direct-host execution. Agent CLIs run on this machine with "
    "permission prompts skipped, confined only by Autop's hooks and command "
    "guards, with access to everything your user can read. Provider terms "
    "expect permission-skipped runs to be sandboxed; the container install "
    "(deploy/compose.yml) is the supported default."
)
UNSET_EXECUTION = (
    f"run: {ENV_EXECUTION} is not set. Autop runs agents in a container by "
    "default (see deploy/INSTALL.md in the runner package). To run agents "
    f"directly on this host anyway, set {ENV_EXECUTION}=direct-host."
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autop", description="Autop command line.")
    p.add_argument("--version", action="version", version=f"autop {__version__}")
    groups = p.add_subparsers(dest="group", required=True)

    runner = groups.add_parser("runner", help="operate this machine's Autop runner")
    runner.add_argument(
        "--config",
        type=pathlib.Path,
        default=DEFAULT_CONFIG,
        help=f"runner config file (default {DEFAULT_CONFIG})",
    )
    sub = runner.add_subparsers(dest="command", required=True)
    for name, help_ in (
        ("status", "print local readiness without contacting Autop"),
        ("enroll", "exchange a one-time enrollment token for a credential"),
        ("run", "claim and execute jobs until stopped"),
        ("drain", "stop claiming, finish current work, exit"),
    ):
        sp = sub.add_parser(name, help=help_)
        # Accept --config after the subcommand too; people type it both ways.
        sp.add_argument(
            "--config", type=pathlib.Path, dest="config_after", default=None
        )
        sp.add_argument(
            "--credential-file",
            type=pathlib.Path,
            default=credstore.DEFAULT_PATH,
            help=f"runner credential (default {credstore.DEFAULT_PATH})",
        )
        if name == "enroll":
            sp.add_argument("--url", help=f"Autop API URL (or {ENV_URL})")
            sp.add_argument(
                "--runner-env-file",
                type=pathlib.Path,
                help="also write a private Docker env file on the host, outside bind mounts",
            )
            sp.add_argument(
                "--token-stdin",
                action="store_true",
                help=f"read the enrollment token from stdin (else {ENV_ENROLL_TOKEN} "
                "or a hidden prompt)",
            )
        if name == "run":
            sp.add_argument(
                "--once", action="store_true", help="run a single job, then exit"
            )
    doctor = sub.add_parser("doctor", help="check mobile build prerequisites")
    doctor.add_argument(
        "--config", type=pathlib.Path, dest="config_after", default=None
    )
    doctor.add_argument("--json", action="store_true", help="print one JSON object")
    # `setup` stays out of that loop: it derives the config and credential paths
    # from the layout it installs (container and direct host differ, D64), so
    # --config / --credential-file would be two ways to say the same thing.
    st = sub.add_parser(
        "setup", help="install and configure this machine's runner interactively"
    )
    st.add_argument("--url", help=f"Autop API URL (or {ENV_URL})")
    st.add_argument(
        "--execution",
        choices=EXECUTION_MODES,
        default="container",
        help="where agents run (default container)",
    )
    st.add_argument(
        "--profile", choices=("mobile",), help="prepare a direct-host mobile runner"
    )
    st.add_argument("--flutter", metavar="VERSION", help="default Flutter version")
    st.add_argument(
        "--home",
        type=pathlib.Path,
        default=HOME,
        help="directory the container engine is given access to (default ~/autop): "
        "runner/ holds the runner state, repos/ the clones",
    )
    st.add_argument(
        "--repos-dir", type=pathlib.Path, help="directory holding your clones"
    )
    st.add_argument("--image", help="runner image to pin (default the published one)")
    st.add_argument(
        "--build", action="store_true", help="build the image from this checkout"
    )
    st.add_argument(
        "--upgrade",
        action="store_true",
        help="upgrade the autop command, then re-pin the image and restart",
    )
    st.add_argument(
        "--to-version",
        metavar="VERSION",
        help="with --upgrade: install exactly this autop-runner version",
    )
    st.add_argument(
        "--no-self-update",
        action="store_true",
        help="with --upgrade: keep the installed autop command; re-pin and restart only",
    )
    tp = st.add_mutually_exclusive_group()
    tp.add_argument(
        "--test-postgres",
        metavar="ENV",
        help="offer jobs a disposable test PostgreSQL, its URL exported as ENV "
        "(for example ATC_TEST_DATABASE_URL); kept across upgrades",
    )
    tp.add_argument(
        "--no-test-postgres",
        action="store_true",
        help="stop offering the test PostgreSQL",
    )
    st.add_argument(
        "--yes", action="store_true", help="no questions: flags and environment only"
    )
    st.add_argument(
        "--install-engine",
        action="store_true",
        help="with --yes: install or start a container engine without asking "
        "(macOS: Colima via Homebrew)",
    )
    hp = sub.add_parser(
        "helper", help="restart the runner's container when Autop asks (host service)"
    )
    hp.add_argument(
        "--home",
        type=pathlib.Path,
        default=HOME,
        help="the directory `setup --home` installed into (default ~/autop)",
    )
    hp.add_argument("--once", action="store_true", help="one pass, then exit")
    clean = sub.add_parser("clean", help="remove only Autop-owned Docker leftovers")
    clean.add_argument("--home", type=pathlib.Path, default=HOME)
    clean.add_argument("--dry-run", action="store_true", help="print the plan only")
    _issue_parser(groups)
    _skills_parser(groups)
    _agent_parser(groups)
    return p


def _agent_parser(groups) -> None:
    agent = groups.add_parser(
        "agent", help="sign the runner's agent CLIs in (claude, codex, gemini)"
    )
    sub = agent.add_subparsers(dest="agent_command", required=True)
    auth = sub.add_parser(
        "auth", help="sign an agent CLI in, check it with one call, restart the runner"
    )
    auth.add_argument("provider", nargs="?", choices=agentauth.PROVIDERS)
    auth.add_argument(
        "--method",
        choices=agentauth.METHOD_KEYS,
        help="subscription sign-in or API key (asked when omitted)",
    )
    auth.add_argument(
        "--no-restart",
        action="store_true",
        help="leave the running runner alone; print the restart command",
    )
    status = sub.add_parser(
        "status", help="show which logins exist and check each offered runtime"
    )
    for sp in (auth, status):
        sp.add_argument(
            "--home",
            type=pathlib.Path,
            default=HOME,
            help="the container install's home (default ~/autop)",
        )


def _issue_parser(groups) -> None:
    issue = groups.add_parser(
        "issue", help="file backlog work for Autop with your own gh login"
    )
    sub = issue.add_subparsers(dest="issue_command", required=True)
    add = sub.add_parser(
        "add", help="create an issue, label it, put it on the board as Todo, link it"
    )
    add.add_argument("--board", required=True, help="<org>/<number> or the board URL")
    add.add_argument("--repo", required=True, help="owner/repo to file in")
    add.add_argument("--title", required=True)
    add.add_argument(
        "--body-file", required=True, help="Markdown body ('-' reads stdin)"
    )
    add.add_argument("--priority", required=True, choices=issues.PRIORITIES)
    add.add_argument(
        "--spec", help="owner/<project>-autopilot@<sha>:specs/…/spec.md#user-story-N"
    )
    add.add_argument("--epic", action="store_true", help="label it an epic")
    add.add_argument(
        "--human", action="store_true", help="human-task: Autop never picks it"
    )
    add.add_argument("--parent", help="epic to attach to as a native sub-issue")
    add.add_argument(
        "--blocked-by",
        action="append",
        metavar="REF",
        help="blocking issue (repeatable): native link plus a Blocked-by: line",
    )
    add.add_argument(
        "--assignee",
        action="append",
        metavar="LOGIN",
        help="GitHub user to assign (repeatable; replaces the @me default)",
    )
    add.add_argument(
        "--no-assignee",
        action="store_true",
        help="leave the issue unassigned instead of assigning @me",
    )
    link = sub.add_parser("link", help="add sub-issue/blocked-by links to an issue")
    link.add_argument("issue", help="owner/repo#N or URL")
    link.add_argument("--parent")
    link.add_argument("--blocked-by", action="append", metavar="REF")
    labels = sub.add_parser("labels", help="create or refresh Autop's labels")
    labels.add_argument("repos", nargs="+", metavar="owner/repo")
    subs = sub.add_parser("subs", help="list an epic's native sub-issues")
    subs.add_argument("epic", help="owner/repo#N or URL")


def _skills_parser(groups) -> None:
    sk = groups.add_parser("skills", help="install public Autop Agent Skills")
    sub = sk.add_subparsers(dest="skills_command", required=True)
    listing = sub.add_parser("list", help="list installed managed skills")
    listing.add_argument("--target", choices=("all", *skills.TARGETS), default="all")
    listing.add_argument(
        "--dest", type=pathlib.Path, help="list this directory instead"
    )
    inst = sub.add_parser(
        "install", help="copy them into ~/.claude/skills and ~/.agents/skills"
    )
    inst.add_argument("--ref", help="pin a tag or commit instead of following main")
    inst.add_argument("--target", choices=("all", *skills.TARGETS), default="all")
    inst.add_argument(
        "--dest", type=pathlib.Path, help="install into this directory instead"
    )


def docker_runner_containers(run=subprocess.run) -> list[str]:
    """`<name>: <status>` for every Autop runner container the local engine
    runs; empty without an engine. `autop runner setup` puts the runner in
    Docker, so on such a host the config and credential paths `status`
    prints are expected to be absent — without this line the report reads
    as "nothing installed" next to a healthy runner (control C77)."""
    try:
        out = run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    found = []
    for line in str(out or "").splitlines():
        name, _, rest = line.partition("\t")
        state, _, image = rest.partition("\t")
        if "autop-runner" in name or "autop-dev/runner" in image:
            found.append(f"{name.strip()}: {state.strip()}")
    return found


def _isolation_mode(state_dir: pathlib.Path) -> str:
    try:
        payload = json.loads((state_dir / "isolation.json").read_text())
        mode = payload.get("mode") if isinstance(payload, dict) else None
    except (OSError, ValueError):
        mode = None
    if mode in {"separate", "shared"}:
        return mode
    return "shared"


def cmd_status(config_path: pathlib.Path) -> int:
    mode = execution_mode()
    # With no explicit path, follow the declared execution mode. Container is
    # still the compatibility preference when no mode is declared, but stale
    # container state must not override an explicit direct-host switch.
    container_spot = layout("container")
    direct_spot = layout("direct-host")
    if config_path == DEFAULT_CONFIG and mode == "direct-host":
        config_path = direct_spot.config
        cred_path = isolation_migrate.credential_path(direct_spot)
    elif config_path == DEFAULT_CONFIG and (
        container_spot.config.exists() or container_spot.credential.exists()
    ):
        config_path = container_spot.config
        cred_path = isolation_migrate.credential_path(container_spot)
    else:
        cred_path = credstore.DEFAULT_PATH
    print(f"autop {__version__}")
    print(f"protocol {PROTOCOL_MIN}..{PROTOCOL_MAX}")
    print(f"os {platform.system().lower()} {platform.machine()}")
    print(f"{ENV_URL} {'set' if os.environ.get(ENV_URL) else 'unset'}")
    print(f"execution {mode or f'unset (set {ENV_EXECUTION})'}")
    boundary = (
        "shared" if mode == "direct-host" else _isolation_mode(config_path.parent)
    )
    if boundary == "separate":
        print(
            "agent isolation: separate account — the runner credential and process "
            "are separated from agent CLI accounts"
        )
    else:
        print(
            "agent isolation: shared account — agent CLIs share this user's access; "
            "container mode with agent-account isolation is the isolated option"
        )
    print(
        f"{ENV_RUNNER_TOKEN} {'set' if os.environ.get(ENV_RUNNER_TOKEN) else 'unset'}"
    )
    print(f"credential {cred_path}: {'present' if cred_path.exists() else 'absent'}")
    # Only for the installed direct-host runner: a container's process is
    # Docker's to report, and a custom --config names no known service.
    if (
        mode != "container"
        and config_path == direct_spot.config
        and config_path.exists()
    ):
        print(
            service.process_line(
                platform.system(), home=pathlib.Path.home(), state=direct_spot.state
            )
        )
    try:
        cfg = RunnerConfig.load(config_path)
    except ConfigError as exc:
        print(f"config {config_path}: {exc}")
        # Only a missing file can mean "the runner lives in a container"; a
        # file that exists and fails to load is a broken config, still exit 1.
        containers = (
            docker_runner_containers()
            if mode != "direct-host" and not config_path.exists()
            else []
        )
        for line in containers:
            print(
                f"container {line} — this machine's runner runs in Docker, so "
                "the host-side config and credential above are expected to be "
                f"absent; read it with `docker logs {line.split(':', 1)[0]}`"
            )
        return 0 if containers else 1
    ready_repos = cfg.ready_repos()
    ready = {r.full_name for r in ready_repos}
    print(
        f"config {config_path}: ok (name={cfg.name}, max_jobs={cfg.max_concurrent_jobs})"
    )
    explicit = {r.full_name for r in cfg.repos}
    for r in cfg.repos:
        # Same test as registration (`ready_repos`): a checkout, not a directory.
        if r.full_name in ready:
            state = "ready"
        elif r.workspace.is_dir():
            state = "not a clone (no .git)"
        else:
            state = "workspace missing"
        print(f"  repo {r.full_name}: {state}")
    for r in ready_repos:
        if r.full_name not in explicit:
            print(f"  repo {r.full_name}: ready (discovered)")
    if cfg.repos_dir is not None:
        print(f"  repos_dir {cfg.repos_dir}")
    print(f"  runtimes {', '.join(cfg.runtimes) or '(none)'}")
    return 0


def cmd_doctor(config_path: pathlib.Path, *, json_output: bool = False) -> int:
    try:
        profile = (
            RunnerConfig.load(config_path).mobile if config_path.exists() else None
        )
    except ConfigError as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"config {config_path}: {exc}")
        return 1
    result = mobile_probe.probe(profile, flutter_root=config_path.parent / "toolchains")
    capabilities = result.capabilities()
    if json_output:
        payload = {
            "checks": [asdict(check) for check in result.checks],
            "capabilities": capabilities,
            "versions": result.versions(),
        }
        print(json.dumps(payload, sort_keys=True))
    else:
        for check in result.checks:
            state = "ok      " if check.ok else "missing "
            detail = check.found if check.ok else check.remedy
            print(f"{state}  {check.name}  {detail}")
        print(f"Capabilities: {', '.join(capabilities) or 'none'}")
    return 0 if all(check.ok for check in result.checks) else 1


def _client(url: str, token: str, *, profile: str) -> PlaneClient:
    """Seam for tests (they substitute an in-process fake plane)."""
    return PlaneClient(url, token, profile=profile)


def helper_installed(state_dir: pathlib.Path | None) -> bool:
    """Whether this container has a host helper installed by a known tool."""
    if execution_mode() != "container" or state_dir is None:
        return False
    try:
        record = json.loads((state_dir / HELPER_FILE).read_text())
    except (OSError, ValueError):
        return False
    installer = record.get("installer") if isinstance(record, dict) else None
    return isinstance(installer, str) and installer in {
        "uv",
        "pipx",
        "venv",
    }


def report(
    cfg: RunnerConfig, prober=None, *, state_dir: pathlib.Path | None = None
) -> dict:
    """What this machine offers: only ready repos, only configured runtimes —
    with a prober, only those whose login passed, plus every login state
    (spec 029). The plane intersects it with the tenant's policy (it can only
    narrow)."""
    body = {
        "name": cfg.name,
        "os": platform.system().lower(),
        "arch": platform.machine(),
        "labels": list(cfg.labels),
        "max_concurrent_jobs": cfg.max_concurrent_jobs,
        "repos_ready": sorted(r.full_name for r in cfg.ready_repos()),
        "runtimes_ready": list(cfg.runtimes),
        "execution": execution_mode(),
        "helper": helper_installed(state_dir),
    }
    if prober is not None:
        ready, body["runtime_auth"] = prober.snapshot()
        body["runtimes_ready"] = [r for r in cfg.runtimes if r in ready]
    return body


def cmd_enroll(args, config_path: pathlib.Path) -> int:
    from autop_runner.executor.settings import RuntimeSettings

    # Compose starts as root with only SETUID/SETGID. Enter the configured
    # account before reading its 0700 state or writing its 0600 credential.
    if execution_mode() == "container" and os.getuid() == 0:
        from autop_runner import isolation

        try:
            isolation.start("container")
        except isolation.IsolationError as exc:
            print(f"enroll: {exc}")
            return 2 if isinstance(exc, isolation.SharedAccountError) else 1
    url = args.url or os.environ.get(ENV_URL)
    if not url:
        print(f"enroll: pass --url or set {ENV_URL}")
        return 1
    try:
        settings = RuntimeSettings.from_env()
        cfg = RunnerConfig.load(config_path)
    except (ConfigError, ValueError) as exc:
        print(f"config {config_path}: {exc}")
        return 1
    if args.token_stdin:
        token = sys.stdin.readline().strip()
    else:
        token = os.environ.get(ENV_ENROLL_TOKEN) or getpass.getpass(
            "Enrollment token: "
        )
    if not token.startswith("autop_enroll_"):
        print("enroll: that is not an Autop enrollment token (autop_enroll_…)")
        return 1
    try:
        client = _client(url, token, profile=settings.profile)
        gitenv.RUNNER_PROFILE = settings.profile
        reg = client.register(report(cfg))
    except ValueError as exc:
        print(f"enroll: {exc}")
        return 1
    except Unauthorized:
        print(
            "enroll: the token was rejected (used, expired, or revoked); "
            "create a new one in the console"
        )
        return EXIT_UNAUTHORIZED
    except Incompatible as exc:
        print(f"enroll: {exc}")
        return EXIT_INCOMPATIBLE
    except PlaneError as exc:
        print(f"enroll: {exc}")
        return 1
    if not reg.get("enrolled"):
        print("enroll: Autop did not issue a credential")
        return 1
    credential = credstore.Credential(
        url=client.url, runner_id=reg["runner_id"], token=client.token
    )
    credstore.save(args.credential_file, credential)
    client.close()
    if args.runner_env_file is not None:
        from autop_runner.setup.isolation_migrate import (
            MigrationError,
            write_credential_env,
        )

        try:
            write_credential_env(args.runner_env_file, credential)
        except (OSError, MigrationError) as exc:
            print(
                f"enroll: credential saved, but Docker environment handoff failed: {exc}"
            )
            return 1
    caps = reg.get("capabilities") or {}
    print(
        f"enrolled runner {reg['runner_id']}; credential saved to "
        f"{args.credential_file}"
    )
    print(f"  repos {', '.join(caps.get('repos') or []) or '(none)'}")
    print(f"  runtimes {', '.join(caps.get('runtimes') or []) or '(none)'}")
    ignored = reg.get("ignored") or {}
    if ignored.get("repos") or ignored.get("runtimes"):
        print(f"  not permitted by your Autop policy: {ignored}")
    return 0


def execution_mode(env=None) -> str | None:
    """`container` or `direct-host` when declared, else None (refuse)."""
    mode = (os.environ if env is None else env).get(ENV_EXECUTION, "").strip()
    return mode if mode in EXECUTION_MODES else None


def cmd_run(args, config_path: pathlib.Path) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    mode = execution_mode()
    if mode is None:
        print(UNSET_EXECUTION)
        return 1
    from autop_runner import isolation
    from autop_runner.executor.settings import RuntimeSettings
    from autop_runner.proclimits import disable_core_dumps

    try:
        isolation.start(mode, state_dir=config_path.parent)
    except isolation.IsolationError as exc:
        print(f"run: {exc}")
        return 2 if isinstance(exc, isolation.SharedAccountError) else 1
    disable_core_dumps()
    if mode == "direct-host":
        print(DIRECT_HOST_WARNING, file=sys.stderr)
        logging.getLogger("autop.runner").warning("execution mode: direct-host")
    try:
        settings = RuntimeSettings.from_env()
        cfg = RunnerConfig.load(config_path)
        gitenv.write_runner_gitconfig(cfg.repos_dir)
        cred = credstore.load(args.credential_file)
        client = _client(cred.url, cred.token, profile=settings.profile)
    except (ConfigError, credstore.CredentialError, ValueError) as exc:
        print(f"run: {exc}")
        return 1
    from autop_runner import testdb

    # Before anything snapshots the environment: jobs inherit it (control C99).
    testdb.apply(cfg.test_postgres, mode, os.environ)
    from autop_runner.executor.agentprobe import Prober
    from autop_runner.executor.registry import build_executors

    gitenv.RUNNER_PROFILE = settings.profile
    settings = replace(
        settings,
        mobile=cfg.mobile,
        mobile_device_slots=cfg.max_concurrent_jobs,
    )
    executors = build_executors(cfg, settings)
    prober = Prober(list(cfg.runtimes), settings, env=dict(os.environ))
    worker = Worker(
        client,
        lambda: report(cfg, prober, state_dir=args.credential_file.parent),
        executors=executors,
        prober=prober,
        execution=mode,
        state_dir=args.credential_file.parent,
        repos_dir=cfg.repos_dir,
        mobile_profile=cfg.mobile,
        mobile_store=settings.state_dir / "toolchains",
        mobile_capabilities=settings.mobile_capabilities,
        mobile_probe_lock=settings.mobile_probe_lock,
    )

    def drain(signum, _frame):
        logging.getLogger("autop.runner").info(
            "signal %s: draining (finishing current work)", signum
        )
        worker.signal_received()

    signal.signal(signal.SIGTERM, drain)
    signal.signal(signal.SIGINT, drain)
    pid_file = args.credential_file.parent / PID_FILE.name
    pid_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pid_file.write_text(str(os.getpid()))
    try:
        return worker.run(max_jobs=1 if args.once else None)
    finally:
        client.close()
        if pid_file.exists() and pid_file.read_text() == str(os.getpid()):
            pid_file.unlink()


def cmd_drain(args) -> int:
    pid_file = args.credential_file.parent / PID_FILE.name
    try:
        pid = int(pid_file.read_text())
    except (FileNotFoundError, ValueError):
        print("drain: no running runner found")
        return 1
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print("drain: the recorded runner is not running")
        pid_file.unlink(missing_ok=True)
        return 1
    print(f"drain: asked runner (pid {pid}) to finish current work and exit")
    return 0


def _enrolled_url(execution: str, home: pathlib.Path) -> str | None:
    """A re-run on an enrolled machine (the resume hint) already knows its URL;
    the credential of the mode being set up wins over the other one's, and a
    container install not yet moved under `--home` is still found."""
    modes = sorted(("container", "direct-host"), key=lambda mode: mode != execution)
    paths = []
    for mode in modes:
        spot = layout(mode, home=home)
        paths.append(spot.credential)
        if mode == "container":
            paths.append(spot.state / "runner-credential.json")
            paths.append(LEGACY_STATE / "runner-credential.json")
    for path in paths:
        try:
            cred = credstore.load(path, env={})
        except (credstore.CredentialError, OSError, ValueError, KeyError, TypeError):
            continue
        print(f"setup: using the Autop URL from {path}")
        return cred.url
    return None


def cmd_setup(args) -> int:
    if args.test_postgres is not None:
        try:
            parse_test_postgres({"env": args.test_postgres})
        except ConfigError as exc:
            print(f"setup: --test-postgres: {exc}")
            return 2
    home = args.home.expanduser().absolute()
    url = args.url or os.environ.get(ENV_URL) or _enrolled_url(args.execution, home)
    if not url:
        print(f"setup: pass --url or set {ENV_URL}")
        return 1
    return run_setup(
        Answers(
            url=url,
            mode=args.execution,
            # The token may come from the environment (`install.sh` exports
            # nothing; an unattended install may). It is never echoed.
            token=os.environ.get(ENV_ENROLL_TOKEN),
            repos_dir=args.repos_dir,
            home=home,
            image=args.image,
            build=args.build,
            upgrade=args.upgrade,
            assume_yes=args.yes,
            install_engine=args.install_engine,
            to_version=args.to_version,
            no_self_update=args.no_self_update,
            profile=args.profile,
            flutter=args.flutter,
            test_postgres_env=args.test_postgres,
            no_test_postgres=args.no_test_postgres,
        )
    )


def cmd_helper(args) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    home = args.home.expanduser().absolute()
    helper = Helper(layout("container", home=home), home=home)
    if not args.once:
        helper.run_forever()
    return 1 if helper.once() == "failed" else 0


def cmd_clean(args) -> int:
    home = args.home.expanduser().absolute()
    spot = layout("container", home=home)

    def print_plan(work: hygiene.Plan) -> None:
        for image in work.remove:
            print(f"remove {image.tag} {image.id[:12]} {image.size} bytes")
        for image, reason in work.keep:
            print(f"keep {image.tag} {image.id[:12]} {image.size} bytes ({reason})")
        if work.prune_dangling:
            print(f"prune dangling images (--filter dangling=true, --filter label={hygiene.LABEL})")  # fmt: skip  # noqa: E501
        else:
            print(f"skip dangling image prune ({work.prune_skip_reason})")
        for container_id in work.containers:
            print(f"container {container_id}")

    work, result = hygiene.run_pass(
        spot,
        dry_run=args.dry_run,
        on_plan=print_plan,
        log=print,
    )
    if result is None:
        return 0
    for kept in result.kept[len(work.keep) :]:
        print(f"keep {kept}")
    print(f"removed {len(result.removed)}, freed {result.freed} bytes, kept {len(result.kept)}, failed {len(result.failed)}")  # fmt: skip  # noqa: E501
    return 1 if result.failed else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.group == "issue":
        return issues.main(args)
    if args.group == "skills":
        return skills.main(args)
    if args.group == "agent":
        return agentauth.main(args)
    if args.group == "runner":
        if args.command == "setup":
            return cmd_setup(args)
        if args.command == "helper":
            return cmd_helper(args)
        if args.command == "clean":
            return cmd_clean(args)
        config_path = args.config_after or args.config
        if args.command == "status":
            return cmd_status(config_path)
        if args.command == "doctor":
            return cmd_doctor(config_path, json_output=args.json)
        if args.command == "enroll":
            return cmd_enroll(args, config_path)
        if args.command == "run":
            return cmd_run(args, config_path)
        if args.command == "drain":
            return cmd_drain(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
