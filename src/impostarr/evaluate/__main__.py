"""`python -m impostarr.evaluate` entry point.

The only place `asyncio.run` is called in this package -- `cli.main` is a
plain coroutine with no event-loop-owning wrapper of its own, so tests
await it directly instead of shelling out to a subprocess.
"""

from __future__ import annotations

import asyncio
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
