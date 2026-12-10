import ast
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('run_closeloop_test', ROOT / 'scripts/run_closeloop.py')
closeloop = importlib.util.module_from_spec(spec); spec.loader.exec_module(closeloop)
FROZEN = {'harbor_version': '0.24.0'}


class HarborVersionTests(unittest.TestCase):
    def installed(self, version):
        return patch.object(closeloop.importlib.metadata, 'version', return_value=version)

    def test_frozen_release_is_accepted_on_both_backends(self):
        with self.installed('0.24.0'):
            for backend in ('standard', 'bridge'):
                self.assertEqual(closeloop.harbor_runtime(FROZEN, docker_backend=backend), '0.24.0')

    def test_other_release_is_refused_by_default(self):
        with self.installed('0.26.0'), self.assertRaisesRegex(ValueError, '--allow-unfrozen-harbor'):
            closeloop.harbor_runtime(FROZEN)

    def test_other_release_runs_only_when_allowed_on_the_standard_backend(self):
        with self.installed('0.26.0'):
            self.assertEqual(closeloop.harbor_runtime(FROZEN, allow_unfrozen_harbor=True), '0.26.0')
            with self.assertRaisesRegex(ValueError, 'bridge backend'):
                closeloop.harbor_runtime(FROZEN, allow_unfrozen_harbor=True, docker_backend='bridge')

    def test_allow_flag_defaults_from_environment(self):
        seen = {}
        def check(**kwargs):
            seen.update(kwargs)
            return {}
        with patch.dict(closeloop.os.environ, SLE_ALLOW_UNFROZEN_HARBOR='1'), \
             patch.object(closeloop, 'load_secret_env'), patch.object(closeloop, 'verify_frozen', side_effect=check), \
             patch('builtins.print'):
            self.assertEqual(closeloop.main(['fixture', '--check']), 0)
        self.assertTrue(seen['allow_unfrozen_harbor'])
        self.assertEqual(seen['docker_backend'], 'standard')


class TaskChecksumTests(unittest.TestCase):
    def test_checksum_matches_harbor_024_without_importing_harbor(self):
        if importlib.util.find_spec('dirhash') is None:
            self.skipTest('dirhash is installed with the closeloop runtime')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'sub').mkdir()
            (root / 'a.txt').write_bytes(b'alpha\n'); (root / 'sub/b.bin').write_bytes(b'beta\n')
            with patch.dict(sys.modules, {'harbor': None, 'harbor.models.task.task': None}):
                checksum = closeloop.task_checksum(root)
        # Value of Harbor 0.24.0's Task.checksum (dirhash 0.5.0, sha256) for this tree.
        self.assertEqual(checksum, '2d009f449908ae62045abec45be5dbc154643802e66a1666d7bafee8e113cc89')

    def test_missing_dirhash_is_a_clear_error(self):
        with patch.dict(sys.modules, {'dirhash': None}), self.assertRaisesRegex(ValueError, 'requirements.lock'):
            closeloop.task_checksum(ROOT)


class ControllerSourceTests(unittest.TestCase):
    def test_controller_modules_parse(self):
        for path in sorted((ROOT / 'harness/closeloop').glob('*.py')):
            with self.subTest(path=path.name):
                ast.parse(path.read_text(), str(path))


if __name__ == '__main__':
    unittest.main()
