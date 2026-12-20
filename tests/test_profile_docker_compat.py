"""Reject ambiguous compatibility settings before selecting a network mode."""
import json
from pathlib import Path
import tempfile
import unittest

import evaluate


class DockerCompatibilityProfileTests(unittest.TestCase):
    def profile(self, **settings):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'agent.json'
            path.write_text(json.dumps({'agent': 'codex', 'model': 'test-model',
                                        'version': '1.2.3', **settings}))
            return evaluate.load_profile(path)

    def test_omitted_compatibility_defaults_to_false(self):
        self.assertIs(self.profile()['docker_compat'], False)

    def test_explicit_booleans_are_preserved(self):
        for value in (False, True):
            with self.subTest(value=value):
                self.assertIs(self.profile(docker_compat=value)['docker_compat'], value)

    def test_non_booleans_are_rejected(self):
        for value in ('false', 'true', 0, 1, None, [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'docker_compat.*boolean'):
                    self.profile(docker_compat=value)


if __name__ == '__main__':
    unittest.main()
