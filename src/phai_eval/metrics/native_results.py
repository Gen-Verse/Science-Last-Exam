import math

from phai_eval.contracts.scoring.headline import validate_headline, validate_headline_evidence
from phai_eval.metrics.receipt_policy import assess
from phai_eval.sdk.constants import NATIVE_FAILURE_CATEGORIES
from phai_eval.sdk.progress import terminal_result as terminal_result
from phai_eval.sdk.sample_schema import check_samples, sample_failure

# Platform metadata attached outside package result documents; archive
# corroboration strips these envelope keys when matching score/status rows.
NATIVE_ENVELOPE_KEYS = frozenset({"platform_release_tag", "stream_timing"})


def validate_results(document, selected, *, headline=None):
    """Require one terminal result per selected ID; infrastructure never scores zero."""
    rows = document["results"]
    if headline is not None:
        headline = validate_headline(headline)
    ids = [row["task_id"] for row in rows]
    if len(set(ids)) != len(ids) or set(ids) != set(selected):
        raise ValueError("native result IDs differ from selected input")
    version = document.get("result_schema_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported result_schema_version")
    if version == 2:
        for row in rows:
            if row.get("status") is not None and row["status"] not in {
                "scored",
                "infra_error",
                "scorer_error",
            }:
                raise ValueError("native result is not terminal")
            check_samples(row.get("samples"))
        return rows
    for row in rows:
        if row["status"] not in {"scored", "infra_error", "scorer_error"}:
            raise ValueError("native result is not terminal")
        failure = row.get("failure_category")
        if failure is not None and (
            not isinstance(failure, str) or failure not in NATIVE_FAILURE_CATEGORIES
        ):
            raise ValueError("unknown native failure_category")
        score = row.get("score")
        if row["status"] == "scored":
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not math.isfinite(score)
            ):
                raise ValueError("native scored result requires a finite numeric score")
        elif score is not None:
            raise ValueError("native infrastructure/scorer failure cannot have a score")
        elif not row.get("failure_category"):
            raise ValueError("native failure requires a failure_category")
        if headline is not None and assess(result_receipt(row)).category == "scored":
            validate_headline_evidence(row.get("native_metrics"), headline, row.get("subset"))
    return rows


def result_receipt(row):
    """Retain unattempted evidence without marking it completed or model-failed."""
    if row.get("result_schema_version") == 2 and "status" not in row:
        failure = next(
            (category for sample in row["samples"] if (category := sample_failure(sample))),
            None,
        )
        if failure is None and (
            not row["samples"] or any(sample["status"] == "unscored" for sample in row["samples"])
        ):
            failure = "unknown"
        row = {
            **row,
            "status": "infra_error" if failure else "scored",
            **({"failure_category": failure} if failure else {}),
        }
    status = "success" if row["status"] == "scored" else "failed"
    if row.get("failure_category") == "not_attempted":
        status = "not_attempted"
    return {
        **row,
        "kind": "native",
        "native_status": row["status"],
        "status": status,
        "reward": row.get("score"),
    }
