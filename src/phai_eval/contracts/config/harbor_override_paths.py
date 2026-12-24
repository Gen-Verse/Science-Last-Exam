"""Walk TOML tables and arrays without hiding platform fields in list leaves."""

from copy import deepcopy
from pathlib import Path, PureWindowsPath


def leaves(value, prefix=""):
    items = enumerate(value) if isinstance(value, list) else value.items()
    for key, item in items:
        path = f"{prefix}.{key}" if prefix else str(key)
        if (
            isinstance(item, dict)
            and item
            or isinstance(item, list)
            and any(isinstance(row, dict) for row in item)
        ):
            yield from leaves(item, path)
        else:
            yield path, item


def get(value, path):
    for key in path.split("."):
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return None
    return value


def put(value, path, item):
    keys = path.split(".")
    for key in keys[:-1]:
        value = value[int(key)] if isinstance(value, list) else value.setdefault(key, {})
    if isinstance(value, list):
        value[int(keys[-1])] = deepcopy(item)
    else:
        value[keys[-1]] = deepcopy(item)


def drop(value, path):
    keys = path.split(".")
    parent = get(value, ".".join(keys[:-1])) if len(keys) > 1 else value
    if isinstance(parent, dict):
        parent.pop(keys[-1], None)


def safe_paths(entries, root=None):
    """Reject host escapes, including symlinks for task-relative instructions."""
    result = []
    for entry in entries:
        paths = (
            [entry] if isinstance(entry, str) else [entry.get("source"), entry.get("destination")]
        )
        valid = True
        for value in paths:
            if value is None:
                continue
            path = Path(value)
            windows = PureWindowsPath(value)
            valid &= (
                not path.is_absolute()
                and not windows.is_absolute()
                and ".." not in path.parts
                and ".." not in windows.parts
            )
            if root and valid:
                valid &= (Path(root) / path).resolve().is_relative_to(Path(root).resolve())
        if valid:
            # Harbor reads instruction paths relative to the worker's cwd.
            # Bind accepted relative paths to the task root before forwarding.
            result.append(str((Path(root) / entry).resolve()) if root else entry)
    return result
