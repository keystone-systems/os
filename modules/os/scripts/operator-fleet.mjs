// Runs from the installed generation. Only the socket unit owns the state directory.
import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { execFileSync, spawnSync } from "node:child_process";
import {
  closeSync,
  fsyncSync,
  openSync,
  mkdtempSync,
  rmSync,
  readFileSync,
  realpathSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { createConnection } from "node:net";
import { fileURLToPath, pathToFileURL } from "node:url";
import { activate, readStatus } from "./fleet-activate.mjs";

export const namespace = "keystone-operator-os-v1";
export const update = "keystone-operator-update-v2";
export const probe = "keystone-operator-check-v1";
const clock = () => Math.floor(Date.now() / 1000);
const hash = (data) => createHash("sha256").update(data).digest("hex");
const read = (file) => readFileSync(file, "utf8");
const run = (file, args, options = {}) =>
  execFileSync(file, args, {
    encoding: "utf8",
    timeout: 120000,
    maxBuffer: 128 * 1024 * 1024,
    ...options,
  });
const hex = /^[a-f0-9]{64}$/;
const fields = (value, names) =>
  assert.deepEqual(Object.keys(value).sort(), names.split(" ").sort());

export function digest(path) {
  const info = JSON.parse(
    run("nix", [
      "path-info",
      "--offline",
      "--recursive",
      "--json",
      "--json-format",
      "1",
      path,
    ]),
  );
  assert(Object.hasOwn(info, path));
  return hash(
    JSON.stringify(
      Object.keys(info)
        .sort()
        .map((p) => {
          const { narHash, references } = info[p];
          assert(
            narHash && references.every((ref) => Object.hasOwn(info, ref)),
          );
          return [p, narHash, references.sort()];
        }),
    ),
  );
}

export function validate(plan, fleet, now) {
  fields(plan, "protocol fleet revision issued expires targets");
  assert([namespace, probe, update].includes(plan.protocol));
  assert.equal(plan.fleet, fleet);
  assert.match(plan.revision, /^[0-9a-f]{40}$/);
  assert(
    Number.isSafeInteger(plan.issued) && Number.isSafeInteger(plan.expires),
  );
  assert(
    plan.issued <= now &&
      now < plan.expires &&
      plan.expires - plan.issued <= 600,
    "expired or invalid plan",
  );
  assert(
    Array.isArray(plan.targets) &&
      plan.targets.length > 0 &&
      plan.targets.length <= 64,
  );
  const names = new Set();
  let services = 0;
  for (const t of plan.targets) {
    const service = Object.hasOwn(t, "services");
    fields(
      t,
      "name mode current staged closure digest nonce" +
        (service ? " services" : ""),
    );
    if (service) {
      services++;
      assert.equal(t.mode, "switch");
      fields(t.services, "tree components");
      assert.match(t.services.tree, hex);
      const list = t.services.components;
      assert(Array.isArray(list) && list.length > 0 && list.length <= 64);
      assert.equal(new Set(list).size, list.length);
      for (const name of list) assert.match(name, /^[a-z][a-z0-9-]{0,62}$/);
    }
    assert.match(t.name, /^[a-z0-9][a-z0-9-]{0,62}$/);
    assert(!names.has(t.name), "duplicate target");
    names.add(t.name);
    assert(["boot", "switch"].includes(t.mode));
    const serviceOnly = service && t.closure === null;
    if (serviceOnly) assert.equal(t.digest, null);
    else assert.match(t.digest, hex);
    assert.match(t.nonce, hex);
    for (const p of serviceOnly
      ? [t.current, t.staged]
      : [t.current, t.staged, t.closure])
      assert.match(
        p,
        new RegExp(
          "^/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-nixos-system-" +
            t.name +
            "-[0-9][a-zA-Z0-9.+_-]*$",
        ),
      );
    if (t.mode === "switch")
      assert.equal(t.current, t.staged, "pending generation");
  }
  assert.equal(services, plan.protocol === update ? 1 : 0);
}

export function checkTarget(plan, policy, status, pending, now) {
  validate(plan, policy.fleet, now);
  const t = plan.targets.find((x) => x.name === policy.name);
  assert(t, "host absent");
  assert.equal(t.mode, policy.mode);
  assert.equal(t.current, status.current);
  assert.equal(t.staged, status.staged);
  assert.equal(t.nonce, pending.nonce);
  assert(
    pending.issued <= now && now < pending.issued + 600,
    "expired challenge",
  );
  return t;
}

export function verifyDetached(
  message,
  signature,
  signers,
  state,
  domain = namespace,
) {
  const file = state + "/approval.sig";
  writeFileSync(file, signature, { mode: 0o600 });
  try {
    const result = spawnSync(
      "ssh-keygen",
      [
        "-vv",
        "-Y",
        "verify",
        "-f",
        signers,
        "-I",
        "operator",
        "-n",
        domain,
        "-s",
        file,
      ],
      { input: message, encoding: "utf8", timeout: 15000 },
    );
    assert.equal(result.status, 0, "OpenSSH signature rejected");
    return result.stderr;
  } finally {
    unlinkSync(file);
  }
}

// OpenSSH 10.6 reports authenticated SK flags at DEBUG2. Require exactly
// one result from the pinned binary. Missing or changed output denies access.
export function requirePresence(diagnostics) {
  const details = [
    ...diagnostics.matchAll(
      /^debug2: sig_verify: signature details: counter = [0-9]+, flags = 0x([0-9a-f]{2})\r?$/gm,
    ),
  ];
  assert.equal(details.length, 1, "security key evidence missing");
  assert((Number.parseInt(details[0][1], 16) & 1) === 1, "touch required");
}

export function verify(...args) {
  requirePresence(verifyDetached(...args));
}

export function consume(state) {
  unlinkSync(state + "/pending");
  const fd = openSync(state, "r");
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

export function checkEnrollment(installed, candidate) {
  assert.match(installed.enrollment, hex);
  assert.equal(
    candidate.enrollment,
    installed.enrollment,
    "enrollment requires sudo",
  );
}

// The consumer owns the component allowlist, tree verification and fixed admin
// entrypoint. Never take a command, executable or environment from the caller.
export function serviceInput(t, policy, bundle, expires) {
  if (!t.services) {
    assert.equal(bundle, undefined);
    return;
  }
  assert.equal(t.name, policy.name);
  assert.match(
    policy.serviceHandler,
    /^\/nix\/store\/[a-z0-9]{32}-[A-Za-z0-9.+_-]+$/,
  );
  assert(Array.isArray(bundle));
  return JSON.stringify({ ...t.services, bundle, expires });
}

export function serviceWorker(
  t,
  handler,
  expires,
  input,
  now = clock,
  switchOS = activate,
  status = readStatus,
  execute = run,
) {
  assert(now() < expires);
  if (t.closure !== null)
    switchOS(t.mode, t.closure, t.current, t.staged, expires - 1);
  const current = status(t.name, t.mode);
  assert.equal(current.current, t.closure ?? t.current);
  assert.equal(current.staged, current.current);
  assert(now() < expires);
  execute(handler, ["apply"], {
    input,
    timeout: 0,
    stdio: ["pipe", "ignore", "inherit"],
  });
}

function handler(request, policy, state, signers) {
  const status = () => readStatus(policy.name, policy.mode);
  const pending = state + "/pending";
  if (["status", "prepare", "probe"].includes(request.op)) {
    fields(request, "op");
    const result = {
      ...status(),
      booted: realpathSync("/run/booted-system"),
      fleet: policy.fleet,
      protocol: namespace,
      updates: update,
      services: Boolean(policy.serviceHandler),
      datasets: policy.datasets,
      enrollment: policy.enrollment,
    };
    if (request.op !== "status") {
      const challenge = {
        purpose: request.op,
        nonce: randomBytes(32).toString("hex"),
        issued: clock(),
      };
      writeFileSync(pending, JSON.stringify(challenge), { mode: 0o600 });
      result.nonce = challenge.nonce;
    }
    return result;
  }
  fields(
    request,
    Object.hasOwn(request, "bundle")
      ? "op message signature bundle"
      : "op message signature",
  );
  assert(["verify", "apply", "check"].includes(request.op));
  const { message, signature } = request;
  assert(typeof message === "string" && typeof signature === "string");
  assert(Buffer.byteLength(message) <= 65536 && signature.length <= 8192);
  const plan = JSON.parse(message);
  const domain = request.op === "check" ? probe : plan.protocol;
  assert(request.op === "check" || [namespace, update].includes(domain));
  verify(message, signature, signers, state, domain);
  assert.equal(message, JSON.stringify(plan, null, 2) + "\n");
  const check = () =>
    checkTarget(plan, policy, status(), JSON.parse(read(pending)), clock());
  const t = check();
  const input = serviceInput(t, policy, request.bundle, plan.expires);
  const purpose = JSON.parse(read(pending)).purpose;
  if (request.op === "check") {
    assert.equal(plan.protocol, probe);
    assert.equal(purpose, "probe");
    consume(state);
    return { authenticated: t.name };
  }
  assert([namespace, update].includes(plan.protocol));
  assert.equal(purpose, "prepare");
  if (t.closure !== null) {
    assert.equal(digest(t.closure), t.digest, "closure content mismatch");
    const next = JSON.parse(
      read(t.closure + "/etc/keystone/operator-fleet.json"),
    );
    checkEnrollment(policy, next);
    assert.equal(next.revision, plan.revision, "candidate revision mismatch");
    assert.equal(next.name, t.name);
    assert.equal(next.mode, t.mode);
    assert.equal(next.fleet, plan.fleet);
  }
  if (input) run(policy.serviceHandler, ["verify"], { input });
  check();
  if (request.op === "verify") return { verified: t.name };
  consume(state);
  console.error(
    "operator approval",
    hash(message),
    plan.revision,
    t.name,
    t.mode,
    t.closure,
    t.services?.components,
    t.services?.tree,
  );
  // Keep activation and its postconditions alive if the socket unit disappears.
  // Share the existing worker unit name so the two paths cannot run concurrently.
  if (input) {
    // Unit I/O must survive removal of the socket during a live switch.
    const payload = state + "/services-" + t.nonce;
    writeFileSync(payload, input, { mode: 0o600, flag: "wx" });
    try {
      run(
        "systemd-run",
        [
          "--unit=ks-fleet-activate",
          "--collect",
          "--wait",
          "--property=StandardInput=file:" + payload,
          "--service-type=exec",
          "--setenv=PATH=/run/current-system/sw/bin",
          process.execPath,
          process.argv[1],
          "service-worker",
          JSON.stringify(t),
          policy.serviceHandler,
          String(plan.expires),
          state,
        ],
        { timeout: 0 },
      );
    } finally {
      rmSync(payload, { force: true });
    }
  } else
    run(
      "systemd-run",
      [
        "--unit=ks-fleet-activate",
        "--collect",
        "--wait",
        "--service-type=exec",
        "--setenv=PATH=/run/current-system/sw/bin",
        process.execPath,
        fileURLToPath(new URL("./fleet-activate.mjs", import.meta.url)),
        "--worker",
        t.mode,
        t.closure,
        t.current,
        t.staged,
        String(plan.expires - 1),
      ],
      { timeout: 0 },
    );
  return {
    ...status(),
    booted: realpathSync("/run/booted-system"),
    applied: t.name,
    ...(input ? { services: t.services } : {}),
  };
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  const [op, ...args] = process.argv.slice(2);
  if (op === "service-worker") {
    const target = JSON.parse(args[0]);
    assert.match(target.nonce, hex);
    const data = read(0);
    unlinkSync(args[3] + "/services-" + target.nonce);
    serviceWorker(target, args[1], Number(args[2]), data);
  } else if (op === "serve") {
    const [config, state, signers] = args;
    try {
      const input = read(0);
      const policy = JSON.parse(read(config));
      assert(
        Buffer.byteLength(input) <= (policy.serviceHandler ? 8388608 : 65536),
      );
      const result = handler(JSON.parse(input), policy, state, signers);
      console.log(JSON.stringify(result));
    } catch (error) {
      console.error("operator request rejected", error.code ?? error.name);
      process.exitCode = 1;
    }
  } else if (op === "request") {
    const client = createConnection("/run/ks-operator-fleet.sock");
    client.end(readFileSync(0));
    let reply = "";
    client.on("data", (chunk) => {
      reply += chunk;
    });
    client.on("end", () => {
      assert(reply, "host rejected request. See ks-operator-fleet journal");
      console.log(JSON.stringify(JSON.parse(reply)));
    });
  } else if (op === "digest") console.log(digest(args[0]));
  else if (op === "sign") {
    const [config, identity] = args;
    const plan = JSON.parse(read(0));
    validate(plan, JSON.parse(read(config)).fleet, clock());
    const message = JSON.stringify(plan, null, 2) + "\n";
    process.stderr.write(message);
    const tty = openSync("/dev/tty", "r");
    const dir = mkdtempSync("/tmp/ks-operator-sign-");
    try {
      const file = dir + "/plan";
      writeFileSync(file, message, { mode: 0o600, flag: "wx" });
      run(
        "ssh-keygen",
        ["-Y", "sign", "-n", plan.protocol, "-f", identity, file],
        {
          stdio: [tty, "ignore", "inherit"],
          timeout: 300000,
          env: {
            ...process.env,
            SSH_AUTH_SOCK: "",
            SSH_ASKPASS_REQUIRE: "never",
          },
        },
      );
      assert.equal(read(file), message);
      console.log(JSON.stringify({ message, signature: read(file + ".sig") }));
    } catch {
      console.error("Fleet signature failed. No activation requested.");
      process.exitCode = 1;
    } finally {
      closeSync(tty);
      rmSync(dir, { recursive: true, force: true });
    }
  } else throw Error("unknown operator command");
}
