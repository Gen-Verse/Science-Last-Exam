from pathlib import Path
from typing import get_args

import pytest

from phai_eval.contracts.models.model_capabilities import (
    _MAPPERS,
    resolve_capabilities,
    runtime_family,
)
from phai_eval.contracts.models.model_protocols import get_agent_protocol
from phai_eval.contracts.packages.evaluation_parameters import (
    parameter_schema,
    parameter_warnings,
    read_parameters,
    resolve_harness_parameters,
)
from phai_eval.contracts.packages.harness_manifest import (
    CapabilityFamily,
    discover_harnesses,
    package_model_binding,
)
from phai_eval.contracts.packages.input_manifest import scan_tree, sha256
from phai_eval.contracts.packages.task_discovery import discover_native_tasks

HARNESS_ROOT = Path(__file__).resolve().parents[2] / "harnesses"
PACKAGES = discover_harnesses(HARNESS_ROOT)


def test_bundled_harness_inventory():
    assert PACKAGES
    assert PACKAGES.keys() == {
        root for root in HARNESS_ROOT.iterdir() if (root / "parameters.toml").is_file()
    }
    assert _MAPPERS.keys() == set(get_args(CapabilityFamily))


@pytest.mark.parametrize("root", PACKAGES, ids=lambda root: root.name)
def test_bundled_harness_parameters(root):
    harness = {**PACKAGES[root], "path": str(root)}
    declared = read_parameters(root / "parameters.toml")
    schema, strict = parameter_schema(harness)
    assert strict and declared and declared.items() <= schema.items()
    defaults = resolve_harness_parameters(harness)
    for name, spec in declared.items():
        assert defaults[name] == spec.get("default")
        if "enum" not in spec:
            continue
        choices = spec["enum"]
        assert len(choices) == len(set(choices))
        for choice in choices:
            assert not parameter_warnings({**harness, "kwargs": {name: choice}})
        warnings = parameter_warnings({**harness, "kwargs": {name: "__invalid__"}})
        assert any(f"{name} must be one of" in message for message in warnings)


@pytest.mark.parametrize("root", PACKAGES, ids=lambda root: root.name)
def test_bundled_harness_capabilities(root):
    manifest = PACKAGES[root]
    harness = {**manifest, "path": str(root)}
    binding = package_model_binding(root)
    family = runtime_family(harness)
    assert family == binding.capabilities == runtime_family(manifest)
    assert family is None or family in _MAPPERS
    for provider in binding.protocols:
        agent = get_agent_protocol(provider, binding.agent_protocol)
        assert agent.name == (binding.agent_protocol or provider)

    limits = {"context_window": 200000, "max_output_tokens": 8192, "tool_search": False}
    model = {"name": "test", "provider": binding.agent_protocol or binding.protocols[0], **limits}
    values, origins, warnings = resolve_capabilities(harness, {"agent": model})
    declared = read_parameters(root / "parameters.toml")
    assert all(key.split(".")[0] in declared for key in origins)
    direct = {key: value for key, value in limits.items() if key in declared}
    for key, value in direct.items():
        assert values[key] == value
        assert origins[key] == f"models.agent.{key}"
    if "upstream_api" in declared:
        assert family == "codex"
        assert values["config"]["model_context_window"] == limits["context_window"]
        assert values["config"]["model_auto_compact_token_limit"] == 180000
    if "llm_args_agent" in declared:
        assert family == "tau2"
        assert values["llm_args_agent"]["max_tokens"] == limits["max_output_tokens"]
    if family is None:
        assert not origins
    for key in limits:
        mapped = f"models.agent.{key}" in origins.values()
        unsupported = any(f"{key} is unsupported" in warning for warning in warnings)
        assert unsupported != mapped
    if "reasoning_effort" in declared:
        assert values["reasoning_effort"] == declared["reasoning_effort"].get("default")
    if direct:
        explicit = {key: declared[key].get("default") for key in direct}
        overridden, sources, _ = resolve_capabilities(
            {**harness, "kwargs": explicit}, {"agent": model}
        )
        assert explicit.items() <= overridden.items()
        assert not sources.keys() & explicit.keys()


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
    harness = {
        "agent": "mini-swe-agent",
        "kwargs": {"config": {"agent": {"step_limit": 1000}}, "prompt_template_path": "prompt.j2"},
    }
    assert parameter_warnings(harness) == []
    schema, _ = parameter_schema(harness)
    assert schema["config"]["type"] == "object"
    assert schema["prompt_template_path"]["type"] == "string"


