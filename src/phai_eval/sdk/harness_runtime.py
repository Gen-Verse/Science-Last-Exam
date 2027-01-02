"""Host cache publication and container installation for pinned harness runtimes."""

import asyncio
import ctypes
import errno
import fcntl
import os
import re
import shlex
import shutil
import stat
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Protocol


def heal_file_mode(path: Path, mode: int = 0o644) -> None:
    """Only worker-owned cache files may be repaired in place."""
    current = path.lstat().st_mode
    if not stat.S_ISREG(current):
        raise ValueError(f"Expected a regular cache file: {path}")
    if stat.S_IMODE(current) != mode:
        path.chmod(mode)


def ensure_tree_readable(tree: Path) -> None:
    """Normalize a private build tree without following npm's symlinks."""
    if not stat.S_ISDIR(tree.lstat().st_mode):
        raise ValueError(f"Expected a bundle directory: {tree}")
    tree.chmod(0o755)
    for path in tree.iterdir():
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            ensure_tree_readable(path)
        elif stat.S_ISREG(mode):
            path.chmod(0o755 if mode & 0o111 else 0o644)


def write_world_readable_tar_gz(tree: Path, out_tgz: Path) -> None:
    ensure_tree_readable(tree)
    with tarfile.open(out_tgz, "w:gz") as archive:
        archive.add(tree, arcname=".")
    heal_file_mode(out_tgz)


@contextmanager
def _upload_target(path: Path, scratch_dir: Path) -> Iterator[Path]:
    mode = path.lstat().st_mode
    if stat.S_ISREG(mode) and mode & 0o444 == 0o444:
        yield path
        return
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"Expected a regular upload file: {path}")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    directory = tempfile.TemporaryDirectory(dir=scratch_dir)
    try:
        yield Path(directory.name) / path.name
    except BaseException:
        with suppress(BaseException):
            directory.cleanup()
        raise
    else:
        directory.cleanup()


def _copy_upload(source: Path, target: Path) -> None:
    shutil.copyfile(source, target)
    target.chmod(0o644)
    target.parent.chmod(0o755)


@contextmanager
def readable_upload_path(path: Path, scratch_dir: Path) -> Iterator[Path]:
    """An upload can land as root even when the agent must open it."""
    with _upload_target(path, scratch_dir) as target:
        if target != path:
            _copy_upload(path, target)
        yield target


def _try_exchange(ready: Path, target: Path) -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(ready), os.fsencode(target)
    if sys.platform == "linux":
        swap = getattr(libc, "renameat2", None)
        if swap is None:
            return False
        swap.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        at_fdcwd, rename_exchange = -100, 2
        args = (at_fdcwd, source, at_fdcwd, destination, rename_exchange)
    elif sys.platform == "darwin":
        swap = getattr(libc, "renamex_np", None)
        if swap is None:
            return False
        swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename_swap = 2
        args = (source, destination, rename_swap)
    else:
        return False
    swap.restype = ctypes.c_int
    if swap(*args) == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
        return False
    raise OSError(code, os.strerror(code), target)


def _publish(ready: Path, target: Path) -> None:
    if not os.path.lexists(target):
        ready.rename(target)
        return

    if _try_exchange(ready, target):
        return

    # Without atomic exchange only readers holding the entry lock are
    # protected from the interval between renames.
    replaced = ready.parent / "replaced"
    os.rename(target, replaced)
    try:
        ready.rename(target)
    except BaseException:
        os.rename(replaced, target)
        raise


def _check_name(name: str) -> None:
    if not name or name == ".." or PurePosixPath(name).name != name:
        raise ValueError(f"Expected a single path component: {name!r}")


