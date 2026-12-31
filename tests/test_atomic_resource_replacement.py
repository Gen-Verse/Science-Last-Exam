"""Resource recovery must preserve old targets until validated replacement."""
import contextlib
import hashlib
import io
import json
import os
import stat
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import fetch_task_data as fetcher


class AtomicResourceTests(unittest.TestCase):
    def invoke(self, root, snapshot, members):
        release = root / 'releases/v1'; release.mkdir(parents=True)
        (release / 'release.json').write_text(json.dumps({
            'datasets': {'data': 'test/data'}, 'revisions': {'data': 'pinned'}}))
        with patch.object(fetcher, 'ROOT', root), patch.object(fetcher, 'RELEASE', release), \
             patch.object(fetcher, 'load_secret_env'), patch.object(fetcher, 'select_tasks', return_value=[]), \
             patch.object(fetcher, 'members_for_tasks', return_value=members), \
             patch('huggingface_hub.snapshot_download', return_value=str(snapshot)), \
             patch.object(sys, 'argv', ['fetch_task_data.py', '--only', 'data']), \
             contextlib.redirect_stdout(io.StringIO()):
            fetcher.main()

    def resources(self, directory):
        root = Path(directory) / 'checkout'; root.mkdir()
        snapshot = Path(directory) / 'snapshot'; snapshot.mkdir()
        (snapshot / 'asset').write_bytes(b'good')
        member = dict(path='asset', dataset='data', size=4,
                      sha256=hashlib.sha256(b'good').hexdigest())
        (root / 'asset').write_bytes(b'old')
        os.link(root / 'asset', root / 'alias')
        return root, snapshot, member

    def test_repair_does_not_write_through_old_hardlinked_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            self.invoke(root, snapshot, [member])
            self.assertEqual((root / 'asset').read_bytes(), b'good')
            self.assertEqual((root / 'alias').read_bytes(), b'old')

    def test_interrupted_copy_keeps_old_target_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            def interrupted(source, target):
                Path(target).write_bytes(b'par')
                raise OSError('simulated interrupted write')
            with patch.object(fetcher.shutil, 'copyfile', side_effect=interrupted):
                with self.assertRaises(OSError):
                    self.invoke(root, snapshot, [member])
            self.assertEqual((root / 'asset').read_bytes(), b'old')
            self.assertEqual((root / 'alias').read_bytes(), b'old')
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['alias', 'asset', 'releases'])

    def test_incomplete_copy_is_not_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            with patch.object(fetcher.shutil, 'copyfile', side_effect=lambda s, t: Path(t).write_bytes(b'bad')):
                with self.assertRaises((OSError, SystemExit)):
                    self.invoke(root, snapshot, [member])
            self.assertEqual((root / 'asset').read_bytes(), b'old')

    def test_repair_preserves_private_existing_resource_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            (root / 'asset').chmod(0o600)
            self.invoke(root, snapshot, [member])
            self.assertEqual(stat.S_IMODE((root / 'asset').stat().st_mode), 0o600)

    def test_new_regular_resource_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            (root / 'asset').unlink()
            self.invoke(root, snapshot, [member])
            self.assertEqual(stat.S_IMODE((root / 'asset').stat().st_mode), 0o600)

    def test_new_duplicate_resources_remain_hardlinked(self):
        with tempfile.TemporaryDirectory() as directory:
            root, snapshot, member = self.resources(directory)
            (root / 'asset').chmod(0o600)
            (snapshot / 'second').write_bytes(b'good')
            self.invoke(root, snapshot, [member, dict(member, path='second')])
            self.assertEqual((root / 'asset').stat().st_ino, (root / 'second').stat().st_ino)
            self.assertEqual((root / 'second').read_bytes(), b'good')


if __name__ == '__main__':
    unittest.main()
