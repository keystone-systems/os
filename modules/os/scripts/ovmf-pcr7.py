#!/usr/bin/env python3
"""Pure prospective SHA-256 PCR7 calculation for an explicitly tested OVMF profile.

This is not general firmware prediction or TPM attestation. The caller must use a
root-owned firmware profile allowlist, capture EFI payloads before enrollment,
read the real current PCR7, validate its signed artifacts, and verify a real cold
boot before enabling the profile. No secret, filesystem, firmware or TPM I/O lives
here. Never accept profile names or allowlists from a client request.

Measurement layout follows EDK2 SecurityPkg/Tcg/Tcg2Dxe/Tcg2Dxe.c and
SecurityPkg/Library/DxeImageVerificationLib/Measurement.c. Notably authority data
is an EFI_SIGNATURE_DATA entry (owner GUID + DER), not an EFI_SIGNATURE_LIST.
"""
from dataclasses import dataclass
import hashlib
import struct
import uuid

MAX_LOG = 16 * 1024 * 1024
MAX_EVENT = 1024 * 1024
MAX_RECORDS = 16384
EFI_VARIABLE_DRIVER_CONFIG = 0x80000001
EFI_VARIABLE_AUTHORITY = 0x800000E0
EV_NO_ACTION = 3
EV_SEPARATOR = 4
SHA256 = 0x000B
DIGEST_SIZES = {0x0004: 20, SHA256: 32, 0x000C: 48, 0x000D: 64, 0x0012: 32}
GLOBAL = uuid.UUID("8be4df61-93ca-11d2-aa0d-00e098032b8c").bytes_le
DATABASE = uuid.UUID("d719b2cb-3d3a-4596-a3bc-dad00e67656f").bytes_le
X509 = uuid.UUID("a5c059a1-94e4-4aa7-87b5-ab155c2bf072").bytes_le
VARIABLES = ("SecureBoot", "PK", "KEK", "db", "dbx")


class PredictionError(ValueError):
    pass


def require(value, message):
    if not value:
        raise PredictionError(message)


class Reader:
    def __init__(self, data):
        require(type(data) is bytes and 0 < len(data) <= MAX_LOG, "Invalid event log size")
        self.data = data
        self.position = 0

    def take(self, size):
        require(0 <= size <= MAX_EVENT and self.position + size <= len(self.data), "Truncated or oversized event log record")
        result = self.data[self.position:self.position + size]
        self.position += size
        return result

    def number(self, kind):
        return struct.unpack(kind, self.take(struct.calcsize(kind)))[0]

    def done(self):
        return self.position == len(self.data)


@dataclass(frozen=True)
class Event:
    pcr: int
    kind: int
    digests: dict
    payload: bytes


def parse_event_log(data):
    """Parse only well-formed PC Client TPM2 logs; no YAML/tool-output assumptions."""
    reader = Reader(data)
    pcr, kind = reader.number("<I"), reader.number("<I")
    digest = reader.take(20)
    spec = Reader(reader.take(reader.number("<I")))
    require(pcr == 0 and kind == EV_NO_ACTION and digest == bytes(20), "Missing TPM2 Spec ID event")
    require(spec.take(16) == b"Spec ID Event03\x00", "Unsupported TPM event log format")
    spec.take(4)  # platform class
    minor, major, errata, uintn = spec.take(4)
    require(major == 2 and uintn in (1, 2), "Unsupported TPM2 Spec ID version")
    count = spec.number("<I")
    require(1 <= count <= len(DIGEST_SIZES), "Invalid digest algorithm count")
    algorithms = {}
    for _ in range(count):
        algorithm, size = spec.number("<H"), spec.number("<H")
        require(algorithm not in algorithms and DIGEST_SIZES.get(algorithm) == size, "Unsupported or duplicate digest algorithm")
        algorithms[algorithm] = size
    require(SHA256 in algorithms, "SHA-256 event log bank unavailable")
    spec.take(spec.number("<B"))
    require(spec.done(), "Malformed Spec ID payload")
    events = []
    while not reader.done():
        require(len(events) < MAX_RECORDS, "Too many event log records")
        pcr, kind, count = reader.number("<I"), reader.number("<I"), reader.number("<I")
        require(pcr < 24 and 1 <= count <= len(algorithms), "Invalid PCR or digest count")
        digests = {}
        for _ in range(count):
            algorithm = reader.number("<H")
            require(algorithm in algorithms and algorithm not in digests, "Unknown or duplicate event digest")
            digests[algorithm] = reader.take(algorithms[algorithm])
        payload = reader.take(reader.number("<I"))
        events.append(Event(pcr, kind, digests, payload))
    return events


def variable_payload(name, data):
    require(name in VARIABLES, "Unsupported firmware variable")
    require(type(data) is bytes and len(data) <= MAX_EVENT - 256, "Invalid firmware variable data")
    vendor = GLOBAL if name in ("SecureBoot", "PK", "KEK") else DATABASE
    return vendor + struct.pack("<QQ", len(name), len(data)) + name.encode("utf-16-le") + data


