import re
from urllib.parse import quote, unquote, urlsplit


def pypi_artifact_path(suffix):
    """Use the wheel or sdist filename and PEP 503 project name, independent of host."""
    filename = unquote(suffix.rsplit("/", 1)[-1])
    if filename.endswith(".whl"):
        parts = filename[:-4].split("-")
        if len(parts) not in {5, 6} or any(not part for part in parts):
            return None
        project, version = parts[:2]
    elif filename.endswith((".tar.gz", ".zip")):
        stem = filename[:-7] if filename.endswith(".tar.gz") else filename[:-4]
        project, separator, version = stem.rpartition("-")
        if not separator:
            return None
    else:
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", project):
        return None
    if not re.fullmatch(r"[0-9][A-Za-z0-9.!+_]*", version):
        return None
    project = re.sub(r"[-_.]+", "-", project).lower()
    return "packages/" + project + "/" + quote(version, safe="") + "/" + quote(filename, safe="")


def pinned_artifact_path(artifact):
    """Require a registry artifact's content pin and a routable PyPI filename."""
    digest = artifact.get("hash")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Registry artifacts must be SHA256-pinned")
    path = pypi_artifact_path(urlsplit(artifact.get("url", "")).path)
    if path is None:
        raise ValueError("Expected a recognized PyPI artifact filename")
    return path
