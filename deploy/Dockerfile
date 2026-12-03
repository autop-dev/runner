# Autop runner image — the default install (FR-026): `autop runner run` and the
# agent CLIs it launches execute inside this container, confined to the
# directories the customer mounts (deploy/compose.yml, deploy/INSTALL.md).
#
# Nothing secret is ever baked in: no runner credential, no provider login, no
# GitHub token. The agent login reaches the container at run time from the
# customer's own env file / read-only mount; the runner never reads it (D34).
#
# Build (from the runner checkout):
#   docker build -f deploy/Dockerfile -t autop/runner:local .
FROM python:3.13-slim

# Scopes Autop hygiene and links the GHCR package to its source repository.
LABEL org.opencontainers.image.source="https://github.com/autop-dev/runner"

# Which agent CLIs to install (space-separated). The published image carries
# all three: a prebuilt artifact cannot take a per-customer build arg, and the
# runtime set is a runner.json/policy choice anyway (D69).
ARG AGENT_CLIS="claude codex gemini"
# Exact versions, never `latest`: a rebuild must not change the agent CLI
# under every customer's jobs unannounced (R010 — 0.1.2's rebuild silently
# moved Claude Code, and its job failures could not be told apart from that).
# Bump them in their own commit, after a job of each runtime passes on the new
# version; `--build-arg` overrides one for a local build.
ARG CLAUDE_CODE_VERSION=2.1.295
ARG CODEX_VERSION=0.172.0
ARG GEMINI_CLI_VERSION=0.63.0
# gh comes from its own release, not Debian: trixie ships 2.46, which rejects
# `gh api --paginate --slurp` (added in 2.48). Every hold, review-completion
# and mention read uses it, so on 2.46 each implement ended "could not verify
# implementation holds" -> needs_human (macmini-1, 2026-10-09).
ARG GH_VERSION=2.102.0
# Node comes from nodejs.org, not Debian: trixie ships 20 with corepack off,
# while the product repos need Node >=22.12 and pnpm from `packageManager`.
# Agents bootstrapped both under /tmp, a container recreate wiped them, and
# web#1380's finalize stopped on "FileNotFoundError: 'pnpm'" (R032). Node 22
# still bundles corepack, whose pnpm shim fetches the repo's pinned version.
ARG NODE_VERSION=22.23.3
# mise installs what each repository pins (R033): Node from `.nvmrc` or
# `engines`, Python, Go, into the mounted state directory, so one image serves
# every repository and a recreate keeps the installs. The image's Node above
# stays the default and runs the agent CLIs.
ARG MISE_VERSION=2026.10.17

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    DISABLE_AUTOUPDATER=1

