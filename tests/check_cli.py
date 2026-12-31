"""Check CLI startup, evaluation package boundaries and model-role validation."""

import ast
import contextlib
import importlib.util
import io
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

# ADR 0080 applies to both the editable checkout and the installed wheel.
EVAL_ALLOWED = {
    "root": set(),
    "sdk": {"sdk"},
    "contracts": {"contracts", "sdk"},
    "metrics": {"metrics", "contracts", "sdk"},
    "relay": {"relay", "contracts", "sdk"},
    "runners": {"runners", "relay", "metrics", "contracts", "sdk"},
    "cli": {"cli", "runners", "relay", "metrics", "contracts", "sdk"},
}
CONTRACTS_ALLOWED = {
    "base": {"base"},
    "images": {"images"},
    "scoring": {"scoring", "base"},
    "packages": {"packages", "scoring", "base"},
    "models": {"models", "packages", "base"},
    "config": {"config", "models", "packages", "scoring", "images", "base"},
}


def module_references(tree, path):
    docs = {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and ast.get_docstring(node, clean=False) is not None
    }
    local_imports = {
        node
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Import | ast.ImportFrom)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, node in local_imports
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, f"{path}:{node.lineno} use absolute imports"
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}", node in local_imports
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
            # Dynamic entry points still obey the dependency graph.
            for name in re.findall(r"\b(?:phai_eval|phai_relay)(?:\.\w+)+", node.value):
                yield node.lineno, name, False


def check_boundaries(package):
    for file in sorted(package.rglob("*.py")):
        path = file.relative_to(package)
        tree = ast.parse(file.read_bytes(), filename=str(file))
        if path.name == "__init__.py" and path != Path("cli/__init__.py"):
            assert len(tree.body) == 1 and ast.get_docstring(tree) is not None, (
                f"{path} must contain only a docstring"
            )

        if path == Path("__init__.py"):
            source = "root"
        else:
            source = path.parts[0]
            assert len(path.parts) >= 2 and source != "root" and source in EVAL_ALLOWED, (
                f"{path} needs an evaluation subpackage"
            )
        if source == "contracts" and path != Path("contracts/__init__.py"):
            assert len(path.parts) >= 3 and path.parts[1] in CONTRACTS_ALLOWED, (
                f"{path} needs a contracts domain"
            )

        for line, name, local_import in module_references(tree, path):
            parts = name.split(".")
            if parts[0] not in {"phai_eval", "phai_relay"}:
                continue
            assert not local_import, f"{path}:{line} function-level import of {name}"
            error = f"{path}:{line} references forbidden {name}"
            assert parts[0] != "phai_relay", error
            target = parts[1] if len(parts) > 1 else "root"
            assert target in EVAL_ALLOWED[source], error
            if source == target == "contracts":
                assert len(parts) > 2 and parts[2] in CONTRACTS_ALLOWED[path.parts[1]], error


phai = Path(sys.executable).with_name("phai")
sys.argv = [str(phai), "--help"]
output = io.StringIO()
with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
    try:
        runpy.run_path(str(phai), run_name="__main__")
    except SystemExit as exit_status:
        assert exit_status.code == 0

help_text = output.getvalue().lower()
modules = [name for name in sys.modules if name.startswith("phai_")]
assert "usage: phai" in help_text and 0 < len(modules) < 10, (help_text, modules)
assert "httpx" not in sys.modules and "harbor" not in sys.modules, (
    "phai --help loaded",
    {"httpx", "harbor"}.intersection(sys.modules),
)
assert not any(word in help_text for word in ("nomad", "nexus", "client.toml")), help_text
print(f"phai --help loaded {len(modules)} phai_* modules and passed the output check")

package = Path(importlib.util.find_spec("phai_eval").origin).parent
check_boundaries(package)
print(f"Evaluation package boundaries passed in {package}")

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    task = root / "task"
    task.mkdir()
    (task / "task.toml").write_text('version = "1.0"\n')
    (task / "instruction.md").write_text("Answer the question.\n")
    (root / "phai-benchmark.toml").write_text('[roles]\nrequired = ["agent", "judge"]\n')
    recipe = root / "missing-judge.phai"
    recipe.write_text("""schema_version = 1
[benchmark]
path = "."
[harness]
agent = "terminus-2"
[models.agent]
base_url = "http://127.0.0.1:1/v1"
name = "smoke"
""")
    check = subprocess.run([phai, "validate", recipe], capture_output=True, text=True)
    assert check.returncode == 2 and "missing model roles: judge" in check.stderr, check
    print(f"Negative validation exited {check.returncode} with {check.stderr.strip()}")
