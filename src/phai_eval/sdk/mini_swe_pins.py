import re
import shlex
import tomllib
from importlib.resources import files

MINI_PARAMETER_FILE = files("phai_eval.sdk").joinpath("resources/mini-parameters.toml")
_PARAMETERS = tomllib.loads(MINI_PARAMETER_FILE.read_text())["parameters"]
INSTALL_VERSIONS = {
    "version": _PARAMETERS["version"]["default"],
    "litellm_version": "1.105.1",
    "orjson_version": "3.11.3",
    "fastapi_version": "0.142.2",
}


class MiniSweInstallPins:
    """Pin both upstream installers through their common execution hook."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("version", INSTALL_VERSIONS["version"])
        self._dependency_versions = {
            name: kwargs.pop(name + "_version", None) or INSTALL_VERSIONS[name + "_version"]
            for name in ("litellm", "orjson", "fastapi")
        }
        super().__init__(*args, **kwargs)

    async def exec_as_agent(self, environment, command, **kwargs):
        if "uv tool install" in command:
            pattern = r"--with(?:=|\s+)(\S+)"
            dependencies = re.findall(pattern, command)
            if sorted(dependencies) != sorted(self._dependency_versions):
                raise RuntimeError("upstream install command changed; dependency pins not applied")
            command = re.sub(
                pattern,
                lambda match: "--with "
                + shlex.quote(match[1] + "==" + str(self._dependency_versions[match[1]])),
                command,
            )
        return await super().exec_as_agent(environment, command, **kwargs)


def __getattr__(name):
    if name != "PinnedMiniSweAgent":
        raise AttributeError(name)
    from harbor.agents.installed.mini_swe_agent import MiniSweAgent

    class PinnedMiniSweAgent(MiniSweInstallPins, MiniSweAgent):
        """Generic mini agent with pinned installer dependencies."""

    return globals().setdefault(name, PinnedMiniSweAgent)
