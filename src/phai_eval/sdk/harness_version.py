"""Read a package's identity from its shipped declaration, without build metadata."""

from importlib import metadata
from pathlib import Path


def package_version(module_file=None):
    """Find the nearest manifest in a source snapshot or an installed package.

    Wheels carry the original manifest inside their import package. Flat agents
    pass their runtime module's file so separately installed packages cannot
    collide on a site-packages-level manifest.
    """
    if module_file is None:
        for distribution in ("science-last-exam", "phai-eval"):
            try:
                return metadata.version(distribution)
            except metadata.PackageNotFoundError:
                continue
        return "unknown (not installed)"

    try:
        import tomllib
    except ImportError:  # Python 3.10 has no stdlib TOML parser.
        import tomli as tomllib

    for directory in Path(module_file).resolve().parents:
        declaration = directory / "phai-harness.toml"
        if declaration.is_file():
            version = tomllib.loads(declaration.read_text())["version"]
            if not isinstance(version, str) or not version:
                raise ValueError(f"{declaration}: expected a nonempty version string")
            return version
    raise FileNotFoundError(f"No phai-harness.toml for {module_file}")
