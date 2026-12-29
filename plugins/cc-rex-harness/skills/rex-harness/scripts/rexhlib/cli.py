from __future__ import annotations

import sys

from . import verify
from .store import default_home


def main() -> int:
    if sys.argv[1:2] == ["__verify"]:
        verify.run_detached(default_home(), int(sys.argv[2]))
        return 0
    return 2
