import pathlib
import re

DOCKERFILE = pathlib.Path(__file__).parent.parent / "deploy" / "Dockerfile"


def test_every_agent_cli_is_pinned_to_an_exact_version():
    """R010: a rebuild of the image must not move an agent CLI or gh."""
    args = dict(
        re.findall(r"^ARG (\w+_VERSION)=(\S+)$", DOCKERFILE.read_text(), re.MULTILINE)
    )
    assert set(args) == {
        "CLAUDE_CODE_VERSION",
        "CODEX_VERSION",
        "GEMINI_CLI_VERSION",
        "GH_VERSION",
        "MISE_VERSION",
        "NODE_VERSION",
    }
    for name, version in args.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"{name}={version}"


def test_gh_comes_from_its_release_not_the_debian_archive():
    """Debian trixie's gh 2.46 lacks `gh api --slurp`; every hold read failed."""
    text = DOCKERFILE.read_text()
    apt = re.search(
        r"apt-get install -y --no-install-recommends \\\n\s*([^;\\]+)", text
    )
    assert apt and "gh" not in apt.group(1).split()
    assert "cli/cli/releases/download" in text
    assert "sha256sum -c" in text
    assert "grep -q -- '--slurp'" in text


def test_node_22_and_pnpm_come_with_the_image():
    """Debian trixie's nodejs is 20 with corepack off, so the product repos'
    gates (Node >=22.12, pnpm via packageManager) could not start; agents
    bootstrapped both under /tmp, which every container recreate wiped, and
    web#1380's finalize then stopped on `FileNotFoundError: 'pnpm'`."""
    text = DOCKERFILE.read_text()
    apt = re.search(
        r"apt-get install -y --no-install-recommends \\\n\s*([^;\\]+)", text
    )
    assert apt and not {"nodejs", "npm"} & set(apt.group(1).split())
    assert re.search(r"^ARG NODE_VERSION=22\.", text, re.MULTILINE)
    assert "nodejs.org/dist/v${NODE_VERSION}" in text
    assert "SHASUMS256.txt" in text
    assert "corepack enable pnpm" in text
    assert "COREPACK_ENABLE_DOWNLOAD_PROMPT=0" in text


def test_the_image_trusts_its_mounted_clones():
    """Bind-mount ownership flapping made git refuse the runner's own clones
    ("dubious ownership"); the container image, never a direct host, trusts
    them system-wide."""
    assert "RUN git config --system --add safe.directory '*'" in DOCKERFILE.read_text()


def test_the_image_carries_the_oci_source_label():
    assert (
        'LABEL org.opencontainers.image.source="https://github.com/autop-dev/runner"'
        in DOCKERFILE.read_text()
    )


def test_mise_is_pinned_and_agent_clis_keep_the_image_node():
    """R033: mise installs each repository's toolchain ahead of the image's on
    PATH, so it is checksum-pinned like gh, and the node-script agent CLIs are
    pinned to the image's Node rather than whichever Node the job's PATH has."""
    text = DOCKERFILE.read_text()
    assert "github.com/jdx/mise/releases/download/v${MISE_VERSION}" in text
    assert 'grep " \\./$mtar\\$"' in text
    assert "sha256sum -c -" in text.split("mtar=")[1]
    assert "#!/usr/local/bin/node" in text
    for script in ("@openai/codex/bin/codex.js", "@google/gemini-cli/bundle/gemini.js"):
        assert script in text


def test_codex_finds_bubblewrap_on_path():
    """Codex warns when bubblewrap is not on PATH, and the analyst treats any
    config warning as broken isolation (R034)."""
    apt = re.search(
        r"apt-get install -y --no-install-recommends \\\n\s*([^;\\]+)",
        DOCKERFILE.read_text(),
    )
    assert apt and "bubblewrap" in apt.group(1).split()


def test_the_image_carries_jq():
    """Repository scripts parse gcloud/gh JSON with jq; without it web's VPC
    setup tests failed in every job (web#1456, 2026-10-22, R038)."""
    apt = re.search(
        r"apt-get install -y --no-install-recommends \\\n\s*([^;\\]+)",
        DOCKERFILE.read_text(),
    )
    assert apt and "jq" in apt.group(1).split()
