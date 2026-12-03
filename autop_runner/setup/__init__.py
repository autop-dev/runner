"""`autop runner setup`: the interactive install the one-liner hands over to.

`install.sh` only puts this package on the machine; every question, file,
Docker call and service unit lives here, where the test suite can reach it
(design: specs/001-atc-platform/installer.md, D67).
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_PREREQ = 3  # something the machine is missing; fix it and run again
