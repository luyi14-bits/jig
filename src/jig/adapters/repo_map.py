# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Bounded repository symbol summaries with import-based PageRank."""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

logger = logging.getLogger(__name__)

_IGNORED = {
    ".git", ".hg", ".svn", ".venv", "venv", ".virtualenv", ".tox", ".nox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".cache", "__pycache__",
    "__pypackages__", "site-packages", "node_modules", ".eggs", "build", "dist",
}
_MAX_SOURCE_BYTES = 1024 * 1024


def _is_link(info: os.stat_result) -> bool:
    # Windows junctions may be reported as directories even with follow_symlinks=False.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _sources(root: Path, suffix: str) -> Iterator[tuple[Path, str]]:
    """Prune before descent, including junctions, and never read an oversized file."""
    try:
        if _is_link(root.lstat()):
            return
    except OSError:
        return
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue
        children = []
        for entry in entries:
            name = entry.name.casefold()
            if name in _IGNORED or name.endswith((".egg-info", ".dist-info")):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False) and not name.endswith(suffix):
                    continue
                info = entry.stat(follow_symlinks=False)
                if _is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    children.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_SOURCE_BYTES:
                    with open(entry.path, "rb") as stream:
                        data = stream.read(info.st_size + 1)
                    if len(data) == info.st_size:
                        yield Path(entry.path), data.decode("utf-8-sig", errors="replace")
            except OSError:
                continue
        pending.extend(reversed(children))


class PySymbolExtractor:
    """Extract top-level declarations and common single-line Python imports."""

    RE_FUNC = re.compile(r"^(?:async[ \t]+)?def[ \t]+(\w+)[ \t]*\(", re.MULTILINE)
    RE_CLASS = re.compile(r"^class[ \t]+(\w+)", re.MULTILINE)
    RE_IMPORT = re.compile(r"^(?:from[ \t]+([\w.]+)[ \t]+)?import[ \t]+([^\r\n#]+)", re.MULTILINE)

    @classmethod
    def extract(cls, source: str, filepath: str = "") -> list[str]:
        symbols = [f"class {name}" for name in cls.RE_CLASS.findall(source)]
        symbols.extend(f"def {name}" for name in cls.RE_FUNC.findall(source))
        for module, names in cls.RE_IMPORT.findall(source):
            prefix = module + "." if module and not module.endswith(".") else module
            for item in names.strip(" \t()").split(","):
                name = item.strip().split(maxsplit=1)
                if name:
                    symbols.append(f"import {prefix}{name[0]}")
            if module and names.strip() == "(":
                symbols.append(f"import {module}")
        return symbols


class RepoMapBuilder:
    """Extract and rank local Python symbols using a sparse import graph."""

    def __init__(self) -> None:
        self._rank: dict[str, float] = {}
        self._graph: dict[str, set[str]] = {}

    def build(self, root_dir: Path, token_budget: int = 1024) -> str:
        """Return the highest-ranked definitions, estimating four characters per token."""
        self._rank.clear()
        self._graph.clear()
        if token_budget <= 0:
            return ""
        root_dir = Path(root_dir).absolute()
        if not root_dir.is_dir():
            return "[Repo Map] 目录不存在"

        all_symbols = {}
        for path, source in _sources(root_dir, ".py"):
            symbols = PySymbolExtractor.extract(source, str(path))
            if symbols:
                all_symbols[path.relative_to(root_dir.parent).as_posix()] = symbols
        if not all_symbols:
            return "[Repo Map] 未找到符号"

        self._build_graph(all_symbols)
        self._page_rank()
        ranked = sorted(self._rank, key=lambda path: (-self._rank[path], path))
        remaining = token_budget * 4
        output = []
        for path in ranked:
            if remaining < 8:
                break
            for symbol in all_symbols[path]:
                size = len(path) + 1 + len(symbol) + bool(output)
                if size > remaining:
                    break
                output.append(f"{path}:{symbol}")
                remaining -= size
        logger.info("Repo Map 构建完成: %d 个符号, %d 文件", len(output), len(ranked))
        return "\n".join(output)

    def build_for_skills(self, skill_dir: Path) -> str:
        """为 skill 目录构建符号索引（提取 SKILL.md 中的关键声明）。"""
        if not skill_dir.is_dir():
            return "[Repo Map] Skill 目录不存在"
        parts = []
        for path, content in _sources(skill_dir, "skill.md"):
            if path.name.casefold() != "skill.md":
                continue
            name_match = re.search(r'^name:\s*"(.+?)"', content, re.MULTILINE)
            desc_match = re.search(r'^description:\s*"(.+?)"', content, re.MULTILINE)
            agent_match = re.search(r'^agent_name:\s*"(.+?)"', content, re.MULTILINE)
            if name_match:
                a_name = agent_match.group(1) if agent_match else name_match.group(1)
                desc = desc_match.group(1) if desc_match else ""
                parts.append(f"[skill] {a_name} ({name_match.group(1)}): {desc[:60]}")
        return "\n".join(parts) if parts else "[Repo Map] 未找到 SKILL.md"

    def _build_graph(self, all_symbols: dict[str, list[str]]) -> None:
        """Index exact module aliases once, including a conventional src/ layout."""
        self._graph = {path: set() for path in all_symbols}
        modules = {}
        packages = {}
        for path in all_symbols:
            stem = path.replace("\\", "/").removesuffix(".py")
            module = stem.removesuffix("/__init__")
            full_name = module.replace("/", ".")
            packages[path] = stem.replace("/", ".").rpartition(".")[0]
            modules[full_name] = path
            _, _, relative = module.partition("/")
            if relative:
                modules.setdefault(relative.replace("/", "."), path)
                if relative.startswith("src/"):
                    modules.setdefault(relative[4:].replace("/", "."), path)

        for path, symbols in all_symbols.items():
            for symbol in symbols:
                if not symbol.startswith("import "):
                    continue
                name = symbol[7:]
                if name.startswith("."):
                    try:
                        name = resolve_name(name, packages[path])
                    except ImportError:
                        continue
                # "from pkg.mod import value" may name a submodule or an attribute.
                target = modules.get(name) or modules.get(name.rpartition(".")[0])
                if target and target != path:
                    self._graph[path].add(target)

    def _page_rank(self, iterations: int = 10, damping: float = 0.85) -> None:
        """Each round visits every file and local edge once, including dangling nodes."""
        count = len(self._graph)
        if not count:
            self._rank = {}
            return
        self._rank = dict.fromkeys(self._graph, 1.0 / count)
        if not any(self._graph.values()):
            return
        sinks = [path for path, edges in self._graph.items() if not edges]
        for _ in range(iterations):
            dangling = sum(self._rank[path] for path in sinks)
            base = (1 - damping + damping * dangling) / count
            scores = dict.fromkeys(self._graph, base)
            for path, targets in self._graph.items():
                if targets:
                    share = damping * self._rank[path] / len(targets)
                    for target in targets:
                        scores[target] += share
            self._rank = scores
