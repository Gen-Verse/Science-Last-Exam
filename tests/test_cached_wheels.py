"""Verified preparation caches work without a network connection."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import fetch_end_to_end_binaries as binaries


class CachedWheelsTests(unittest.TestCase):
    def prepare(self, root, cached):
        content = b'verified fixture wheel'
        filename = 'example-1.0-py3-none-any.whl'
        root.joinpath('wheels').mkdir()
        root.joinpath('openfoam9.deb').write_bytes(b'deb fixture')
        root.joinpath('openfoam9.sha256').write_text(
            hashlib.sha256(b'deb fixture').hexdigest() + '  openfoam9.deb\n')
        root.joinpath('wheels.sha256').write_text(
            hashlib.sha256(content).hexdigest() + '  ' + filename + '\n')
        if cached is not None:
            root.joinpath('wheels', filename).write_bytes(cached)
        return filename, content

    def test_verified_cache_never_contacts_pypi(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            filename, _ = self.prepare(root, b'verified fixture wheel')
            with patch.object(binaries, 'ENVIRONMENT', root), \
                 patch.object(binaries.urllib.request, 'urlopen', side_effect=AssertionError('network')), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                binaries.main()
            self.assertEqual(json.loads(output.getvalue()), {'openfoam9.deb': 'present', filename: 'present'})

    def test_missing_and_corrupt_wheels_are_resolved_and_downloaded(self):
        for cached in (None, b'corrupt'):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                filename, content = self.prepare(root, cached)
                url = 'https://example.invalid/' + filename
                metadata = json.dumps({'urls': [{'filename': filename, 'url': url}]}).encode()
                with patch.object(binaries, 'ENVIRONMENT', root), \
                     patch.object(binaries.urllib.request, 'urlopen', side_effect=[io.BytesIO(metadata), io.BytesIO(content)]) as request, \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    binaries.main()
                self.assertEqual(request.call_count, 2)
                self.assertEqual(request.call_args_list[1].args, (url,))
                self.assertEqual(root.joinpath('wheels', filename).read_bytes(), content)
                self.assertEqual(json.loads(output.getvalue())[filename], 'downloaded')

    def test_replacement_download_still_requires_matching_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            filename, _ = self.prepare(root, b'corrupt')
            metadata = json.dumps({'urls': [{'filename': filename, 'url': 'https://example.invalid/wheel'}]}).encode()
            with patch.object(binaries, 'ENVIRONMENT', root), \
                 patch.object(binaries.urllib.request, 'urlopen', side_effect=[io.BytesIO(metadata), io.BytesIO(b'wrong')]), \
                 self.assertRaisesRegex(SystemExit, 'Checksum mismatch'):
                binaries.main()
            self.assertEqual(root.joinpath('wheels', filename).read_bytes(), b'corrupt')
            self.assertFalse(root.joinpath('wheels', filename + '.part').exists())


if __name__ == '__main__':
    unittest.main()
