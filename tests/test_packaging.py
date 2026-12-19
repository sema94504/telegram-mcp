import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL_MODULES = {"conftest", "tg_mcp"}


def declared(requirements: list[str]) -> set[str]:
    return {re.split(r"[<>=!~\[ ;]", r, maxsplit=1)[0].lower().replace("_", "-") for r in requirements}


def test_test_imports_are_declared_dependencies() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    available = declared(project["project"]["dependencies"]) | declared(project["dependency-groups"]["dev"])
    imported = set()
    for path in (ROOT / "tests").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
    third_party = {name for name in imported if name not in sys.stdlib_module_names and name not in LOCAL_MODULES}
    assert {name.lower() for name in third_party} - available == set()


def test_ci_workflow_runs_all_checks_with_pinned_uv() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    for command in ("uv sync --locked", "uv run pytest", "uv run ruff check", "uv run ruff format --check"):
        assert command in workflow
    uv_version = re.search(r"astral-sh/uv:(\d+\.\d+\.\d+)", (ROOT / "Dockerfile").read_text()).group(1)
    assert uv_version in workflow
    assert "push" in workflow and "pull_request" in workflow
