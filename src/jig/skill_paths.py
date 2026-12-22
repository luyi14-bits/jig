"""Resolve an explicit skill directory or find the installed skill bundle."""

from __future__ import annotations

import os
from pathlib import Path

from .settings import settings


def resolve_skills_dir(skills_dir: str | Path | None = None) -> Path:
    """Explicit and configured paths always win, even when they do not exist."""
    configured = skills_dir or os.getenv("JIG_SKILLS_DIR")
    if not configured and "skills_dir" in settings.model_fields_set:
        configured = settings.skills_dir
    if configured:
        return Path(configured).expanduser().resolve()
    package = Path(__file__).resolve().parent
    bundled = package / "_skills"
    if bundled.is_dir():
        return bundled
    # Source checkout and PEP 660 editable installation.
    return package.parent.parent / "skills"
