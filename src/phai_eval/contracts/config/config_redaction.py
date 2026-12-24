"""Secret-safe receipt rendering separate from executable override values."""

import re
from copy import deepcopy
from urllib.parse import parse_qsl, urlsplit

from phai_eval.contracts.models.model_routing import model_url_key

_REDACTED = "[REDACTED]"
_CREDENTIAL_REFERENCES = {"AUTH_ENV", "APP_SECRET_ENV"}
_URL_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>()]+")
_BEARER_PREFIX = re.compile(r"(?i)^bearer\s+(\S+)")


def _secret_key(path):
    raw = path.rsplit(".", 1)[-1].upper()
    if raw in _CREDENTIAL_REFERENCES:
        return False
    key = raw.replace("-", "_")
    return any(
        marker in key
        for marker in (
            "API_KEY",
            "APIKEY",
            "TOKEN",
            "SECRET",
            "PASSWORD",
            "PASSWD",
            "CREDENTIAL",
            "COOKIE",
            "AUTH",
            "PRIVATE_KEY",
        )
    ) or (".ENV." in f".{path.upper()}." and key.endswith("_KEY"))


def _is_credential_query_key(key):
    return key.upper().replace("-", "_") == "KEY" or _secret_key(key)


def _url_credential_values(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return []
    if not parsed.scheme or not parsed.netloc:
        return []
    found = []
    if parsed.password:
        found.append(parsed.password)
    for key, item in parse_qsl(parsed.query):
        if item and _is_credential_query_key(key):
            found.append(item)
    return found


def _url_has_credentials(url, *, require_password=False):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return not require_password
    if not parsed.scheme or not parsed.netloc:
        return False
    has_query = any(_is_credential_query_key(key) for key, _ in parse_qsl(parsed.query))
    has_userinfo = parsed.password is not None if require_password else parsed.username is not None
    return has_userinfo or has_query


def _secret_strings(secrets):
    normalized = []
    for secret in secrets:
        if isinstance(secret, (tuple, list)):
            secret = secret[0]
        if isinstance(secret, bytes):
            secret = secret.decode(errors="replace")
        if isinstance(secret, str) and len(secret) >= 8:
            normalized.append(secret)
    return sorted(dict.fromkeys(normalized), key=len, reverse=True)


def redact(value, secrets=(), *, _path="", _sensitive=False):
    """Redact secret keys, credential-bearing URLs, and known secret substrings."""
    if not _path:
        secrets = tuple(secrets) + tuple(_known_secrets(value))
    secrets = _secret_strings(secrets)
    sensitive = _sensitive or _secret_key(_path)
    if isinstance(value, dict):
        if _path.rsplit(".", 1)[-1] == "_sources" and not sensitive:
            # Keys name configuration fields, not credentials. Preserve only
            # the two fixed recipe-baseline labels; arbitrary strings still mask.
            return {
                key: source
                if isinstance(source, str) and source in {"recipe", "package"}
                else redact(source, secrets, _path=f"{_path}.{key}")
                for key, source in value.items()
            }
        # Pin records and resolved leaves carry their semantic key separately.
        raw_path = value.get("path")
        path = raw_path if isinstance(raw_path, str) else _path
        if "value" in value and "source" in value:
            return {
                k: redact(v, secrets, _path=path if k == "value" else str(k))
                for k, v in value.items()
            }
        return {
            k: redact(
                v,
                secrets,
                _path=path
                if k in {"requested", "applied", "recipe", "effective"}
                else f"{_path}.{k}".strip("."),
                _sensitive=sensitive,
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets, _path=_path, _sensitive=sensitive) for v in value]
    if isinstance(value, str):
        leaf = _path.rsplit(".", 1)[-1]
        if sensitive and leaf.upper() not in _CREDENTIAL_REFERENCES:
            return _REDACTED
        if model_url_key(leaf) and _url_has_credentials(value, require_password=False):
            return _REDACTED
        if "://" in value:
            if _URL_PATTERN.fullmatch(value) and _url_has_credentials(value, require_password=True):
                return _REDACTED
            value = _URL_PATTERN.sub(
                lambda m: _REDACTED
                if _url_has_credentials(m.group(0), require_password=True)
                else m.group(0),
                value,
            )
        for secret in secrets:
            if secret:
                value = value.replace(str(secret), _REDACTED)
    return deepcopy(value)


def _known_secrets(value, path="", sensitive=False):
    if path.rsplit(".", 1)[-1].upper() in _CREDENTIAL_REFERENCES:
        return []
    sensitive = sensitive or _secret_key(path)
    if isinstance(value, dict):
        return [
            secret
            for key, item in value.items()
            for secret in _known_secrets(item, f"{path}.{key}", sensitive)
        ]
    if isinstance(value, (list, tuple)):
        return [secret for item in value for secret in _known_secrets(item, path, sensitive)]
    if isinstance(value, str) and value != _REDACTED:
        found = []
        if sensitive and len(value) >= 8:
            found.append(value)
            match = _BEARER_PREFIX.match(value.strip())
            if match and len(match.group(1)) >= 8 and match.group(1) != _REDACTED:
                found.append(match.group(1))
        if "://" in value:
            for url in _URL_PATTERN.findall(value):
                for credential in _url_credential_values(url):
                    if len(credential) >= 8 and credential != _REDACTED:
                        found.append(credential)
        return found
    return []


def sanitize_request(value, secrets=(), *, path=""):
    """Preserve execution options and auth_env references; scrub owned credentials.

    Receipt masking recognizes additional secret names while retaining numeric
    options, lifecycle flags, and auth_env variable references.
    """
    known = _secret_strings(secrets)
    if path in {"metadata.effective_config", "metadata.effective_recipe_values"}:
        return redact(value, known)
    key = path.rsplit(".", 1)[-1].upper()
    owned_secret = key in {"API_KEY", "OPENAI_API_KEY"} or (
        ".ENV." in f".{path.upper()}." and (key.endswith("_KEY") or _secret_key(path))
    )
    if owned_secret and isinstance(value, str):
        return _REDACTED
    if isinstance(value, dict):
        return {
            k: sanitize_request(v, known, path=f"{path}.{k}".strip(".")) for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_request(v, known, path=path) for v in value]
    if isinstance(value, str):
        if model_url_key(key):
            return redact(value, known, _path=path)
        for secret in known:
            value = value.replace(secret, _REDACTED)
    return deepcopy(value)
