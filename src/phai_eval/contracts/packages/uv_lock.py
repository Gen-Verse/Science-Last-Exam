from phai_eval.contracts.base import toml_document
from phai_eval.contracts.packages.artifacts import pinned_artifact_path


def validate_frozen_artifacts(project):
    """Require pinned registry artifacts with standard PyPI filenames."""
    document = toml_document.loads((project / "uv.lock").read_text())
    for package in document.get("package", []):
        if package.get("source", {}).get("registry") is None:
            continue
        for artifact in _artifacts(package):
            try:
                pinned_artifact_path(artifact)
            except ValueError as exc:
                raise ValueError(
                    f"uv.lock package {package.get('name', '<unnamed>')!r}, "
                    f"artifact {artifact.get('url', '<missing URL>')!r}: {exc}. "
                    "Regenerate uv.lock against official PyPI with "
                    "uv lock --default-index https://pypi.org/simple --refresh"
                ) from exc


def _artifacts(package):
    return ([package["sdist"]] if "sdist" in package else []) + package.get("wheels", [])