def locked_cache_entry(
    cache_dir: Path,
    name: str,
    *,
    is_valid: Callable[[Path], bool],
    build: Callable[[Path], None],
) -> Path:
    """Build into an empty directory. Its parent is disposable scratch space.

    Both callbacks run under the per-entry lock. The caller owns validity
    checks and may heal modes on valid hits. The cache must be trusted.
    """
    _check_name(name)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / name
    with (cache_dir / f"{name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.is_symlink() and target.is_dir() and is_valid(target):
            return target
        with tempfile.TemporaryDirectory(dir=cache_dir, prefix=f".{name}-") as temporary:
            ready = Path(temporary) / "ready"
            ready.mkdir()
            build(ready)
            if ready.is_symlink() or not ready.is_dir() or not is_valid(ready):
                raise ValueError(f"Invalid cache build for {name}")
            _publish(ready, target)
    return target


class _Result(Protocol):
    return_code: int
    stdout: str | None
    stderr: str | None


_Run = Callable[[str], Awaitable[_Result]]


def _shell(script: str, *args: str) -> str:
    return shlex.join(["sh", "-ec", script, "install", *args])


_PREPARE = """\
umask 022
mkdir -p -m 755 "$1"
mkdir -m 755 "$2"
"""

_INSTALL = """\
stage=$1
binary=$2
shift 2
trap 'rm -rf -- "$stage"' EXIT
if [ -n "$binary" ]; then
    cp "$stage/.upload" "$stage/$binary"
    chmod 555 "$stage/$binary"
else
    tar -xzof "$stage/.upload" -C "$stage"
fi
rm -f "$stage/.upload"
chmod -R a+rX "$stage"
"$@"
trap - EXIT
"""


def _check_result(result: _Result, stage: str) -> None:
    if result.return_code:
        detail = (result.stderr or result.stdout or f"exit {result.return_code}").strip()
        raise RuntimeError(f"Runtime install at {stage} failed: {detail}")


async def install_runtime(
    source: Path,
    *,
    scratch_dir: Path,
    primary_root: str,
    fallback_root: str,
    exec_as_root: _Run,
    exec_as_agent: _Run,
    upload_file: Callable[[Path, str], Awaitable[None]],
    version_argv: Callable[[str], Sequence[str]],
    expected_version: str,
    binary_name: str | None = None,
    exit_errors: tuple[type[Exception], ...] = (),
) -> str:
    """Return the fresh install directory only after the pinned version matches.

    Supply trusted absolute roots and a verified tar.gz or single binary.
    Runners take a shell command and return an exit result or raise one of
    exit_errors. Only the initial directory probe may change runners.
    """
    if binary_name is not None:
        _check_name(binary_name)
        if binary_name == ".upload":
            raise ValueError("Reserved upload name")
    if not expected_version or not all(
        PurePosixPath(root).is_absolute() for root in (primary_root, fallback_root)
    ):
        raise ValueError("Expected a pinned version and absolute installation roots")

    # mkdir without -p on a unique child probes the actual mount and ensures
    # cleanup can never remove a pre-existing installation.
    name = f".install-{uuid.uuid4().hex}"
    stage = str(PurePosixPath(primary_root) / name)
    run = exec_as_root
    try:
        prepared = await run(_shell(_PREPARE, primary_root, stage))
    except exit_errors:
        prepared = None
    if prepared is None or prepared.return_code:
        run = exec_as_agent
        stage = str(PurePosixPath(fallback_root) / name)
        _check_result(await run(_shell(_PREPARE, fallback_root, stage)), stage)

    cleanup = shlex.join(["rm", "-rf", "--", stage])
    try:
        # Cancellation cannot stop a worker thread. Keep the temporary
        # directory in the task's scope before dispatching the copy.
        with _upload_target(source, scratch_dir) as upload:
            if upload != source:
                await asyncio.to_thread(_copy_upload, source, upload)
            await upload_file(upload, f"{stage}/.upload")
        command = _shell(_INSTALL, stage, binary_name or "", *version_argv(stage))
        result = await run(command)
        _check_result(result, stage)
        stdout = (result.stdout or "").strip()
        if not re.search(r"(?<![0-9.])" + re.escape(expected_version) + r"(?![0-9.])", stdout):
            raise RuntimeError(
                f"Runtime version mismatch: expected {expected_version}, got {stdout[:200]}"
            )
    except Exception as error:
        # The shell trap cannot see upload failures or host-side version checks.
        detail = str(error)
        try:
            _check_result(await run(cleanup), stage)
        except (OSError, RuntimeError, *exit_errors) as cleanup_error:
            raise RuntimeError(f"{detail} (cleanup failed: {cleanup_error})") from cleanup_error
        if (
            isinstance(error, OSError)
            and error.errno == errno.ENOSPC
            or "No space left on device" in detail
            or "ENOSPC" in detail
        ):
            raise RuntimeError(f"ENOSPC installing runtime at {stage}: {detail}") from error
        raise
    except BaseException:
        with suppress(BaseException):
            await run(cleanup)
        raise
    return stage
