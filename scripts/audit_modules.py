"""Report production import reachability separately from public re-exports.

Run from a checkout with Python 3.10+. No Jig imports, credentials or external
dependencies are needed. Dynamic plugins and call-level behavior require tests.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from importlib.util import resolve_name
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
ENTRY_POINTS = {
    "jig.api", "jig.cli.main", "jig.cli.__main__", "jig.server.app",
    "jig.server.async_app", "jig.desktop_bridge",
}


def sources(revision=None):
    if revision is None:
        return {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8-sig")
                for p in sorted((ROOT / "src/jig").rglob("*.py"))}
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT).decode("utf-8-sig")
    commit = git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").strip()
    paths = git("ls-tree", "-r", "--name-only", commit, "src/jig").splitlines()
    return {p: git("show", f"{commit}:{p}") for p in paths if p.endswith(".py")}


def analyze(files, entries=ENTRY_POINTS):
    modules = {}
    packages = set()
    exports = {}
    broken = []
    for path, text in files.items():
        name = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
        if name.endswith(".__init__"):
            name = name.removesuffix(".__init__")
            packages.add(name)
        modules[name] = ast.parse(text, filename=path)

    def origin(name, node):
        if not node.level:
            return node.module or ""
        package = name if name in packages else name.rpartition(".")[0]
        return resolve_name("." * node.level + (node.module or ""), package)

    for name in sorted(packages):
        bound = set()
        public = []
        for node in modules[name].body:
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    key = alias.asname or alias.name
                    bound.add(key)
                    exports[(name, key)] = origin(name, node)
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                bound.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bound.add(target.id)
                        if target.id == "__all__":
                            public = ast.literal_eval(node.value)
        broken.extend(f"{name}.{key}" for key in public if key not in bound)

    edges = defaultdict(set)
    for name, tree in modules.items():
        if name in packages:
            continue
        loaded = {node.id for node in ast.walk(tree)
                  if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for item in node.names:
                if (item.asname or item.name.split(".")[0]) not in loaded:
                    continue
                if isinstance(node, ast.ImportFrom):
                    base = origin(name, node)
                    target = exports.get((base, item.name), base)
                    if base + "." + item.name in modules:
                        target = base + "." + item.name
                else:
                    target = item.name
                if target in modules and target not in packages and target != name:
                    edges[name].add(target)
    remaining = set(modules) - packages
    roots = remaining & set(entries)
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in remaining:
            remaining.remove(name)
            pending.extend(edges[name])
    exported = set(exports.values())
    return {
        "module_count": len(modules) - len(packages),
        "entry_points": sorted(roots),
        "reachable_count": len(modules) - len(packages) - len(remaining),
        "unreferenced": sorted(remaining - exported),
        "export_only": sorted(remaining & exported),
        "broken_exports": sorted(broken),
        "imports": {k: sorted(v) for k, v in sorted(edges.items()) if v},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", help="Compare a historical Git tree without checking it out")
    parser.add_argument("--edges", action="store_true", help="Include production import edges")
    args = parser.parse_args()
    report = analyze(sources(args.revision))
    if not args.edges:
        report.pop("imports")
    print(json.dumps(report, indent=2))
    return int(bool(report["broken_exports"] or report["unreferenced"] or report["export_only"]))


if __name__ == "__main__":
    raise SystemExit(main())
