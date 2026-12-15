"""Process entry point for the ``trellis`` console script.

Contract: ``docs/architecture.md`` §8 (startup sequence) / §9 (shutdown sequence)
and ``docs/plugin-api.md`` § "CLI 与入口".

``python -m trellis`` and the installed ``trellis`` command both land here.
Everything substantive lives in :mod:`trellis.app`; this module only
guarantees a UTF-8 tolerant stdio pair and a clean exit code.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from .runtime import configure_stdio


def main(argv: Sequence[str] | None = None) -> int:
    """Run the launcher and return its exit code (0/2/3/4/5, see ``app.py``)."""
    configure_stdio()
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        from .app import run

        return run(args)
    except KeyboardInterrupt:  # pragma: no cover - the app handles SIGINT first
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
