"""In-memory PIV test double shared by the VM and CLI screenshot run."""
import datetime as dt
from contextlib import nullcontext
from types import SimpleNamespace

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import root_ca as c


class Token:
    key = cert = None
    allow_replace = False

    def open_connection(self, kind):
        return nullcontext(self)

    def get_slot_metadata(self, slot):
        assert slot == c.SLOT.SIGNATURE
        if self.key is None:
            raise c.ApduError(b"", c.SW.REFERENCE_DATA_NOT_FOUND)
        return SimpleNamespace(generated=True, public_key=self.key.public_key(),
                               pin_policy=c.PIN_POLICY.ALWAYS, touch_policy=c.TOUCH_POLICY.ALWAYS,
                               key_type=c.KEY_TYPE.ECCP384)

    def get_certificate(self, slot):
        if slot == c.SLOT.ATTESTATION:
            return self.attest_key(c.SLOT.SIGNATURE)
        assert slot == c.SLOT.SIGNATURE
        if self.cert is None:
            raise c.ApduError(b"", c.SW.FILE_NOT_FOUND)
        return self.cert

    def get_pin_metadata(self):
        return SimpleNamespace(attempts_remaining=2, total_attempts=3)

    def get_puk_metadata(self):
        return SimpleNamespace(attempts_remaining=3, total_attempts=3)

    def verify_pin(self, pin):
        assert pin == "fixture"

    def authenticate(self, key):
        assert key == b"fixture"

    def generate_key(self, slot, algorithm, pin, touch):
        assert (self.key is None or self.allow_replace) and slot == c.SLOT.SIGNATURE
        assert (algorithm, pin, touch) == (c.KEY_TYPE.ECCP384, c.PIN_POLICY.ALWAYS, c.TOUCH_POLICY.ALWAYS)
        self.key = ec.generate_private_key(ec.SECP384R1())
        return self.key.public_key()

    def attest_key(self, slot):
        return c.root_template("Fixture", self.key.public_key(), dt.datetime.now(dt.timezone.utc)).sign(
            self.key, hashes.SHA384())

    def sign(self, slot, algorithm, data, digest, padding):
        assert slot == c.SLOT.SIGNATURE
        return self.key.sign(data, ec.ECDSA(digest))

    def put_certificate(self, slot, cert):
        assert (self.cert is None or self.allow_replace) and slot == c.SLOT.SIGNATURE
        self.cert = cert
