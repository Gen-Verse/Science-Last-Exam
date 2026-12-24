from enum import Enum

BENCHMARK_KINDS = ("harbor", "native")
_HARBOR, _NATIVE = BENCHMARK_KINDS


def benchmark_kind(harness):
    kind = harness if isinstance(harness, str) else harness.get("kind", _HARBOR)
    if kind not in BENCHMARK_KINDS:
        raise ValueError(f"unknown benchmark type: {kind}")
    return kind


def is_native_kind(harness):
    return benchmark_kind(harness) == _NATIVE


class FailureCategory(str, Enum):
    """Host bootstrap imports this module on Python 3.10, which has no ``StrEnum``."""

    SCORED = "scored"
    CALL_FAILURE = "call_failure"
    ENVIRONMENT_FAILURE = "environment_failure"
    GRADER_ERROR = "grader_error"
    PLATFORM_FAILURE = "platform_failure"
    UNSCORED = "unscored"
    SAMPLED = "sampled"

    def __str__(self):
        return self.value


EXECUTION_OUTCOMES = frozenset(
    {
        "completed",
        "agent_timeout",
        "not_attempted",
        "cancelled",
        "unknown",
        FailureCategory.CALL_FAILURE,
        FailureCategory.ENVIRONMENT_FAILURE,
        FailureCategory.GRADER_ERROR,
        FailureCategory.PLATFORM_FAILURE,
    }
)


# The only supported Harbor release; config.Harness accepts only this value.
HARBOR_VERSION = "0.23.0"
MODEL_RELAY_TOKEN_PREFIX = "phai-relay-"

ARTIFACT_REPLAY_CAPABILITY = "artifact_replay"
EVALUATION_CONTAINER_CAPABILITY = "native_evaluation_container"

# Existing score-row categories that prevent a sample from being scored.
INFRA_FAILURE_CATEGORIES = frozenset(
    {
        FailureCategory.CALL_FAILURE,
        FailureCategory.ENVIRONMENT_FAILURE,
        FailureCategory.PLATFORM_FAILURE,
    }
)
RETRYABLE = INFRA_FAILURE_CATEGORIES | {FailureCategory.GRADER_ERROR}

# A sampling Run declares that no verifier runs, so a trial without a reward is
# the Run's product, not a failure (ADR 0060). These categories are neither
# infrastructure evidence nor retryable, and they never enter a score mean.
SAMPLING_CATEGORIES = frozenset({FailureCategory.SAMPLED})

# Native package protocol: allowed strings and their score-row interpretation.
# scorer_error status still takes precedence (e.g. LCB upstream_error).
NATIVE_FAILURE_CATEGORIES = {
    "not_attempted": FailureCategory.UNSCORED,
    "agent_timeout": FailureCategory.UNSCORED,
    "cancelled": FailureCategory.UNSCORED,
    "unknown": FailureCategory.UNSCORED,
    "batch_interrupted": FailureCategory.PLATFORM_FAILURE,
    "upstream_error": FailureCategory.PLATFORM_FAILURE,
    "resources": FailureCategory.ENVIRONMENT_FAILURE,
    "environment": FailureCategory.ENVIRONMENT_FAILURE,
    "scorer": FailureCategory.GRADER_ERROR,
    "judge_failure": FailureCategory.GRADER_ERROR,
    **dict.fromkeys(
        (
            "call_failure",
            "authentication",
            "authorization",
            "rate_limit",
            "model_or_endpoint",
            "provider_http",
            "provider_timeout",
            "provider_tls",
            "provider_transport",
            "provider_response",
        ),
        FailureCategory.CALL_FAILURE,
    ),
}
INFRA_FAILURE_THRESHOLD = 0.5

# Default per-task resources when a .phai omits them.
DEFAULT_CPU_CORES = 4
DEFAULT_MEMORY_MB = 8192
# The build fan-out a Run gets when it declares none (``config_schema.Build.parallel_builds``).
# It lives here, not in config_schema, because the consumers that answer the same question for
# a config written before the field existed include ``shared/node_capacity.run_demand``, which
# host bootstrap imports on an image's own Python with no site-packages: this module is
# stdlib-only, config_schema pulls in pydantic (``tests/ops/bootstrap/test_config.py``).
PARALLEL_BUILDS = 16


# Provider failures; model output/context limits retain upstream scoring semantics.
CALL_FAILURES = frozenset(
    {
        "APIConnectionError",
        "APITimeoutError",
        "Timeout",
        "AuthenticationError",
        "BadRequestError",
        "InternalServerError",
        "BadGatewayError",
        "PermissionDeniedError",
        "RateLimitError",
        "ServiceUnavailableError",
        "ApiError",
        "ApiRateLimitError",
        "ApiUsageLimitError",
        "ApiInternalServerError",
        "ApiOverloadedError",
        "ApiConnectionClosedError",
        "ApiResponseStalledError",
        "UnknownApiError",
        "ApiProviderResourceNotFoundError",
        "AgentAuthenticationError",
        "ModelNotFoundError",
        "NetworkConnectionError",
    }
)
