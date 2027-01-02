"""Interpret failure receipts once, independently of score-row presentation."""

import json
from math import isfinite
from typing import NamedTuple

from phai_eval.contracts.base.benchmark_types import is_legacy_math, is_native
from phai_eval.contracts.config.run_modes import is_rollout
from phai_eval.contracts.packages.trial_status import (
    agent_did_not_start,
    all_upstream_requests_blocked,
    blocked_upstream_requests,
    last_upstream_failure_blocked,
)
from phai_eval.metrics.evidence_scanner import relay_evidence_check
from phai_eval.metrics.grader_errors import is_grader_error, is_judge_error
from phai_eval.metrics.stream_speed import is_slow_stream_timeout
from phai_eval.sdk.constants import CALL_FAILURES, NATIVE_FAILURE_CATEGORIES
from phai_eval.sdk.constants import FailureCategory as Category
from phai_eval.sdk.rewards import verifier_rewards


def number(value):
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def receipt_reward(receipt, metrics=None):
    """Select the declared primary, preserving legacy Harbor/math fallback semantics."""
    if is_native(receipt):
        return number(receipt.get("score"))
    rewards = verifier_rewards(receipt)
    if metrics is not None and not is_legacy_math(receipt.get("kind")):
        value = number(rewards.get(metrics.get("primary", "reward")))
        return value if value is not None and isfinite(value) else None
    value = number(rewards.get("reward"))
    return value if value is not None else number(receipt.get("reward"))


# Harness exceptions expose transport/protocol categories in diagnostics.
_MODEL_CALL_CATEGORIES = frozenset(
    {
        "call_failure",
        "transport_error",
        "http_error",
        "connect_timeout",
        "read_timeout",
        "open_timeout",
        "timeout_unknown_phase",
        "incomplete_response",
        "invalid_response",
    }
)


def _model_call_failed(receipt):
    exception = (receipt.get("result") or {}).get("exception_info") or {}
    diagnostics = exception.get("diagnostics")
    if isinstance(diagnostics, dict) and isinstance(diagnostics.get("category"), str):
        return diagnostics["category"] in _MODEL_CALL_CATEGORIES
    # Compatibility with receipts written before structured diagnostics.
    message = exception.get("exception_message")
    if isinstance(message, str) and message.startswith("Model request failed: "):
        try:
            diagnostics = json.loads(message.removeprefix("Model request failed: "))
        except ValueError:
            diagnostics = None
    return any(
        isinstance(value, dict)
        and any(
            value.get(key) in _MODEL_CALL_CATEGORIES
            for key in keys
            if isinstance(value.get(key), str)
        )
        for value, keys in (
            (receipt, ("failure_category",)),
            (exception, ("category", "failure_category")),
            (diagnostics, ("category", "failure_category")),
            (receipt.get("error"), ("category", "failure_category")),
        )
    )


def _connection_failure(receipt):
    relays = [("agent", receipt.get("model_relay") or {})]
    return next(
        ((role, relay) for role, relay in relays if relay.get("connection_failure")), (None, {})
    )


def _controller_failure(receipt):
    context = (receipt.get("result") or {}).get("agent_result") or {}
    failure = (context.get("metadata") or {}).get("controller_failure")
    return failure if isinstance(failure, dict) else {}


# The cause of a trial the relay evidence rule took away from `scored`: the
# failure is the pair the scanner found, not the agent exception the receipt ends
# on, which is a consequence of it (ADR 0061).
EVIDENCE_CAUSE = {
    "role": "model_relay",
    "exception_type": "infra_pollution",
    "message": "relay evidence: upstream failures with agent exception",
}


def _cause(receipt, category, *, polluted=False, oom=None):
    if polluted:
        return dict(EVIDENCE_CAUSE)
    if oom is not None:
        return oom
    # Replay's formal verifier result can accompany a generation startup fault.
    # Retain the exception from the stage that supplied that infrastructure evidence.
    stages = (receipt.get("generation"), receipt.get("replay"))
    if category != Category.SCORED and not receipt.get("failed_phase"):
        receipt = next(
            (
                stage
                for stage in stages
                if stage and (agent_did_not_start(stage) or _connection_failure(stage)[1])
            ),
            receipt,
        )
    exception = (receipt.get("result") or {}).get("exception_info") or {}
    error = receipt.get("error")
    controller = _controller_failure(receipt)
    details = error if isinstance(error, dict) else {}
    primary = controller or (details if category == Category.PLATFORM_FAILURE else {})
    relay_role, relay = _connection_failure(receipt)
    if category == Category.GRADER_ERROR and is_judge_error(receipt):
        relay_role, relay = "judge", receipt["judge_relay"]
    role = next(
        (
            value
            for value in (
                "judge" if relay_role == "judge" else None,
                "controller" if controller else primary.get("role"),
                receipt.get("role"),
                details.get("role"),
                receipt.get("failure_role"),
                exception.get("role"),
                relay_role,
                "verifier" if category == Category.GRADER_ERROR else None,
                "platform"
                if category == Category.PLATFORM_FAILURE
                or receipt.get("stage") == "build"
                or receipt.get("failed_phase") == "environment_setup"
                else None,
                "agent" if exception or receipt.get("agent_exception_type") else None,
            )
            if value
        ),
        None,
    )
    message = (
        primary.get("message")
        or exception.get("exception_message")
        or details.get("message")
        or (error if isinstance(error, str) else None)
    )
    at = next(
        (
            value
            for value in (
                primary.get("at"),
                relay.get("connection_failure_at"),
                exception.get("occurred_at"),
                exception.get("exception_time"),
                details.get("at"),
                receipt.get("call_time"),
                receipt.get("failure_time"),
                receipt.get("failed_at"),
            )
            if value is not None
        ),
        None,
    )
    return {
        key: value
        for key, value in {
            "role": role,
            "exception_type": primary.get("type")
            or exception.get("exception_type")
            or details.get("type")
            or receipt.get("error_type")
            or receipt.get("agent_exception_type"),
            "message": message[:500] if isinstance(message, str) else None,
            "at": at,
        }.items()
        if value is not None
    }


