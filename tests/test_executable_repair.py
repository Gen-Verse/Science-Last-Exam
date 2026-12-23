"""Restore executable bits without fetching already verified resources."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import fetch_task_data as fetcher


class ExecutableRepairTests(unittest.TestCase):
    def test_intact_executable_permissions_repaired_without_download(self):
        for executable in (True, False):
            with self.subTest(executable=executable), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                release = root / 'releases/v1'; release.mkdir(parents=True)
                (release / 'release.json').write_text(json.dumps({
                    'datasets': {'data': 'test/data'}, 'revisions': {'data': 'pinned'}}))
                target = root / 'tool.sh'; target.write_bytes(b'echo hello\n'); target.chmod(0o644)
                member = dict(path='tool.sh', dataset='data', size=target.stat().st_size,
                              sha256=hashlib.sha256(target.read_bytes()).hexdigest(), executable=executable)
                with patch.object(fetcher, 'ROOT', root), patch.object(fetcher, 'RELEASE', release), \
                     patch.object(fetcher, 'load_secret_env'), patch.object(fetcher, 'select_tasks', return_value=[]), \
                     patch.object(fetcher, 'members_for_tasks', return_value=[member]), \
                     patch('huggingface_hub.snapshot_download') as download, \
                     patch.object(sys, 'argv', ['fetch_task_data.py', '--only', 'data']), \
                     contextlib.redirect_stdout(io.StringIO()):
                    fetcher.main()
                download.assert_not_called()
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755 if executable else 0o644)
                self.assertEqual(target.read_bytes(), b'echo hello\n')


if __name__ == '__main__':
    unittest.main()
