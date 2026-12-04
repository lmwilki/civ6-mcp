"""Environment-variable switches shared across the server.

Anything that deletes files, kills processes or opens a network listener
beyond loopback is opt-in. The benchmark harness sets the opt-ins it needs
in ``evals/civbench.py``; an interactive user gets the conservative default.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``name`` is set to anything other than ''/0/false/no/off."""
    env = os.environ if environ is None else environ
    return env.get(name, "").strip().lower() not in _FALSE_VALUES
