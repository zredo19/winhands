"""The modules of the package fit together: also the imports that only run inside a function."""
import ast, importlib, importlib.util, pathlib

import winhands

ROOT = pathlib.Path(winhands.__file__).parent


def test_every_name_imported_from_the_package_exists():
    missing = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).with_suffix("")
        package = ".".join(("winhands", *rel.parts[:-1]))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not (node.level or (node.module or "").split(".")[0] == "winhands"):
                continue
            source = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
            file = ROOT.joinpath(*source.split(".")[1:])
            if (file / "__init__.py").exists():
                file = file / "__init__.py"
            else:
                file = file.with_suffix(".py")
            tree = ast.parse(file.read_text(encoding="utf-8"))
            top = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            top |= {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
            top |= {(a.asname or a.name).split(".")[0] for n in ast.walk(tree)
                    if isinstance(n, (ast.Import, ast.ImportFrom)) and n is not node for a in n.names}
            for alias in node.names:
                here = file.parent / alias.name
                if alias.name not in top and not (file.name == "__init__.py" and (
                        here.with_suffix(".py").exists() or here.is_dir())):
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {source}.{alias.name}")
    assert missing == []


def test_no_method_of_desk_is_in_two_of_its_files():
    seen = {}
    for path in (ROOT / "uia.py", *sorted(ROOT.glob("desk_*.py"))):
        for cls in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(cls, ast.ClassDef):
                names = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}  # a property has two of its own
                for name in names:
                    assert name not in seen, f"{name} is in {seen[name]} and in {path.name}"
                    seen[name] = path.name
    assert len(seen) > 150


def test_exo_reads_the_window_in_front(monkeypatch):
    from winhands import winapi
    from winhands.exo import app
    monkeypatch.setattr(app, "_u32", type("U", (), {"GetForegroundWindow": staticmethod(lambda: 7)}))
    monkeypatch.setattr(winapi, "_title", lambda h: f"title {h}")
    monkeypatch.setattr(winapi, "_pid", lambda h: h * 10)
    monkeypatch.setattr(winapi, "_exe", lambda pid: f"exe {pid}")
    assert app.foreground() == ("title 7", "exe 70")


def test_the_watchdog_of_a_session_that_was_open_during_an_update_still_finds_its_way():
    """It imports this only when its session ends, by then from the new files. Without it the parked windows stay lost."""
    from winhands.parking import recover_ghosts
    from winhands.uia import recover_ghosts as as_until_0_6_1
    assert as_until_0_6_1 is recover_ghosts