def signature_entries(data):
    """Return typed EFI_SIGNATURE_DATA entries; validate every list boundary."""
    require(type(data) is bytes and len(data) <= MAX_EVENT, "Invalid signature database")
    result = []
    offset = 0
    while offset < len(data):
        require(len(data) - offset >= 28, "Truncated signature list")
        kind = data[offset:offset + 16]
        length, header, size = struct.unpack_from("<III", data, offset + 16)
        require(28 <= length <= len(data) - offset and header <= length - 28 and size >= 16,
                "Invalid signature list bounds")
        start, end = offset + 28 + header, offset + length
        require(start < end and (end - start) % size == 0, "Malformed signature entries")
        result.extend((kind, data[pos:pos + size]) for pos in range(start, end, size))
        offset = end
    return result


def authority_payload(signature_data):
    require(type(signature_data) is bytes and 16 < len(signature_data) <= MAX_EVENT - 256,
            "Invalid authority signature data")
    name = "db".encode("utf-16-le")
    return DATABASE + struct.pack("<QQ", 2, len(signature_data)) + name + signature_data


def extend(pcr, payload):
    return hashlib.sha256(pcr + hashlib.sha256(payload).digest()).digest()


def _validate_policy(variables):
    require(type(variables) is dict and set(variables) == set(VARIABLES),
            "Unsupported firmware policy variables")
    for name in VARIABLES:
        variable_payload(name, variables[name])


def _validate_events(event_log, current_pcr7, expected):
    require(type(current_pcr7) is bytes and len(current_pcr7) == 32, "Invalid observed SHA-256 PCR7")
    relevant = [event for event in parse_event_log(event_log) if event.pcr == 7]
    require(len(relevant) == len(expected), "Unexpected PCR7 measurement sequence")
    replay = bytes(32)
    for event, (kind, payload) in zip(relevant, expected):
        require(event.kind == kind and event.payload == payload, "PCR7 policy or ordering mismatch")
        require(event.digests.get(SHA256) == hashlib.sha256(payload).digest(), "PCR7 payload digest mismatch")
        replay = hashlib.sha256(replay + event.digests[SHA256]).digest()
    require(replay == current_pcr7, "Event log does not reproduce observed TPM PCR7")


def _policy_events(variables):
    expected = [(EFI_VARIABLE_DRIVER_CONFIG, variable_payload(name, variables[name])) for name in VARIABLES]
    expected.append((EV_SEPARATOR, bytes(4)))
    return expected


def _validate_final_policy(after, authority_signature_data):
    _validate_policy(after)
    require(after["SecureBoot"] == b"\x01", "Prospective boot must enforce Secure Boot")
    for name in ("PK", "KEK", "db"):
        require(signature_entries(after[name]), "Enrolled policy database is empty")
    entries = signature_entries(after["db"])
    require(sum(kind == X509 and data == authority_signature_data for kind, data in entries) == 1,
            "Boot authority is not uniquely enrolled in final db")
    require(type(authority_signature_data) is bytes and len(authority_signature_data) > 16
            and authority_signature_data[16] == 0x30,
            "Boot authority must contain an X.509 DER certificate")


def validate_baseline(event_log, current_pcr7, before):
    """Validate the strict unenrolled profile against real current TPM PCR7.

    This validates measurement shape, not firmware identity; the caller must
    separately enforce its root-owned tested firmware profile allowlist.
    """
    _validate_policy(before)
    require(before["SecureBoot"] == b"\x00" and before["PK"] == b"", "Baseline must be unenrolled Setup Mode")
    _validate_events(event_log, current_pcr7, _policy_events(before))


def validate_final(event_log, current_pcr7, after, authority_signature_data):
    """Validate actual enforced boot's exact policy, single authority and PCR7."""
    _validate_final_policy(after, authority_signature_data)
    expected = _policy_events(after)
    expected.append((EFI_VARIABLE_AUTHORITY, authority_payload(authority_signature_data)))
    _validate_events(event_log, current_pcr7, expected)


def predict_pcr7(event_log, current_pcr7, before, after, authority_signature_data, profile, allowed_profiles):
    """Return prospective PCR7 for one tested no-Option-ROM OVMF boot path.

    before/after are payload bytes with the efivarfs attribute prefix removed.
    Exactly five policy variables are supported; dbt/dbr/additional measurements
    are intentionally unsupported. Both signed bootloader and UKI must use the
    single supplied authority, which EDK2 measures once. The caller validates
    that boot path and reads current_pcr7 directly from the TPM.
    """
    require(type(profile) is str and profile and isinstance(allowed_profiles, frozenset)
            and profile in allowed_profiles, "Firmware profile is not explicitly approved")
    validate_baseline(event_log, current_pcr7, before)
    _validate_final_policy(after, authority_signature_data)
    require(after["dbx"] == before["dbx"], "Enrollment must preserve the firmware revocation database")
    predicted = bytes(32)
    for _, payload in _policy_events(after):
        predicted = extend(predicted, payload)
    predicted = extend(predicted, authority_payload(authority_signature_data))
    return predicted
