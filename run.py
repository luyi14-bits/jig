# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Run Jig from a source checkout. With no arguments, open interactive chat."""

from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    # Resolve only the import path here. The caller's directory owns relative paths,
    # reports and checkpoints, including when launching run.py from another drive.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    from jig.cli.main import main as cli_main

    return cli_main(sys.argv[1:] or ["--chat"])


if __name__ == "__main__":
    raise SystemExit(main())
