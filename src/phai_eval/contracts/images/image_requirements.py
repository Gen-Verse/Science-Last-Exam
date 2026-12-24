"""The recipe image requirement record: its format, binding and every projection.

Shared so the client can validate published configs; the publication planner that
produces a record is execution.image_plan.requirements_plan."""

import copy
import re

from phai_eval.contracts.images.image_lock import validate_image

SCHEMA = 1
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_IDENTITY = re.compile(r"[a-f0-9]{64}")


def validate(record):
    try:
        if type(record["schema"]) is not int or record["schema"] != SCHEMA:
            raise ValueError("unsupported image requirements schema")
        keys, bindings = set(), {}
        if not isinstance(record["images"], list) or not isinstance(record["upstream"], list):
            raise ValueError("image requirements must contain image and upstream lists")
        for row in record["images"]:
            key = (row["task_id"], row["component"])
            if key in keys or not all(isinstance(v, str) and v for v in key):
                raise ValueError("duplicate or invalid image requirement component")
            keys.add(key)
            if not _DIGEST.fullmatch(row["manifest_digest"]):
                raise ValueError("invalid image requirement manifest digest")
            if (
                bindings.setdefault(row["identity"], row["manifest_digest"])
                != row["manifest_digest"]
            ):
                raise ValueError("conflicting manifests for image identity")
            if row["kind"] == "derived":
                if not _IDENTITY.fullmatch(row["identity"]):
                    raise ValueError("invalid image requirement identity")
            elif row["kind"] == "prebuilt":
                validate_image(row["entry"])
                if (
                    row["identity"] != row["manifest_digest"]
                    or row["entry"]["platform_manifest_digest"] != row["manifest_digest"]
                ):
                    raise ValueError("prebuilt manifest binding mismatch")
            else:
                raise ValueError("unknown image requirement kind")
        for entry in record["upstream"]:
            validate_image(entry)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid image requirements record") from exc
    return record


def complete(planned, published):
    """Bind each derived identity to the writer's published OCI manifest once."""
    result = copy.deepcopy(planned)
    cache = {}
    for row in result["images"]:
        if row["kind"] != "derived":
            continue
        value = row["identity"]
        if value not in cache:
            cache[value] = published(value)
        receipt = cache[value]
        if receipt["identity"] != value:
            raise ValueError("published identity differs from image requirement")
        row["manifest_digest"] = receipt["manifest_digest"]
    return validate(result)


def project(config, tasks=None, component=None):
    record = validate(config["image_requirements"])
    selected = (
        None
        if tasks is None
        else {(t[0] if isinstance(t, tuple) else t).partition("#")[0] for t in tasks}
    )
    return {
        **copy.deepcopy(record),
        "images": [
            copy.deepcopy(r)
            for r in record["images"]
            if (selected is None or r["task_id"] == "evaluation" or r["task_id"] in selected)
            and (
                component is None
                or r["component"] == component
                or r["component"].startswith(component + ":")
            )
        ],
    }


def identities(config, tasks=None, component=None):
    return [
        {k: r[k] for k in ("task_id", "component", "identity", "manifest_digest")}
        for r in project(config, tasks, component)["images"]
        if r["kind"] == "derived"
    ]


def upstream_entries(config):
    return copy.deepcopy(validate(config["image_requirements"])["upstream"])


def worker_settings(config, tasks=None):
    record = project(config, tasks)
    return {
        "image_requirements": record,
        "image_lock": record["upstream"],
        "base_image_references": [],
        "base_image_pins": {},
    }


def component(config, task_id, name):
    rows = project(config, [task_id], name)["images"]
    return next((row for row in rows if row["component"] == name), None)


def status(config):
    return "recorded" if "image_requirements" in config else "legacy"


def planned_identities(planned):
    """Derived work to reuse or build before a plan has manifest bindings."""
    return [
        {k: row[k] for k in ("task_id", "component", "identity")}
        for row in planned["images"]
        if row["kind"] == "derived"
    ]
