import subprocess
import sys
from importlib import import_module
from pathlib import Path


def test_stdlib_imports():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-S",
            "-c",
            """
import sys
sys.path.insert(0, "src")
import phai_eval
import phai_eval.sdk.wire_codec
from phai_eval.sdk import (
    atomic, constants, harness_version, metric_samples,
    exchanges, progress, model_outage, chat_stream, stream_timing, receipt_samples
)
forbidden = ("phai_relay", "phai_eval.contracts", "phai_eval.metrics", "pydantic")
assert not any(name.startswith(forbidden) for name in sys.modules)
""",
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
    )


def test_frozen_harness_exports():
    exports = (
        ("phai_relay.execution.atomic", "phai_eval.sdk.atomic", "atomic_json"),
        ("phai_relay.constants", "phai_eval.sdk.constants", "NATIVE_FAILURE_CATEGORIES"),
        ("phai_relay.shared.harness_version", "phai_eval.sdk.harness_version", "package_version"),
        ("phai_relay.shared.metric_samples", "phai_eval.sdk.metric_samples", "validate_samples"),
        ("phai_relay.execution.harness.exchanges", "phai_eval.sdk.exchanges", "ExchangeRecorder"),
        ("phai_relay.execution.harness.progress", "phai_eval.sdk.progress", "ProgressWriter"),
        ("phai_relay.execution.harness.model_outage", "phai_eval.sdk.model_outage", "OutageHold"),
        ("phai_relay.execution.chat_stream", "phai_eval.sdk.chat_stream", "SSEDecoder"),
        (
            "phai_relay.execution.harness.chat_sse",
            "phai_eval.sdk.chat_sse",
            "ChatCompletionAssembler",
        ),
        (
            "phai_relay.execution.harness.exchange_transport",
            "phai_eval.sdk.exchange_transport",
            "RecordingTransport",
        ),
        ("phai_relay.execution.primitives", "phai_eval.sdk.primitives", "read_regular_json"),
        ("phai_relay.execution.model_relay_hooks", "phai_eval.sdk.hooks", "HookRejected"),
        (
            "phai_relay.execution.harbor.mini_swe_agent",
            "phai_eval.sdk.mini_swe_pins",
            "MiniSweInstallPins",
        ),
    )
    for path, module, name in exports:
        old = import_module(path)
        new = import_module(module)
        assert getattr(old, name) is getattr(new, name), path


def test_progress_writer_uses_patched_export(monkeypatch, tmp_path):
    from phai_eval.sdk.progress import ProgressWriter
    from phai_relay.execution.harness import progress

    writes = []
    monkeypatch.setattr(progress, "atomic_json", lambda path, value: writes.append(value))
    with ProgressWriter(tmp_path / "progress.json", lambda: len(writes)):
        pass
    assert writes == [0, 1]


def test_standalone_version(monkeypatch):
    from phai_eval.sdk import harness_version

    def installed(distribution):
        if distribution == "science-last-exam":
            return "1.2.3"
        raise harness_version.metadata.PackageNotFoundError(distribution)

    monkeypatch.setattr(harness_version.metadata, "version", installed)
    assert harness_version.package_version() == "1.2.3"
