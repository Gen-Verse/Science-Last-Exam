"""Safe benchmark task paths and offline Harbor task discovery."""

import json
import os
import re
import tomllib
from pathlib import Path


def safe_relative(root: Path, value: str) -> Path:
    """Resolve `value` under `root`, rejecting absolute or escaping paths."""
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"path must stay inside input root: {value}")
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"path escapes input root: {value}")
    return resolved


def safe_relative_name(root: Path, value: str) -> str:
    """Return `value` resolved under `root`, as a path relative to `root`.

    `safe_relative` returns a fully resolved path, so callers must diff it
    against a resolved `root` too -- an unresolved `root` (e.g. one whose
    ancestor, not `root` itself, is a symlink such as a GPFS-backed
    `inputs/` directory) makes a plain `.relative_to(root)` raise even
    though the value never escaped `root`.
    """
    return str(safe_relative(root, value).relative_to(Path(root).resolve()))


def discover_task_dirs(root: Path, *, include_hidden: bool = False) -> list[Path]:
    """Return sorted Harbor task directories under ``root`` without descending into tasks."""
    root = Path(root).resolve()
    found: list[Path] = []
    for parent, dirs, files in os.walk(root, followlinks=False):
        # Checking ``files`` intentionally ignores directories named ``task.toml``.
        if "task.toml" in files:
            found.append(Path(parent))
            dirs[:] = []
            continue
        if include_hidden:
            dirs.sort()
        else:
            dirs[:] = sorted(name for name in dirs if not name.startswith("."))
    return sorted(found)


def _manifest_tasks(path: Path, *, native=False) -> list[dict]:
    data = json.loads(path.read_text())
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or not isinstance(data.get("tasks"), list)
    ):
        label = "native tasks" if native else "tasks"
        raise ValueError(f"{label} manifest requires schema_version=1 and tasks list")
    return data["tasks"]


def discover_tasks(root: Path, manifest: str | None = None) -> list[dict]:
    """List Harbor tasks under `root` (task.toml + instruction.md), or from a manifest."""
    root = root.resolve()
    if manifest:
        entries = _manifest_tasks(safe_relative(root, manifest))
    else:
        entries = [
            {"id": directory.name, "path": str(directory.relative_to(root))}
            for directory in discover_task_dirs(root)
        ]
    seen = set()
    if not entries:
        raise ValueError("no Harbor task.toml found")
    for entry in entries:
        task_id = entry.get("id", "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", task_id) or task_id in seen:
            raise ValueError(f"invalid or duplicate task ID: {task_id}")
        seen.add(task_id)
        directory = safe_relative(root, entry["path"])
        if not (directory / "task.toml").is_file() or not (directory / "instruction.md").is_file():
            raise ValueError(f"incomplete Harbor task: {task_id}")
        metadata = tomllib.loads((directory / "task.toml").read_text()).get("metadata", {})
        if metadata:
            entry["metadata"] = metadata
            context = metadata.get(
                "metric_context",
                {key: metadata[key] for key in ("subset", "groups", "counts") if key in metadata},
            )
            if context:
                entry.setdefault("metric_context", context)
    return entries


def discover_native_tasks(root, manifest=None):
    """Read explicit upstream IDs from an input manifest, retaining upstream fields."""
    root = Path(root).resolve()
    tasks = _manifest_tasks(safe_relative(root, manifest or "tasks.json"), native=True)
    seen = set()
    for task in tasks:
        value = task.get("id") if isinstance(task, dict) else None
        if not isinstance(value, str) or not value or "\x00" in value or value in seen:
            raise ValueError("native task IDs must be nonempty strings and unique")
        seen.add(value)
    if not tasks:
        raise ValueError("native tasks manifest must not be empty")
    return tasks
