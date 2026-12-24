# Post-install Onboarding, Secure Boot, and TPM 2.0 Recovery Digital Twin
#
# Boots a real Keystone OS LUKS2 + Lanzaboote + TPM 2.0 disk image under
# QEMU/KVM + OVMF (UEFI Secure Boot in Setup Mode) + swtpm (TPM 2.0) and
# verifies the post-install onboarding & recovery lifecycle across five boots:
#
#   Boot 1 (UEFI Setup Mode): unlock with non-public initial key; prove
#     `changeme` & `keystone` are rejected; run `keystone-onboard` pass 1
#     (recovery key generated, saved exclusively without trailing newline,
#     no stdout key leak, bootstrap password slot wiped, Lanzaboote EFI
#     artifacts verified, Secure Boot enrolled -> exit 75).
#   Boot 2 (Secure Boot ENFORCED): unlock with saved recovery key; verify
#     `secureBootEnforced == true`; run `keystone-onboard` pass 2 to bind
#     TPM 2.0 to PCR 1+7; verify trust-collector marker.
#   Boot 3 (Unattended): zero passphrase input -> TPM 2.0 auto-unlock to SSH.
#   Boot 4 (PCR 1 / hardware change): altered RAM + SMBIOS blocks TPM unlock
#     and prompts for recovery key; unlock with recovery key and run
#     `keystone-onboard --re-enroll`.
#   Boot 5 (Unattended restored): zero passphrase input -> auto-unlock on
#     the new hardware baseline.
#
# Run with:
#   nix build -L .#vmTests.onboarding-tpm-recovery
{
  pkgs,
  lib,
  self,
}:
let
  initialInstallKey = "initial-per-host-install-key-9f3a8c2e";

  sshKeyPair =
    pkgs.runCommand "onboarding-twin-ssh-key"
      {
        nativeBuildInputs = [ pkgs.openssh ];
      }
      ''
        mkdir -p $out
        ssh-keygen -t ed25519 -N "" -C "onboarding-twin@keystone" -f $out/id_ed25519
      '';

  sshPubKey = lib.removeSuffix "\n" (builtins.readFile "${sshKeyPair}/id_ed25519.pub");

  targetSystem = self.inputs.nixpkgs.lib.nixosSystem {
    system = "x86_64-linux";
    modules = [
      self.nixosModules.operating-system
      self.nixosModules.diskoVmToolsCompat
      {
        nixpkgs.overlays = [ self.overlays.default ];
        networking.hostName = "ks-onboard-twin";
        networking.hostId = "c0ffee42";
        system.stateVersion = "25.11";
        boot.kernelPackages = pkgs.linuxPackages_6_12;
        boot.initrd.availableKernelModules = [
          "virtio_pci"
          "virtio_blk"
          "virtio_scsi"
          "virtio_net"
          "tpm_crb"
          "tpm_tis"
        ];
        boot.initrd.systemd.tpm2.enable = true;
        security.tpm2.enable = true;

        keystone.os = {
          enable = true;
          hostKind = "server";
          storage = {
            type = "lvm";
            devices = [ "/dev/vda" ];
            swap.size = "0";
          };
          secureBoot.enable = true;
          tpm = {
            enable = true;
            pcrs = [
              1
              7
            ];
          };
          tailscale.enable = false;
          releaseBootstrap.enable = false;
          services.avahi.enable = false;
          users.keystone = {
            fullName = "Onboarding Twin Admin";
            admin = true;
            initialPassword = null;
            terminal.enable = false;
          };
        };

        users.users.keystone.openssh.authorizedKeys.keys = [ sshPubKey ];
        security.sudo.wheelNeedsPassword = false;
        services.openssh.enable = true;
      }
    ];
  };

  diskImage = self.lib.mkVMImage {
    nixosSystem = targetSystem;
    devices = [ "/dev/vda" ];
    imageSize = "8G";
    memSize = 2048;
    luksPasswordFile = "${pkgs.writeText "twin-initial-install-key" initialInstallKey}";
  };

  ovmfCode = "${pkgs.OVMFFull.fd}/FV/OVMF_CODE.fd";
  ovmfVars = "${pkgs.OVMFFull.fd}/FV/OVMF_VARS.fd";

  testDriver = pkgs.writeText "onboarding-twin-driver.py" ''
    from contextlib import contextmanager
    import json
    import os
    import pty
    import re
    import select
    import shutil
    import socket
    import subprocess
    import tempfile
    import time
    from pathlib import Path

    DISK_SRC = Path(os.environ["DISK_IMAGE"]) / "root.qcow2"
    OVMF_CODE = Path(os.environ["OVMF_CODE"])
    OVMF_VARS_SRC = Path(os.environ["OVMF_VARS"])
    SSH_KEY = Path(os.environ["SSH_KEY"])
    INITIAL_KEY = os.environ["INITIAL_KEY"]
    LUKS_PROMPT = r"Please enter (passphrase|recovery key) for disk"


    def log(msg):
        print(f"[onboarding-twin] {msg}", flush=True)


    def free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


    class TwinVM:
        def __init__(self, work: Path, disk: Path, ovmf_vars: Path, swtpm_dir: Path, mem_mb=2048, extra_args=None):
            self.work = work
            self.disk = disk
            self.ovmf_vars = ovmf_vars
            self.swtpm_dir = swtpm_dir
            self.swtpm_sock = swtpm_dir / "swtpm.sock"
            self.mem_mb = mem_mb
            self.extra_args = extra_args or []
            self.ssh_port = free_port()
            self.swtpm_proc = None
            self.proc = None
            self.master_fd = None
            self.serial_buf = ""
            self.qemu_err = work / "qemu.stderr.log"
            self.swtpm_err = work / "swtpm.stderr.log"
            self._err_files = []

        def start(self):
            self.swtpm_dir.mkdir(parents=True, exist_ok=True)
            self.swtpm_sock.unlink(missing_ok=True)
            sw_f = self.swtpm_err.open("ab")
            self._err_files.append(sw_f)
            self.swtpm_proc = subprocess.Popen(
                [
                    "swtpm", "socket", "--tpm2",
                    "--tpmstate", f"dir={self.swtpm_dir}",
                    "--ctrl", f"type=unixio,path={self.swtpm_sock}",
                    "--log", "level=1",
                ],
                stdout=subprocess.DEVNULL,
                stderr=sw_f,
            )
            deadline = time.time() + 15
            while not self.swtpm_sock.exists():
                if self.swtpm_proc.poll() is not None or time.time() >= deadline:
                    raise RuntimeError(f"swtpm failed: {self.swtpm_err.read_text(errors='replace')[-1000:]}")
                time.sleep(0.1)

            master_fd, slave_fd = pty.openpty()
            self.master_fd = master_fd
            q_f = self.qemu_err.open("ab")
            self._err_files.append(q_f)
            self.proc = subprocess.Popen(
                [
                    "qemu-system-x86_64",
                    "-machine", "q35,smm=on,accel=kvm",
                    "-cpu", "host",
                    "-m", str(self.mem_mb),
                    "-smp", "2",
                    "-global", "driver=cfi.pflash01,property=secure,value=on",
                    "-drive", f"if=pflash,format=raw,unit=0,file={OVMF_CODE},readonly=on",
                    "-drive", f"if=pflash,format=raw,unit=1,file={self.ovmf_vars}",
                    "-drive", f"file={self.disk},format=qcow2,if=virtio",
                    "-chardev", f"socket,id=chrtpm,path={self.swtpm_sock}",
                    "-tpmdev", "emulator,id=tpm0,chardev=chrtpm",
                    "-device", "tpm-crb,tpmdev=tpm0",
                    "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{self.ssh_port}-:22",
                    "-device", "virtio-net-pci,netdev=net0",
                    "-display", "none",
                    "-serial", "stdio",
                    "-no-reboot",
                    *self.extra_args,
                ],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=q_f,
                close_fds=True,
            )
            os.close(slave_fd)

        def _drain_serial(self, timeout=0.5):
            r, _, _ = select.select([self.master_fd], [], [], timeout)
            if r:
                try:
                    chunk = os.read(self.master_fd, 4096).decode(errors="replace")
                    self.serial_buf += chunk
                except OSError:
                    pass

        def wait_serial(self, pattern, timeout=180):
            regex = re.compile(pattern, re.IGNORECASE)
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"QEMU exited early (rc={self.proc.returncode}). serial:\n{repr(self.serial_buf[-3000:])}")
                self._drain_serial(0.5)
                if regex.search(self.serial_buf):
                    return
            raise TimeoutError(f"Timed out waiting for {pattern!r}.\nserial:\n{repr(self.serial_buf[-3000:])}")

        def send_line(self, text):
            os.write(self.master_fd, (text + "\n").encode())

        def ssh(self, cmd, check=True, timeout=60):
            res = subprocess.run(
                [
                    "ssh", "-i", str(SSH_KEY), "-p", str(self.ssh_port),
                    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
                    "keystone@127.0.0.1", cmd,
                ],
                capture_output=True, text=True, timeout=timeout,
            )
            if check and res.returncode != 0:
                raise RuntimeError(f"SSH failed (rc={res.returncode}): {cmd}\nstdout: {res.stdout}\nstderr: {res.stderr}")
            return res

        def wait_ssh(self, timeout=180):
            deadline = time.time() + timeout
            while time.time() < deadline:
                self._drain_serial(0.2)
                if self.proc.poll() is not None:
                    raise RuntimeError(f"QEMU exited early (rc={self.proc.returncode}). serial:\n{repr(self.serial_buf[-3000:])}")
                if self.ssh("echo ready", check=False, timeout=10).returncode == 0:
                    return
                time.sleep(2)
            raise TimeoutError(f"Timed out waiting for SSH on port {self.ssh_port}.\nserial:\n{repr(self.serial_buf[-3000:])}")

        def poweroff(self):
            try:
                self.ssh("sudo systemctl poweroff", check=False, timeout=15)
            except Exception:
                pass
            deadline = time.time() + 45
            while self.proc and self.proc.poll() is None and time.time() < deadline:
                self._drain_serial(0.2)
                time.sleep(0.5)
            for p in (self.proc, self.swtpm_proc):
                if p and p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        p.kill()
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
            for f in self._err_files:
                f.close()


    @contextmanager
    def boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=None, mem_mb=2048, extra_args=None):
        vm = TwinVM(work, disk, ovmf_vars, swtpm_dir, mem_mb=mem_mb, extra_args=extra_args)
        vm.start()
        try:
            if passphrase is not None:
                vm.wait_serial(LUKS_PROMPT, timeout=180)
                vm.send_line(passphrase)
            vm.wait_ssh(timeout=180)
            yield vm
        finally:
            vm.poweroff()


    def main():
        with tempfile.TemporaryDirectory(prefix="ks-onboard-twin-") as tmp:
            work = Path(tmp)
            disk = work / "root.qcow2"
            ovmf_vars = work / "OVMF_VARS.fd"
            swtpm_dir = work / "swtpm"
            shutil.copy2(DISK_SRC, disk)
            os.chmod(disk, 0o600)
            shutil.copy2(OVMF_VARS_SRC, ovmf_vars)
            os.chmod(ovmf_vars, 0o600)

            log("=== BOOT 1: UEFI Setup Mode -> recovery key + Secure Boot enrollment ===")
            with boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=INITIAL_KEY) as vm:
                status = json.loads(vm.ssh("sudo keystone-onboard --status --json").stdout)
                dev = status["device"]
                assert status["uefi"] and status["setupMode"] and not status["secureBootEnforced"]
                assert status["tpm2Present"] and not status["hasRecoveryKey"] and not status["hasTpm2"]
                assert status["nextStep"] == "enroll-recovery-key"

                # Non-root --status must fail closed (never claim enroll-recovery-key).
                assert vm.ssh("keystone-onboard --status", check=False).returncode != 0

                for bad in ("changeme", "keystone"):
                    res = vm.ssh(f"printf '%s' {bad} | sudo cryptsetup open --test-passphrase {dev} -", check=False)
                    assert res.returncode != 0, f"LUKS accepted hardcoded passphrase {bad!r}"

                vm.ssh(f"printf '%s' '{INITIAL_KEY}' | sudo tee /run/initial.key >/dev/null && sudo chmod 600 /run/initial.key")
                res = vm.ssh(
                    "sudo keystone-onboard --non-interactive --wipe-bootstrap-password "
                    "--unlock-key-file /run/initial.key --save-recovery-key /run/recovery.key",
                    check=False, timeout=120,
                )
                assert res.returncode == 75, f"Expected exit 75, got {res.returncode}\nstdout:{res.stdout}\nstderr:{res.stderr}"
                recovery_key = vm.ssh("sudo cat /run/recovery.key").stdout
                assert re.fullmatch(r"[a-z]{8}(-[a-z]{8}){7}", recovery_key), "Saved recovery key must match 8x8 format with no trailing newline"
                assert recovery_key not in res.stdout, "Recovery key leaked into non-interactive stdout!"
                # Verify saved file directly with cryptsetup (proves exact byte match) and that initial slot was wiped.
                vm.ssh(f"sudo cryptsetup open --test-passphrase --key-file /run/recovery.key {dev}")
                assert vm.ssh(f"sudo cryptsetup open --test-passphrase --key-file /run/initial.key {dev}", check=False).returncode != 0
                vm.ssh("sudo rm -f /run/initial.key /run/recovery.key")
                log("Boot 1 passed: recovery key saved/verified, no stdout leak, bootstrap slot wiped, Secure Boot enrolled.")

            log("=== BOOT 2: Enforced Secure Boot -> TPM 2.0 (PCR 1+7) enrollment ===")
            with boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=recovery_key) as vm:
                status = json.loads(vm.ssh("sudo keystone-onboard --status --json").stdout)
                assert status["secureBootEnforced"] and not status["setupMode"]
                assert status["hasRecoveryKey"] and not status["hasTpm2"] and status["nextStep"] == "enroll-tpm2"

                vm.ssh(f"printf '%s' '{recovery_key}' | sudo tee /run/recovery.key >/dev/null && sudo chmod 600 /run/recovery.key")
                vm.ssh("sudo keystone-onboard --non-interactive --unlock-key-file /run/recovery.key", timeout=120)
                vm.ssh("sudo rm -f /run/recovery.key")

                post = json.loads(vm.ssh("sudo keystone-onboard --status --json").stdout)
                assert post["hasTpm2"] and post["tpm2Pcrs"] == [1, 7] and post["tpm2PolicyMatches"]
                assert post["hasRecoveryKey"] and post["nextStep"] == "complete"
                vm.ssh("test -f /var/lib/keystone/tpm-enrollment-complete")
                log("Boot 2 passed: Secure Boot enforced, TPM 2.0 bound to PCR 1+7, trust-collector marker present.")

            log("=== BOOT 3: Unattended TPM 2.0 auto-unlock (zero passphrase input) ===")
            with boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=None) as vm:
                post = json.loads(vm.ssh("sudo keystone-onboard --status --json").stdout)
                assert post["secureBootEnforced"] and post["hasTpm2"] and post["nextStep"] == "complete"
                log("Boot 3 passed: unattended TPM 2.0 auto-unlock succeeded.")

            hw_args = ["-smbios", "type=1,product=KeystoneReplacementChassis"]
            log("=== BOOT 4: Simulated PCR 1 / hardware change -> recovery-key fallback + re-enroll ===")
            with boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=recovery_key, mem_mb=2560, extra_args=hw_args) as vm:
                vm.ssh(f"printf '%s' '{recovery_key}' | sudo tee /run/recovery.key >/dev/null && sudo chmod 600 /run/recovery.key")
                vm.ssh("sudo keystone-onboard --re-enroll --non-interactive --unlock-key-file /run/recovery.key", timeout=120)
                vm.ssh("sudo rm -f /run/recovery.key")
                log("Boot 4 passed: PCR 1 drift blocked TPM, recovery key unlocked disk, re-enrolled cleanly.")

            log("=== BOOT 5: Unattended TPM 2.0 auto-unlock restored on new hardware baseline ===")
            with boot_vm(work, disk, ovmf_vars, swtpm_dir, passphrase=None, mem_mb=2560, extra_args=hw_args) as vm:
                log("Boot 5 passed: unattended auto-unlock restored after recovery + re-enroll.")

        log("ALL 5 DIGITAL TWIN ONBOARDING BOOTS PASSED!")


    if __name__ == "__main__":
        main()
  '';
in
pkgs.runCommand "keystone-onboarding-tpm-recovery-twin"
  {
    requiredSystemFeatures = [ "kvm" ];
    nativeBuildInputs = [
      pkgs.python3
      pkgs.qemu_kvm
      pkgs.swtpm
      pkgs.openssh
    ];
  }
  ''
    export DISK_IMAGE=${diskImage}
    export OVMF_CODE=${ovmfCode}
    export OVMF_VARS=${ovmfVars}
    export SSH_KEY=${sshKeyPair}/id_ed25519
    export INITIAL_KEY=${lib.escapeShellArg initialInstallKey}
    python3 ${testDriver}
    touch "$out"
  ''
