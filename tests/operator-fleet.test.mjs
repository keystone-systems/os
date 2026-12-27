import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import {
  checkTarget,
  checkEnrollment,
  parseSshSig,
  verify,
  verifyAttestation,
  verifyDetached,
  requirePresence,
  consume,
  namespace,
  probe,
  validate,
} from "../modules/os/scripts/operator-fleet.mjs";

function entry(name, mode) {
  const path = (c) =>
    "/nix/store/" + c.repeat(32) + "-nixos-system-" + name + "-26.11";
  return {
    name,
    mode,
    current: path("a"),
    staged: path(mode === "boot" ? "b" : "a"),
    closure: path("c"),
    digest: "d".repeat(64),
    nonce: (mode === "boot" ? "e" : "f").repeat(64),
  };
}
const targets = [entry("server", "switch"), entry("client", "boot")];
const plan = {
  protocol: namespace,
  fleet: "test/fleet",
  revision: "a".repeat(40),
  issued: 1000,
  expires: 1600,
  targets,
};
const [server] = targets;
const policy = { name: "server", mode: "switch", fleet: plan.fleet };
const pending = { issued: 999, nonce: server.nonce };
test("one authorization covers two exact targets", () => {
  for (const t of targets)
    assert.equal(
      checkTarget(
        plan,
        { ...policy, name: t.name, mode: t.mode },
        t,
        { ...pending, nonce: t.nonce },
        1001,
      ),
      t,
    );
});
test("reject changed state, wrong identity, stale and mismatched challenge", () => {
  for (const p of [{ name: "other" }, { mode: "boot" }, { fleet: "other" }])
    assert.throws(() =>
      checkTarget(plan, { ...policy, ...p }, server, pending, 1001),
    );
  for (const s of [{ current: server.closure }, { staged: server.closure }])
    assert.throws(() =>
      checkTarget(plan, policy, { ...server, ...s }, pending, 1001),
    );
  for (const c of [
    { nonce: "b".repeat(64) },
    { issued: 300 },
    { issued: 1100 },
  ])
    assert.throws(() =>
      checkTarget(plan, policy, server, { ...pending, ...c }, 1001),
    );
});
test("exact schema, lifetime, OS-only scope, unique names and host-specific closures", () => {
  // Deferred (approve-before-build) plans bind the concrete evaluated closure
  // store path, require an attestor key, and allow up to 7200s TTL.
  validate(
    {
      ...plan,
      expires: 8200,
      attestor: "ssh-ed25519 AAAA",
      targets: [{ ...server, digest: null }],
    },
    plan.fleet,
    1001,
  );
  // Placeholder / unbound closure paths must be rejected (fail closed).
  assert.throws(() =>
    validate(
      {
        ...plan,
        expires: 8200,
        attestor: "ssh-ed25519 AAAA",
        targets: [{ ...server, closure: "deferred", digest: null }],
      },
      plan.fleet,
      1001,
    ),
  );
  // Deferred plan without attestor must fail closed at validate().
  assert.throws(
    () =>
      validate(
        {
          ...plan,
          expires: 8200,
          targets: [{ ...server, digest: null }],
        },
        plan.fleet,
        1001,
      ),
    /attestor/,
  );
  // Conventional (non-deferred) plans remain capped at 600s TTL.
  assert.throws(() => validate({ ...plan, expires: 1601 }, plan.fleet, 1001));
  // Probes remain capped at 600s and require a digest.
  assert.throws(() =>
    validate({ ...plan, protocol: probe, expires: 1601 }, plan.fleet, 1001),
  );
  assert.throws(() =>
    validate(
      { ...plan, protocol: probe, targets: [{ ...server, digest: null }] },
      plan.fleet,
      1001,
    ),
  );
  // Valid optional attestor + nextEnrollment fields pass; malformed ones fail.
  validate(
    {
      ...plan,
      attestor: "ssh-ed25519 AAAA",
      targets: [{ ...server, nextEnrollment: "b".repeat(64) }],
    },
    plan.fleet,
    1001,
  );
  assert.throws(() =>
    validate({ ...plan, attestor: "ssh-rsa AAAA" }, plan.fleet, 1001),
  );
  assert.throws(() =>
    validate(
      { ...plan, targets: [{ ...server, nextEnrollment: "bad" }] },
      plan.fleet,
      1001,
    ),
  );
  for (const patch of [
    { issued: 1100 },
    { expires: 8201 },
    { expires: 1001 },
    { services: [] },
    { targets: [] },
    { targets: [server, server] },
    { targets: [{ ...server, closure: targets[1].closure }] },
    { targets: [{ ...server, staged: server.closure }] },
    { targets: [{ ...server, mode: "test" }] },
  ])
    assert.throws(() => validate({ ...plan, ...patch }, plan.fleet, 1001));
});
test("real detached signature binds both entries and namespace, consumption is exclusive", (t) => {
  const dir = mkdtempSync(tmpdir() + "/operator-test-");
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const key = dir + "/key",
    file = dir + "/allowed";
  execFileSync("ssh-keygen", ["-q", "-t", "ed25519", "-N", "", "-f", key]);
  const pub = readFileSync(key + ".pub", "utf8");
  const message = JSON.stringify(plan, null, 2) + "\n";
  const sign = (n) =>
    execFileSync("ssh-keygen", ["-q", "-Y", "sign", "-f", key, "-n", n], {
      input: message,
      encoding: "utf8",
    });
  const sig = sign(namespace);
  // An ed25519 key listed only as owner is rejected by verify() (ed25519 is sudo-only).
  writeFileSync(file, "owner " + pub);
  assert.throws(() => verify(message, sig, file, dir));
  // Enrolled as sudo, verify() authenticates it cleanly with role "sudo".
  writeFileSync(file, "sudo " + pub);
  assert.deepEqual(verify(message, sig, file, dir), {
    role: "sudo",
    keyType: "ssh-ed25519",
  });
  verifyDetached(message, sig, file, dir, namespace, "sudo");
  verifyDetached(message, sign(probe), file, dir, probe, "sudo");
  assert.throws(() => verifyDetached(message, sig, file, dir, probe, "sudo"));
  assert.throws(() =>
    verifyDetached(message, sign(probe), file, dir, namespace, "sudo"),
  );
  assert.throws(() =>
    verifyDetached(
      message.replace("client", "other"),
      sig,
      file,
      dir,
      namespace,
      "sudo",
    ),
  );
  assert.throws(() =>
    verifyDetached(message, sign("other"), file, dir, namespace, "sudo"),
  );
  writeFileSync(dir + "/pending", "{}");
  consume(dir);
  assert.throws(() => consume(dir));
});

