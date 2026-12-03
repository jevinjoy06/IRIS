"""Every file the installed hub reads or imports from outside ``hub/`` is in the bundle, or listed here with a reason.

The source tree has every file, so a missing one only shows on an installed hub (the sensitive-word list read from
``tests/``, the device helpers in ``clients/laptop``, the tool inventory in ``scripts``). This reads the source of every
shipped module, including the shipped helpers themselves, and fails on such a reference. Files inside ``hub/`` are
covered by ``tests/test_package_leak.py`` (every tracked one ships).
"""
import ast
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTSIDE = ("clients", "docs", "hardware", "media", "packaging", "publish", "scripts", "tests", "voice")
FILE_STRING = re.compile(rf"(?:{'|'.join(OUTSIDE)})/[\w./-]*\.\w+")

SOURCE_ONLY = "doctor looks at a source checkout's client and voice setup; each check copes with the file being absent"
PROTECTED = "a path the hub refuses to touch; never read"
HARDWARE = "tools for the FPGA project in a source checkout; without it they say the file or folder was not found"
VOICE = "voice is installed separately; without it the tool says the engine or model is not there"

# (shipped module, what it refers to) -> why an installed hub works without it
NOT_SHIPPED = {
    ("hub/agent/shellclass.py", "clients/laptop/config.json"): PROTECTED,
    ("hub/agent/shellclass.py", "clients/hub-dashboard/config.json"): PROTECTED,
    ("hub/agent/shellclass.py", "voice/config.json"): PROTECTED,
    ("hub/autonomy/gate.py", "clients"): PROTECTED,
    ("hub/autonomy/gate.py", "voice/config.json"): PROTECTED,
    ("hub/doctor.py", "clients/laptop"): SOURCE_ONLY,
    ("hub/doctor.py", "clients/laptop/config.json"): SOURCE_ONLY,
    ("hub/doctor.py", "clients/hub-dashboard/config.json"): SOURCE_ONLY,
    ("hub/doctor.py", "clients/laptop/oauth_client.py"): SOURCE_ONLY,
    ("hub/doctor.py", "voice/models"): SOURCE_ONLY,
    ("hub/doctor.py", "voice/config.json"): SOURCE_ONLY,
    ("hub/rvcheck/programs.py", "hardware/rv32i/programs"): HARDWARE,
    ("hub/tools/hw_read.py", "hardware"): HARDWARE,
    ("hub/tools/toolchain.py", "hardware"): HARDWARE,
    ("hub/tools/media_tools.py", "voice/calibrate.py"): VOICE,
    ("hub/tools/media_tools.py", "voice/models/iris.onnx"): VOICE,
    ("hub/tools/transcribe_tools.py", "voice/transcribe.py"): VOICE,
    ("hub/tts.py", "voice/models/kokoro-v1.0.onnx"): VOICE,
    ("hub/tts.py", "voice/models/voices-v1.0.bin"): VOICE,
    ("hub/tts.py", "voice/tts.py"): VOICE,
    ("hub/tools/meta_tools.py", "scripts"): "the folder put on sys.path; the modules imported from it are checked as imports",
    ("hub/webapp.py", "clients/laptop/dist"): "the web client build; without it /app/ is not mounted (IRIS_CLIENT_DIST)",
    ("scripts/tools_doc.py", "docs/TOOLS.md"): "written only when the script is run by hand",
    ("scripts/tools_inventory.py", "scripts"): "its own folder, put on sys.path; tools_doc is checked as an import",
    ("packaging/hubctl.py", "packaging"): "the bundle's own folder, matched against running processes",
}


