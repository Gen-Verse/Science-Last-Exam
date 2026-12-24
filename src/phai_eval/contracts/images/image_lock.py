import hashlib
import json
import re

from phai_eval.sdk.primitives import canonical_image as canonical_image

PLATFORM = "linux/amd64"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def canonical_reference(reference):
    """Normalize Docker aliases and implicit latest while retaining explicit tags."""
    if not isinstance(reference, str) or not reference or any(c.isspace() for c in reference):
        raise ValueError("invalid base image reference")
    if "@" in reference:
        raise ValueError("base pin reference must be a floating tag")
    registry, name = canonical_image(reference)
    if registry == "docker.io" and "/" not in name:
        name = "library/" + name
    if not name or name.startswith("/") or name.endswith("/") or "://" in reference:
        raise ValueError("invalid base image reference")
    if ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    return registry + "/" + name


def content_digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def lock_digest(lock):
    return content_digest(
        json.dumps(
            {key: value for key, value in lock.items() if key != "digest"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def validate_lock(lock, inputs=None):
    """Reject changed bytes, input binding, descriptors or unsupported platforms."""
    if (
        type(lock.get("schema")) is not int
        or lock.get("schema") != 1
        or lock.get("platform") != PLATFORM
    ):
        raise ValueError("unsupported image lock schema/platform")
    if lock.get("digest") != lock_digest(lock):
        raise ValueError("image lock digest mismatch")
    if inputs is not None and lock.get("inputs") != inputs:
        raise ValueError("image lock inputs mismatch")
    if "sources" in lock:
        sources = lock["sources"]
        if (
            not isinstance(sources, dict)
            or not sources
            or set(sources) - {"benchmark", "harness", "runtime"}
            or any(not isinstance(v, str) or not v.startswith("phai://") for v in sources.values())
        ):
            raise ValueError("invalid component image lock sources")
    seen = set()
    for image in lock["images"]:
        if image["reference"] in seen:
            raise ValueError("duplicate image lock reference")
        seen.add(image["reference"])
        validate_image(image)
    return lock


def validate_image(image):
    registry, name = canonical_image(image["reference"])
    repository = registry + "/" + name.split("@", 1)[0].split(":", 1)[0]
    if image["repository"] != repository:
        raise ValueError("locked repository differs from authored image origin")
    for field in ("digest", "platform_manifest_digest"):
        if not DIGEST.fullmatch(image[field]):
            raise ValueError("invalid image manifest digest")
    if content_digest(image["top_manifest_raw"].encode()) != image["digest"]:
        raise ValueError("locked top manifest digest mismatch")
    raw = image["manifest_raw"].encode()
    if content_digest(raw) != image["platform_manifest_digest"]:
        raise ValueError("locked manifest digest mismatch")
    top = json.loads(image["top_manifest_raw"])
    if top.get("schemaVersion") != 2:
        raise ValueError("image lock requires schema 2 manifests")
    if "manifests" in top:
        selected = [
            row
            for row in top["manifests"]
            if (
                row.get("platform", {}).get("os") == "linux"
                and row.get("platform", {}).get("architecture") == "amd64"
                and row.get("platform", {}).get("variant", "") in ("", "v1")
            )
        ]
        if (
            len(selected) != 1
            or selected[0]["digest"] != image["platform_manifest_digest"]
            or selected[0]["size"] != len(raw)
        ):
            raise ValueError("locked index does not bind selected linux/amd64 manifest")
    elif image["digest"] != image["platform_manifest_digest"]:
        raise ValueError("single manifest lock has different platform digest")
    manifest = json.loads(raw)
    if manifest.get("schemaVersion") != 2:
        raise ValueError("image lock requires schema 2 manifests")
    if manifest != image["manifest"]:
        raise ValueError("locked manifest differs from raw bytes")
    if manifest["config"] != image["config"] or manifest["layers"] != image["layers"]:
        raise ValueError("locked descriptors differ from manifest")
    for descriptor in [image["config"], *image["layers"]]:
        if (
            not DIGEST.fullmatch(descriptor["digest"])
            or type(descriptor["size"]) is not int
            or descriptor["size"] < 0
        ):
            raise ValueError("invalid image blob descriptor")