test("owner P-256 key and owner-certified device/sudo certificates verify strictly by role", (t) => {
  const dir = mkdtempSync(tmpdir() + "/operator-cert-test-");
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const ownerKey = dir + "/owner";
  const deviceKey = dir + "/device";
  const sudoKey = dir + "/sudo";
  const rogueKey = dir + "/rogue";
  const signers = dir + "/signers";

  execFileSync("ssh-keygen", [
    "-q",
    "-t",
    "ecdsa",
    "-b",
    "256",
    "-N",
    "",
    "-f",
    ownerKey,
  ]);
  execFileSync("ssh-keygen", [
    "-q",
    "-t",
    "ecdsa",
    "-b",
    "256",
    "-N",
    "",
    "-f",
    deviceKey,
  ]);
  execFileSync("ssh-keygen", ["-q", "-t", "ed25519", "-N", "", "-f", sudoKey]);
  execFileSync("ssh-keygen", [
    "-q",
    "-t",
    "ecdsa",
    "-b",
    "256",
    "-N",
    "",
    "-f",
    rogueKey,
  ]);

  // Owner certifies device (principal=device) and hub (principal=sudo).
  execFileSync("ssh-keygen", [
    "-q",
    "-s",
    ownerKey,
    "-I",
    "gavlick-iphone",
    "-n",
    "device",
    "-V",
    "-1m:+1h",
    deviceKey + ".pub",
  ]);
  execFileSync("ssh-keygen", [
    "-q",
    "-s",
    ownerKey,
    "-I",
    "ocean-sudo",
    "-n",
    "sudo",
    "-V",
    "-1m:+1h",
    sudoKey + ".pub",
  ]);
  // A cert claiming principal=owner must be rejected by verify().
  execFileSync("ssh-keygen", [
    "-q",
    "-s",
    ownerKey,
    "-I",
    "bad-owner-cert",
    "-n",
    "owner",
    "-V",
    "-1m:+1h",
    rogueKey + ".pub",
  ]);

  const ownerPub = readFileSync(ownerKey + ".pub", "utf8").trim();
  const ns = `${namespace},${probe},${update}`;
  writeFileSync(
    signers,
    [
      `owner namespaces="${ns}" ${ownerPub}`,
      `device,sudo cert-authority,namespaces="${ns}" ${ownerPub}`,
    ].join("\n") + "\n",
  );

  const message = JSON.stringify(plan, null, 2) + "\n";
  const signWith = (k) =>
    execFileSync(
      "ssh-keygen",
      ["-q", "-Y", "sign", "-f", k, "-n", namespace],
      { input: message, encoding: "utf8" },
    );

  // Direct P-256 owner key (Apple Secure Enclave owner).
  const ownerSig = signWith(ownerKey);
  assert.deepEqual(verify(message, ownerSig, signers, dir), {
    role: "owner",
    keyType: "ecdsa-sha2-nistp256",
  });

  // Certified device key (Gavlick MacBook / secondary iPhone).
  const deviceSig = signWith(deviceKey + "-cert.pub");
  assert.deepEqual(parseSshSig(deviceSig).principals, ["device"]);
  assert.deepEqual(verify(message, deviceSig, signers, dir), {
    role: "device",
    keyType: "ecdsa-sha2-nistp256-cert-v01@openssh.com",
  });

  // Certified sudo host key (ocean / workstation).
  const sudoSig = signWith(sudoKey + "-cert.pub");
  assert.deepEqual(parseSshSig(sudoSig).principals, ["sudo"]);
  assert.deepEqual(verify(message, sudoSig, signers, dir), {
    role: "sudo",
    keyType: "ssh-ed25519-cert-v01@openssh.com",
  });

  // Cert claiming owner principal must fail closed.
  const rogueSig = signWith(rogueKey + "-cert.pub");
  assert.throws(
    () => verify(message, rogueSig, signers, dir),
    /one valid role/,
  );

  // Multi-principal cert (device,extra) must be rejected by principals.length === 1.
  const multiKey = dir + "/multi";
  execFileSync("ssh-keygen", ["-q", "-t", "ed25519", "-N", "", "-f", multiKey]);
  execFileSync("ssh-keygen", [
    "-q",
    "-s",
    ownerKey,
    "-I",
    "multi-principal",
    "-n",
    "device,extra",
    "-V",
    "-1m:+1h",
    multiKey + ".pub",
  ]);
  const multiSig = signWith(multiKey + "-cert.pub");
  assert.throws(
    () => verify(message, multiSig, signers, dir),
    /exactly one principal/,
  );

  // Uncertified raw device key must fail closed.
  const rawDeviceSig = signWith(deviceKey);
  assert.throws(() => verify(message, rawDeviceSig, signers, dir));

  // Split-CA isolation: a sudo-only CA must reject device certs and vice versa.
  const sudoOnlySigners = dir + "/sudo-only-signers";
  writeFileSync(
    sudoOnlySigners,
    `sudo cert-authority,namespaces="${ns}" ${ownerPub}\n`,
  );
  assert.deepEqual(verify(message, sudoSig, sudoOnlySigners, dir), {
    role: "sudo",
    keyType: "ssh-ed25519-cert-v01@openssh.com",
  });
  assert.throws(() => verify(message, deviceSig, sudoOnlySigners, dir));
});

