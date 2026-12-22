# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Allow `python -m jig.cli` in both installed wheels and source checkouts."""

from .main import main


if __name__ == "__main__":
    raise SystemExit(main())
