#!/usr/bin/env python3
"""Predictor parsing/boundary tests; synthetic fixtures are not firmware acceptance."""
import hashlib
import importlib.util
import os
from pathlib import Path
import struct
import sys
import unittest
import uuid

path = Path(sys.argv.pop(1)) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / 'modules/os/scripts/ovmf-pcr7.py'
spec = importlib.util.spec_from_file_location('ovmf_pcr7', path)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


def signature_list(data, kind=m.X509):
    return kind + struct.pack('<III', 28 + len(data), 0, len(data)) + data


def event_record(kind, payload, pcr=7, digest=None):
    return struct.pack('<IIIH', pcr, kind, 1, m.SHA256) + (digest or hashlib.sha256(payload).digest()) + struct.pack('<I', len(payload)) + payload


def event_log(records):
    payload = b'Spec ID Event03\x00' + struct.pack('<IBBBBIHHB', 0, 0, 2, 0, 2, 1, m.SHA256, 32, 0)
    return struct.pack('<II', 0, m.EV_NO_ACTION) + bytes(20) + struct.pack('<I', len(payload)) + payload + b''.join(records)


class PredictionTests(unittest.TestCase):
    def setUp(self):
        self.before = {name: b'' for name in m.VARIABLES}
        self.before['SecureBoot'] = b'\x00'
        self.authority = uuid.UUID('11111111-2222-3333-4444-555555555555').bytes_le + b'\x30\x05\x02\x03abc'
        esl = signature_list(self.authority)
        self.after = dict(SecureBoot=b'\x01', PK=esl, KEK=esl, db=esl, dbx=b'')
        self.payloads = [m.variable_payload(name, self.before[name]) for name in m.VARIABLES] + [bytes(4)]
        self.records = [event_record(m.EFI_VARIABLE_DRIVER_CONFIG, payload) for payload in self.payloads[:-1]] + [event_record(m.EV_SEPARATOR, bytes(4))]
        self.current = bytes(32)
        for payload in self.payloads:
            self.current = hashlib.sha256(self.current + hashlib.sha256(payload).digest()).digest()

    def predict(self, **changes):
        args = dict(event_log=event_log(self.records), current_pcr7=self.current,
                    before=self.before, after=self.after, authority_signature_data=self.authority,
                    profile='tested-ovmf-code-sha256', allowed_profiles=frozenset({'tested-ovmf-code-sha256'}))
        args.update(changes)
        return m.predict_pcr7(**args)

    def test_valid_fixture_predicts_enforced_policy_with_one_authority(self):
        result = self.predict()
        self.assertEqual(len(result), 32)
        self.assertNotEqual(result, self.current)
        self.assertEqual(result.hex(), '3046a04fa6ee745abff11ef714e29ccce1fc693165f64a65b69ebed22dea5bfc')

    def test_requires_allowlisted_profile_and_actual_pcr_match(self):
        for change in [dict(profile='other'), dict(allowed_profiles=frozenset()),
                       dict(allowed_profiles={'tested-ovmf-code-sha256'}),
                       dict(current_pcr7=bytes(32)), dict(current_pcr7=b'short')]:
            with self.subTest(change=list(change)), self.assertRaises(m.PredictionError):
                self.predict(**change)

    def test_rejects_payload_hash_order_and_unknown_measurements(self):
        invalid_records = [
            [self.records[1], self.records[0]] + self.records[2:],
            self.records + [event_record(m.EFI_VARIABLE_AUTHORITY, m.authority_payload(self.authority))],
            self.records + [event_record(5, b'unknown firmware action')],
            self.records[:-1] + [event_record(m.EV_SEPARATOR, b'\x01\x00\x00\x00')],
            [event_record(m.EFI_VARIABLE_DRIVER_CONFIG, self.payloads[0], digest=bytes(32))] + self.records[1:],
        ]
        for records in invalid_records:
            with self.subTest(length=len(records)), self.assertRaises(m.PredictionError):
                self.predict(event_log=event_log(records))

    def test_rejects_truncated_or_unsupported_event_logs(self):
        log = event_log(self.records)
        for broken in [b'', log[:12], log[:-1], log + b'x', bytes(len(log)),
                       log[:4] + struct.pack('<I', 1) + log[8:]]:
            with self.subTest(length=len(broken)), self.assertRaises(m.PredictionError):
                self.predict(event_log=broken)

    def test_rejects_unenrolled_or_unexpected_future_firmware_state(self):
        for name, value in [('SecureBoot', b'\x00'), ('PK', b''), ('KEK', b''), ('db', b'')]:
            after = dict(self.after, **{name: value})
            with self.subTest(name=name), self.assertRaises(m.PredictionError):
                self.predict(after=after)
        with self.assertRaises(m.PredictionError):
            self.predict(after=dict(self.after, dbt=b''))
        with self.assertRaises(m.PredictionError):
            self.predict(before=dict(self.before, PK=b'already enrolled'))

    def test_authority_must_match_exact_unique_x509_entry_in_final_db(self):
        for data in [self.authority[:-1] + b'x', b'short']:
            with self.assertRaises(m.PredictionError):
                self.predict(authority_signature_data=data)
        with self.assertRaises(m.PredictionError):
            self.predict(after=dict(self.after, db=self.after['db'] * 2))
        with self.assertRaises(m.PredictionError):
            self.predict(after=dict(self.after, db=signature_list(self.authority, kind=bytes(16))))

    def test_malformed_signature_list_never_becomes_authority(self):
        for broken in [b'x', self.after['db'][:-1],
                       m.X509 + struct.pack('<III', 28, 0, 0),
                       m.X509 + struct.pack('<III', 29, 0, 16) + b'x']:
            with self.assertRaises(m.PredictionError):
                self.predict(after=dict(self.after, db=broken))

    def test_non_pcr7_records_are_parsed_but_do_not_change_prediction(self):
        result = self.predict()
        self.records.insert(2, event_record(5, b'other PCR measurement', pcr=4))
        self.assertEqual(result, self.predict())

    def test_baseline_validator_checks_real_replay_without_future_certificates(self):
        self.assertIsNone(m.validate_baseline(event_log(self.records), self.current, self.before))
        with self.assertRaises(m.PredictionError):
            m.validate_baseline(event_log(self.records), bytes(32), self.before)

    def test_final_validator_requires_exact_policy_authority_and_actual_replay(self):
        final_records = [event_record(m.EFI_VARIABLE_DRIVER_CONFIG, m.variable_payload(name, self.after[name])) for name in m.VARIABLES]
        final_records += [event_record(m.EV_SEPARATOR, bytes(4)),
                          event_record(m.EFI_VARIABLE_AUTHORITY, m.authority_payload(self.authority))]
        predicted = self.predict()
        self.assertIsNone(m.validate_final(event_log(final_records), predicted, self.after, self.authority))
        for records, actual in [(final_records[:-1], predicted),
                                (final_records + [final_records[-1]], predicted),
                                (final_records, self.current)]:
            with self.assertRaises(m.PredictionError):
                m.validate_final(event_log(records), actual, self.after, self.authority)

    def test_prediction_preserves_existing_revocations(self):
        with self.assertRaises(m.PredictionError):
            self.predict(after=dict(self.after, dbx=b'changed revocation database'))


    @unittest.skipUnless(os.environ.get('OVMF_REAL_BASELINE'), 'Set OVMF_REAL_BASELINE to the captured public OVMF fixture')
    def test_real_ovmf_setup_event_log_replays_observed_tpm_pcr7(self):
        raw = Path(os.environ['OVMF_REAL_BASELINE']).read_bytes()
        self.assertEqual(len(raw), 2989)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '0d66d4859604ca4dcd5371466247d3e4261e2c40b021941572fbd80372244ce1')
        before = {name: b'' for name in m.VARIABLES}
        before['SecureBoot'] = b'\x00'
        actual = bytes.fromhex('65caf8dd1e0ea7a6347b635d2b379c93b9a1351edc2afc3ecda700e534eb3068')
        self.assertEqual(len(m.parse_event_log(raw)), 33)
        self.assertIsNone(m.validate_baseline(raw, actual, before))



if __name__ == '__main__':
    unittest.main()
