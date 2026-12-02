"""Policy and transaction failures; the qcow2 test covers real system activation."""
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import update


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name)
        self.key = Ed25519PrivateKey.generate()
        public = self.state / 'public.pem'
        public.write_bytes(self.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
        self.config = dict(host='test', publicKeyFile=str(public), manifestURL='https://example.test/manifest.json',
                           deferForSessions=False, healthUnits=['k3s.service'], weekday=6, startHour=3, endHour=5,
                           allowReboot=False)
        self.closure = '/nix/store/' + 'a' * 32 + '-nixos-system-test'
        self.manifest = dict(schema=1, release='weekly-2026-11-30.2', hosts={'test': {'closure': self.closure}})

    def fetch(self, corrupt=False):
        content = json.dumps(self.manifest).encode()
        signature = base64.b64encode(self.key.sign(content))
        if corrupt:
            content += b' '
        return patch.object(update.urllib.request, 'urlopen', side_effect=[io.BytesIO(content), io.BytesIO(signature)])

    def test_signature_rejected_before_store_access(self):
        with self.fetch(corrupt=True), patch.object(update, 'command') as command:
            with self.assertRaises(Exception):
                update.stage(self.state, self.config)
            command.assert_not_called()
        self.assertFalse((self.state / 'candidate.json').exists())

    def test_replayed_or_rewritten_release_is_rejected(self):
        for previous in ['weekly-2026-11-30.3', 'weekly-2026-11-30.2']:
            (self.state / 'last-healthy.json').write_text(json.dumps({'release': previous, 'closure': 'different'}))
            with self.fetch(), patch.object(update, 'command') as command:
                with self.assertRaises(ValueError):
                    update.stage(self.state, self.config)
                command.assert_not_called()

    def test_failed_health_restores_previous_profile_and_activation(self):
        (self.state / 'candidate.json').write_text(json.dumps(self.manifest))
        current = str(Path('/run/current-system').resolve())
        with patch.object(update, 'command', return_value='') as command, patch.object(update, 'check_health', side_effect=RuntimeError('unhealthy')):
            with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                update.activate(self.state, self.config, True)
        calls = [args.args for args in command.call_args_list]
        self.assertIn(('nix-env', '--profile', '/nix/var/nix/profiles/system', '--set', self.closure), calls)
        self.assertEqual(calls[-2:], [('nix-env', '--profile', '/nix/var/nix/profiles/system', '--set', current), (current + '/bin/switch-to-configuration', 'switch')])
        self.assertFalse((self.state / 'transaction.json').exists())

    def test_active_session_defers_without_switching(self):
        (self.state / 'candidate.json').write_text(json.dumps(self.manifest))
        self.config['deferForSessions'] = True
        with patch.object(update, 'command', return_value='1 1000 user') as command:
            update.activate(self.state, self.config, True)
            self.assertEqual(command.call_count, 1)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['reason'], 'active-login-session')

    def test_staging_preserves_pending_reboot(self):
        pending = {'closure': self.closure, 'release': self.manifest['release']}
        (self.state / 'transaction.json').write_text(json.dumps(pending))
        update.record(self.state, 'reboot-pending', **pending)
        with patch.object(update.urllib.request, 'urlopen') as fetch:
            update.stage(self.state, self.config)
            fetch.assert_not_called()
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'reboot-pending')
        self.assertFalse((self.state / 'last-healthy.json').exists())

    def test_repeated_activation_does_not_hide_required_reboot(self):
        (self.state / 'candidate.json').write_text(json.dumps(self.manifest))
        def resolve(path):
            if str(path) == '/run/current-system':
                return Path(self.closure)
            return path
        with patch.object(Path, 'resolve', resolve), patch.object(update, 'check_health'), patch.object(update, 'command') as command:
            update.activate(self.state, self.config, True)
            command.assert_not_called()
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'reboot-pending')
        self.assertFalse((self.state / 'last-healthy.json').exists())
        self.config['allowReboot'] = True
        with patch.object(Path, 'resolve', resolve), patch.object(update, 'check_health'), patch.object(update, 'command') as command:
            update.activate(self.state, self.config, True)
            command.assert_called_once_with('systemctl', 'reboot')

    def test_no_candidate_is_noop(self):
        with patch.object(update, 'command') as command:
            update.activate(self.state, self.config, True)
            command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