test("deferred attestation binds both approved closure path and realized digest", (t) => {
  const dir = mkdtempSync(tmpdir() + "/operator-attest-test-");
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const attKey = dir + "/attestor";
  execFileSync("ssh-keygen", ["-q", "-t", "ed25519", "-N", "", "-C", "", "-f", attKey]);
  const attPub = readFileSync(attKey + ".pub", "utf8").trim().split(/\s+/).slice(0, 2).join(" ");
  const deferredPlan = {
    ...plan,
    expires: 8200,
    attestor: attPub,
    targets: [{ ...server, digest: null }],
  };
  const planHash = "c".repeat(64);
  const expectedDigest = "1".repeat(64);
  const tamperedDigest = "2".repeat(64);
  const signAttest = (host, closurePath, dig) =>
    execFileSync(
      "ssh-keygen",
      ["-q", "-Y", "sign", "-f", attKey, "-n", "keystone-operator-attest-v1"],
      { input: `${planHash}\n${host}\n${closurePath}\n${dig}\n`, encoding: "utf8" },
    );

  const validAtt = signAttest(server.name, server.closure, expectedDigest);
  verifyAttestation(
    deferredPlan,
    planHash,
    deferredPlan.targets[0],
    validAtt,
    dir,
    () => expectedDigest,
  );

  // Same approved closure path realized with different contents (different NAR
  // digest) must fail closed against the attestation for the expected build.
  assert.throws(() =>
    verifyAttestation(
      deferredPlan,
      planHash,
      deferredPlan.targets[0],
      validAtt,
      dir,
      () => tamperedDigest,
    ),
  );

  // Attestation signed for a different closure path must also fail closed.
  const otherPathAtt = signAttest(server.name, server.current, expectedDigest);
  assert.throws(() =>
    verifyAttestation(
      deferredPlan,
      planHash,
      deferredPlan.targets[0],
      otherPathAtt,
      dir,
      () => expectedDigest,
    ),
  );
});

test("require authenticated presence and reject missing or ambiguous details", () => {
  const line = (flags) =>
    "debug2: sig_verify: signature details: counter = 4, flags = 0x" +
    flags +
    "\r\n";
  for (const value of ["", line("00"), line("04"), line("01") + line("05")])
    assert.throws(() => requirePresence(value));
  requirePresence(line("01"));
  requirePresence(line("05"));
});

