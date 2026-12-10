"""XFileConverter command-line interface

Entry point, declared in pyproject.toml under [tool.xfc.entrypoint].
"""

from __future__ import annotations

import argparse


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xfc-cli", description=__doc__.split("\n\n")[0])
    parser.parse_args(argv)
    return 0
