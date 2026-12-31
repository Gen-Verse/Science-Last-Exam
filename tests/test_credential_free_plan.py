"""Planning must remain usable without opening credential files."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import evaluate


class CredentialFreePlanTests(unittest.TestCase):
    def argv(self, *extra):
        return ['evaluate.py', '--profile', str(evaluate.ROOT / 'env/native/profiles/codex.example.json'),
                '--tasks', str(evaluate.ROOT / 'selected_tasks/smoke.txt'), *extra]

    def test_plan_does_not_load_secrets_or_create_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'runs'
            before = dict(os.environ)
            with patch.object(sys, 'argv', self.argv('--plan', '--output', str(output))), \
                 patch.object(evaluate, 'load_secret_env', side_effect=AssertionError('credential read')), \
                 patch.object(evaluate, 'run_environment', side_effect=AssertionError('execution')), \
                 patch.object(evaluate, 'prepare_image', side_effect=AssertionError('Docker')), \
                 contextlib.redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(evaluate.main(), 0)
            self.assertEqual(json.loads(stream.getvalue())['total'], 3)
            self.assertEqual(dict(os.environ), before)
            self.assertFalse(output.exists())

    def test_execution_still_loads_environment_before_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def credential_check(*args):
                calls.append('credentials')
                raise ValueError('stop before Docker')
            with patch.object(sys, 'argv', self.argv('--output', directory)), \
                 patch.object(evaluate, 'withheld_missing', return_value=[]), \
                 patch.object(evaluate, 'load_secret_env', side_effect=lambda *args: calls.append('secrets')), \
                 patch.object(evaluate, 'run_environment', side_effect=credential_check), \
                 patch.object(evaluate, 'prepare_image', side_effect=AssertionError('Docker')), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    evaluate.main()
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(calls, ['secrets', 'credentials'])


if __name__ == '__main__':
    unittest.main()
