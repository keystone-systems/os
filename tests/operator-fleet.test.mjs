import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import {
  checkTarget,
  checkEnrollment,
  verify,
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
  for (const patch of [
    { issued: 1100 },
    { expires: 1601 },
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
    });
  const sig = sign(namespace);
  // Software key allowed only in this test fixture. Production Nix accepts SK keys only.
  writeFileSync(file, "operator " + pub);
  assert.throws(() => verify(message, sig, file, dir), /evidence missing/);
  verifyDetached(message, sig, file, dir);
  verifyDetached(message, sign(probe), file, dir, probe);
  assert.throws(() => verifyDetached(message, sig, file, dir, probe));
  assert.throws(() => verifyDetached(message, sign(probe), file, dir));
  assert.throws(() =>
    verifyDetached(message.replace("client", "other"), sig, file, dir),
  );
  assert.throws(() => verifyDetached(message, sign("other"), file, dir));
  writeFileSync(dir + "/pending", "{}");
  consume(dir);
  assert.throws(() => consume(dir));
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
  serviceInput,
  serviceWorker,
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
    [{ ...serviceTarget, closure: server.closure }],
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
