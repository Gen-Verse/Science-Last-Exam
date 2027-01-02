"""Unix file transfers into agent-owned directories and separate-verifier tests uploads."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PurePosixPath

from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.docker_unix import UnixOps
from harbor.models.task.verifier_mode import resolve_effective_verifier_env_config
from harbor.models.trial.paths import EnvironmentPaths

# A capability-free root cannot enter a 0700 non-root directory. Starting root
# tar there fails with permission denied or closes stdin before the archive is sent.
_PRIVATE_PARENT = """
if [ -d "$1" ] && [ ! -L "$1" ] && ! diagnostic=$(cd "$1" 2>&1); then
    stat -c '%u:%a' "$1"
fi
"""

_WRITE = """
uid=$(id -u)
case "$uid" in ''|*[!0-9]*) exit 1;; esac
[ "$uid" -ne 0 ]
[ -z "$5" ] || [ "$uid" = "$5" ]
dir=$1
name=$2
[ ! -L "$3" ]
if [ -d "$3" ]; then
    dir=$3
    name=$4
fi
umask 077
mkdir -p "$dir"
dest=${dir%/}/$name
check_dest() {
    [ ! -L "$dest" ] || exit 1
    [ ! -e "$dest" ] || [ -f "$dest" ] || exit 1
}
check_dest
tmp=$(mktemp "${dir%/}/.upload.XXXXXXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chmod "$6" "$tmp"
check_dest
mv -f "$tmp" "$dest"
trap - EXIT
"""


_TAR_TRAILING = (
    [],
    ["tar: Exiting with failure status due to previous errors"],
    ["tar: Error is not recoverable: exiting now"],
)


def verifier_uploads_tests(task, step_cfg=None) -> bool:
    """Whether a separate verifier reuses the agent image and needs tests uploaded."""
    if resolve_effective_verifier_env_config(task.config, step_cfg) is None:
        return False
    declared = (
        step_cfg.verifier.environment
        if step_cfg is not None and step_cfg.verifier.environment is not None
        else task.config.verifier.environment
    )
    if declared is not None and declared.docker_image:
        return False
    tests_dir = task.paths.tests_dir
    if step_cfg is not None:
        step_tests_dir = task.paths.step_tests_dir(step_cfg.name)
        if step_tests_dir.exists():
            tests_dir = step_tests_dir
    return (
        not (tests_dir / "Dockerfile").is_file()
        and not (tests_dir / "docker-compose.yaml").is_file()
    )


def _compose_diagnostic(error, command):
    if type(error) is not RuntimeError:
        return None
    message = str(error)
    if message.startswith("Docker compose command failed: "):
        return message.removeprefix("Docker compose command failed: ").strip()
    # Harbor combines both streams; Relay forwards only the diagnostic.
    match = re.fullmatch(
        r"Docker compose command failed for environment .+?\. Command: .+? "
        + re.escape(command)
        + r" .+?\. Return code: [1-9]\d*\. Stdout: (.*?)\. Stderr: (.*?)\. ",
        message,
        re.DOTALL,
    )
    if not match:
        return None
    return "\n".join(s.strip() for s in match.groups() if s and s != "None")


def _diagnostic(error, command):
    return _compose_diagnostic(error, command) or ""


_DUAL_FAILURE_PREFIX = "Docker compose cp failed, and tar upload fallback also failed. cp error: "

_CP_NOISE = (
    r"(?P<container>[a-zA-Z0-9][a-zA-Z0-9_.-]*) (?:copy {paths} Copying|Copying {paths})|"
    r"time=\S+ level=error msg=\"Can't "
    r"(?:add file .+ to tar|close tar writer): io: read/write on closed pipe\""
)


def _dual_failure(error):
    tar = error.__cause__
    if type(error) is not RuntimeError or tar is None:
        return None, None
    cp = getattr(tar, "__context__", None)
    if cp is not None:
        if str(error) != f"{_DUAL_FAILURE_PREFIX}{cp}. tar error: {tar}":
            return None, None
        return cp, tar
    # asyncio.StreamWriter.drain() raises BrokenPipeError from an event-loop
    # callback, leaving tar.__context__ unset even inside Harbor's except block.
    if not isinstance(tar, (BrokenPipeError, ConnectionResetError)):
        return None, None
    message = str(error)
    suffix = f". tar error: {tar}"
    if not (message.startswith(_DUAL_FAILURE_PREFIX) and message.endswith(suffix)):
        return None, None
    cp_message = message[len(_DUAL_FAILURE_PREFIX) : len(message) - len(suffix)]
    return RuntimeError(cp_message), tar


def _missing_parent_targets(cp, source, target):
    copying = [line.strip() for line in _diagnostic(cp, "cp").splitlines() if line.strip()]
    if not copying:
        return []
    # Compose writes archive-writer closed-pipe logs from a concurrent goroutine,
    # so benign noise lines may appear before or after the daemon error line.
    paths = rf"{re.escape(str(source))} to (?P=container):{re.escape(target)}"
    noise = re.compile(_CP_NOISE.format(paths=paths))
    non_noise = [line for line in copying if not noise.fullmatch(line)]
    if len(non_noise) != 1:
        return []
    matched = []
    for is_dir in (False, True):
        directory, member = UnixOps._container_file_target(source, target, is_dir)
        if re.fullmatch(
            "Error response from daemon: Could not find the file "
            + re.escape(directory)
            + r" in container \S+",
            non_noise[0],
        ):
            matched.append((directory, member))
    return matched


def _permission_failure(error, source, target):
    cp, tar = _dual_failure(error)
    if cp is None:
        return False
    targets = _missing_parent_targets(cp, source, target)
    if not targets:
        return False
    extracting = _diagnostic(tar, "exec").splitlines()
    if not extracting:
        return False
    if extracting[1:] not in ([], ["tar: Exiting with failure status due to previous errors"]):
        return False
    return any(
        extracting[0] == f"tar: {member}: Cannot open: Permission denied" for _, member in targets
    )


def _private_parent_directory(error, source, target):
    cp, tar = _dual_failure(error)
    if cp is None:
        return None
    targets = _missing_parent_targets(cp, source, target)
    if not targets:
        return None
    if isinstance(tar, (BrokenPipeError, ConnectionResetError)):
        return targets[0][0]
    diagnostic = _compose_diagnostic(tar, "exec")
    if diagnostic is None:
        return None
    extracting = diagnostic.splitlines()
    if not extracting:
        return targets[0][0]
    if extracting[1:] not in _TAR_TRAILING:
        return None
    for directory, _ in targets:
        if extracting[0] in (
            f"tar: {directory}: Cannot open: Permission denied",
            f"tar: {directory}: Cannot chdir: Permission denied",
        ):
            return directory
    return None


class DockerUploadEnvironment(DockerEnvironment):
    _is_separate_verifier: bool = False
    _verifier_uploads_tests: bool = False

    async def _upload_environment_dir_after_start(self):
        # Separate verifier environments have environment_dir=task/tests, never
        # task/environment. Harbor's base hook would upload tests/ into WORKDIR
        # when no tests/Dockerfile exists, while Trial._run_separate_verifier
        # hardcodes skip_tests_upload=True assuming the image owns tests_dir.
        if self._is_separate_verifier:
            if self._verifier_uploads_tests and self.environment_dir.is_dir():
                await self.upload_dir(
                    self.environment_dir, str(EnvironmentPaths.for_os(self.os).tests_dir)
                )
            return
        await super()._upload_environment_dir_after_start()

    async def _probe_private_parent(self, directory):
        probe = await self._run_docker_compose_command(
            [
                "exec",
                "-T",
                "-u",
                "root",
                MAIN_SERVICE_NAME,
                "sh",
                "-ec",
                _PRIVATE_PARENT,
                "_",
                directory,
            ],
            check=False,
        )
        match = re.fullmatch(r"([1-9][0-9]*):700", (probe.stdout or "").strip())
        return match[1] if probe.return_code == 0 and match else ""

    async def upload_file(self, source_path, target_path):
        target = PurePosixPath(target_path)
        if (
            not isinstance(self._platform, UnixOps)
            or not target.is_absolute()
            or ".." in target.parts
        ):
            return await super().upload_file(source_path, target_path)
        try:
            info = os.lstat(source_path)
        except OSError:
            info = None
        if info is None or not stat.S_ISREG(info.st_mode):
            return await super().upload_file(source_path, target_path)

        directory, name = UnixOps._container_file_target(source_path, target_path)
        owner = ""
        if stat.S_IMODE(info.st_mode) == 0o600:
            owner = await self._probe_private_parent(directory)
        if owner:
            await self._write_as_agent(source_path, target, directory, name, owner)
            return
        try:
            await super().upload_file(source_path, target_path)
        except RuntimeError as error:
            if _permission_failure(error, source_path, target_path):
                await self._write_as_agent(source_path, target, directory, name, "")
                return
            probe_dir = _private_parent_directory(error, source_path, target_path)
            if probe_dir:
                owner = await self._probe_private_parent(probe_dir)
                if owner:
                    await self._write_as_agent(source_path, target, directory, name, owner)
                    return
            raise

    async def _write_as_agent(self, source, target, directory, name, owner):
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular upload source")
            mode = stat.S_IMODE(info.st_mode) & 0o777
            payload = stream.read()
        user = self._resolve_user(None)
        args = ["-u", str(user)] if user is not None else []
        await self._run_docker_compose_command(
            [
                "exec",
                "-T",
                *args,
                MAIN_SERVICE_NAME,
                "sh",
                "-ec",
                _WRITE,
                "_",
                directory,
                name,
                str(target),
                Path(source).name,
                owner,
                f"{mode:o}",
            ],
            check=True,
            stdin_data=payload,
        )
