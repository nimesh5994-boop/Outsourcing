"""Keeps the package structure honest (see docs/ARCHITECTURE.md).

The packages form layers, and each may only import from the layers listed for it below. If one of these tests fails
because you added a legitimate new dependency, change ALLOWED here deliberately and say why in the commit; if it fails
because of a shortcut, move the code instead.
"""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"

# package -> the other app packages it is allowed to import from
ALLOWED = {
    "core": set(),
    "storage": set(),
    "ingest": {"core", "storage"},
    "integrations": {"core", "storage"},
    "reconciliation": {"core"},
    "tax": {"core"},
    "review": {"core", "reconciliation"},
    "workbook": {"core", "reconciliation", "review", "tax"},
    "pipeline": {"core", "ingest", "integrations", "reconciliation", "review", "storage", "tax", "workbook"},
    "web": {"core", "ingest", "integrations", "pipeline", "reconciliation", "review", "storage", "tax", "workbook"},
    "main": {"web"},
}


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(APP.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package(module: str) -> str:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else "app"


def _imports():
    """Yield (importing_module, imported_module, imported_names) for every `from app... import ...` in the app."""
    for path in sorted(APP.rglob("*.py")):
        me = _module_name(path)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.split(".")[0] == "app":
                yield me, node.module, [a.name for a in node.names]
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.split(".")[0] == "app":
                        yield me, a.name, []


def _all_modules():
    return {_module_name(p) for p in APP.rglob("*.py")}


def test_every_top_level_package_is_known():
    packages = {_package(m) for m in _all_modules()} - {"app"}
    assert packages == set(ALLOWED), f"update ALLOWED: unknown {packages - set(ALLOWED)}, missing {set(ALLOWED) - packages}"


def test_packages_only_import_from_the_layers_below_them():
    breaches = []
    for me, target, names in _imports():
        src, dst = _package(me), _package(target)
        if target == "app":  # `from app import storage, ...`
            dsts = set(names)
        else:
            dsts = {dst}
        for d in dsts - {src, "app"}:
            if d in ALLOWED and d not in ALLOWED.get(src, set()):
                breaches.append(f"{me} imports {d} (package '{src}' may only import {sorted(ALLOWED.get(src, set())) or 'nothing'})")
    assert not breaches, "layering breached:\n  " + "\n  ".join(sorted(set(breaches)))


def test_there_are_no_import_cycles_between_modules():
    modules = _all_modules()
    deps: dict[str, set[str]] = {m: set() for m in modules}
    for me, target, names in _imports():
        for cand in [target] + [f"{target}.{n}" for n in names]:
            if cand in modules and cand != me:
                deps[me].add(cand)
    state: dict[str, int] = {}
    cycles: list[list[str]] = []

    def visit(node: str, trail: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(deps[node]):
            if state.get(nxt) == 1:
                cycles.append(trail[trail.index(nxt):] + [nxt])
            elif nxt not in state:
                visit(nxt, trail + [nxt])
        state[node] = 2

    for m in sorted(modules):
        if m not in state:
            visit(m, [m])
    assert not cycles, "import cycles: " + "; ".join(" -> ".join(c) for c in cycles)


def test_no_module_imports_another_modules_private_names():
    leaks = [f"{me} imports {target}.{n}" for me, target, names in _imports() for n in names if n.startswith("_")]
    assert not leaks, "private names imported across modules (make them public or move the code):\n  " + "\n  ".join(leaks)


def test_only_the_storage_package_reaches_inside_it():
    """Everyone else uses the flat `from app import storage` surface (or storage.db in tests)."""
    leaks = [f"{me} imports {target}" for me, target, _ in _imports()
             if target.startswith("app.storage.") and _package(me) != "storage"]
    assert not leaks, "import app.storage submodules only inside the storage package:\n  " + "\n  ".join(leaks)


def test_the_app_never_imports_the_tests():
    leaks = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "tests":
                leaks.append(_module_name(path))
    assert not leaks, f"app code importing tests: {leaks}"
