"""Run unmodified Codex CLI through Harbor's installed-agent lifecycle."""

import asyncio
import json
import os
import re
import shlex
import tempfile
import tomllib
import warnings
from importlib.resources import files
from pathlib import Path

import phai_codex_runtime
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.codex import Codex
from harbor.models.trial.paths import EnvironmentPaths
from phai_codex_runtime.archive import ARCHIVES, CODEX_VERSION, archive_spec, ensure_codex
from phai_codex_runtime.parameters import bundled_model_catalog, validate_upstream_api
from phai_codex_runtime.stream import failed_stream_summary

from phai_relay.shared.harness_version import package_version

_PARAMETER_CONTRACT = files("phai_codex_runtime").joinpath("parameters.toml")
if not _PARAMETER_CONTRACT.is_file():
    _PARAMETER_CONTRACT = Path(__file__).with_name("parameters.toml")

_PARAMETER_DEFAULTS = {
    key: declaration["default"]
    for key, declaration in tomllib.loads(_PARAMETER_CONTRACT.read_text())["parameters"].items()
    if "default" in declaration
}

if _PARAMETER_DEFAULTS["version"] not in ARCHIVES:
    raise RuntimeError(f"Missing SHA512 for pinned Codex CLI {_PARAMETER_DEFAULTS['version']}")


def count_reasoning_evidence(session_root):
    """Count retained response items without retaining model text or encrypted blobs."""
    root = Path(session_root)
    if not root.is_dir():
        return None
    total = present = 0
    try:
        for path in sorted(root.rglob("*.jsonl")):
            with path.open() as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        return None
                    payload = event.get("payload")
                    if event.get("type") != "response_item" or not isinstance(payload, dict):
                        continue
                    if payload.get("type") == "reasoning":
                        total += 1
                        value = payload.get("encrypted_content")
                        present += isinstance(value, str) and bool(value.strip())
    except (OSError, UnicodeError, ValueError):
        return None
    return {"encrypted_content": {"total": total, "present": present}}


