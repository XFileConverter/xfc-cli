"""XFileConverter command-line interface"""

from __future__ import annotations

import tomllib
from pathlib import Path


def _read_version() -> str:
    # in a root and in a checkout the package sits in <module dir>/src/xfc_cli, next to pyproject
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    try:
        with pyproject.open("rb") as f:
            project = tomllib.load(f).get("project", {})
        if project.get("name") == "xfc-cli":
            return str(project["version"])
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        pass
    return "0.0.0"


__version__ = _read_version()
