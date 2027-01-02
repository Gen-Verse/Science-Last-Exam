import asyncio
import ctypes
import errno
import fcntl
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from phai_eval.sdk.harness_runtime import (
    heal_file_mode,
    install_runtime,
    locked_cache_entry,
    readable_upload_path,
    write_world_readable_tar_gz,
)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class HostRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_private_umask_preserves_executables_and_links(self):
        self.addCleanup(os.umask, os.umask(0o077))
        tree = self.root / "tree"
        nested = tree / "a/b"
        nested.mkdir(parents=True)
        (nested / "data").touch()
        (nested / "cli").touch(mode=0o700)
        outside = self.root / "outside"
        outside.touch()
        (tree / "link").symlink_to(outside)
        bundle = self.root / "bundle.tar.gz"
        write_world_readable_tar_gz(tree, bundle)
        self.assertEqual(_mode(bundle), 0o644)
        self.assertEqual(_mode(outside), 0o600)
        with tarfile.open(bundle) as archive:
            members = {Path(member.name): member for member in archive}
            self.assertTrue(members[Path("link")].issym())
            for path in (tree, tree / "a", nested, nested / "cli", nested / "data"):
                expected = 0o644 if path.name == "data" else 0o755
                self.assertEqual(_mode(path), expected)
                self.assertEqual(members[path.relative_to(tree)].mode, expected)

    def test_private_upload_copy_lives_only_during_upload(self):
        self.addCleanup(os.umask, os.umask(0o077))
        source = self.root / "supplied"
        source.write_bytes(b"original")
        source.chmod(0o400)
        scratch = self.root / "scratch"
        with self.assertRaisesRegex(OSError, "interrupted"):
            with readable_upload_path(source, scratch) as copy:
                self.assertEqual(copy.parent.parent, scratch)
                self.assertEqual(_mode(copy.parent), 0o755)
                self.assertEqual(_mode(copy), 0o644)
                self.assertEqual(copy.read_bytes(), b"original")
                raise OSError("interrupted")
        self.assertFalse(copy.parent.exists())
        self.assertEqual(_mode(source), 0o400)
        source.chmod(0o444)
        with readable_upload_path(source, scratch) as readable:
            self.assertEqual(readable, source)
        self.assertEqual(_mode(source), 0o444)

    def test_upload_dereferences_readable_symlink_and_rejects_directories(self):
        source = self.root / "source"
        source.write_bytes(b"bundle")
        source.chmod(0o644)
        link = self.root / "link"
        link.symlink_to(source)
        scratch = self.root / "scratch"
        with readable_upload_path(link, scratch) as copy:
            self.assertEqual(copy.parent.parent, scratch)
            self.assertTrue(stat.S_ISREG(copy.lstat().st_mode))
            self.assertEqual(copy.read_bytes(), b"bundle")
            self.assertEqual(_mode(copy), 0o644)
        self.assertFalse(copy.parent.exists())
        self.assertTrue(link.is_symlink())
        with self.assertRaises(ValueError), readable_upload_path(self.root, scratch):
            self.fail("A directory cannot be uploaded as a file")

    def test_cache_hit_heals_without_building_or_chmodding_link_targets(self):
        target = self.root / "entry"
        target.mkdir()
        bundle = target / "bundle"
        bundle.touch(mode=0o600)

        def valid(entry):
            heal_file_mode(entry / "bundle")
            return True

        cached = locked_cache_entry(self.root, "entry", is_valid=valid, build=self.fail)
        self.assertEqual(cached, target)
        self.assertEqual(_mode(bundle), 0o644)
        heal_file_mode(bundle, 0o755)
        self.assertEqual(_mode(bundle), 0o755)
        link = target / "symlink"
        link.symlink_to(bundle)
        with self.assertRaises(ValueError):
            heal_file_mode(link)
        self.assertEqual(_mode(bundle), 0o755)

    def test_concurrent_misses_share_one_build_under_lock(self):
        barrier = threading.Barrier(6, timeout=10)
        builds = []

        def build(ready):
            with (self.root / "entry.lock").open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            builds.append(ready)
            (ready / "complete").touch()

        def fetch():
            barrier.wait()
            return locked_cache_entry(
                self.root, "entry", is_valid=lambda path: (path / "complete").exists(), build=build
            )

        with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
            futures = [pool.submit(fetch) for _ in range(barrier.parties)]
            for future in futures:
                self.assertEqual(future.result(), self.root / "entry")
        self.assertEqual(len(builds), 1)

    def test_old_directory_survives_failed_builds_and_is_replaced_before_cleanup(self):
        target = self.root / "entry"
        target.mkdir()
        marker = target / "version"
        marker.write_text("old")

        def refresh(build):
            return locked_cache_entry(
                self.root,
                "entry",
                is_valid=lambda p: (p / "version").read_text() == "new",
                build=build,
            )

        def broken(ready):
            (ready / "partial").touch()
            raise OSError("download failed")

        with self.assertRaisesRegex(OSError, "download failed"):
            refresh(broken)
        with self.assertRaisesRegex(ValueError, "Invalid cache build"):
            refresh(lambda ready: (ready / "version").write_text("bad"))
        self.assertEqual(marker.read_text(), "old")

        def build(ready):
            (ready / "version").write_text("new")
            self.assertEqual(marker.read_text(), "old")

        cleanup = tempfile.TemporaryDirectory.cleanup
        observed = []

        def observe_cleanup(directory):
            staging = Path(directory.name)
            retired = [path.read_text() for path in staging.rglob("version")]
            observed.append((marker.read_text(), retired))
            cleanup(directory)
            self.assertFalse(staging.exists())

        with patch.object(tempfile.TemporaryDirectory, "cleanup", observe_cleanup):
            self.assertEqual(refresh(build), target)
        self.assertEqual(marker.read_text(), "new")
        self.assertEqual(observed, [("new", ["old"])])
        self.assertEqual(set(self.root.iterdir()), {target, self.root / "entry.lock"})

    def refresh_entry(self):
        return locked_cache_entry(
            self.root,
            "entry",
            is_valid=lambda path: (path / "complete").exists(),
            build=lambda path: (path / "complete").write_text("built"),
        )

    def test_unsupported_swap_falls_back_on_linux_and_darwin(self):
        target = self.root / "entry"
        target.mkdir()
        old = target / "old"
        for platform, symbol in (("linux", "renameat2"), ("darwin", "renamex_np")):
            for code in (None, errno.ENOSYS, errno.EINVAL, *{errno.EOPNOTSUPP, errno.ENOTSUP}):
                with self.subTest(platform=platform, code=code):
                    old.touch()
                    libc = SimpleNamespace()
                    if code is not None:
                        exchange = Mock(return_value=-1)
                        setattr(libc, symbol, exchange)
                    with (
                        patch.object(sys, "platform", platform),
                        patch.object(ctypes, "CDLL", return_value=libc),
                        patch.object(ctypes, "get_errno", return_value=code),
                    ):
                        self.assertEqual(self.refresh_entry(), target)
                    if code is not None:
                        exchange.assert_called_once()
                        self.assertEqual(exchange.call_args.args[-2:], (os.fsencode(target), 2))
                        self.assertIs(exchange.restype, ctypes.c_int)
                    self.assertFalse(old.exists())
                    self.assertEqual((target / "complete").read_text(), "built")
                    (target / "complete").unlink()
                    self.assertEqual(set(self.root.iterdir()), {target, self.root / "entry.lock"})

    def test_fallback_rolls_back_failed_publication(self):
        target = self.root / "entry"
        target.mkdir()
        (target / "old").write_text("original")

        def fail(ready, destination):
            self.assertEqual(destination, target)
            self.assertFalse(target.exists())
            self.assertEqual((ready.parent / "replaced" / "old").read_text(), "original")
            raise OSError("publication failed")

        with (
            patch.object(ctypes, "CDLL", return_value=SimpleNamespace()),
            patch.object(Path, "rename", fail),
            self.assertRaisesRegex(OSError, "publication failed"),
        ):
            self.refresh_entry()
        self.assertEqual((target / "old").read_text(), "original")
        self.assertEqual(set(self.root.iterdir()), {target, self.root / "entry.lock"})

    def test_unexpected_swap_error_does_not_attempt_fallback(self):
        target = self.root / "entry"
        target.mkdir()
        (target / "old").touch()
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(
                ctypes, "CDLL", return_value=SimpleNamespace(renameat2=Mock(return_value=-1))
            ),
            patch.object(ctypes, "get_errno", return_value=errno.EACCES),
            self.assertRaises(PermissionError),
        ):
            self.refresh_entry()
        self.assertTrue((target / "old").is_file())

    def test_stale_cache_symlink_is_replaced_without_following_it(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "complete").write_text("unrelated")
        target = self.root / "entry"
        for swap in (nullcontext(), patch.object(ctypes, "CDLL", return_value=SimpleNamespace())):
            target.symlink_to(outside)
            with swap:
                self.refresh_entry()
            self.assertFalse(target.is_symlink())
            self.assertEqual((target / "complete").read_text(), "built")
            self.assertEqual((outside / "complete").read_text(), "unrelated")
            shutil.rmtree(target)
        for name in ("", ".", "..", "nested/path", str(self.root)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                locked_cache_entry(self.root, name, is_valid=self.fail, build=self.fail)

    def test_isolated_stdlib_import_and_python310_syntax(self):
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-I",
                "-S",
                "-c",
                """
import ast, pathlib, sys
sys.path.insert(0, "src")
import phai_eval.sdk.harness_runtime as runtime
ast.parse(pathlib.Path(runtime.__file__).read_text(), feature_version=(3, 10))
assert not any(name.startswith(("phai_relay", "phai_eval.contracts", "phai_eval.metrics",
                                "phai_eval.relay", "phai_eval.runners", "harbor"))
               for name in sys.modules)
""",
            ],
            cwd=Path(__file__).resolve().parents[2],
            check=True,
        )


