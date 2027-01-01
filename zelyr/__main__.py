"""Entry point for `python -m zelyr`."""

from __future__ import annotations

import sys


def main() -> int:
    from zelyr.cli.main import main as cli_main

    return int(cli_main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
