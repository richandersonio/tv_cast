"""Entry point for running as a module: python -m tv_cast"""

import atexit
import signal
import sys
from typing import Any

from .casting import cleanup_on_exit
from .cli import run_cli


def _sigterm_handler(sig: int, frame: Any) -> None:
    """Exit cleanly on SIGTERM so atexit/finally hooks run outside signal context."""
    sys.exit(0)


def main() -> int:
    """Main entry point. Returns the process exit code."""
    atexit.register(cleanup_on_exit)
    # Leave SIGINT as Python's default handler so KeyboardInterrupt works properly
    # for interactive menus, ffmpeg cancellation, and playback stopping.
    signal.signal(signal.SIGTERM, _sigterm_handler)

    try:
        return run_cli()
    except KeyboardInterrupt:
        cleanup_on_exit()
        print("👋 Goodbye!")
        return 130  # conventional exit code for Ctrl+C


if __name__ == "__main__":
    sys.exit(main())