def _oom_cause(receipt, *, require_exit):
    # Only the final attempt and its paired replay stages can invalidate this reward.
    # Exit 137 alone can also mean an explicit SIGKILL.
    for stage in (receipt, receipt.get("generation"), receipt.get("replay")):
        if not isinstance(stage, dict):
            continue
        services = stage.get("service_summary")
        if not isinstance(services, list):
            continue
        for service in services:
            if not isinstance(service, dict):
                continue
            state = service.get("state", {})
            if not isinstance(state, dict):
                continue
            flag = state.get("OOMKilled", state.get("oom_killed", service.get("oom_killed")))
            if flag is not True or (require_exit and state.get("Status") not in ("exited", "dead")):
                continue
            name = service.get("service") or "unknown"
            environment = service.get("environment") or "unknown"
            role = (
                "verifier" if environment == "tests" else "agent" if name == "main" else "service"
            )
            return {
                "role": role,
                "exception_type": "container_oom",
                "message": f"Out-of-memory kill in container {name} ({environment})"[:500],
            }
    return None


class Assessment(NamedTuple):
    category: Category
    cause: dict
    original_reward: float | None


def assess(receipt, *, metrics=None, mode=None) -> Assessment:
    """First matching rule wins; explicit infrastructure evidence outranks reward.

    Native status owns its protocol semantics. Legacy math keeps its historical
    category fallback; Harbor retains its original rule order after D1 evidence.
    Missing relay evidence never implies that an agent failed to start.

    The relay evidence rule (ADR 0061) sits with the other infrastructure rules,
    so it outranks a reward wherever one exists: a would-be ``scored`` trial, a
    grader error carrying a reward, and the legacy scored path alike. The
    slow-stream timeout rule sits beside it and outranks a reward for the same
    reason (``registry/stream_speed.py``): a trial the clock ended below the
    stream-speed floor was graded on interrupted work.

    ``mode`` is the Run's declared purpose. A rollout Run runs no verifier, so
    its trials carry no reward to classify and a trial without infrastructure
    evidence is the Run's product rather than a failed evaluation (ADR 0060).
    The declaration, not the receipt, decides this: a reward that reaches the
    receipt anyway does not make a sampling trial scored. The rule sits last, so
    every infrastructure rule still outranks it.
    """
    native = is_native(receipt)
    legacy = is_legacy_math(receipt.get("kind")) or (
        not receipt.get("kind") and metrics is None and bool(receipt.get("failure_category"))
    )
    status = receipt.get("native_status")
    failure = receipt.get("failure_category")
    exception_info = (receipt.get("result") or {}).get("exception_info")
    exception = (exception_info or {}).get("exception_type")
    # A sampling Run runs no verifier, so no verifier-derived evidence classifies
    # its trials: no reward, no verifier status, no grader error (ADR 0060). A
    # service-reward task whose file is missing is not a grader failure there --
    # nothing was asking for a grade.
    rollout = is_rollout({"mode": mode})
    verifier = None if rollout else (receipt.get("verifier_outcome") or {}).get("status")
    original_reward = receipt_reward(receipt, metrics)
    reward = None if rollout else original_reward
    grader_error = not rollout and (
        receipt.get("grader_error") is True or is_grader_error(receipt, None if legacy else metrics)
    )
    # Validation rejects unknown current package output. Historical unknown
    # categories are visible as platform failures rather than guessed call faults.
    native_failure = (
        NATIVE_FAILURE_CATEGORIES.get(failure, Category.PLATFORM_FAILURE)
        if failure
        else Category.CALL_FAILURE
    )
    # A provider that refuses on payment or credentials ends the trial whatever
    # state the agent had reached, so a verifier reward measures the interrupted
    # work rather than the model. One such answer only shows that when it also
    # denied every request, or the agent stopped while it was still the last
    # answer the provider gave. An agent that rode out a block and finished has
    # no exception and keeps its score. Native packages share one run-scoped
    # relay, so its counters describe the Run, not this task.
    blocked_upstream = (
        not native
        and blocked_upstream_requests(receipt) > 0
        and (
            all_upstream_requests_blocked(receipt)
            or _model_call_failed(receipt)
            or exception in CALL_FAILURES
            or (bool(exception) and last_upstream_failure_blocked(receipt))
        )
    )
    # The same pair the evidence scanner reports: the relay recorded upstream
    # failures and the agent then ended on an exception, so a verifier reward
    # measures an interrupted run rather than the model (ADR 0061). It is the
    # general form of the block above, which needs a billing or credential
    # refusal; here any upstream failure counts, and the agent's exception is
    # what shows the trial did not ride it out. `relay_evidence_check` excludes
    # native packages for the same reason the block does.
    evidence_rule = (
        reward is not None and bool(relay_evidence_check(receipt)),
        Category.CALL_FAILURE,
    )
    # The timeout half of the same argument. A trial the clock ended whose stream
    # never reached the speed floor spent its budget on the transport, so a
    # verifier reward -- Harbor grades the interrupted workspace and often writes
    # 0.0 -- measures that, not the model. Unlike the rule above this needs no
    # reward: a timeout at a measured 40 tok/s is infrastructure's whether or not
    # a grade followed. Healthy or missing timing leaves the remaining rules
    # to determine the category.
    stream_rule = (is_slow_stream_timeout(receipt), Category.CALL_FAILURE)
    # Docker also flags a killed child that the agent recovered from. Rollouts
    # expect no reward, and a timeout alone can still leave a valid partial score.
    verifier_failed = grader_error or verifier in ("failed", "unknown")
    agent_exception = receipt.get("agent_exception_type")
    interrupted = (
        (reward is None and not rollout)
        or verifier_failed
        or exception_info is not None
        or bool(agent_exception)
        or (rollout and receipt.get("status") == "failed")
    )
    oom = None
    if not native and not legacy and interrupted:
        require_exit = (
            reward is not None
            and reward > 0
            and not verifier_failed
            and (exception or agent_exception) == "AgentTimeoutError"
            and agent_exception in (None, "AgentTimeoutError")
        )
        oom = _oom_cause(receipt, require_exit=require_exit)
    oom_rule = (oom is not None, Category.ENVIRONMENT_FAILURE)
    rules = (
        (bool(_controller_failure(receipt)), Category.ENVIRONMENT_FAILURE),
        (failure == "platform_failure", Category.PLATFORM_FAILURE),
        (bool(receipt.get("failed_phase")), Category.ENVIRONMENT_FAILURE),
        (bool(_connection_failure(receipt)[1]), Category.CALL_FAILURE),
        (blocked_upstream, Category.CALL_FAILURE),
        evidence_rule,
        stream_rule,
        oom_rule,
        (agent_did_not_start(receipt), Category.ENVIRONMENT_FAILURE),
        (native and status == "scored", Category.SCORED),
        (native and status == "scorer_error", Category.GRADER_ERROR),
        (
            native and status == "infra_error",
            native_failure,
        ),
        (native, Category.PLATFORM_FAILURE),
        (legacy and reward is not None and not grader_error, Category.SCORED),
        (legacy and failure == "scorer", Category.GRADER_ERROR),
        (legacy and failure == "resources", Category.ENVIRONMENT_FAILURE),
        (legacy, Category.CALL_FAILURE),
        (grader_error, Category.GRADER_ERROR),
        (reward is not None, Category.SCORED),
        (
            receipt.get("stage") == "build" or receipt.get("status") == "cached_failure",
            Category.ENVIRONMENT_FAILURE,
        ),
        (exception == "AssetMountError", Category.ENVIRONMENT_FAILURE),
        (verifier == "failed" or (verifier == "unknown" and not exception), Category.GRADER_ERROR),
        (failure == "call_failure", Category.CALL_FAILURE),
        (receipt.get("error_type") == "GenerationProcessError", Category.ENVIRONMENT_FAILURE),
        (receipt.get("failure_scope") == "run", Category.PLATFORM_FAILURE),
        (_model_call_failed(receipt) or exception in CALL_FAILURES, Category.CALL_FAILURE),
        # Older wrappers left only this redacted signature when a trial already existed.
        (
            receipt.get("stage") == "execute"
            and receipt.get("status") == "failed"
            and receipt.get("error_type") == "FileExistsError"
            and receipt.get("error") == "Runtime operation failed; inspect private worker logs"
            and receipt.get("result") is None
            and original_reward is None,
            Category.PLATFORM_FAILURE,
        ),
        (rollout, Category.SAMPLED),
        (True, Category.UNSCORED),
    )
    matched = next(rule for rule in rules if rule[0])
    cause = _cause(
        receipt,
        matched[1],
        polluted=matched is evidence_rule,
        oom=oom if matched is oom_rule else None,
    )
    return Assessment(matched[1], cause, original_reward)