test("enrollment must be present and unchanged", () => {
  const installed = { enrollment: "a".repeat(64) };
  checkEnrollment(installed, { ...installed });
  for (const other of [
    {},
    { enrollment: "b".repeat(64) },
    { enrollment: null },
  ]) {
    assert.throws(() => checkEnrollment(installed, other));
  }
  assert.throws(() => checkEnrollment({}, {}));
});

import {
  pinCandidateClosure,
  serviceInput,
  serviceWorker,
  unpinCandidateClosure,
  update,
} from "../modules/os/scripts/operator-fleet.mjs";

const services = { tree: "9".repeat(64), components: ["core", "development"] };
const serviceTarget = { ...server, services, closure: null, digest: null };
const combined = {
  ...plan,
  protocol: update,
  targets: [serviceTarget, targets[1]],
};
const serviceHandler = "/nix/store/" + "a".repeat(32) + "-service-handler";

test("services have a separate operator domain and exactly one switch target", () => {
  validate(combined, plan.fleet, 1001);
  validate(
    { ...combined, targets: [{ ...server, services }] },
    plan.fleet,
    1001,
  );
  for (const protocol of [namespace, probe])
    assert.throws(() => validate({ ...combined, protocol }, plan.fleet, 1001));
  for (const invalid of [
    targets,
    [serviceTarget, { ...serviceTarget, name: "another" }],
    [{ ...targets[1], services }],
    [{ ...serviceTarget, digest: server.digest }],
    [{ ...serviceTarget, extra: 1 }],
    ...[
      { tree: "" },
      { components: [] },
      { components: ["core", "core"] },
      { components: ["--all"] },
      { components: ["core,other"] },
      { command: "apply" },
    ].map((change) => [
      { ...serviceTarget, services: { ...services, ...change } },
    ]),
  ])
    assert.throws(() =>
      validate({ ...combined, targets: invalid }, plan.fleet, 1001),
    );
  assert.throws(() =>
    checkTarget(
      combined,
      policy,
      server,
      { ...pending, nonce: "0".repeat(64) },
      1001,
    ),
  );
});

test("only enrolled local services receive a bundle", () => {
  const configured = { ...policy, serviceHandler };
  const input = serviceInput(serviceTarget, configured, [], 1600);
  assert.deepEqual(JSON.parse(input), {
    ...services,
    bundle: [],
    expires: 1600,
  });
  for (const bad of [
    policy,
    { ...configured, name: "other" },
    { ...configured, serviceHandler: "/tmp/apply" },
  ])
    assert.throws(() => serviceInput(serviceTarget, bad, [], 1600));
  assert.throws(() => serviceInput(server, configured, [], 1600));
  assert.throws(() => serviceInput(serviceTarget, configured, undefined, 1600));
});

test("service worker orders OS first, rechecks generation and expiry, propagates failure", () => {
  for (const t of [serviceTarget, { ...server, services }]) {
    const calls = [];
    let time = 1001;
    const path = t.closure ?? t.current;
    const exec = (current = path, fail = false) =>
      serviceWorker(
        t,
        serviceHandler,
        1600,
        "payload",
        () => time,
        () => calls.push("switch"),
        () => ({ current, staged: path }),
        (cmd, args, opts) => {
          assert.equal(cmd, serviceHandler);
          assert.deepEqual(args, ["apply"]);
          assert.equal(opts.input, "payload");
          if (fail) throw Error("failure");
          calls.push("services");
        },
      );
    exec();
    assert.deepEqual(calls, t.closure ? ["switch", "services"] : ["services"]);
    assert.throws(() => exec("stale"));
    assert.throws(() => exec(path, true), /failure/);
    time = 1600;
    assert.throws(() => exec());
    assert.equal(calls.filter((x) => x === "services").length, 1);
  }
});

test("pinCandidateClosure and unpinCandidateClosure manage GC root symlink atomically", (t) => {
  const dir = mkdtempSync(tmpdir() + "/operator-gcroot-");
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const gcroot = dir + "/ks-operator-fleet-candidate";
  const targetA = "/nix/store/" + "a".repeat(32) + "-nixos-system-laptop-26.11";
  const targetB = "/nix/store/" + "b".repeat(32) + "-nixos-system-laptop-26.11";
  assert.equal(pinCandidateClosure(targetA, gcroot), true);
  assert.equal(
    execFileSync("readlink", [gcroot], { encoding: "utf8" }).trim(),
    targetA,
  );
  // Replacing an existing pin must succeed atomically.
  assert.equal(pinCandidateClosure(targetB, gcroot), true);
  assert.equal(
    execFileSync("readlink", [gcroot], { encoding: "utf8" }).trim(),
    targetB,
  );
  unpinCandidateClosure(gcroot);
  assert.throws(() => execFileSync("readlink", [gcroot]));
  // Calling unpin twice must be idempotent.
  unpinCandidateClosure(gcroot);
});
