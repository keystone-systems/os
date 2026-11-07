#!/usr/bin/env python3
"""Generate the native client's v1 manifest from a completed onboarding ISO."""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse


def manifest(image, version, url):
    if not image.is_file() or not image.name.endswith('.iso'):
        raise ValueError('A completed onboarding ISO is required')
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('github.com', 'git.ncrmro.com'):
        raise ValueError('Use the OS release publisher HTTPS URL')
    with image.open('rb') as source:
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b''):
            digest.update(chunk)
    digest = digest.hexdigest()
    return dict(schemaVersion=1, version=version, architecture='x86_64',
                filename=image.name, bytes=image.stat().st_size, url=url,
                sha256=digest, onboardingProtocol=2, transport='ssh')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('--version', required=True)
    parser.add_argument('--url', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    value = manifest(args.image, args.version, args.url)
    args.output.write_text(json.dumps(value, indent=2) + '\n')
    args.output.with_name('SHA256SUMS').write_text(value['sha256'] + '  ' + value['filename'] + '\n')
