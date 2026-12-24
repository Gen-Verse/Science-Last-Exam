"""Remove known run secrets before subprocess output becomes a public artifact."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from phai_eval.sdk.constants import MODEL_RELAY_TOKEN_PREFIX

PROVIDER_MESSAGE_LIMIT = 300

_SECRETS = ContextVar("run_log_secrets", default=())
PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy")
BLOCK_SIZE = 65536


def output_secrets(env=None):
    """Capture every role key and the proxy values used by this command."""
    values = dict(_SECRETS.get())
    for key, value in (os.environ if env is None else env).items():
        if key.lower() in PROXY_ENV_KEYS and value:
            values[value.encode()] = b"[PRIVATE_PROXY]"
    return tuple(values.items())


@contextmanager
def redaction_scope(spec, *, secrets=()):
    """Keep credentials in memory only, including during preparation/cleanup."""
    values = dict(output_secrets())
    paths = list(spec.get("model_private_paths", {}).values())
    if spec.get("model_private_path"):
        paths.append(spec["model_private_path"])
    for path in paths:
        try:
            connection = json.loads(Path(path).read_text()) if path else {}
        except (OSError, ValueError):
            continue
        secret = connection.get("api_key") if isinstance(connection, dict) else None
        if isinstance(secret, str) and secret:
            values[secret.encode()] = b"[REDACTED]"
    values.update((value.encode(), b"[REDACTED]") for value in secrets if value)
    token = _SECRETS.set(tuple(values.items()))
    try:
        yield
    finally:
        _SECRETS.reset(token)


class OutputRedactor:
    """Bounded byte matching across chunks, including overlapping secrets.

    A possible match at the end of a chunk stays private until the next chunk
    or EOF. Match masks are computed against original bytes before replacement,
    so replacing one key cannot hide an overlapping key from the matcher.
    """

    def __init__(self, secrets=None):
        self.secrets = output_secrets() if secrets is None else secrets
        self.pending = b""
        self.masked = b""
        self.previous_mask = 0

    def feed(self, block, *, final=False):
        data = self.pending + block
        masked = bytearray(self.masked) + bytearray(len(block))
        cut = len(data)
        for secret, marker in self.secrets:
            code = 2 if marker == b"[PRIVATE_PROXY]" else 1
            start = data.find(secret)
            while start >= 0:
                masked[start : start + len(secret)] = bytes([code]) * len(secret)
                start = data.find(secret, start + 1)
            if not final:
                # Withhold only a suffix that can still become a secret.
                for length in range(1, min(len(data), len(secret) - 1) + 1):
                    if data.endswith(secret[:length]):
                        cut = min(cut, len(data) - length)
        pieces = []
        for match in re.finditer(rb"\x00+|\x01+|\x02+", masked[:cut]):
            code = masked[match.start()]
            if not code:
                pieces.append(data[match.start() : match.end()])
            elif code != self.previous_mask:
                pieces.append(b"[PRIVATE_PROXY]" if code == 2 else b"[REDACTED]")
            self.previous_mask = code
        # Carry the mask along with the bounded raw suffix: a match may have
        # begun in already-emitted bytes. Overlapping matches can cover an
        # arbitrarily long run, but must never make us retain that whole run.
        self.pending, self.masked = data[cut:], bytes(masked[cut:])
        return b"".join(pieces)


def publish_output(source, target, *, secrets=None):
    """Redact staged declared-container logs in bounded blocks before publication."""
    redactor = OutputRedactor(secrets)
    source.seek(0)
    with Path(target).open("wb", buffering=0) as destination:
        while block := source.read(BLOCK_SIZE):
            destination.write(redactor.feed(block))
        destination.write(redactor.feed(b"", final=True))


def diagnostic(source, limit=8192):
    """Read both ends of an already-redacted public log with bounded memory."""
    source.seek(0, os.SEEK_END)
    size = source.tell()
    source.seek(0)
    head = source.read(limit)
    if size <= limit:
        return head.decode(errors="replace")
    source.seek(max(0, size - limit))
    tail = source.read(limit)
    marker = "\n... subprocess output truncated ...\n"
    first = (limit - len(marker)) // 2
    return (
        head.decode(errors="replace")[:first]
        + marker
        + tail.decode(errors="replace")[-(limit - len(marker) - first) :]
    )


def redact_text(text, env=None):
    """Use the same overlap-safe matcher for worker tracebacks and callbacks."""
    data = text if isinstance(text, bytes) else text.encode()
    return OutputRedactor(output_secrets(env)).feed(data, final=True).decode(errors="replace")


def public_provider_message(value, *, secrets=()):
    """Render parsed provider diagnostics through the platform's secret matcher."""
    if not isinstance(value, str) or not value.strip():
        return None
    known = dict(output_secrets())
    credentials = [secret for secret in secrets if isinstance(secret, str) and secret]
    credentials += re.findall(r"(?i)\bBearer\s+([^\s,;\"'<>]+)", value)
    credentials += re.findall(re.escape(MODEL_RELAY_TOKEN_PREFIX) + r"[\w-]+", value)
    # URL paths and arbitrary query names can carry credentials unknown to this Run.
    credentials += re.findall(r"https?://[^\s\"'<>]+", value, flags=re.IGNORECASE)
    known.update((credential.encode(), b"[REDACTED]") for credential in credentials)
    safe = (
        OutputRedactor(tuple(known.items()))
        .feed(value.encode(), final=True)
        .decode(errors="replace")
    )
    return " ".join(safe.split())[:PROVIDER_MESSAGE_LIMIT]
