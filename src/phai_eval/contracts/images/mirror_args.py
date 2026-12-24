"""Docker build argument names and pip's HTTP trust scope."""

from urllib.parse import urlsplit

PREFIX = "PHAI_MIRROR_"
TRUSTED_HOST = PREFIX + "PIP_TRUSTED_HOST"


def pip_trusted_hosts(values: dict[str, str]) -> str:
    hosts = set()
    for name, value in values.items():
        if name == PREFIX + "PYPI" or name.startswith((PREFIX + "PYPI_INDEX_", PREFIX + "FILES_")):
            url = urlsplit(value)
            if url.scheme == "http" and url.hostname:
                hosts.add(url.hostname)
    return " ".join(sorted(hosts))
