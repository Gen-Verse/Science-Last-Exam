"""Preflight resource integrity without Docker, credentials or downloads."""
import hashlib
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('integrity_preflight', ROOT / 'scripts/check_setup.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class IntegrityPreflightTests(unittest.TestCase):
    def test_data_status_distinguishes_correct_corrupt_and_missing_files(self):
        for content, expected in [(b'good', True), (b'evil', False), (b'', False), (None, False)]:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'requirements.txt').write_text('')
                if content is not None:
                    (root / 'asset').write_bytes(content)
                member = dict(path='asset', dataset='data', size=4,
                              sha256=hashlib.sha256(b'good').hexdigest())
                with patch.object(checker, 'ROOT', root), patch.object(checker, 'load_secret_env'), \
                     patch.object(checker, 'select_tasks', return_value=[]), \
                     patch.object(checker, 'members_for_tasks', return_value=[member]), \
                     patch.object(checker, 'run', return_value=None), \
                     patch.object(checker, 'report') as report, patch.object(sys, 'argv', ['check_setup.py']):
                    checker.main()
                data = [call for call in report.call_args_list if call.args[1] == 'Task data']
                self.assertEqual(len(data), 1)
                self.assertEqual(data[0].args[0], expected)


if __name__ == '__main__':
    unittest.main()
