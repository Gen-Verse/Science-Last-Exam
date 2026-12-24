import pytest

from phai_eval.contracts.packages.input_manifest import scan_tree, sha256
from phai_eval.contracts.packages.task_discovery import discover_native_tasks


def test_verify_reuses_hash_function_for_changed_files(tmp_path):
    calls = []

    def measured(path):
        calls.append(path)
        return sha256(path)

    source = tmp_path / "input"
    source.write_text("initial")
    scan = scan_tree(tmp_path, hash_file=measured)
    source.write_text("different contents")
    with pytest.raises(ValueError, match="input changed"):
        scan.verify()
    assert calls == [source, source]


def test_native_manifest_requires_an_object(tmp_path):
    (tmp_path / "tasks.json").write_text("[]")
    with pytest.raises(ValueError, match="native tasks manifest"):
        discover_native_tasks(tmp_path)


def test_mini_inline_configuration_and_prompt_template():
    from phai_eval.contracts.packages.evaluation_parameters import (
        parameter_schema,
        parameter_warnings,
    )

    harness = {
        "agent": "mini-swe-agent",
        "kwargs": {"config": {"agent": {"step_limit": 1000}}, "prompt_template_path": "prompt.j2"},
    }
    assert parameter_warnings(harness) == []
    schema, _ = parameter_schema(harness)
    assert schema["config"]["type"] == "object"
    assert schema["prompt_template_path"]["type"] == "string"
