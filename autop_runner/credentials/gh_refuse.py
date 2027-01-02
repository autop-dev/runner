"""The Solo gh shim has no delegation or credential lookup."""

SCRIPT = r"""#!/bin/sh
printf '%s\n' 'gh is not available in Solo' >&2
exit 1
"""
