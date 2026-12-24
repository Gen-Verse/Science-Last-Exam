"""Read TOML before installation, using the pinned interpreter on Python 3.10."""

import json
import subprocess

try:
    import tomllib
except ImportError:  # Python 3.10 bootstrap; releases already require a pinned Python 3.12.
    tomllib = None


def loads(text, *, python=None):
    """Use stdlib TOML locally or in the release's explicit install interpreter."""
    if tomllib is not None:
        return tomllib.loads(text)
    if python is None:
        raise ValueError("TOML requires the release install interpreter on Python 3.10")
    result = subprocess.run(
        [python, '-B', '-I', '-S', '-c',
         'import json,sys,tomllib;json.dump(tomllib.loads(sys.stdin.read()),sys.stdout)'],
        input=text, text=True, capture_output=True, check=True,
    )  # fmt: skip
    return json.loads(result.stdout)
