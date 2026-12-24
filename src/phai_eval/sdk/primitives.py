"""Shared execution primitives: subprocess wrappers, durable writes, image queries.

Only shared modules sit below these primitives, so every execution module
and ops can depend on them without creating an import cycle.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path

from phai_eval.sdk.atomic import atomic_json as atomic_json
from phai_eval.sdk.atomic import atomic_write_text as atomic_write_text
from phai_eval.sdk.redaction import diagnostic, output_secrets
from phai_eval.sdk.subprocess_output import OutputThreads

DIAGNOSTIC_LIMIT = 8192


def canonical_image(image):
    """Split an image reference into (registry, repository path) Docker-style."""
    first, sep, rest = image.partition("/")
    if not sep:
        return "docker.io", "library/" + image
    if "." in first or ":" in first or first == "localhost":
        return ("docker.io" if first == "index.docker.io" else first), rest
    return "docker.io", image


def bounded_diagnostic(output, limit=DIAGNOSTIC_LIMIT):
    """Keep early root-cause context and the final summary without unbounded logs."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    output = output or ""
    if len(output) <= limit:
        return output
    marker = "\n... subprocess output truncated ...\n"
    head = (limit - len(marker)) // 2
    return output[:head] + marker + output[-(limit - len(marker) - head) :]


def new_command_logs(directory: Path, executable: str) -> tuple[Path, Path, Path]:
    """Create unique stdout/stderr files and a JSON index for one subprocess."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stem = uuid.uuid4().hex
    paths = tuple(directory / (stem + suffix) for suffix in (".stdout", ".stderr", ".json"))
    for path in paths[:2]:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
    paths[2].write_text(
        json.dumps(
            {
                "executable": Path(executable).name,
                "stdout": paths[0].name,
                "stderr": paths[1].name,
                "status": "running",
            }
        )
    )
    os.chmod(paths[2], 0o600)
    return paths


def finish_command_logs(index, stdout, stderr, *, status, returncode, **extra):
    """Record a subprocess's terminal status beside its durable stream files."""
    atomic_json(
        index,
        {
            **json.loads(Path(index).read_text()),
            **extra,
            "status": status,
            "returncode": returncode,
            "stdout_bytes": Path(stdout).stat().st_size,
            "stderr_bytes": Path(stderr).stat().st_size,
        },
    )


def kill_group(pid):
    """SIGKILL a process group that this process created with start_new_session."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        # The group already exited; there is nothing left to reap.
        return


def command(args, *, timeout=600, env=None, on_output=None, output_limit=None):
    """Stream redacted public logs; return original stripped stdout or raise.

    Two reader threads drain pipes concurrently. Only the required raw stdout
    return grows with output; stderr, redaction and diagnostics stay bounded.
    Each call owns immutable stream identities under $PHAI_COMMAND_LOG_DIR
    (or a temporary directory removed afterwards). ``on_output`` receives only
    redacted bytes and a ``stream`` keyword (stdout/stderr); both
    pipe readers may call it concurrently.
    ``output_limit`` retains only that many bytes per persisted stream and in
    the private stdout return, buffering tails until stream close for one write;
    callbacks still receive all redacted chunks as they arrive.
    """
    if output_limit is not None and output_limit <= 0:
        raise ValueError("output_limit must be positive")
    directory = os.environ.get("PHAI_COMMAND_LOG_DIR")
    temporary = tempfile.TemporaryDirectory() if not directory else None
    stdout_path, stderr_path, index = new_command_logs(
        Path(directory or temporary.name), str(args[0])
    )
    process = None
    status = "failed"
    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            **({"env": env} if env is not None else {}),
        )
        readers = OutputThreads(
            process,
            (stdout_path, stderr_path),
            output_secrets(env),
            lambda: kill_group(process.pid),
            on_output=on_output,
            output_limit=output_limit,
        )
        try:
            process.wait(timeout=timeout)
        except BaseException as exc:
            kill_group(process.pid)
            process.wait()
            readers.join()
            if isinstance(exc, subprocess.TimeoutExpired):
                with stderr_path.open("rb") as err, stdout_path.open("rb") as out:
                    detail = diagnostic(err) or diagnostic(out)
                exc.add_note("Last subprocess output before timeout:\n" + detail)
            raise
        finally:
            # An exited leader may have left descendants holding pipe writers.
            kill_group(process.pid)
            readers.join()
        if process.returncode:
            with stderr_path.open("rb") as err:
                detail = diagnostic(err)
            raise RuntimeError(
                f"{args[0]} {args[1] if len(args) > 1 else ''} failed "
                f"(exit {process.returncode}): {detail}"
            )
        status = "success"
        return readers.stdout.decode(errors="replace").strip()
    finally:
        finish_command_logs(
            index,
            stdout_path,
            stderr_path,
            status=status,
            returncode=process.returncode if process else None,
        )
        if temporary:
            temporary.cleanup()


def inspect_image(image):
    """Return Docker's inspect record for a local image, or None if it is absent."""
    try:
        return json.loads(command(["docker", "image", "inspect", image], timeout=30))[0]
    except RuntimeError:
        return None


def digest_tree(path):
    """Content digest of a directory (relative path, mode, bytes); rejects symlinks.

    Normalizes file modes to Git's two canonical file modes (0o755 if any execute bit is set,
    else 0o644) so umask-dependent checkouts and git-archive releases produce identical digests.
    """
    rows = []
    for item in sorted(Path(path).rglob("*")):
        if item.is_symlink():
            raise ValueError("Build context symlinks are not supported")
        if item.is_file():
            digest = hashlib.sha256()
            with item.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            rows.append(
                (
                    str(item.relative_to(path)),
                    0o755 if (item.stat().st_mode & 0o111) else 0o644,
                    digest.hexdigest(),
                )
            )
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def read_regular_bytes(path):
    """Read an untrusted output without following links or blocking on a FIFO.

    Open every directory relative to its already-open parent. Both directory
    and file descriptors remain bound to the checked objects across renames.
    """
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("regular-file path must not contain parent traversal")
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    descriptor = None
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("output must be a regular file")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            return stream.read()
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(directory)


def read_regular_json(path):
    """Decode JSON from the same checked regular-file descriptor."""
    return json.loads(read_regular_bytes(path))
