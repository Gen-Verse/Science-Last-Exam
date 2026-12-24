"""Read named credentials without changing the process environment."""

from __future__ import annotations

import os
import re
import shlex
import stat
from pathlib import Path


def default_env_file() -> Path:
    return Path.home() / ".config/phai/keys.env"


class Credentials:
    """Shell-first lookup; file reading is explicitly enabled by the client."""

    def __init__(self, path: str | Path | None = None, *, default_file=False):
        self.path = (
            Path(path).expanduser()
            if path is not None
            else (default_env_file() if default_file else None)
        )
        self.explicit = path is not None
        self._values: dict[str, str] | None = None

    def _parse_lines(self, stream) -> dict[str, str]:
        values = {}
        for number, raw in enumerate(stream, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            name, separator, value = line.removeprefix("export ").lstrip().partition("=")
            name, value = name.strip(), value.strip()
            malformed = not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            if value.startswith(("'", '"')):
                if len(value) < 2 or value[-1] != value[0]:
                    malformed = True
                else:
                    value = value[1:-1]
            elif value.endswith(("'", '"')) or any(char.isspace() for char in value):
                malformed = True
            if malformed:
                raise ValueError(f"{self.path}: malformed credential line {number}")
            values[name] = value
        return values

    def _file_values(self) -> dict[str, str]:
        if self._values is not None:
            return self._values
        if self.path is None:
            self._values = {}
            return self._values
        try:
            stream = self.path.open(encoding="utf-8")
        except FileNotFoundError:
            if self.explicit:
                raise ValueError(f"credential file not found: {self.path}") from None
            self._values = {}
            return self._values
        with stream:
            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) & 0o077:
                raise ValueError(
                    f"credential file permissions are too open: {self.path}; "
                    f"run chmod 600 {shlex.quote(str(self.path))}"
                )
            try:
                self._values = self._parse_lines(stream)
            except UnicodeError:
                raise ValueError(f"{self.path}: credential file must be UTF-8") from None
        return self._values

    def check(self) -> None:
        """Validate the selected file once, before a command starts its work."""
        self._file_values()

    def lookup(self, names) -> dict[str, str | None]:
        values = self._file_values()
        return {name: os.environ.get(name, values.get(name)) for name in set(names) if name}

    def get(self, name: str | None) -> str | None:
        return self.lookup([name]).get(name)

    def for_config(self, config: dict) -> list[str | None]:
        """Only resolve variable names actually referenced by this configuration."""
        names = [
            model.get("auth_env")
            for model in [config.get("model") or {}, *(config.get("models") or {}).values()]
        ]
        names.append((config.get("notify") or {}).get("lark", {}).get("app_secret_env"))
        return list(self.lookup(names).values())

    def check_input(self, root: Path) -> None:
        if (
            self.path is not None
            and self.path.exists()
            and self.path.resolve().is_relative_to(root.resolve())
        ):
            raise ValueError(
                f"credential file must be outside snapshot input directories: {self.path}"
            )

    def missing(self, kind: str, name: str) -> str:
        location = f" or in {self.path}" if self.path is not None else ""
        return f"{kind} credential {name} is not set in the shell{location}"
