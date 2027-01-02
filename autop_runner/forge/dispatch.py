"""Route runner-owned forge calls through the configured profile."""

from functools import wraps

from autop_runner import gitenv
from autop_runner.forge import solo


def local(cloud):
    name = cloud.__name__

    @wraps(cloud)
    def dispatch(*args, **kwargs):
        if gitenv.RUNNER_PROFILE != "solo":
            return cloud(*args, **kwargs)
        if name in solo.UNAVAILABLE:
            return solo.result(name, stderr=f"{name} is not available in Solo")
        return solo.OPS[name](*args, **kwargs)

    return dispatch