def test_parameter_schema_and_defaults_isolate_mutable_values(tmp_path, monkeypatch):
    from phai_eval.contracts.packages import evaluation_parameters as parameters

    # Partial declarations are valid for parameter-only callers.
    (tmp_path / "phai-harness.toml").write_text('agent="pkg:Agent"')
    path = tmp_path / "parameters.toml"
    path.write_text('[parameters]\ncustom={type="object",default={items=[1]},description="Nested"}')
    harness = {"path": str(tmp_path)}
    read_parameters(path)["custom"]["default"]["items"].clear()
    schema, strict = parameter_schema(harness)
    assert strict and schema["custom"]["default"] == {"items": [1]}
    schema["custom"]["default"]["items"].append(2)
    schema["timeout_multiplier"]["default"] = 7
    defaults = resolve_harness_parameters(harness)
    assert defaults["timeout_multiplier"] == 1
    assert defaults["custom"] == {"items": [1]}
    defaults["custom"]["items"].clear()
    assert resolve_harness_parameters(harness)["custom"] == {"items": [1]}
    assert "custom" not in parameter_schema({})[0]
    assert not parameter_schema({**harness, "agent": "other:Agent"})[1]

    names = parameters.harbor_parameter_names()
    calls = []
    monkeypatch.setattr(parameters, "harbor_parameter_names", lambda: calls.append(1) or names)
    warnings = parameter_warnings({**harness, "kwargs": dict.fromkeys(names, 1)})
    assert len(warnings) == len(names)
    assert calls == [1]


def test_concurrent_manifest_reads_validate_once_and_copy_nested_values(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch

    from phai_eval.contracts.base import file_signature
    from phai_eval.contracts.packages.harness_manifest import HarnessModel, read_harness_manifest

    path = tmp_path / "phai-harness.toml"
    path.write_text('schema_version=1\n[model]\nconnection="openai"\nprotocols=["openai-chat"]\n')
    info = path.stat()
    now = max(info.st_mtime_ns, info.st_ctime_ns) + file_signature.RACY_MARGIN_NS + 1
    monkeypatch.setattr(file_signature, "time_ns", lambda: now)
    with (
        patch.object(HarnessModel, "model_validate", wraps=HarnessModel.model_validate) as validate,
        ThreadPoolExecutor(8) as pool,
    ):
        results = list(pool.map(read_harness_manifest, [path] * 100))
    assert validate.call_count == 1
    for result in results:
        assert result["model"]["protocols"].pop() == "openai-chat"
    assert read_harness_manifest(path)["model"]["protocols"] == ["openai-chat"]


def test_token_limits_follow_sibling_presence_and_same_tick_rewrites(tmp_path, monkeypatch):
    from phai_eval.contracts.base.file_signature import FileSignature
    from phai_eval.contracts.packages.harness_manifest import read_harness_manifest

    def same_tick(info):
        return FileSignature((info.st_dev, info.st_ino, info.st_size, 1, 1), 1)

    monkeypatch.setattr(FileSignature, "from_stat", staticmethod(same_tick))
    path = tmp_path / "phai-harness.toml"
    path.write_text(
        'schema_version=1\nversion="1"\n[model]\nagent_protocol="openai-chat"\n'
        'connection="openai"\nprotocols=["openai-chat"]\n'
    )
    parameters = tmp_path / "parameters.toml"
    limits = "".join(
        f'[parameters.{key}]\ntype="integer"\nnullable=true\ndescription="Limit"\n'
        for key in ("context_window", "max_output_tokens")
    )

    def capabilities():
        return read_harness_manifest(path)["model"].get("capabilities")

    assert capabilities() is None
    parameters.write_text(limits)
    assert capabilities() == "token-limits"
    parameters.write_text(limits.replace("integer", "boolean", 1))
    assert capabilities() is None
    assert read_parameters(parameters)["context_window"]["type"] == "boolean"
    parameters.write_text(limits)
    assert capabilities() == "token-limits"
    parameters.unlink()
    assert capabilities() is None
    path.write_text(path.read_text().replace('version="1"', 'version="2"'))
    assert read_harness_manifest(path)["version"] == "2"
