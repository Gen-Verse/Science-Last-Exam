"""Harness-facing metric samples. Returned samples are independent of the writer."""

from copy import deepcopy

from phai_eval.sdk.receipt_samples import execution_outcome as execution_outcome
from phai_eval.sdk.receipt_samples import normalize_samples as normalize_samples
from phai_eval.sdk.rewards import scalar as scalar
from phai_eval.sdk.rewards import verifier_rewards as verifier_rewards
from phai_eval.sdk.sample_schema import check_samples
from phai_eval.sdk.sample_schema import sample_failure as sample_failure


def validate_samples(samples, expected=None):
    check_samples(samples, expected)
    return deepcopy(samples)
