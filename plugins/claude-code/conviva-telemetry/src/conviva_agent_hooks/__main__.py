"""Allows ``python -m conviva_agent_hooks <agent> [event]``.

The plugin wrappers use this form rather than the installed console script, so
the package works from a plain checkout with nothing installed.
"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
