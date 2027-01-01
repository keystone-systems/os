"""Unit tests for ks secrets sign-intermediate certificate constraints."""

import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

KS_PKG = Path(__file__).resolve().parents[2] / "packages" / "ks"
sys.path.insert(0, str(KS_PKG))

import sign_intermediate as mod  # noqa: E402


class TestSignIntermediate(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.root_key = ec.generate_private_key(ec.SECP384R1())
        root_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test yubi-green Root CA")])
        self.root_cert = (
            x509.CertificateBuilder()
            .subject_name(root_name)
            .issuer_name(root_name)
            .public_key(self.root_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.now - dt.timedelta(minutes=5))
            .not_valid_after(self.now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.root_key.public_key()), critical=False)
            .sign(self.root_key, hashes.SHA384())
        )

    def test_constrained_intermediate_and_leaf_verification(self):
        int_key = ec.generate_private_key(ec.SECP384R1())
        # Deliberately include disallowed extensions in the CSR to ensure they are ignored.
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "ncrmro Fleet Supply Chain Intermediate CA")]))
            .add_extension(x509.BasicConstraints(ca=True, path_length=5), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(int_key, hashes.SHA384())
        )

        builder = mod.build_intermediate_certificate(csr, self.root_cert, now=self.now, days=730)
        int_cert = builder.sign(self.root_key, hashes.SHA384())

        bc = int_cert.extensions.get_extension_for_class(x509.BasicConstraints)
        self.assertTrue(bc.critical)
        self.assertTrue(bc.value.ca)
        self.assertEqual(bc.value.path_length, 0)

        ku = int_cert.extensions.get_extension_for_class(x509.KeyUsage)
        self.assertTrue(ku.critical)
        self.assertTrue(ku.value.key_cert_sign)
        self.assertTrue(ku.value.crl_sign)
        self.assertFalse(ku.value.digital_signature)

        eku = int_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        self.assertEqual(list(eku.value), [ExtendedKeyUsageOID.CODE_SIGNING])

        root_pem = self.root_cert.public_bytes(serialization.Encoding.PEM)
        int_pem = int_cert.public_bytes(serialization.Encoding.PEM)
        mod.verify_intermediate_chain(root_pem, int_pem)

        # Issue a code-signing leaf (must pass -purpose codesign) and a TLS leaf (must fail -purpose sslserver).
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        code_leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "home-channel.ncrmro.com")]))
            .issuer_name(int_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.now - dt.timedelta(minutes=5))
            .not_valid_after(self.now + dt.timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(int_key.public_key()), critical=False)
            .sign(int_key, hashes.SHA384())
        )
        tls_leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "evil.example.com")]))
            .issuer_name(int_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.now - dt.timedelta(minutes=5))
            .not_valid_after(self.now + dt.timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(int_key.public_key()), critical=False)
            .sign(int_key, hashes.SHA384())
        )

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "root.pem").write_bytes(root_pem)
            (t / "int.pem").write_bytes(int_pem)
            (t / "code.pem").write_bytes(code_leaf.public_bytes(serialization.Encoding.PEM))
            (t / "tls.pem").write_bytes(tls_leaf.public_bytes(serialization.Encoding.PEM))

            ok = subprocess.run(
                [
                    "openssl", "verify", "-no-CApath", "-no-CAstore",
                    "-purpose", "codesign", "-x509_strict",
                    "-CAfile", str(t / "root.pem"),
                    "-untrusted", str(t / "int.pem"),
                    str(t / "code.pem"),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr or ok.stdout)

            bad = subprocess.run(
                [
                    "openssl", "verify", "-no-CApath", "-no-CAstore",
                    "-purpose", "sslserver", "-x509_strict",
                    "-CAfile", str(t / "root.pem"),
                    "-untrusted", str(t / "int.pem"),
                    str(t / "tls.pem"),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bad.returncode, 0, "Intermediate with codeSigning EKU must reject sslserver leaf")

    def test_acquire_openbao_token_remote_ssh_uses_token_prompt(self):
        import io
        from contextlib import redirect_stderr
        from unittest.mock import patch

        stderr_buf = io.StringIO()
        with (
            patch.object(mod.subprocess, "run", side_effect=AssertionError("must not run bao login on remote SSH")),
            redirect_stderr(stderr_buf),
        ):
            token, revoke = mod.acquire_openbao_token(
                "https://openbao.example.com",
                "admin",
                env={"SSH_CONNECTION": "100.64.0.1 1234 100.64.0.2 22"},
                stdin_isatty=True,
                prompt_fn=lambda _prompt: "\x1b[200~hvs.remote-token\x1b[201~\n",
            )
        self.assertEqual(token, "hvs.remote-token")
        self.assertTrue(revoke)
        self.assertIn("https://openbao.example.com/ui/", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