def _package_hub():
    spec = importlib.util.spec_from_file_location("package_hub_runtime", ROOT / "scripts" / "package_hub.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _is_main_block(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and "__name__" in ast.dump(node.test) and "__main__" in ast.dump(node.test)


def _walk(node: ast.AST):
    """Every node except the bodies of ``if __name__ == "__main__":`` (not run when the hub imports a module)."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not _is_main_block(child):
            yield from _walk(child)


def _imported_files(node: ast.AST, root: Path):
    """Repository files outside hub/ that an import statement loads."""
    if isinstance(node, ast.Import):
        wanted = [(a.name, []) for a in node.names]
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        wanted = [(node.module, [a.name for a in node.names])]
    else:
        return
    for module, names in wanted:
        top = module.split(".")[0]
        if top == "hub" or top in sys.stdlib_module_names:
            continue
        if top in OUTSIDE:                       # from voice import calibrate / from voice.tts import x
            base = module.replace(".", "/")
            subs = [f"{base}/{n}.py" for n in names if (root / f"{base}/{n}.py").is_file()]
            yield from subs or [f"{base}.py" if (root / f"{base}.py").is_file() else f"{base}/__init__.py"]
        else:                                    # a bare name found through sys.path: import tools_inventory
            for folder in ("scripts", "clients/laptop", "packaging"):
                if (root / folder / f"{top}.py").is_file():
                    yield f"{folder}/{top}.py"


def _built_path(parts: list[ast.expr]) -> str | None:
    """The repository-relative tail of ``x / "clients" / "laptop" / "y.py"`` (or the same as call arguments)."""
    text: list[str] = []
    for part in parts:
        value = part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else None
        if text:
            if value is None:
                break
            text.append(value)
        elif value is not None and value.replace("\\", "/").split("/")[0] in OUTSIDE:
            text.append(value)
    return "/".join(text).replace("\\", "/").rstrip("/") or None


def references(source: str, root: Path = ROOT) -> set[str]:
    out: set[str] = set()
    inner: set[int] = set()
    for node in _walk(ast.parse(source)):
        out.update(_imported_files(node, root))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in inner:
            parts, cur = [], node
            while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
                inner.add(id(cur))
                parts.insert(0, cur.right)
                cur = cur.left
            out.add(_built_path([cur, *parts]) or "")
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("Path", "joinpath", "join"):
                out.add(_built_path(node.args) or "")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and FILE_STRING.fullmatch(node.value):
            out.add(node.value)
    return out - {""}


def _needed_but_not_shipped() -> set[tuple[str, str]]:
    shipped = {rel: src for src, rel in _package_hub().collect(ROOT)}
    return {(rel, ref) for rel, src in shipped.items() if rel.endswith(".py")
            for ref in references(src.read_text(encoding="utf-8")) if ref not in shipped}


def test_every_file_the_hub_needs_at_run_time_is_shipped():
    missing = sorted(_needed_but_not_shipped() - set(NOT_SHIPPED))
    assert not missing, ("the installed hub would not have these. Add the file to package_hub's allow-list "
                         "(HUB_DATA_FILES or OUTSIDE_HUB_FILES), or to NOT_SHIPPED with the reason the hub works "
                         "without it: " + ", ".join(f"{m} needs {r}" for m, r in missing))


def test_the_not_shipped_list_has_no_stale_entry():
    # an entry whose file is not in this checkout (the public export leaves some out) cannot be judged here
    here = {k for k in NOT_SHIPPED if (ROOT / k[0]).is_file()}
    assert not sorted(here - _needed_but_not_shipped())


def test_the_scan_sees_every_way_the_hub_has_reached_outside_hub():
    source = '''
from pathlib import Path
A = Path(__file__).resolve().parent.parent / "tests" / "data" / "words.json"
B = Path(__file__).parents[2].joinpath("hardware", "ml")
C = os.path.join(root, "clients", "laptop", "helper.py")
D = [sys.executable, "scripts/tool.py"]
def f():
    import tools_inventory
    from voice import calibrate
if __name__ == "__main__":
    import _temprun
'''
    assert references(source) == {"tests/data/words.json", "hardware/ml", "clients/laptop/helper.py",
                                  "scripts/tool.py", "scripts/tools_inventory.py", "voice/calibrate.py"}
