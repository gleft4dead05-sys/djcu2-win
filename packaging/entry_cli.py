"""PyInstaller CLI entry point for djcu2-cli.exe."""

from __future__ import annotations

import multiprocessing

from djcu2.cli import main as cli_main


def main() -> int:
    multiprocessing.freeze_support()
    return int(cli_main())


if __name__ == "__main__":
    raise SystemExit(main())
