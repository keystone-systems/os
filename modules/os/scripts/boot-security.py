#!/usr/bin/env python3
"""Read-only boot inventory. Configuration intent is never proof of enforcement."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

EFI_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
IMAGE_GUID = "d719b2cb-3d3a-4596-a3bc-dad00e67656f"


def efi_boolean(root, name):
    try:
        raw = (root / (name + "-" + EFI_GUID)).read_bytes()
    except OSError:
        return None
    # efivarfs prefixes the payload with four attribute bytes.
    if len(raw) != 5 or raw[4] not in (0, 1):
        return None
    return raw[4] == 1


def inventory(host_id, sys_root=Path("/sys")):
    efi = sys_root / "firmware/efi/efivars"
    uefi = efi.is_dir()
    setup = efi_boolean(efi, "SetupMode") if uefi else None
    enforced = efi_boolean(efi, "SecureBoot") if uefi else None
    try:
        tpm = (sys_root / "class/tpm/tpm0/tpm_version_major").read_text().strip() == "2"
    except OSError:
        tpm = False
    blockers = []
    if not uefi:
        blockers.append("UEFI boot is required.")
    if not tpm:
        blockers.append("TPM 2.0 is required; do not clear the TPM.")
    if setup is None or enforced is None:
        blockers.append("Firmware Secure Boot state could not be read.")
    elif not setup:
        blockers.append("Firmware Setup Mode is required for Keystone key enrollment; preserve existing recovery information and vendor certificates.")
    # No current code predicts the final post-enrollment PCR7 policy. The
    # insecure experimental VM exception cannot establish secure readiness.
    blockers.append("Hands-off Secure Boot installation is unavailable until final-policy TPM enrollment is validated.")
    policy={}
    for name in ('SecureBoot','SetupMode','PK','KEK','db','dbx'):
        guid=IMAGE_GUID if name in ('db','dbx') else EFI_GUID
        try: value=(efi/(name+'-'+guid)).read_bytes()
        except FileNotFoundError: value=b''
        except OSError: value=None
        policy[name]=hashlib.sha256(value).hexdigest() if value is not None else None
    policy_digest=hashlib.sha256(json.dumps(policy,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return dict(version=1, hostID=host_id, observedAt=int(time.time()),
                uefi=uefi, tpm2=tpm, setupMode=setup,
                secureBootEnforced=enforced, enrollmentReady=uefi and tpm and setup is True,
                firmwarePolicyDigest=policy_digest, unattendedSupported=False, blockers=blockers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-directory", required=True)
    parser.add_argument("--secure-helper")
    parser.add_argument("--predictor")
    parser.add_argument("--tpm-plugin", default='')
    args = parser.parse_args()
    state = json.loads((Path(args.state_directory) / "state.json").read_text())
    result=inventory(state["hostID"])
    if args.secure_helper and args.predictor:
        process=subprocess.run([sys.executable,'-I',args.secure_helper,'inventory',
                                '--state-directory',args.state_directory,'--predictor',args.predictor,
                                '--tpm-plugin',args.tpm_plugin],check=True,stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL,timeout=30)
        if len(process.stdout)>65536: raise RuntimeError('Boot observation exceeded limit')
        result.update(json.loads(process.stdout))
    result['ownerVerified']=state.get('claimed') is True and not state.get('pending')
    print(json.dumps(result))


if __name__ == "__main__":
    main()
