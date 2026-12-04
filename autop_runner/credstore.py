"""Where the runner credential lives on this machine (decision D27).

`autop runner enroll` exchanges the one-time enrollment token for the runner
credential and writes it to `~/.autop/runner-credential.json` with mode 0600
(created atomically with that mode, never world-readable even briefly). The
non-secret config file never holds it.

Service installs may instead provide `AUTOP_RUNNER_TOKEN` (+ `AUTOP_URL`) in
the service environment; the environment wins over the file. Nothing prints
the credential: `status` reports only set/unset.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
from collections.abc import Mapping

DEFAULT_PATH = pathlib.Path("~/.autop/runner-credential.json").expanduser()
ENV_URL = "AUTOP_URL"
ENV_TOKEN = "AUTOP_RUNNER_TOKEN"
ENV_ENROLL_TOKEN = "AUTOP_ENROLL_TOKEN"


class CredentialError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Credential:
    url: str
    runner_id: str | None
    token: str

    def __repr__(self) -> str:
        return f"Credential(url={self.url!r}, runner_id={self.runner_id!r})"


def save(path: pathlib.Path, credential: Credential) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(dataclasses.asdict(credential), fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load(path: pathlib.Path, env: Mapping[str, str] | None = None) -> Credential:
    process_env = env is None
    env = os.environ if process_env else env
    if env.get(ENV_TOKEN):
        if not env.get(ENV_URL):
            raise CredentialError(f"{ENV_TOKEN} is set but {ENV_URL} is not")
        credential = Credential(env[ENV_URL], None, env[ENV_TOKEN])
    else:
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            raise CredentialError(
                f"no runner credential at {path}; run `autop runner enroll` first"
            ) from None
        if mode & 0o077:
            raise CredentialError(f"{path} must not be readable by others (chmod 600)")
        data = json.loads(path.read_text())
        credential = Credential(
            url=env.get(ENV_URL) or data["url"],
            runner_id=data.get("runner_id"),
            token=data["token"],
        )
    if process_env:
        os.environ.pop(ENV_TOKEN, None)
        os.environ.pop(ENV_ENROLL_TOKEN, None)
    return credential