class PlatformCodex(Codex):
    def __init__(self, *args, **kwargs):
        archive_spec(kwargs.setdefault("version", CODEX_VERSION))
        subagents = kwargs.pop("subagents", _PARAMETER_DEFAULTS["subagents"])
        if type(subagents) is not bool:
            raise ValueError("subagents must be a boolean")
        # Harbor's effort enum lags the native CLI. Pass the new level via TOML.
        self._ultra = kwargs.get("reasoning_effort") == "ultra"
        if self._ultra:
            kwargs.pop("reasoning_effort")
        self.supports_system_message = kwargs.pop(
            "supports_system_message", _PARAMETER_DEFAULTS["supports_system_message"]
        )
        self.upstream_api = kwargs.pop("upstream_api", _PARAMETER_DEFAULTS["upstream_api"])
        validate_upstream_api(self.upstream_api, self.supports_system_message)
        self.effective_parameters = {
            "subagents": subagents,
            "supports_system_message": self.supports_system_message,
            "upstream_api": self.upstream_api,
        }
        for key in ("request_max_retries", "stream_max_retries"):
            value = kwargs.pop(key, _PARAMETER_DEFAULTS[key])
            if type(value) is not int or value < 0:
                warnings.warn(f"{key} must be a nonnegative integer", stacklevel=2)
            self.effective_parameters[key] = value
        super().__init__(*args, **kwargs)
        self.setup_download_env = None

    def version(self):
        return package_version(phai_codex_runtime.__file__)

    def configure_setup_downloads(self, download_env, route_lock):
        self.setup_download_env = dict(download_env)

    def populate_context_post_run(self, context):
        super().populate_context_post_run(context)
        context.metadata = {
            **(context.metadata or {}),
            "reasoning_evidence": count_reasoning_evidence(self.logs_dir / "sessions"),
        }

    async def install(self, environment):
        # Task containers may have no network or package manager: download and verify the
        # official native binaries on the host, then upload them.
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phai/codex"
        codex = await asyncio.to_thread(
            ensure_codex, cache, version=self._version, download_env=self.setup_download_env
        )
        if self._needs_catalog:
            self._catalog = await asyncio.to_thread(
                bundled_model_catalog,
                codex,
                direct_tools=self.upstream_api == "chat",
                subagents=self.effective_parameters["subagents"],
                model_slug=(self.model_name or "").removeprefix("openai/"),
                model_context_window=self._base_config.get("model_context_window"),
            )
        native = f"/opt/phai-codex/{self._version}/vendor/x86_64-unknown-linux-musl"
        await self._sh(
            environment,
            f'test "$(uname -m)" = x86_64 && mkdir -p {native}',
            "Codex CLI requires an x86_64 task container",
        )
        # The whole verified native tree: Codex needs codex-code-mode-host and its resources too.
        await environment.upload_dir(codex.parents[1], native)
        await self._sh(
            environment,
            f"chmod -R a+rX {native}"
            f" && ln -sf {native}/bin/codex /usr/local/bin/codex"
            f" && ln -sf {native}/codex-path/rg /usr/local/bin/rg",
            "Cannot install Codex CLI binaries in the task container",
        )
        result = await environment.exec(command="codex --version", user="root")
        if result.return_code or (result.stdout or "").strip() != f"codex-cli {self._version}":
            raise RuntimeError("Uploaded Codex binary version does not match pinned version")

    @staticmethod
    async def _sh(environment, script, failure):
        # Plain POSIX sh: minimal task images have no bash, curl, tar or package manager.
        result = await environment.exec(command="sh -ec " + shlex.quote(script), user="root")
        if result.return_code:
            raise RuntimeError(failure)

    def _resolve_auth_json_path(self):
        # Never consume worker/user ChatGPT login state in a benchmark trial.
        return None

    @property
    def _needs_catalog(self):
        return "model_catalog_json" not in self._base_config and (
            self.upstream_api == "chat"
            or not self.effective_parameters["subagents"]
            or type(self._base_config.get("model_context_window")) is int
        )

    @staticmethod
    async def _config_exec(environment, command, *, user=None):
        result = await environment.exec(command=command, user=user)
        if result.return_code:
            raise RuntimeError(f"Codex configuration command failed: {command}")
        return result.stdout or ""

    async def _restrict_config(self, environment, path, *, directory=False):
        identity = await self._config_exec(environment, "id -u && id -g")
        ids = identity.splitlines()
        if len(ids) != 2 or not all(value.isascii() and value.isdecimal() for value in ids):
            raise RuntimeError("Cannot resolve the Codex container user")
        owner = ":".join(ids)
        quoted = shlex.quote(str(path))
        test, mode = ("-d", "700") if directory else ("-f", "600")
        inspect = f"[ ! -L {quoted} ] && [ {test} {quoted} ] && stat -c '%u:%g:%a' {quoted}"
        metadata = (await self._config_exec(environment, inspect)).strip()
        if not re.fullmatch(r"[0-9]+:[0-9]+:[0-7]{1,4}", metadata):
            raise RuntimeError(f"Invalid metadata for Codex path {path}")
        # A successful chmod alone cannot establish the expected group.
        if metadata.rsplit(":", 1)[0] != owner:
            await self._config_exec(environment, f"chown -h {owner} {quoted}", user="root")
        await self._config_exec(environment, f"chmod {mode} {quoted}")
        if (await self._config_exec(environment, inspect)).strip() != f"{owner}:{mode}":
            raise RuntimeError(f"Cannot verify Codex ownership and permissions for {path}")

    async def _upload_config_text(self, environment, *, content, remote_path, filename):
        with tempfile.TemporaryDirectory(prefix="harbor-agent-config-") as directory:
            source = Path(directory) / filename
            fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, 0o600)
                stream.write(content.encode())
            await environment.upload_file(source, remote_path)
        await self._restrict_config(environment, remote_path)

    async def _upload_effective_config(self, environment, config, remote_path):
        await self._restrict_config(environment, self._REMOTE_CODEX_HOME, directory=True)
        if self._needs_catalog:
            await self._upload_config_text(
                environment,
                content=json.dumps(self._catalog),
                remote_path=config["model_catalog_json"],
                filename="phai-models.json",
            )
        await super()._upload_effective_config(environment, config, remote_path)

    def _build_effective_config(self, openai_base_url=None):
        config = super()._build_effective_config(openai_base_url)
        config.pop("openai_base_url", None)
        config.setdefault("features", {})["multi_agent"] = self.effective_parameters["subagents"]
        if self._ultra:
            config["model_reasoning_effort"] = "ultra"
        if self._needs_catalog:
            config["model_catalog_json"] = str(self._REMOTE_CODEX_HOME / "phai-models.json")
        # Leave context and compaction unset unless authored; Codex owns model defaults.
        config.update(
            {
                "model_provider": "phai",
                "web_search": "disabled",
            }
        )
        config["model_providers"] = {
            "phai": {
                "name": "PHAI model relay",
                "base_url": openai_base_url or self.model_connection.base_url,
                "env_key": "OPENAI_API_KEY",
                "wire_api": "responses",
                "requires_openai_auth": False,
                "supports_websockets": False,
                "request_max_retries": self.effective_parameters["request_max_retries"],
                "stream_max_retries": self.effective_parameters["stream_max_retries"],
            }
        }
        return config

    async def run(self, instruction, environment, context):
        access = self.model_connection
        # Strip only Harbor's provider prefix, preserving names such as org/model.
        model = self.model_name.removeprefix("openai/")
        try:
            await super().run(instruction, environment, context)
        except NonZeroAgentExitCodeError as err:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            text = ""
            try:
                path = self.logs_dir / self._OUTPUT_FILENAME
                await environment.download_file(
                    (EnvironmentPaths.agent_dir / self._OUTPUT_FILENAME).as_posix(), path
                )
                text = path.read_text(errors="replace")
            except Exception:
                # Keep the process failure if it produced no log or retrieval fails.
                self.logger.exception("Unable to retrieve Codex failure log")
            # Harbor 0.23.0 exposes the exit status only in this message prefix.
            status = re.match(r"Command failed \(exit (-?\d+)\):", str(err))
            diagnostic = failed_stream_summary(
                text,
                int(status[1]) if status else "unknown",
                sensitive_values=(access.api_key or "", instruction, shlex.quote(instruction)),
            )
            # Harbor classifies captured Codex errors; retain that exact subclass
            # so score handling and retry selection remain unchanged.
            raise type(err)(diagnostic) from err
        finally:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            (self.logs_dir / "phai-codex.json").write_text(
                json.dumps(
                    {
                        "codex_version": self._version,
                        "model": model,
                        "model_relay_receipt": "execute.model_relay",
                        "supports_system_message": self.supports_system_message,
                        "effective_parameters": self.effective_parameters,
                    },
                    indent=2,
                )
            )
