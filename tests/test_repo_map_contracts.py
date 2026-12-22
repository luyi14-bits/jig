# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Repo Map contracts and an optional local benchmark of the current implementation."""

import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import pytest

from jig.adapters.repo_map import PySymbolExtractor, RepoMapBuilder


def write(root, path, source):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source, encoding="utf-8")
    return file


def make_project(root, size=600):
    """One ring of imports and two equally large trees that should never be parsed."""
    for i in range(size):
        source = f"import m{(i+1) % size:04}\ndef f{i}(): pass\n"
        name = f"m{i:04}.py"
        for folder in ("src", ".venv/Lib/site-packages/vendor", "build/generated"):
            write(root, f"{folder}/{name}", source)


def benchmark(builder_type=RepoMapBuilder, size=600, runs=5):
    """Report a median, without making machine-dependent timing a pass condition."""
    with TemporaryDirectory() as temp:
        root = Path(temp) / "project"
        make_project(root, size)
        builder_type().build(root)
        durations = []
        for _ in range(runs):
            builder = builder_type()
            start = perf_counter()
            builder.build(root)
            durations.append((perf_counter() - start) * 1000)
        return median(durations), len(builder._graph)


def test_includes_isolated_files_and_resets_between_directories(tmp_path):
    builder = RepoMapBuilder()
    root = tmp_path / "one"
    write(root, "z.py", "class Zebra: pass")
    write(root, "a.py", "async def apple(): pass")
    assert builder.build(root).splitlines() == ["one/a.py:def apple", "one/z.py:class Zebra"]
    assert set(builder._rank.values()) == {0.5}
    other = tmp_path / "two"
    write(other, "only.py", "def only(): pass")
    assert builder.build(other) == "two/only.py:def only"
    assert builder._rank == {"two/only.py": 1.0}
    assert builder.build(tmp_path / "absent").startswith("[Repo Map]")
    assert not builder._rank and not builder._graph


def test_exact_imports_relative_imports_and_dangling_rank(tmp_path):
    root = tmp_path / "project"
    write(root, "src/pkg/client.py", "from . import helpers\nfrom pkg.helpers import run\nimport os")
    write(root, "src/pkg/sub/api.py", "from ..helpers import run as start")
    write(root, "src/pkg/helpers.py", "def run(): pass")
    write(root, "src/pkg/helpers_extra.py", "class Extra: pass")
    write(root, "src/pkg/costs.py", "def analyze(): pass")
    builder = RepoMapBuilder()
    output = builder.build(root)
    helper = "project/src/pkg/helpers.py"
    assert builder._graph["project/src/pkg/client.py"] == {helper}
    assert builder._graph["project/src/pkg/sub/api.py"] == {helper}
    assert output.splitlines()[0] == f"{helper}:def run"
    assert len(builder._rank) == 5
    assert sum(builder._rank.values()) == pytest.approx(1)
    assert builder.build(root) == output


def test_walk_prunes_caches_and_limits_work_before_extraction(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_project(root, size=8)
    for cache in ("node_modules", ".git", "__pycache__", "dist", "venv", ".tox", ".pytest_cache"):
        write(root, f"{cache}/nested/bad.py", "def unwanted(): pass")
    write(root, "huge.py", "def huge(): pass\n" + "#" * (2 * 1024 * 1024))
    seen = []
    extract = PySymbolExtractor.extract

    def record(source, filepath):
        seen.append(Path(filepath).relative_to(root).as_posix())
        return extract(source, filepath)

    monkeypatch.setattr(PySymbolExtractor, "extract", record)
    builder = RepoMapBuilder()
    result = builder.build(root, token_budget=25)
    assert seen == [f"src/m{i:04}.py" for i in range(8)]
    assert len(builder._graph) == 8 and all(len(edges) == 1 for edges in builder._graph.values())
    assert 0 < len(result) <= 4 * 25
    assert builder.build(root, token_budget=0) == ""
    assert len(seen) == 8


def test_skips_file_and_directory_links(tmp_path):
    root = tmp_path / "project"
    write(root, "safe.py", "class Safe: pass")
    linked = write(tmp_path, "outside/external.py", "class External: pass")
    try:
        (root / "alias.py").symlink_to(linked)
        (root / "linked").symlink_to(linked.parent, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("The current account cannot create symbolic links")
        # Standard Windows accounts can create junctions without symlink privileges.
        from _winapi import CreateJunction

        CreateJunction(str(linked.parent), str(root / "junction"))
    assert RepoMapBuilder().build(root) == "project/safe.py:class Safe"


def test_multiple_imports_and_package_exports_are_resolved(tmp_path):
    root = tmp_path / "project"
    write(root, "a.py", "import b as first, c\nfrom pkg import exported")
    write(root, "b.py", "def beta(): pass")
    write(root, "c.py", "def gamma(): pass")
    write(root, "pkg/__init__.py", "from .api import exported")
    write(root, "pkg/api.py", "def exported(): pass")
    builder = RepoMapBuilder()
    builder.build(root)
    assert builder._graph["project/a.py"] == {
        "project/b.py", "project/c.py", "project/pkg/__init__.py",
    }
    assert builder._graph["project/pkg/__init__.py"] == {"project/pkg/api.py"}


def test_skill_index_also_skips_generated_copies(tmp_path):
    definition = '---\nname: "demo"\ndescription: "Example"\n---\n'
    write(tmp_path, "demo/SKILL.md", definition)
    write(tmp_path, "build/demo/SKILL.md", definition)
    assert RepoMapBuilder().build_for_skills(tmp_path) == "[skill] demo (demo): Example"


if __name__ == "__main__":
    elapsed_ms, count = benchmark()
    print(f"Median build {elapsed_ms:.2f} ms for {count} indexed modules")
