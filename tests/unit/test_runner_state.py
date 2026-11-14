"""Preserve the deployed runner identity while supporting fresh enrollment."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / 'modules/os/git-server/scripts/prepare-runner.sh'

class RunnerState(unittest.TestCase):
    def invoke(self, root, token='fixture-enrollment'):
        instance = root / 'instance'
        instance.mkdir(exist_ok=True)
        runner = root / 'runner'
        runner.write_text('#!/bin/sh\nprintf called >> "$CALLS"\nprintf \'{"id":7,"uuid":"fixture-uuid","token":"fixture-node-token"}\' > .runner\n')
        runner.chmod(0o700)
        env = {'PATH': os.environ['PATH'], 'RUNNER_INSTANCE_DIR': str(instance),
               'RUNNER_BINARY': str(runner), 'RUNNER_URL': 'http://fixture.invalid',
               'RUNNER_NAME': 'fixture', 'RUNNER_LABELS': 'native:host',
               'RUNNER_CONFIG': str(root / 'config'), 'CALLS': str(root / 'calls'), 'TOKEN': token}
        return subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True)

    def test_retains_identity_despite_new_registration_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root/'instance').mkdir()
            identity = json.dumps({'id': 3, 'uuid': 'old-uuid', 'token': 'old-node-token'})
            (root/'instance/.runner').write_text(identity)
            self.assertEqual(self.invoke(root).returncode, 0)
            self.assertEqual((root/'instance/.runner').read_text(), identity)
            self.assertFalse((root/'calls').exists())

    def test_fresh_registration_is_private_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.invoke(root).returncode, 0)
            self.assertEqual((root/'instance/.runner').stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.invoke(root).returncode, 0)
            self.assertEqual((root/'calls').read_text(), 'called')

    def test_malformed_or_linked_state_never_triggers_registration(self):
        for symlink in [False, True]:
            with self.subTest(symlink=symlink), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); (root/'instance').mkdir()
                state = root/'instance/.runner'
                if symlink:
                    (root/'outside').write_text('private original')
                    state.symlink_to(root/'outside')
                else:
                    state.write_text('{malformed')
                self.assertNotEqual(self.invoke(root).returncode, 0)
                self.assertFalse((root/'calls').exists())
                self.assertEqual(state.read_text(), 'private original' if symlink else '{malformed')

    def test_empty_enrollment_token_never_calls_register(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertNotEqual(self.invoke(root, token='').returncode, 0)
            self.assertFalse((root/'calls').exists())

if __name__ == '__main__':
    unittest.main()
