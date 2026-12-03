# Install another runner on the same machine

Use a separate container installation for each account or project. Each needs
its own runner registration, home directory, provider logins, clones, and
Docker Compose project name. The machine and Docker engine are shared.

This guide creates `client-b` alongside an existing installation without
changing the existing runner. Run the commands on the host, in the same shell,
as your normal user. The `autop` command and Docker Compose 2.24+ must already
be installed; see the [installation guide](../deploy/INSTALL.md).

## Why the additional installation is manual

Currently, `autop runner setup --home ...` still generates the fixed Compose
name `autop-runner` and uses the shared `~/.config/autop/agent.env` for Claude
and Gemini. A different `--home` alone does **not** isolate all credentials.
`AUTOP_AGENT_ENV_FILE` is supported by the repository's manual Compose example,
but is not a setup-wizard option.

The procedure below persists a unique Compose name and an instance-specific
environment-file path. Do not run `autop runner setup` (including `--upgrade`)
against this manually managed installation: it would overwrite those choices.
Use the maintenance commands at the end instead.

## 1. Create another runner in the console

In [Runners](https://app.autop.dev/runners), create a **new** runner named
`client-b`. Select only its intended repositories, including its project's
control repository where needed, and the runtimes it will use. Start with one
concurrent job. Obtain this runner's own enrollment token; do not reuse the
first runner's token or credential file.

Review the first runner's policy too: an unrestricted first runner could still
claim the second project's repository jobs. Account for the combined CPU and
memory use of both instances.

Repository restrictions apply to repository jobs. They are not a universal
project boundary: the current claim path also allows jobs without a repository
ID, subject to their other eligibility rules. Do not treat two runners in the
same workspace as strict project isolation for every flow. Separate workspaces
provide the existing tenant boundary when that separation is required.

## 2. Create private directories and pin the image

Choose a new path with no spaces. If the first `mkdir` fails because it already
exists, stop and choose an unused path; do not overwrite an existing install.

```sh
export AUTOP_INSTANCE_HOME="$HOME/autop-client-b"
mkdir -m 700 "$AUTOP_INSTANCE_HOME"
```

```sh
mkdir -m 700 "$AUTOP_INSTANCE_HOME/runner" "$AUTOP_INSTANCE_HOME/repos"
mkdir -m 700 "$AUTOP_INSTANCE_HOME/runner/agent-home" "$AUTOP_INSTANCE_HOME/runner/codex-home"
touch "$AUTOP_INSTANCE_HOME/runner/agent.env"
chmod 600 "$AUTOP_INSTANCE_HOME/runner/agent.env"
docker pull ghcr.io/autop-dev/runner:latest
```

```sh
AUTOP_INSTANCE_IMAGE=$(docker image inspect ghcr.io/autop-dev/runner:latest --format '{{index .RepoDigests 0}}')
```

Check that the pull succeeded and `AUTOP_INSTANCE_IMAGE` contains an image
reference with `@sha256:` before continuing. Pulling an image does not restart
the first runner.

Docker must be able to read and write the new home. Docker Desktop normally
shares `/Users`; Colima needs a writable mount covering this path. Adding a
Colima mount can require restarting the shared VM, which also interrupts the
first runner. Arrange a drain first if a restart is necessary, and preserve
existing mounts. See the installation guide's container-engine instructions.

## 3. Write this instance's configuration

This example offers Claude. Change `runtimes` to match the selection in the
console, for example `["claude", "codex"]`. Empty `repos` is intentional:
after registration, Autop prepares clones allowed by the runner's policy in
the new `repos_dir`.

```sh
cat > "$AUTOP_INSTANCE_HOME/runner/runner.json" <<EOF
{
  "schema_version": 1,
  "name": "client-b",
  "labels": [],
  "max_concurrent_jobs": 1,
  "repos": {},
  "repos_dir": "$AUTOP_INSTANCE_HOME/repos",
  "runtimes": ["claude"]
}
EOF
chmod 600 "$AUTOP_INSTANCE_HOME/runner/runner.json"

cat > "$AUTOP_INSTANCE_HOME/runner/compose.yml" <<EOF
name: autop-client-b
services:
  runner:
    image: "$AUTOP_INSTANCE_IMAGE"
    restart: unless-stopped
    init: true
    user: "$(id -u):$(id -g)"
    group_add: ["0"]
    stop_signal: SIGTERM
    stop_grace_period: 65m
    env_file:
      - path: $AUTOP_INSTANCE_HOME/runner/agent.env
        required: true
    environment:
      AUTOP_EXECUTION: container
    volumes:
      - "$AUTOP_INSTANCE_HOME/runner:/home/autop/.autop"
      - "$AUTOP_INSTANCE_HOME/runner/agent-home:/home/autop/.claude"
      - "$AUTOP_INSTANCE_HOME/runner/codex-home:/home/autop/.codex"
      - "$AUTOP_INSTANCE_HOME/repos:$AUTOP_INSTANCE_HOME/repos"
    network_mode: bridge
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "5"
EOF
chmod 600 "$AUTOP_INSTANCE_HOME/runner/compose.yml"
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" config -q
```

Use `config -q` for validation; plain `config` can print resolved credentials
after you add them. Do not copy the first runner's credential or login files.

## 4. Sign in, enroll, and start

Authenticate only the runtimes you configured. Use the intended account in
each login flow. `autop agent auth` reads the environment-file path from this
instance's Compose file; `--no-restart` keeps it from starting before enrollment.

```sh
COMPOSE_PROJECT_NAME=autop-client-b autop agent auth claude --home "$AUTOP_INSTANCE_HOME" --no-restart
```

For other configured runtimes, replace `claude` with `codex` or `gemini`.
For an API key, add `--method api-key`. Enter secrets only at the hidden prompt.
The login check must succeed before proceeding.

```sh
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" run --rm runner runner enroll --url https://api.autop.dev
```

Paste the **new runner's** enrollment token at the hidden prompt. After successful
enrollment, start it:

```sh
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" up -d
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" ps
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" logs --since 5m runner
```

Confirm a new `registered:` line, then check the console: both runner identities
should be online, `client-b` should have the intended runtime/repository policy,
and its `prepare_repo` jobs should succeed. Verify the original runner is still
running. A restart is automatic when Docker returns, unless you explicitly
stopped this instance.

## Maintain only this instance

In a new shell, set `AUTOP_INSTANCE_HOME` to the same path again. The explicit
`-p` and `COMPOSE_PROJECT_NAME` below also override any unrelated Compose project
name inherited from your shell. The wizard's generic printed commands do not
include these overrides; use this guide's commands.

```sh
export AUTOP_INSTANCE_HOME="$HOME/autop-client-b"

# Check provider logins (makes a small provider call per configured runtime).
COMPOSE_PROJECT_NAME=autop-client-b autop agent status --home "$AUTOP_INSTANCE_HOME"

# Replace only this instance's Claude login; lets its current job finish.
COMPOSE_PROJECT_NAME=autop-client-b autop agent auth claude --home "$AUTOP_INSTANCE_HOME"

# Drain and stop; allow the configured grace period for active work.
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" stop

# Start again.
docker compose -p autop-client-b -f "$AUTOP_INSTANCE_HOME/runner/compose.yml" up -d
```

To upgrade, drain this instance, pull the desired published runner version,
inspect its `RepoDigests` as in step 2, and edit **only** `image:` in this
instance's Compose file to that digest. Validate with `config -q`, run `up -d`,
and verify registration again. Keep its name, environment-file path, and mounts.
Do not use `autop runner setup --upgrade` for this manual installation.

Repeat with a different name, home, enrollment, and logins for a third runner.
Separate containers isolate their mounted state; the host administrator and
machine resources remain shared.
