#!/usr/bin/env python3
import hashlib
import importlib.util
from pathlib import Path
import tempfile
import sys
import unittest

publisher_path = Path(sys.argv.pop(1)) if len(sys.argv)>1 else Path(__file__).with_name('publish-onboarding-manifest.py')
spec = importlib.util.spec_from_file_location('publisher', publisher_path)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)

class ManifestTests(unittest.TestCase):
    def test_manifest_matches_actual_image(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'keystone-test.iso'
            image.write_bytes(b'test image')
            value = publisher.manifest(image, 'revision', 'https://github.com/keystone-systems/os/releases/download/test/keystone-test.iso')
            self.assertEqual(value['bytes'], 10)
            self.assertEqual(value['sha256'], hashlib.sha256(b'test image').hexdigest())
            self.assertEqual(value['onboardingProtocol'], 2)
            self.assertEqual(value['transport'], 'ssh')
            self.assertEqual(value['architecture'], 'x86_64')
            self.assertEqual(value['schemaVersion'], 1)

    def test_missing_image_and_untrusted_url_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'test.iso'
            with self.assertRaises(ValueError):
                publisher.manifest(image, 'test', 'https://github.com/test')
            image.write_bytes(b'image')
            for url in ['http://github.com/test', 'https://evil.example/image.iso']:
                with self.assertRaises(ValueError):
                    publisher.manifest(image, 'test', url)

if __name__ == '__main__':
    unittest.main()
