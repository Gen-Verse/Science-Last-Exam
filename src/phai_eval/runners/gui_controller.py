"""Bridge the worker-side desktop client and the separate Docker verifier."""

import os
from pathlib import Path

from phai_eval.contracts.packages.harness_manifest import read_harness_manifest
from phai_eval.relay.server import LOOPBACK

_GUI_TOKEN = "SCIENTIFIC_GUI_CONTROLLER_TOKEN"
_GUI_URL = "SCIENTIFIC_GUI_CONTROLLER_URL"
_TOKEN = "SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_TOKEN"
_URL = "SCIENTIFIC_SOFTWARE_OPERATION_CONTROLLER_URL"
_VERIFIER_URL = "SCIENTIFIC_SOFTWARE_OPERATION_VERIFIER_CONTROLLER_URL"
_NETWORK = "SCIENTIFIC_SOFTWARE_OPERATION_CONTROL_NETWORK"
_DEFAULT_NETWORK = "scientific-software-operation-control"
_PORT = 8090


def controller_environment(config, source):
    harness = config.get("harness", {})
    agent = harness.get("agent", "")
    if path := harness.get("path"):
        manifest = Path(path) / "phai-harness.toml"
        if manifest.is_file():
            agent = read_harness_manifest(manifest).get("agent", agent)
    if agent not in {"codex-gui", "claude-code-gui"} and not agent.startswith(
        ("phai_codex_gui.", "phai_claude_gui.")
    ):
        return {}
    token = source.get(_GUI_TOKEN) or source.get(_TOKEN)
    if not token or len(token) < 24:
        raise ValueError(
            f"Start the controller in env/gui/compose.yaml and set {_TOKEN} "
            "to its token (at least 24 characters)."
        )
    lookup = source.credentials.get
    url = lookup(_GUI_URL) or lookup(_URL) or f"http://{LOOPBACK}:{_PORT}"
    env = {_GUI_URL: url, _GUI_TOKEN: token, _TOKEN: token}
    for key in (_VERIFIER_URL, _NETWORK):
        if value := lookup(key):
            env[key] = value
    return env


def configure_verifier(task, config):
    """Only a separate verifier declaring controller access joins its network."""
    from harbor.models.task.verifier_mode import task_has_any_separate_verifier
    from harbor.utils.env import resolve_env_vars

    env = task.verifier.env
    if not task_has_any_separate_verifier(task) or (
        _TOKEN not in env and f"controller:{_PORT}" not in env.get(_VERIFIER_URL, "")
    ):
        return
    config.environment.kwargs["verifier_control_network"] = os.getenv(_NETWORK) or _DEFAULT_NETWORK
    # Harbor resolves the secret at verification, leaving a template in trial logs.
    config.verifier.env[_TOKEN] = "${" + _TOKEN + "}"
    if url := os.getenv(_VERIFIER_URL) or env.get(_VERIFIER_URL):
        config.verifier.env.update(resolve_env_vars({_VERIFIER_URL: url}))


def verifier_url(config):
    if config.environment.kwargs.get("verifier_control_network"):
        return config.verifier.env.get(_VERIFIER_URL)
    return None


def consume_control_network(document, network):
    """Accept only the controller binding owned by this verifier."""
    main = document.get("services", {}).get("main", {})
    networks = document.get("networks", {})
    if not network or "control" not in networks or main.get("networks") != ["control"]:
        return False
    control = networks["control"]
    template = "${" + _NETWORK + ":-" + _DEFAULT_NETWORK + "}"
    if control not in ({"external": True, "name": network}, {"external": True, "name": template}):
        return False
    del main["networks"]
    del networks["control"]
    return True
