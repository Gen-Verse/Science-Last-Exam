"""Pure Harbor sample identities; attempts remain recovery within one sample."""


def samples(task_id, count):
    """Expand an original task into stable, safe execution identities.

    Single-sample Runs retain their historical task/job/trial identity.
    Discovery forbids '#' in original IDs, so task#index is unambiguous.
    """
    if type(count) is not int or not 1 <= count <= 1024:
        raise ValueError("samples_per_task must be an integer from 1 to 1024")
    if "#" in task_id:
        task, _, raw = task_id.rpartition("#")
        if (
            count == 1
            or not task
            or "#" in task
            or not raw.isdecimal()
            or str(int(raw)) != raw
            or not 1 <= int(raw) <= count
        ):
            raise ValueError("selected Harbor sample must lie inside samples_per_task")
        return [{"task_id": task_id, "benchmark_task_id": task, "sample_index": int(raw)}]
    if count == 1:
        return [{"task_id": task_id}]
    return [
        {
            "task_id": f"{task_id}#{index}",
            "benchmark_task_id": task_id,
            "sample_index": index,
        }
        for index in range(1, count + 1)
    ]


def sample_metadata(row, *, expected=None):
    """Validate explicit sample evidence; never decode untagged historical IDs."""
    if expected is not None and sample_metadata(expected) != sample_metadata(row):
        raise ValueError("missing or conflicting sample receipt identity")
    if not {"benchmark_task_id", "sample_index"} & row.keys():
        return {}
    task, index = row.get("benchmark_task_id"), row.get("sample_index")
    if (
        not isinstance(task, str)
        or not task
        or type(index) is not int
        or not 1 <= index <= 1024
        or row.get("task_id") != f"{task}#{index}"
    ):
        raise ValueError("invalid Harbor sample identity")
    return {"benchmark_task_id": task, "sample_index": index}


def sample_tasks(tasks, count):
    """Expand discovered (original ID, relative path) pairs without touching paths."""
    return [
        (identity["task_id"], path) for task, path in tasks for identity in samples(task, count)
    ]


def samples_per_task(config):
    """Read the Run sampling count, retaining the default for old configurations."""
    return config.get("execution", {}).get("samples_per_task", 1)


def validate_selection(selected, entries, count):
    available = {entry["id"] for entry in entries}
    seen = set()
    for task in selected:
        if task.partition("#")[0] not in available:
            raise ValueError("no tasks or selected task does not exist")
        for identity in samples(task, count):
            key = identity["task_id"]
            if key in seen:
                raise ValueError("duplicate Harbor sample in selection")
            seen.add(key)
