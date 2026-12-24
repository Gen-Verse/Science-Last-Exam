"""Classify Run purpose without coupling lifecycle code to evaluation readers."""

from phai_eval.contracts.base.benchmark_types import benchmark_type


def is_build_only(config):
    """Whether a Run prepares caches without evaluating tasks."""
    return config.get("mode") == "build_only"


def is_rollout(config):
    """Whether a Run samples trajectories for training instead of evaluating (ADR 0060)."""
    return config.get("mode") == "rollout"


RUN_MODES = ("evaluation", "build_only", "rollout")


def run_mode(config):
    """The public mode label of a Run: one of ``RUN_MODES``."""
    if is_build_only(config):
        return "build_only"
    return "rollout" if is_rollout(config) else "evaluation"


def image_mode(config):
    """How a Run obtains its images: ``consume``, ``none`` or ``build``.

    A Run with recorded image requirements only loads published images. A native
    package that declares no evaluation container uses no image. Every other Run
    builds missing images where it runs, if that node may build.
    """
    if "image_requirements" in config:
        return "consume"
    harness = config.get("harness", {})
    if benchmark_type(harness).package and not (harness.get("evaluation") or {}).get("container"):
        return "none"
    return "build"


def requires_builder(config):
    """Whether only a node that may build images can run this Run.

    A ``build``-mode Run that carries a release's image lock loads the locked
    images where building is not allowed, so only a lockless one needs a builder.
    """
    return is_build_only(config) or (image_mode(config) == "build" and not config.get("image_lock"))
