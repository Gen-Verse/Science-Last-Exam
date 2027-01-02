"""Docker-specific adapter for the pinned Harbor environment."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import yaml
from filelock import AsyncFileLock
from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.utils import (
    default_docker_platform,
    docker_image_exists,
    ensure_docker_image_built,
)
from harbor.models.task.config import NetworkMode, NetworkPolicy
from platformdirs import user_cache_path

from phai_eval.contracts.base.merge import merge
from phai_eval.contracts.images.dockerfile import dockerfile_arg_names
from phai_eval.contracts.packages.gpu_passthrough import (
    gpu_device_reservation,
    parse_visible_gpu_ids,
    task_gpu_count,
)
from phai_eval.relay.server import LOOPBACK
from phai_eval.runners.build_args import OFFICIAL_MIRRORS as OFFICIAL_MIRRORS
from phai_eval.runners.build_args import build_args
from phai_eval.runners.compose_network import (
    flatten_egress_services,
    main_network_isolated,
    public_default_owners,
    supported_network_mode,
)
from phai_eval.runners.constants import RUN_LABEL
from phai_eval.runners.docker_upload import DockerUploadEnvironment
from phai_eval.runners.gui_controller import consume_control_network
from phai_eval.runners.uds_relay import UDS_CONTAINER_DIR, start_container_bridge
from phai_eval.sdk.redaction import redact_text


def _network_owners(doc, services, egress):
    """Only implicit default-network owners can receive a detachable public bridge."""
    networks = doc.get("networks") or {}
    error = "Task-defined Compose networks cannot enforce local phase isolation"
    if not isinstance(networks, dict) or egress in services:
        raise ValueError(error)
    for network in networks.values():
        if (
            not isinstance(network, dict)
            or network.get("internal") is not True
            or network.get("driver", "bridge") != "bridge"
            or set(network) - {"driver", "internal"}
        ):
            raise ValueError(error)
    owners = []
    for name, service in services.items():
        if not isinstance(name, str) or name.startswith("-") or not isinstance(service, dict):
            raise ValueError(error)
        if "network_mode" in service:
            if not supported_network_mode(name, service, services, egress):
                raise ValueError(error)
        elif "networks" in service:
            attached = service["networks"]
            if (
                not isinstance(attached, (list, dict))
                or not attached
                or set(attached) - networks.keys()
            ):
                raise ValueError(error)
        else:
            owners.append(name)
    return public_default_owners(doc, owners)


def _clean_authored_doc(doc: dict, environment_dir: Path) -> dict:
    cleaned = deepcopy(doc)
    services = cleaned.get("services")
    if isinstance(services, dict):
        if isinstance(services.get("main"), dict):
            services["main"].pop("deploy", None)
        for service in services.values():
            if not isinstance(service, dict) or "build" not in service:
                continue
            build = service["build"]
            if isinstance(build, str):
                service["build"] = str((environment_dir / build).resolve())
            elif isinstance(build, dict) and isinstance(build.get("context"), str):
                build["context"] = str((environment_dir / build["context"]).resolve())
    return cleaned


def _local_gpu_device_ids(gpu_count: int) -> list[str]:
    if "CUDA_VISIBLE_DEVICES" in os.environ:
        return parse_visible_gpu_ids(os.environ, gpu_count)
    return [str(index) for index in range(gpu_count)]


def _build_source(root: Path, build: str | dict) -> str:
    if isinstance(build, str):
        build = {"context": build}
    if "dockerfile_inline" in build:
        return build["dockerfile_inline"]
    path = root / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
    # Remote build contexts have no local Dockerfile.
    return path.read_text() if path.is_file() else ""


def _docker(*args, check=True, timeout=300):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=check
    )


def bridge_gateway(network="bridge") -> str:
    gateway = _docker(
        "network", "inspect", network, "--format", "{{(index .IPAM.Config 0).Gateway}}"
    ).stdout.strip()
    if not gateway:
        raise RuntimeError(f"Docker network {network} has no bridge gateway")
    return gateway


async def _sidecar_image(root: Path) -> str:
    context = root / f"sidecar-{uuid4().hex}"
    shutil.copytree(DockerEnvironment._EGRESS_CONTROL_SIDECAR_CONTEXT_PATH, context)
    path = context / "gost.yaml"
    config = yaml.safe_load(path.read_text())
    config["services"][0]["handler"]["metadata"]["readTimeout"] = "660s"
    path.write_text(yaml.safe_dump(config))
    return await ensure_docker_image_built(
        docker_name=DockerEnvironment._EGRESS_CONTROL_SIDECAR_DOCKER_NAME,
        docker_build_context=context,
        dockerfile_path=context / "Dockerfile",
        build_args={},
        platform=await default_docker_platform(),
    )


_SIDECAR_CACHE: dict[tuple, str | None] = {}


def _local_kernel_egress_support(config_path: Path = Path("/", "proc", "config.gz")) -> bool:
    try:
        config = gzip.decompress(config_path.read_bytes())
    except FileNotFoundError:
        # Like Harbor, defer to the nft probe when the kernel exports no config.
        return True
    except (OSError, EOFError, zlib.error):
        return False
    return any(
        line in (b"CONFIG_NFT_FIB_INET=y", b"CONFIG_NFT_FIB_INET=m") for line in config.splitlines()
    )


def _probe_sidecar(label: str, root: Path) -> str | None:
    engine = tuple(LocalDockerEnvironment._engine_cmd())
    context = os.environ.get("DOCKER_CONTEXT")
    endpoint = os.environ.get("DOCKER_HOST")
    if context or not endpoint:
        # A persisted context can select a remote daemon even without DOCKER_HOST.
        endpoint = _docker(
            "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
        ).stdout.strip()
    target = (sys.platform, engine, context, endpoint)
    if target in _SIDECAR_CACHE:
        image = _SIDECAR_CACHE[target]
        if image is None or asyncio.run(docker_image_exists(image)):
            return image
        del _SIDECAR_CACHE[target]

    local = (
        sys.platform.startswith("linux")
        and engine == ("docker",)
        and endpoint.startswith("unix://")
    )
    image = _check_sidecar(label, root, local)
    _SIDECAR_CACHE[target] = image
    return image


def _check_sidecar(label: str, root: Path, local: bool) -> str | None:
    cmd = ["run", "--rm", "--label", label, "--network", "none"]
    if local:
        if not _local_kernel_egress_support():
            return None
    else:
        result = _docker(
            *cmd,
            DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_IMAGE,
            "sh",
            "-c",
            DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_SCRIPT,
            check=False,
        )
        if result.returncode == 1:
            return None
        result.check_returncode()
    image = asyncio.run(_sidecar_image(root))
    result = _docker(
        *cmd,
        "--cap-add",
        "NET_ADMIN",
        "--entrypoint",
        "network-policy",
        image,
        "deny-all",
        check=False,
    )
    if result.returncode and "nft" in result.stderr.lower():
        return None
    if result.returncode == 1:
        return None
    result.check_returncode()
    return image


@dataclass(frozen=True)
class TrialNetwork:
    enforcement: str
    gateway: str
    options: dict


@contextmanager
def trial_network(run_id: str, root: Path):
    label = f"{RUN_LABEL}={run_id}"
    image = _probe_sidecar(label, root)
    if image:
        yield TrialNetwork("harbor-sidecar", bridge_gateway(), {"sidecar_image": image})
        return

    # Keep one bridge for inter-service traffic and the host relay. Only the
    # second, detachable bridge can provide a default route to the Internet.
    internal = f"phai-{uuid4().hex}"
    public = f"{internal}-public"
    _docker("network", "create", "--label", label, "--internal", internal)
    try:
        _docker("network", "create", "--label", label, public)
        try:
            yield TrialNetwork(
                "docker-internal",
                bridge_gateway(internal),
                {"internal_network": internal, "public_network": public},
            )
        finally:
            _docker("network", "rm", public, check=False)
    finally:
        _docker("network", "rm", internal, check=False)


# Harbor constructs separate verifier environments from serialized kwargs. Keep the
# trial's diagnostic sink out of those kwargs and share it across its asyncio tasks.
_SERVICE_EVIDENCE = ContextVar("service_evidence", default=None)
_INSPECT_TIMEOUT = 5
_STATE_FIELDS = ("Status", "ExitCode", "OOMKilled", "StartedAt", "FinishedAt", "Error")
_INSPECT_FORMAT = (
    '{"service":{{json (index .Config.Labels "com.docker.compose.service")}},"State":{'
    + ",".join('"' + key + '":{{json .State.' + key + "}}" for key in _STATE_FIELDS)
    + '},"RestartCount":{{json .RestartCount}}}'
)


@contextmanager
def service_evidence(receipt):
    evidence = {}
    token = _SERVICE_EVIDENCE.set(evidence)
    try:
        yield
    finally:
        _SERVICE_EVIDENCE.reset(token)
        receipt.update(evidence)


def _inspect_service(container, environment):
    result = _docker(
        "inspect",
        "--type",
        "container",
        "--format",
        _INSPECT_FORMAT,
        container,
        timeout=_INSPECT_TIMEOUT,
    )
    inspected = json.loads(result.stdout)
    state = {key: inspected["State"][key] for key in _STATE_FIELDS}
    state["RestartCount"] = inspected["RestartCount"]
    state["Error"] = redact_text(state["Error"])
    if state["OOMKilled"] or state["ExitCode"] or state["RestartCount"] or state["Error"]:
        return {"service": inspected["service"], "environment": environment, "state": state}
    return None


class LocalDockerEnvironment(DockerUploadEnvironment):
    def __init__(
        self,
        *args,
        run_id,
        local_mounts,
        relay_uds_dir=None,
        sidecar_image=None,
        internal_network=None,
        public_network=None,
        verifier_control_network=None,
        verifier_upload_tests=False,
        **kwargs,
    ):
        self._sidecar_image = sidecar_image
        self._internal_network = internal_network
        self._public_network = public_network
        self._verifier_control_network = verifier_control_network
        self._verifier_upload_tests = bool(verifier_upload_tests)
        self._local_mounts = local_mounts
        self._labels = {RUN_LABEL: run_id}
        self._overlay = None
        self._inspected = set()
        self._public = False
        self._owns_control = False
        self._services = {}
        self._bypass = ()
        self._replaces_authored = False
        super().__init__(*args, **kwargs)
        self._relay_uds_dir = None if self._is_separate_verifier else relay_uds_dir

    @property
    def _is_separate_verifier(self) -> bool:
        return self.environment_dir.name == "tests" and "__verifier__" in self.session_id

    @property
    def _verifier_uploads_tests(self) -> bool:
        return self._verifier_upload_tests

    def _requires_egress_control(self, **kwargs):
        # The verifier policy includes a run-specific relay endpoint, which
        # isn't available to Harbor's task-only network plan at construction.
        return bool(self._sidecar_image)

    def _egress_control_kernel_support(self):
        # Only _probe_sidecar supplies this image, after both kernel and nft checks.
        return bool(self._sidecar_image)

    async def _ensure_egress_control_sidecar_image_built(self):
        self._env_vars.egress_control_sidecar_image_name = self._sidecar_image

    @property
    def capabilities(self):
        capabilities = super().capabilities.model_copy(update={"gpus": True})
        if self._internal_network:
            return capabilities.model_copy(
                update={"disable_internet": True, "dynamic_network_policy": True}
            )
        return capabilities

    def validate_network_policy_support(self, network_policy=None):
        if (
            self._internal_network
            and (network_policy or self.network_policy).network_mode == NetworkMode.ALLOWLIST
        ):
            # In fallback mode allowlisted Internet sites are also inaccessible.
            return
        super().validate_network_policy_support(network_policy)

    async def _apply_network_policy(self, network_policy: NetworkPolicy):
        if self._enable_egress_control:
            return await super()._apply_network_policy(network_policy)
        await self._switch_internet(network_policy.network_mode == NetworkMode.PUBLIC)

    async def _switch_internet(self, public: bool):
        if public == self._public or not self._public_services:
            return
        containers = await self._run_docker_compose_command(["ps", "-q", *self._public_services])
        ids = (containers.stdout or "").split()
        if not ids:
            raise RuntimeError("No running containers to apply Docker network policy")
        for container in ids:
            await asyncio.to_thread(
                _docker,
                "network",
                "connect" if public else "disconnect",
                self._public_network,
                container,
            )
        self._public = public

    def _merge_env(self, env):
        merged = super()._merge_env(env)
        if not self._bypass:
            return merged
        values = merged or {}
        inherited = [values.get(key, "") for key in ("NO_PROXY", "no_proxy")]
        bypass = ",".join(dict.fromkeys(filter(None, [*inherited, *self._bypass])))
        return {**values, "NO_PROXY": bypass, "no_proxy": bypass}

    def _compose_inputs(self):
        authored = self._environment_docker_compose_path
        doc = (yaml.safe_load(authored.read_text()) or {}) if authored.exists() else {}
        # Harbor reuses the agent's kwargs for a separate verifier, whose
        # tests/ Compose file can omit services already validated on the agent.
        separate_verifier = self._is_separate_verifier
        control = self._verifier_control_network if separate_verifier else None
        self._owns_control = consume_control_network(doc, control)
        services = {"main": {}, **doc.get("services", {})}
        self._services = services
        self._public_services = _network_owners(doc, services, self._EGRESS_CONTROL_SERVICE_NAME)
        self.phai_network_isolated = main_network_isolated(doc)
        self._bypass = (
            (LOOPBACK, "localhost", *services)
            if self.phai_network_isolated or self._relay_uds_dir or len(services) > 1
            else ()
        )
        return doc, control

    def _compose_overlay(self):
        doc, control = self._compose_inputs()
        services = self._services.copy()
        gpu_count = task_gpu_count(self._effective_gpus, doc or None)
        authored_deploy = bool(services["main"].get("deploy"))
        self._replaces_authored = self._owns_control or authored_deploy
        if self._enable_egress_control:
            services[self._EGRESS_CONTROL_SERVICE_NAME] = {}
        overrides = {name: {"labels": self._labels} for name in services}
        if gpu_count:
            devices = [gpu_device_reservation(_local_gpu_device_ids(gpu_count))]
            overrides["main"]["deploy"] = {"resources": {"reservations": {"devices": devices}}}
        self._configure_builds(services, overrides)
        self._configure_mounts(overrides)
        network = (
            {"external": True, "name": self._internal_network}
            if self._internal_network
            else {"labels": self._labels}
        )
        networks = {"default": network}
        for name in doc.get("networks") or {}:
            networks[name] = {"labels": self._labels}
        if control:
            if _docker("network", "inspect", "--", control, check=False).returncode == 0:
                # Main shares the sidecar namespace when Harbor enforces egress.
                owner = self._EGRESS_CONTROL_SERVICE_NAME if self._enable_egress_control else "main"
                networks["control"] = {"external": True, "name": control}
                overrides[owner]["networks"] = ["default", "control"]
        overlay = {"services": overrides, "networks": networks}
        # A service cannot both name its own networks and share a sidecar namespace,
        # and Form B authored deploy count must be replaced rather than merged.
        if self._replaces_authored:
            cleaned = _clean_authored_doc(doc, self.environment_dir)
            for name, service in cleaned.get("services", {}).items():
                if "volumes" in overrides[name]:
                    overrides[name]["volumes"] = [
                        *service.get("volumes", []),
                        *overrides[name]["volumes"],
                    ]
            if self._enable_egress_control:
                # This overlay follows Harbor's sidecar overlay in Compose order.
                for name in self._egress_controlled_service_names():
                    cleaned.get("services", {}).get(name, {}).pop("network_mode", None)
            return merge(cleaned, overlay)
        return overlay

    def _configure_builds(self, services, overrides):
        self._build_images = {}
        self._build_specs = {}
        for name, service in services.items():
            if name == "main":
                if self.task_env_config.docker_image:
                    continue
                image = self._main_image_name
            elif "build" in service:
                image = f"{self._main_image_name}-{name.lower()}"
            else:
                continue
            self._build_images[name] = image
            self._build_specs[name] = service.get("build", ".")
            overrides[name].update(image=image, pull_policy="never")

    def _configure_mounts(self, overrides):
        for service, volumes in self._local_mounts.items():
            if service not in overrides:
                if self._is_separate_verifier:
                    continue
                raise ValueError(f"Unknown mount service {service!r}")
            overrides[service]["volumes"] = list(volumes)
        if self._relay_uds_dir:
            overrides["main"].setdefault("volumes", []).append(
                {
                    "type": "bind",
                    "source": str(self._relay_uds_dir),
                    "target": UDS_CONTAINER_DIR,
                    "read_only": True,
                    "bind": {"create_host_path": False},
                }
            )

    def _egress_controlled_service_names(self):
        if not self._services:
            self._compose_inputs()
        names = super()._egress_controlled_service_names()
        if self._owns_control and "main" not in names:
            names.append("main")
        owners = [name for name in names if name in self._public_services]
        return flatten_egress_services(owners, self._services)

    @property
    def _docker_compose_paths(self):
        paths = super()._docker_compose_paths
        if self._replaces_authored and self._environment_docker_compose_path in paths:
            paths.remove(self._environment_docker_compose_path)
        return [*paths, self._overlay] if self._overlay else paths

    async def start(self, force_build: bool):
        self._overlay_dir = TemporaryDirectory()
        self._overlay = Path(self._overlay_dir.name) / "local.json"
        self._overlay.write_text(json.dumps(self._compose_overlay()))
        await super().start(force_build=False)
        if self._internal_network:
            await self._switch_internet(self.network_policy.network_mode == NetworkMode.PUBLIC)
        if self._relay_uds_dir:
            await start_container_bridge(self)

    async def _collect_service_state(self, *services):
        evidence = _SERVICE_EVIDENCE.get()
        if evidence is None:
            return
        environment = self.environment_dir.name

        def missing(operation, exc):
            evidence.setdefault("service_inspection_errors", []).append(
                {
                    "environment": environment,
                    "operation": operation,
                    "error_type": type(exc).__name__,
                }
            )

        try:
            # Include stopped containers, and never interpret Compose warnings as IDs.
            listing = await self._run_docker_compose_command(
                ["ps", "--all", "--quiet", *services], timeout_sec=_INSPECT_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 - never include raw Compose output in the receipt
            missing("ps", exc)
            return
        try:
            async with asyncio.timeout(10):
                for container in (listing.stdout or "").splitlines():
                    if not re.fullmatch(r"[a-f0-9]{12,64}", container):
                        continue
                    if container in self._inspected:
                        continue
                    try:
                        row = await asyncio.to_thread(_inspect_service, container, environment)
                    except Exception as exc:  # noqa: BLE001 - retain evidence from other services
                        missing("inspect", exc)
                        continue
                    self._inspected.add(container)
                    if row:
                        evidence.setdefault("service_summary", []).append(row)
        except TimeoutError as exc:
            missing("inspect", exc)

    async def stop_service(self, service: str):
        # Harbor may stop main before collecting sidecar artifacts.
        try:
            await self._collect_service_state(service)
        finally:
            await super().stop_service(service)

    async def stop(self, delete: bool):
        try:
            try:
                await self._collect_service_state()
            finally:
                await super().stop(delete)
        finally:
            if self._overlay:
                self._overlay_dir.cleanup()
                self._overlay = None

    async def _build_once(self):
        # Harbor's asyncio lock only covers one process. Recheck every tag after
        # waiting, including secondary services of a Compose task.
        lock = user_cache_path("phai-eval") / f"{self.environment_id}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        async with AsyncFileLock(lock):
            missing = [
                name
                for name, image in self._build_images.items()
                if not await docker_image_exists(image)
            ]
            if missing:
                # Compose resolves bare argument names from its environment.
                # Values can carry credentials and must stay off argv.
                requested = set()
                for name in missing:
                    source = _build_source(self.environment_dir, self._build_specs[name])
                    requested.update(dockerfile_arg_names(source))
                args, values = build_args(requested)
                # Harbor merges persistent env into the subprocess env. Keep the
                # overlay on a build-only copy, isolated from concurrent commands.
                builder = copy(self)
                builder._persistent_env = {**(self._persistent_env or {}), **values}
                await builder._run_docker_compose_command(["build", *args, *missing])

    async def _run_docker_compose_command(self, command, *args, **kwargs):
        if command == ["build"]:
            return await self._build_once()
        if command[0] == "up":
            if self._use_prebuilt and self._build_images:
                await self._build_once()
            command = [*command, "--no-build"]
        if command[0] == "down" and "--rmi" in command:
            command = ["down", "--volumes", "--remove-orphans"]
        return await super()._run_docker_compose_command(command, *args, **kwargs)