# git + gh (the job's `gh` shim execs the real one with a per-job token), node
# for the npm-distributed agent CLIs and the repos' gates, ripgrep, procps and
# jq for the agents' and repos' tools (R038), bubblewrap so Codex finds its
# sandbox on PATH (R034). TARGETARCH is set by buildx (amd64/arm64), matching
# gh's .deb asset names; the checksum files guard against a truncated or
# swapped download.
ARG TARGETARCH
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      git curl ca-certificates xz-utils ripgrep procps less bubblewrap jq; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in amd64) narch=x64 ;; arm64) narch=arm64 ;; \
      *) echo "unsupported arch: $arch" >&2; exit 1 ;; esac; \
    tarball="node-v${NODE_VERSION}-linux-${narch}.tar.xz"; \
    nbase="https://nodejs.org/dist/v${NODE_VERSION}"; \
    cd /tmp; \
    curl -fsSLO "$nbase/$tarball"; \
    curl -fsSL "$nbase/SHASUMS256.txt" | grep " $tarball\$" | sha256sum -c -; \
    tar -xJf "$tarball" -C /usr/local --strip-components=1 --no-same-owner; \
    rm -f "$tarball"; \
    node -v | grep -q "^v${NODE_VERSION}\$"; \
    corepack enable pnpm; \
    command -v pnpm; \
    deb="gh_${GH_VERSION}_linux_${arch}.deb"; \
    base="https://github.com/cli/cli/releases/download/v${GH_VERSION}"; \
    cd /tmp; \
    curl -fsSLO "$base/$deb"; \
    curl -fsSL "$base/gh_${GH_VERSION}_checksums.txt" | grep " $deb\$" | sha256sum -c -; \
    apt-get install -y --no-install-recommends "./$deb"; \
    rm -f "$deb"; \
    gh api --help | grep -q -- '--slurp'; \
    mtar="mise-v${MISE_VERSION}-linux-${narch}.tar.gz"; \
    mbase="https://github.com/jdx/mise/releases/download/v${MISE_VERSION}"; \
    curl -fsSLO "$mbase/$mtar"; \
    curl -fsSL "$mbase/SHASUMS256.txt" | grep " \./$mtar\$" | sed 's| \./| |' | sha256sum -c -; \
    tar -xzf "$mtar" -C /tmp --no-same-owner; \
    install -m 0755 /tmp/mise/bin/mise /usr/local/bin/mise; \
    rm -rf "$mtar" /tmp/mise; \
    mise --version | grep -q "^${MISE_VERSION} "; \
    rm -rf /var/lib/apt/lists/*

# The only repositories this container sees are the runner's own clones under
# the mounted repos directory. Docker Desktop's bind mounts can report another
# owner for them now and then, and git's ownership check then refuses every
# command ("detected dubious ownership"): a pre-review attempt and two worktree
# reaps failed on 2026-10-10. Trust them here only, not on a direct host.
RUN git config --system --add safe.directory '*'

# The node-script agent CLIs here are pinned to the image's Node: a job's
# PATH starts with the repository's own toolchain (R033), and a repository
# pinning Node 18 must not run codex or gemini on it. claude is native.
RUN set -eu; \
    for cli in $AGENT_CLIS; do \
      case "$cli" in \
        claude) pkg="@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" ;; \
        codex)  pkg="@openai/codex@${CODEX_VERSION}" ;; \
        gemini) pkg="@google/gemini-cli@${GEMINI_CLI_VERSION}" ;; \
        *) echo "unknown agent CLI: $cli" >&2; exit 1 ;; \
      esac; \
      npm install -g --omit=dev "$pkg"; \
    done; \
    npm cache clean --force; \
    for script in /usr/local/lib/node_modules/@openai/codex/bin/codex.js \
                  /usr/local/lib/node_modules/@google/gemini-cli/bundle/gemini.js; do \
      [ -f "$script" ] || continue; \
      sed -i '1s|^#!/usr/bin/env node$|#!/usr/local/bin/node|' "$script"; \
      head -n1 "$script" | grep -qx '#!/usr/local/bin/node'; \
    done

# One fixed runner uid for direct image use, plus the agent account used by an
# isolated compose install. Both share group 0 and /home/autop; setup gives the
# bind-mounted agent homes to uid 1001 without moving their existing contents.
RUN useradd -m -u 1000 -s /bin/bash autop \
 && useradd -M -d /home/autop -u 1001 -g 0 -s /bin/bash autop-agent \
 && mkdir -p /home/autop/.autop /home/autop/.claude \
 && chown -R 1000:0 /home/autop \
 && chmod -R g=u /home/autop \
 && chmod 0770 /home/autop/.autop

COPY pyproject.toml README.md /src/
COPY autop_runner /src/autop_runner
RUN pip install /src && rm -rf /src

USER autop
WORKDIR /home/autop
# AUTOP_EXECUTION=container is the FR-026 declaration `autop runner run`
# requires; CLAUDE_CONFIG_DIR keeps Claude Code's writable state in the
# `agent-home` volume rather than in the image.
ENV HOME=/home/autop \
    AUTOP_EXECUTION=container \
    AUTOP_STATE=/home/autop/.autop \
    CLAUDE_CONFIG_DIR=/home/autop/.claude

ENTRYPOINT ["autop"]
CMD ["runner", "run"]
