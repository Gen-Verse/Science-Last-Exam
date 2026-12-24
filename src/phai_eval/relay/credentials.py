"""One run's credentials and the matching rules used by all its writers."""

import json
from threading import RLock

from phai_eval.contracts.config.credentials import Credentials
from phai_eval.sdk.redaction import OutputRedactor, output_secrets


class CredentialAndRedactionSource:
    """Register before returning even when another thread is publishing logs."""

    def __init__(self, credentials: Credentials | None = None):
        self.credentials = credentials or Credentials()
        self._lock = RLock()
        self._known = dict(output_secrets())

    def register(self, secret: str | None):
        if secret:
            with self._lock:
                # A wire body may contain a JSON escape even before capture serializes it.
                for value in (
                    secret,
                    json.dumps(secret, ensure_ascii=False)[1:-1],
                    json.dumps(secret)[1:-1],
                ):
                    self._known[value.encode()] = b"[REDACTED]"
        return secret

    def get(self, name):
        with self._lock:
            return self.register(self.credentials.get(name))

    def for_config(self, config):
        with self._lock:
            return [self.register(value) for value in self.credentials.for_config(config)]

    def secrets(self):
        with self._lock:
            return tuple(self._known.items())

    def redact(self, text: str) -> str:
        return OutputRedactor(self.secrets()).feed(text.encode(), final=True).decode()

    def redact_json(self, document):
        # Mask string values before serialization so quotes cannot corrupt JSON syntax.
        if isinstance(document, dict):
            return {self.redact_json(k): self.redact_json(v) for k, v in document.items()}
        if isinstance(document, (list, tuple)):
            return [self.redact_json(v) for v in document]
        return self.redact(document) if isinstance(document, str) else document