class _ExitError(Exception):
    pass


class ContainerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.primary = self.root / "opt" / "runtime"
        self.fallback = self.root / "tmp" / "agent's runtime"
        self.existing = self.fallback / "previous"
        self.existing.mkdir(parents=True)
        (self.existing / "keep").write_text("preserved")
        self.roles = []
        self.source = self.root / "bundle.tar.gz"
        self.cli = self.root / "tree" / "cli"
        self.cli.parent.mkdir()
        self.cli.write_text('#!/bin/sh\ntest "$1" = --version && echo tool-v1.2.3\n')
        self.cli.chmod(0o700)
        write_world_readable_tar_gz(self.cli.parent, self.source)
        self.source.chmod(0o600)
        self.options = dict(
            scratch_dir=self.root / "scratch",
            primary_root=str(self.primary),
            fallback_root=str(self.fallback),
            exec_as_root=self.read_only,
            exec_as_agent=self.agent,
            upload_file=self.upload,
            version_argv=lambda stage: [f"{stage}/cli", "--version"],
            expected_version="1.2.3",
            exit_errors=(_ExitError,),
        )

    async def upload(self, source, destination):
        self.assertEqual(_mode(source) & 0o444, 0o444)
        self.assertEqual(_mode(Path(destination).parent), 0o755)
        shutil.copyfile(source, destination)

    async def read_only(self, command):
        self.roles.append("root")
        return SimpleNamespace(return_code=1, stderr="Read-only file system", stdout="")

    def execute(self, role, command):
        self.roles.append(role)
        result = subprocess.run(["sh", "-ec", command], capture_output=True, text=True)
        return SimpleNamespace(
            return_code=result.returncode, stdout=result.stdout, stderr=result.stderr
        )

    async def agent(self, command):
        return self.execute("agent", command)

    def assert_clean_fallback(self):
        self.assertEqual(self.roles[0], "root")
        self.assertNotIn("root", self.roles[1:])
        self.assertEqual(set(self.fallback.iterdir()), {self.existing})
        self.assertEqual((self.existing / "keep").read_text(), "preserved")
        self.assertEqual(list((self.root / "scratch").iterdir()), [])

    async def test_primary_install_under_private_umask(self):
        async def root(command):
            return self.execute("root", command)

        self.addCleanup(os.umask, os.umask(0o077))
        self.options["exec_as_root"] = root
        stage = Path(await install_runtime(self.source, **self.options))
        self.assertEqual(stage.parent, self.primary)
        self.assertEqual(_mode(self.primary.parent), 0o755)
        self.assertEqual(_mode(stage / "cli"), 0o755)
        self.assertEqual(self.roles, ["root", "root"])
        self.assertEqual(_mode(self.source), 0o600)

    async def test_read_only_root_uses_agent_and_keeps_prior_installation(self):
        stage = Path(await install_runtime(self.source, **self.options))
        self.assertEqual(stage.parent, self.fallback)
        self.assertEqual(set(stage.iterdir()), {stage / "cli"})
        self.assertTrue(self.existing.is_dir())
        self.assertEqual(self.roles, ["root", "agent", "agent"])

    async def test_raised_probe_failure_and_single_binary(self):
        async def unavailable(command):
            self.roles.append("root")
            raise _ExitError("read only")

        self.options.update(exec_as_root=unavailable, binary_name="cli")
        stage = Path(await install_runtime(self.cli, **self.options))
        self.assertEqual(stage.parent, self.fallback)
        self.assertEqual(_mode(stage / "cli"), 0o555)
        self.assertEqual(self.roles, ["root", "agent", "agent"])

    async def test_dangling_bundle_link_survives_extraction_with_short_tar_flags(self):
        (self.cli.parent / "link").symlink_to("missing")
        write_world_readable_tar_gz(self.cli.parent, self.source)
        tar = self.root / "tar"
        original = shutil.which("tar")
        tar.write_text('#!/bin/sh\n[ "$1" = -xzof ] || exit 2\nexec "$TAR_EXE" "$@"\n')
        tar.chmod(0o755)
        with patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", TAR_EXE=original):
            stage = Path(await install_runtime(self.source, **self.options))
        self.assertEqual((stage / "link").readlink(), Path("missing"))

    async def test_invalid_names_and_relative_roots_are_rejected_before_probe(self):
        for key, value in (
            ("binary_name", ".upload"),
            ("binary_name", ""),
            ("binary_name", str(Path("..") / "x")),
            ("primary_root", "opt"),
            ("fallback_root", "tmp"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                await install_runtime(self.source, **{**self.options, key: value})
        self.assertEqual(self.roles, [])

    async def test_cancellation_survives_cleanup_failure_during_upload_or_extraction(self):
        for phase in ("upload", "extract"):
            for interrupt in (asyncio.CancelledError, KeyboardInterrupt):
                with self.subTest(phase=phase, interrupt=interrupt):
                    await self.check_interruption(phase, interrupt(phase))

    async def check_interruption(self, phase, interruption):
        self.roles.clear()

        async def upload(source, destination):
            if phase == "upload":
                raise interruption
            await self.upload(source, destination)

        async def agent(command):
            if command.startswith("rm "):
                self.roles.append("cleanup")
                raise _ExitError("cleanup failed")
            if len(self.roles) == 2:
                raise interruption
            return await self.agent(command)

        self.options.update(upload_file=upload, exec_as_agent=agent)
        with self.assertRaises(type(interruption)) as raised:
            await install_runtime(self.source, **self.options)
        self.assertIs(raised.exception, interruption)
        self.assertEqual(self.roles, ["root", "agent", "cleanup"])
        self.assertEqual(list((self.root / "scratch").iterdir()), [])

    async def test_cancellation_survives_scratch_cleanup_failure(self):
        async def cancel(source, destination):
            raise asyncio.CancelledError("upload")

        cleanup = tempfile.TemporaryDirectory.cleanup

        def fail_cleanup(directory):
            cleanup(directory)
            raise OSError("denied")

        self.options["upload_file"] = cancel
        with (
            patch.object(tempfile.TemporaryDirectory, "cleanup", fail_cleanup),
            self.assertRaisesRegex(asyncio.CancelledError, "upload"),
        ):
            await install_runtime(self.source, **self.options)

    async def test_cancelling_in_flight_copy_releases_scratch_directory(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        copyfile = shutil.copyfile

        def slow_copy(source, destination):
            copyfile(source, destination)
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)

        with patch.object(shutil, "copyfile", slow_copy):
            task = asyncio.create_task(install_runtime(self.source, **self.options))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assert_clean_fallback()
            finally:
                release.set()

    async def test_partial_upload_failure(self):
        async def interrupted(source, destination):
            Path(destination).write_bytes(b"partial")
            raise OSError("upload interrupted")

        self.options["upload_file"] = interrupted
        with self.assertRaisesRegex(OSError, "upload interrupted"):
            await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()

    async def test_cleanup_error_reports_both_failures_without_escalating(self):
        async def interrupted(source, destination):
            raise OSError("upload interrupted")

        async def cannot_remove(command):
            if command.startswith("rm "):
                self.roles.append("agent")
                return SimpleNamespace(return_code=1, stderr="permission denied", stdout="")
            return await self.agent(command)

        self.options.update(upload_file=interrupted, exec_as_agent=cannot_remove)
        with self.assertRaisesRegex(RuntimeError, "upload interrupted.*permission denied"):
            await install_runtime(self.source, **self.options)
        self.assertEqual(self.roles, ["root", "agent", "agent"])

    async def test_extraction_trap_cleans_before_runner_returns(self):
        with tarfile.open(self.source, "w:gz") as archive:
            archive.addfile(tarfile.TarInfo("partial"))
            archive.addfile(tarfile.TarInfo("partial/child"))

        async def agent(command):
            result = await self.agent(command)
            if result.return_code:
                self.assertEqual(set(self.fallback.iterdir()), {self.existing})
                raise _ExitError(result.stderr)
            return result

        self.options["exec_as_agent"] = agent
        with self.assertRaisesRegex(_ExitError, "partial/child"):
            await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()

    async def test_version_mismatch_after_successful_command(self):
        self.options["expected_version"] = "1.2"
        with self.assertRaisesRegex(RuntimeError, "version mismatch.*tool-v1.2.3"):
            await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()

    async def test_failed_version_command_cannot_pass_on_matching_stdout(self):
        self.options["version_argv"] = lambda stage: ["sh", "-c", "echo 1.2.3 && exit 1"]
        with self.assertRaisesRegex(RuntimeError, "failed.*1.2.3"):
            await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()

    async def test_enospc_from_raised_exit_error(self):
        async def agent(command):
            if len(self.roles) == 2 and not command.startswith("rm "):
                raise _ExitError("tar: cli: No space left on device")
            return await self.agent(command)

        self.options["exec_as_agent"] = agent
        with self.assertRaisesRegex(RuntimeError, "ENOSPC.*tar: cli: No space left"):
            await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()

    async def test_enospc_preserves_tar_diagnostic_and_cleans(self):
        tar = self.root / "tar"
        tar.write_text("#!/bin/sh\necho 'tar: cli: No space left on device' >&2\nexit 2\n")
        tar.chmod(0o755)
        with patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"):
            with self.assertRaisesRegex(RuntimeError, "ENOSPC.*tar: cli: No space left"):
                await install_runtime(self.source, **self.options)
        self.assert_clean_fallback()
