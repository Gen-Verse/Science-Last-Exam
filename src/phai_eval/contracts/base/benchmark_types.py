"""Dependency-free registry for Harbor tasks and native packages."""

from dataclasses import dataclass

from phai_eval.sdk.constants import BENCHMARK_KINDS, benchmark_kind, is_native_kind

MATH_MIGRATION_ERROR = (
    'kind = "math" was removed in phai-relay 0.5.0. Use the native math package: '
    'replace [harness] with path = "/path/to/harnesses/math" '
    '(kind = "native" is read from phai-harness.toml). Convert the benchmark JSONL '
    "to tasks.json with harnesses/math/scripts/convert_dataset.py, or use an updated "
    "math25/math700 recipe. Custom scorer/entrypoint is no longer supported; copy "
    "harnesses/math to customize scoring. Existing Run scores remain readable."
)


def is_legacy_math(kind):
    return kind == "math"


def reject_removed_kind(kind):
    """Reject obsolete execution declarations before input or model operations."""
    if is_legacy_math(kind):
        raise ValueError(MATH_MIGRATION_ERROR)


@dataclass(frozen=True)
class BenchmarkType:
    package: bool = False

    @property
    def task(self):
        """Task name used to select the worker stage."""
        return "native" if self.package else "execute"


TYPES = {kind: BenchmarkType(package=is_native_kind(kind)) for kind in BENCHMARK_KINDS}


def benchmark_type(harness):
    """Resolve a declaration or type name; reject unknown types explicitly."""
    return TYPES[benchmark_kind(harness)]


def is_native(receipt):
    """Use the benchmark registry while retaining historical unknown/removed kinds.

    Lives here rather than with the classifier because both the classifier and
    the evidence scanner ask it, and the scanner is what the classifier reads
    (ADR 0061).
    """
    kind = receipt.get("kind")
    if not isinstance(kind, str):
        return False
    try:
        return benchmark_type(kind).package
    except ValueError:
        return False


def task_type(stage):
    """Resolve the benchmark type from the execution stage."""
    return next((item for item in TYPES.values() if item.task == stage), None)
