"""The root probe's real script, executed on the host against disposable
directories: `docker run`'s bind targets are rewritten to their host sources,
so every read, type/size check and write in `PROBE_SCRIPT` actually runs.
Only the container boundary (`--user`, `--group-add`) is not reproduced."""

import os
import shlex
import subprocess


def run_on_host(argv, **_kwargs):
    assert argv[:2] == ["docker", "run"]
    mounts = [argv[i + 1].rsplit(":", 1) for i, a in enumerate(argv) if a == "-v"]
    script = argv[argv.index("-c") + 1]
    for source, target in mounts:
        script = script.replace(target, shlex.quote(source))
    assert "/probe/" not in script  # every container path was a bind target
    positionals = argv[argv.index("-c") + 2 :]
    return subprocess.run(
        ["sh", "-c", script, *positionals],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
