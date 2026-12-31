// Runs from the installed generation. Only the socket unit owns the state directory.
import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { execFileSync, spawnSync } from "node:child_process";
import {
  chmodSync,
  closeSync,
  existsSync,
  fsyncSync,
  openSync,
  mkdtempSync,
  renameSync,
  rmSync,
  readFileSync,
  realpathSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { createConnection } from "node:net";
import { tmpdir } from "node:os";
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
const closurePattern = (name) =>
  new RegExp(
    "^/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-nixos-system-" +
      name +
      "-[0-9][a-zA-Z0-9.+_-]*$",
  );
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

export function isDeferredPlan(plan) {
  return (
    Array.isArray(plan?.targets) &&
    plan.targets.some((t) => t?.closure !== null && t?.digest === null)
  );
}

export function validate(plan, fleet, now) {
  const hasAttestor = Object.hasOwn(plan, "attestor");
  fields(
    plan,
    "protocol fleet revision issued expires targets" +
      (hasAttestor ? " attestor" : ""),
  );
  assert([namespace, probe, update].includes(plan.protocol));
  assert.equal(plan.fleet, fleet);
  assert.match(plan.revision, /^[0-9a-f]{40}$/);
  if (hasAttestor) {
    assert(
      typeof plan.attestor === "string" &&
        /^ssh-ed25519 [A-Za-z0-9+/]+=*$/.test(plan.attestor),
      "invalid attestor public key",
    );
  }
  assert(
    Number.isSafeInteger(plan.issued) && Number.isSafeInteger(plan.expires),
  );
  const deferred = isDeferredPlan(plan);
  if (deferred) {
    assert(hasAttestor, "deferred plan requires attestor public key");
  }
  const maxTtl = deferred && plan.protocol !== probe ? 7200 : 600;
  assert(
    plan.issued <= now &&
      now < plan.expires &&
      plan.expires - plan.issued <= maxTtl,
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
    const hasNextEnrollment = Object.hasOwn(t, "nextEnrollment");
    fields(
      t,
      "name mode current staged closure digest nonce" +
        (service ? " services" : "") +
        (hasNextEnrollment ? " nextEnrollment" : ""),
    );
    if (hasNextEnrollment) {
      assert.match(t.nextEnrollment, hex);
    }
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
    if (serviceOnly) {
      assert.equal(t.digest, null);
    } else if (t.digest !== null) {
      assert.match(t.digest, hex);
    } else {
      assert(plan.protocol !== probe, "probe requires digest");
    }
    assert.match(t.nonce, hex);
    const pathPattern = closurePattern(t.name);
    for (const p of serviceOnly
      ? [t.current, t.staged]
      : [t.current, t.staged, t.closure])
      assert.match(p, pathPattern);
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

function readSshString(buf, offset) {
  assert(offset + 4 <= buf.length, "truncated ssh buffer");
  const len = buf.readUInt32BE(offset);
  const start = offset + 4;
  assert(start + len <= buf.length, "truncated ssh string");
  return [buf.subarray(start, start + len), start + len];
}

function skipSshStrings(buf, offset, count) {
  let pos = offset;
  for (let i = 0; i < count; i++) [, pos] = readSshString(buf, pos);
  return pos;
}

export function parseSshSig(signature) {
  const match = signature.match(
    /-----BEGIN SSH SIGNATURE-----\r?\n([\s\S]+?)\r?\n-----END SSH SIGNATURE-----/,
  );
  assert(match, "malformed ssh signature");
  const raw = Buffer.from(match[1].replace(/\s+/g, ""), "base64");
  assert(raw.length >= 10 && raw.subarray(0, 6).toString("ascii") === "SSHSIG");
  assert.equal(raw.readUInt32BE(6), 1, "unsupported sshsig version");
  const [pubBlob] = readSshString(raw, 10);
  const [keyTypeBuf, afterType] = readSshString(pubBlob, 0);
  const keyType = keyTypeBuf.toString("latin1");
  let principals = [];
  if (keyType.endsWith("-cert-v01@openssh.com")) {
    let pos = afterType;
    // Skip nonce + key-type-specific public key fields before serial (uint64).
    const keyFieldCount =
      keyType === "ssh-ed25519-cert-v01@openssh.com"
        ? 2 // nonce, pk
        : keyType === "sk-ssh-ed25519-cert-v01@openssh.com"
          ? 3 // nonce, pk, application
          : keyType === "ecdsa-sha2-nistp256-cert-v01@openssh.com"
            ? 3 // nonce, curve, Q
            : keyType === "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com"
              ? 4 // nonce, curve, Q, application
              : -1;
    assert(keyFieldCount > 0, "unsupported certificate key type");
    pos = skipSshStrings(pubBlob, pos, keyFieldCount);
    assert(pos + 12 <= pubBlob.length, "truncated cert header");
    pos += 8; // serial (uint64)
    const certType = pubBlob.readUInt32BE(pos);
    assert.equal(certType, 1, "expected user certificate");
    pos += 4;
    [, pos] = readSshString(pubBlob, pos); // key_id
    const [principalsBuf] = readSshString(pubBlob, pos);
    let pPos = 0;
    while (pPos < principalsBuf.length) {
      const [pBuf, nextPos] = readSshString(principalsBuf, pPos);
      principals.push(pBuf.toString("utf8"));
      pPos = nextPos;
    }
  }
  return { keyType, principals };
}

export function verifyDetached(
  message,
  signature,
  signers,
  state,
  domain = namespace,
  principal = "owner",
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
        principal,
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

export function verify(message, signature, signers, state, domain = namespace) {
  const { keyType, principals } = parseSshSig(signature);
  if (
    keyType === "sk-ssh-ed25519@openssh.com" ||
    keyType === "sk-ecdsa-sha2-nistp256@openssh.com"
  ) {
    requirePresence(
      verifyDetached(message, signature, signers, state, domain, "owner"),
    );
    return { role: "owner", keyType };
  }
  if (keyType === "ecdsa-sha2-nistp256") {
    verifyDetached(message, signature, signers, state, domain, "owner");
    return { role: "owner", keyType };
  }
  if (keyType.endsWith("-cert-v01@openssh.com")) {
    assert.equal(
      principals.length,
      1,
      "certificate must carry exactly one principal",
    );
    const [role] = principals;
    assert(
      role === "device" || role === "sudo",
      "certificate must carry one valid role",
    );
    const stderr = verifyDetached(message, signature, signers, state, domain, role);
    if (keyType.startsWith("sk-")) {
      requirePresence(stderr);
    }
    return { role, keyType };
  }
  if (keyType === "ssh-ed25519") {
    verifyDetached(message, signature, signers, state, domain, "sudo");
    return { role: "sudo", keyType };
  }
  throw new Error("unsupported signer key type");
}

const DEFAULT_GCROOT_PATH = "/nix/var/nix/gcroots/ks-operator-fleet-candidate";

export function pinCandidateClosure(
  closurePath,
  gcrootPath = process.env.KS_OPERATOR_GCROOT || DEFAULT_GCROOT_PATH,
) {
  if (!closurePath || !gcrootPath) return false;
  const tmp = `${gcrootPath}.tmp.${process.pid}`;
  try {
    rmSync(tmp, { force: true });
    symlinkSync(closurePath, tmp);
    renameSync(tmp, gcrootPath);
    return true;
  } catch {
    try {
      rmSync(tmp, { force: true });
    } catch {
      // Ignore cleanup errors on unwritable gcroot directories.
    }
    return false;
  }
}

export function unpinCandidateClosure(
  gcrootPath = process.env.KS_OPERATOR_GCROOT || DEFAULT_GCROOT_PATH,
) {
  if (!gcrootPath) return;
  try {
    unlinkSync(gcrootPath);
  } catch {
    // Ignore ENOENT or unwritable gcroot dir in non-root test runs.
  }
}

export function consume(state, { preserveGcroot = false } = {}) {
  unlinkSync(state + "/pending");
  if (!preserveGcroot) unpinCandidateClosure();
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

function writeAtomic(state, filename, obj) {
  const target = state + "/" + filename;
  const tmp = target + ".tmp." + process.pid;
  const tmpFd = openSync(tmp, "w", 0o600);
  try {
    writeFileSync(tmpFd, JSON.stringify(obj), "utf8");
    fsyncSync(tmpFd);
  } finally {
    closeSync(tmpFd);
  }
  renameSync(tmp, target);
  const fd = openSync(state, "r");
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

export function verifyAttestation(
  plan,
  planHash,
  t,
  attestation,
  state,
  computeDigest = digest,
) {
  assert(
    typeof plan.attestor === "string",
    "deferred OS apply requires attestor key in signed plan",
  );
  assert(
    typeof attestation === "string" && attestation.length <= 8192,
    "deferred OS apply requires build attestation signature",
  );
  const actualDigest = computeDigest(t.closure);
  const payload = `${planHash}\n${t.name}\n${t.closure}\n${actualDigest}\n`;
  const signersFile = state + "/attestor.signers";
  writeFileSync(
    signersFile,
    `attestor namespaces="keystone-operator-attest-v1" ${plan.attestor}\n`,
    { mode: 0o600 },
  );
  try {
    verifyDetached(
      payload,
      attestation,
      signersFile,
      state,
      "keystone-operator-attest-v1",
      "attestor",
    );
  } finally {
    rmSync(signersFile, { force: true });
  }
}

function verifyCandidateClosure(t, plan, planHash, policy, role, attestation, state) {
  if (t.digest !== null) {
    assert.equal(digest(t.closure), t.digest, "closure content mismatch");
  } else {
    verifyAttestation(plan, planHash, t, attestation, state);
  }
  const next = JSON.parse(
    read(t.closure + "/etc/keystone/operator-fleet.json"),
  );
  if (role === "owner" && typeof t.nextEnrollment === "string") {
    assert.equal(
      next.enrollment,
      t.nextEnrollment,
      "candidate enrollment does not match signed nextEnrollment",
    );
  } else {
    checkEnrollment(policy, next);
  }
  assert.equal(next.revision, plan.revision, "candidate revision mismatch");
  assert.equal(next.name, t.name);
  assert.equal(next.mode, t.mode);
  assert.equal(next.fleet, plan.fleet);
}

export function handler(request, policy, state, signers) {
  const status = () => readStatus(policy.name, policy.mode);
  const pending = state + "/pending";
  if (["status", "prepare", "probe", "cancel"].includes(request.op)) {
    fields(request, "op");
    if (request.op === "cancel") {
      if (existsSync(pending)) consume(state);
      else unpinCandidateClosure();
      return { cancelled: policy.name };
    }
    const result = {
      ...status(),
      booted: realpathSync("/run/booted-system"),
      fleet: policy.fleet,
      protocol: namespace,
      updates: update,
      services: Boolean(policy.serviceHandler),
      datasets: policy.datasets,
      enrollment: policy.enrollment,
      deferred: Boolean(policy.allowDeferredBuild),
    };
    if (request.op !== "status") {
      unpinCandidateClosure();
      const challenge = {
        state: "pending",
        purpose: request.op,
        nonce: randomBytes(32).toString("hex"),
        issued: clock(),
      };
      // Atomically replaces any prior pending or approved transaction.
      writeAtomic(state, "pending", challenge);
      result.nonce = challenge.nonce;
    }
    return result;
  }
  const allowedFields =
    "op message signature" +
    (Object.hasOwn(request, "bundle") ? " bundle" : "") +
    (Object.hasOwn(request, "attestation") ? " attestation" : "");
  fields(request, allowedFields);
  assert(["verify", "apply", "check"].includes(request.op));
  const { message, signature } = request;
  assert(typeof message === "string" && typeof signature === "string");
  assert(Buffer.byteLength(message) <= 65536 && signature.length <= 8192);
  const plan = JSON.parse(message);
  const domain = request.op === "check" ? probe : plan.protocol;
  assert(request.op === "check" || [namespace, update].includes(domain));
  const { role, keyType } = verify(message, signature, signers, state, domain);
  assert.equal(message, JSON.stringify(plan, null, 2) + "\n");

  const planHash = hash(message);
  const tx = JSON.parse(read(pending));
  const txState = tx.state ?? "pending";
  const deferredPlan = isDeferredPlan(plan);
  if (deferredPlan) {
    assert(
      policy.allowDeferredBuild === true,
      "deferred plans require explicit host allowDeferredBuild enrollment",
    );
  }
  let t;

  if (request.op === "apply" && txState === "approved") {
    const now = clock();
    assert.equal(tx.planHash, planHash, "approved plan mismatch");
    assert.equal(tx.role, role, "approved role mismatch");
    assert(now < tx.expires, "approved plan expired");
    validate(plan, policy.fleet, now);
    t = plan.targets.find((x) => x.name === policy.name);
    assert(t, "host absent");
    const cur = status();
    assert.equal(t.mode, policy.mode);
    assert.equal(t.current, cur.current);
    assert.equal(t.staged, cur.staged);
    assert.equal(t.nonce, tx.target.nonce);
    assert.equal(t.closure, tx.target.closure);
    assert.equal(t.digest, tx.target.digest);
  } else {
    assert.equal(txState, "pending", "transaction already promoted");
    const check = () =>
      checkTarget(plan, policy, status(), JSON.parse(read(pending)), clock());
    t = check();
    if (request.op === "check") {
      assert.equal(plan.protocol, probe);
      assert.equal(tx.purpose, "probe");
      consume(state);
      return { authenticated: t.name, role, keyType };
    }
    assert([namespace, update].includes(plan.protocol));
    assert.equal(tx.purpose, "prepare");
    assert(
      !(request.op === "apply" && deferredPlan),
      "deferred plan must be verified before apply",
    );
  }

  if (request.op !== "apply") {
    assert.equal(request.attestation, undefined, "unexpected attestation field");
  }

  const input = serviceInput(t, policy, request.bundle, plan.expires);
  if (t.closure !== null && (!deferredPlan || request.op === "apply")) {
    verifyCandidateClosure(
      t,
      plan,
      planHash,
      policy,
      role,
      request.attestation,
      state,
    );
  }
  if (input) run(policy.serviceHandler, ["verify"], { input });
  if (request.op === "verify") {
    if (deferredPlan) {
      // Promote ALL participating targets (including service-only targets)
      // atomically so mixed OS+service plans share the 2-hour window.
      writeAtomic(state, "pending", {
        state: "approved",
        planHash,
        role,
        revision: plan.revision,
        expires: plan.expires,
        target: t,
      });
      return { verified: t.name, role, pendingBuild: true };
    }
    // Pin the verified candidate closure against concurrent nh-clean / nix GC
    // between verify and apply.
    if (t.closure !== null) pinCandidateClosure(t.closure);
    // Recheck pending challenge freshness after expensive verification.
    checkTarget(plan, policy, status(), JSON.parse(read(pending)), clock());
    return { verified: t.name, role };
  }
  // Final recheck immediately before consuming the single transaction record.
  const finalTx = JSON.parse(read(pending));
  assert.equal(finalTx.state ?? "pending", txState);
  if (t.closure !== null) pinCandidateClosure(t.closure);
  consume(state, { preserveGcroot: t.closure !== null });
  console.error(
    "operator approval",
    role,
    keyType,
    planHash,
    plan.revision,
    t.name,
    t.mode,
    t.closure,
    t.services?.components,
    t.services?.tree,
  );
  // Keep activation and its postconditions alive if the socket unit disappears.
  // Share the existing worker unit name so the two paths cannot run concurrently.
  try {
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
  } finally {
    unpinCandidateClosure();
  }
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
        Buffer.byteLength(input) <= (policy.serviceHandler ? 16777216 : 65536),
      );
      const result = handler(JSON.parse(input), policy, state, signers);
      console.log(JSON.stringify(result));
    } catch (error) {
      const detail =
        typeof error?.message === "string"
          ? error.message.split("\n")[0].slice(0, 160)
          : "";
      console.error(
        "operator request rejected",
        error.code ?? error.name,
        detail,
      );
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
    if (process.env.KS_QUIET === "1") {
      const ttl = plan.expires - plan.issued;
      const modeTag = isDeferredPlan(plan) ? "deferred approve-before-build" : "direct";
      const summaryLines = [
        `Plan: ${plan.fleet} @ ${plan.revision.slice(0, 12)} (${plan.protocol}, ${modeTag}, TTL ${ttl}s)`,
      ];
      for (const t of plan.targets) {
        const parts = [`  - ${t.name} (${t.mode})`];
        if (t.closure) parts.push(`os=${t.closure.slice(11, 19)}`);
        if (t.digest === null && t.closure !== null) parts.push("digest=deferred");
        if (t.nextEnrollment) parts.push(`nextEnrollment=${t.nextEnrollment}`);
        if (t.services) parts.push(`services=${t.services.components.join(",")}`);
        summaryLines.push(parts.join(" "));
      }
      process.stderr.write(summaryLines.join("\n") + "\n");
    } else {
      process.stderr.write(message);
    }
    const tty = openSync("/dev/tty", "r");
    const dir = mkdtempSync(tmpdir() + "/ks-operator-sign-");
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
  } else if (op === "sign-sudo") {
    const [config, keyPath] = args;
    assert.equal(
      process.getuid?.(),
      0,
      "sign-sudo must be invoked as root via sudo",
    );
    process.umask(0o077);
    const plan = JSON.parse(read(0));
    validate(plan, JSON.parse(read(config)).fleet, clock());
    const message = JSON.stringify(plan, null, 2) + "\n";
    assert(existsSync("/run"), "/run tmpfs is required for sign-sudo");
    const dir = mkdtempSync("/run/ks-operator-sign-");
    chmodSync(dir, 0o700);
    const cleanup = () => rmSync(dir, { recursive: true, force: true });
    const onSignal = (sig) => {
      cleanup();
      process.exit(sig === "SIGINT" ? 130 : 143);
    };
    process.once("SIGINT", onSignal);
    process.once("SIGTERM", onSignal);
    const certPath = keyPath + "-cert.pub";
    const credPath = keyPath + ".cred";
    try {
      let signingIdentity = keyPath;
      if (existsSync(credPath)) {
        const tmpKey = dir + "/id_ed25519";
        run("systemd-creds", [
          "decrypt",
          "--name=ks-operator-sudo-key",
          credPath,
          tmpKey,
        ]);
        chmodSync(tmpKey, 0o600);
        if (existsSync(keyPath + ".pub")) {
          writeFileSync(tmpKey + ".pub", readFileSync(keyPath + ".pub"), {
            mode: 0o644,
          });
        }
        if (existsSync(certPath)) {
          writeFileSync(tmpKey + "-cert.pub", readFileSync(certPath), {
            mode: 0o644,
          });
          signingIdentity = tmpKey + "-cert.pub";
        } else {
          signingIdentity = tmpKey;
        }
      } else if (existsSync(certPath)) {
        signingIdentity = certPath;
      }
      const file = dir + "/plan";
      writeFileSync(file, message, { mode: 0o600, flag: "wx" });
      run(
        "ssh-keygen",
        ["-Y", "sign", "-n", plan.protocol, "-f", signingIdentity, file],
        {
          stdio: ["ignore", "ignore", "inherit"],
          timeout: 30000,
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
      console.error("Fleet sudo signature failed. No activation requested.");
      process.exitCode = 1;
    } finally {
      process.off("SIGINT", onSignal);
      process.off("SIGTERM", onSignal);
      cleanup();
    }
  } else throw Error("unknown operator command");
}
