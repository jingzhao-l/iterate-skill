import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, mkdirSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, test } from "node:test";
import Ajv2020 from "ajv/dist/2020.js";

import {
  CANONICAL_JSON_MAX_DEPTH,
  DECISION_LOG_CODES,
  DECISION_LOG_ENTRY_JSON_SCHEMA,
  KernelDecisionLogError,
  appendDecisionLogEntry,
  buildDecisionLogEntry,
  canonicalJson,
  decisionLogEntryHash,
  decisionLogHead,
  newDecisionEntryId,
  readDecisionLog,
  serializeDecisionLogEntry,
  verifyDecisionLogText
} from "../dist/index.js";
import { canonical as helperCanonical, readFixture } from "./helpers.mjs";

/**
 * The decision log chain — kernel/src/decision-log.ts.
 *
 * Anything that could pass merely by being self-consistent is checked against a
 * second implementation on purpose: the fixture hashes are recomputed with
 * `openssl` (not with this package), and the canonical form is compared against
 * the repository's other TypeScript canonicaliser.
 */

const fixture = readFixture("decision-log-chain.ok-01.json");
const ajv = new Ajv2020({ allErrors: true });
const validateAjv = ajv.compile(DECISION_LOG_ENTRY_JSON_SCHEMA);

const sha256hex = (buffer) => createHash("sha256").update(buffer).digest("hex");

function opensslSha256(buffer) {
  const run = spawnSync("openssl", ["dgst", "-sha256", "-r"], { input: buffer });
  assert.equal(run.status, 0, `openssl is the independent implementation in this test: ${run.stderr}`);
  const match = /[0-9a-f]{64}/.exec(run.stdout.toString());
  assert.ok(match, `cannot parse openssl output: ${run.stdout}`);
  return match[0];
}

const scratchRoot = join(tmpdir(), "gp-kernel-decision-log");
rmSync(scratchRoot, { recursive: true, force: true });
mkdirSync(scratchRoot, { recursive: true, mode: 0o700 });
after(() => rmSync(scratchRoot, { recursive: true, force: true }));

let counter = 0;
function ledgerPath() {
  const dir = join(scratchRoot, `case-${(counter += 1)}`);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  return join(dir, "decisions.jsonl");
}

function draft(overrides = {}) {
  counter += 1;
  return {
    entryId: newDecisionEntryId(),
    summary: "attach matched the window the action targeted",
    outcome: "pass",
    createdAt: new Date(Date.parse("2026-09-25T04:00:00.000Z") + counter * 1000).toISOString().replace(/\d{3}Z$/, "000Z"),
    ...overrides
  };
}

function expectRefusal(code, run) {
  assert.throws(run, (error) => {
    assert.ok(error instanceof KernelDecisionLogError, `expected KernelDecisionLogError, got ${error}`);
    assert.equal(error.code, code, `expected ${code}, got ${error.code}: ${error.message}`);
    assert.ok(error.remedy.length > 0, "every refusal must carry a remedy an agent can act on");
    return true;
  });
}

function assertAbsent(path) {
  assert.throws(() => statSync(path), (error) => error.code === "ENOENT", "a refused write must leave nothing behind");
}

// ------------------------------------------------------------------ the anchor

test("fixture chain verifies, and openssl (not this package) reproduces every link", () => {
  const verified = verifyDecisionLogText(fixture.lines.join("\n") + "\n");
  assert.equal(verified.ok, true, verified.reason);
  assert.equal(verified.entries.length, 3);
  fixture.lines.forEach((line, index) => {
    assert.equal(canonicalJson(JSON.parse(line)), line, `line ${index + 1} is canonical JSON`);
    assert.equal(fixture.hashes[index], opensslSha256(Buffer.from(line, "utf8")), `line ${index + 1} hash matches openssl`);
    assert.equal(fixture.hashes[index], sha256hex(Buffer.from(line, "utf8")), `line ${index + 1} hash matches node:crypto`);
    assert.equal(JSON.parse(line).prevEntryHash, index === 0 ? "" : fixture.hashes[index - 1]);
  });
});

test("a one-word edit to line 1 breaks the chain at line 2", () => {
  const tampered = [...fixture.lines];
  tampered[0] = tampered[0].replace('"outcome":"pass"', '"outcome":"fail"');
  const verified = verifyDecisionLogText(tampered.join("\n") + "\n");
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 2);
  assert.equal(verified.brokenKind, "chain");
  assert.match(verified.reason, /hashes to/);
});

test("the kernel's canonicaliser agrees with the repo's other TypeScript one", () => {
  const samples = [
    readFixture("decision-log-entry.ok-01.json"),
    ...fixture.lines.map((line) => JSON.parse(line)),
    { b: 1, a: [3, { z: null, y: "é\\/" }], " ": true }
  ];
  for (const sample of samples) {
    assert.equal(canonicalJson(sample), helperCanonical(sample), `divergent canonical form for ${JSON.stringify(sample)}`);
  }
});

// ------------------------------------------------------------------ the writer

test("genesis append: empty prevEntryHash, sequence 0, file mode 0600, one line", () => {
  const path = ledgerPath();
  const result = appendDecisionLogEntry(path, draft());
  assert.equal(result.entry.sequence, 0);
  assert.equal(result.entry.prevEntryHash, "");
  assert.equal(result.line, 1);
  assert.equal(statSync(path).mode & 0o777, 0o600);
  const onDisk = readFileSync(path, "utf8");
  assert.equal(onDisk, `${serializeDecisionLogEntry(result.entry)}\n`);
  assert.equal(result.hash, decisionLogEntryHash(result.entry));
  assert.equal(result.bytesWritten, Buffer.byteLength(onDisk, "utf8"));
});

test("three appends produce a chain whose links openssl can recompute", () => {
  const path = ledgerPath();
  const first = appendDecisionLogEntry(path, draft({ outcome: "pass" }));
  const second = appendDecisionLogEntry(path, draft({ outcome: "fail", summary: "act refused: element not focusable" }));
  const third = appendDecisionLogEntry(path, draft({ outcome: "blocked" }));
  const lines = readFileSync(path, "utf8").trimEnd().split("\n");
  assert.equal(lines.length, 3);
  assert.equal(second.entry.prevEntryHash, first.hash);
  assert.equal(third.entry.prevEntryHash, second.hash);
  assert.equal(opensslSha256(Buffer.from(lines[1], "utf8")), third.entry.prevEntryHash);
  const verified = readDecisionLog(path);
  assert.equal(verified.ok, true, verified.reason);
  assert.deepEqual(verified.entries.map((entry) => entry.outcome), ["pass", "fail", "blocked"]);
});

test("a caller cannot send chain fields at all — forging is refused, not overridden", () => {
  const path = ledgerPath();
  const first = appendDecisionLogEntry(path, draft());
  expectRefusal("KERNEL_E_DECISION_LOG_DRAFT", () =>
    appendDecisionLogEntry(path, { ...draft(), sequence: 99, prevEntryHash: "f".repeat(64) })
  );
  const verified = readDecisionLog(path);
  assert.equal(verified.entries.length, 1, "the refused attempt added nothing");
  assert.equal(verified.entries[0].entryId, first.entry.entryId);
  // and the honest path still works: the ledger supplies the chain fields.
  const second = appendDecisionLogEntry(path, draft());
  assert.equal(second.entry.sequence, 1);
  assert.equal(second.entry.prevEntryHash, first.hash);
});

test("an extra field on the draft is refused before anything is written", () => {
  const path = ledgerPath();
  expectRefusal("KERNEL_E_DECISION_LOG_DRAFT", () => appendDecisionLogEntry(path, { ...draft(), extra: "smuggled" }));
  assertAbsent(path);
});

test("an invalid entryId is refused before anything is written", () => {
  const path = ledgerPath();
  expectRefusal("KERNEL_E_DECISION_LOG_DRAFT", () => appendDecisionLogEntry(path, draft({ entryId: "dl_nope" })));
  assertAbsent(path);
});

// ------------------------------------------------- refusals must not mutate

test("corrupt tail: refuse, name the line, and leave the bytes exactly as found", () => {
  const path = ledgerPath();
  appendDecisionLogEntry(path, draft());
  appendDecisionLogEntry(path, draft());
  writeFileSync(path, Buffer.concat([readFileSync(path), Buffer.from("not json at all\n", "utf8")]));
  const before = sha256hex(readFileSync(path));
  expectRefusal("KERNEL_E_DECISION_LOG_CORRUPT", () => appendDecisionLogEntry(path, draft()));
  assert.equal(sha256hex(readFileSync(path)), before, "a refused append must not mutate the ledger");
  const verified = readDecisionLog(path);
  assert.equal(verified.firstBrokenLine, 3);
  assert.equal(verified.brokenKind, "corrupt");
});

test("a valid entry stored in non-canonical form is caught, not silently re-hashed", () => {
  const path = ledgerPath();
  const appended = appendDecisionLogEntry(path, draft());
  writeFileSync(path, `${JSON.stringify(appended.entry, null, 2).replace(/\s+/g, " ")}\n`);
  const verified = readDecisionLog(path);
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 1);
  assert.match(verified.reason, /canonical JSON form/);
  expectRefusal("KERNEL_E_DECISION_LOG_CORRUPT", () => appendDecisionLogEntry(path, draft()));
});

/**
 * A ledger whose entire content is a lone blank line is NOT an empty chain — it is
 * a corrupt line 1. Reading it as a healthy empty chain used to let an append
 * trust `sequence 0`, write past the blank line, and only then fail its own
 * re-verification (`JSON.parse("")`), leaving the bytes on disk and every later
 * read reporting a permanently poisoned ledger. A blank line is kept as a line so
 * the refusal happens before any write.
 */
test("a lone blank line is a corrupt ledger, not an empty chain", () => {
  const path = ledgerPath();
  writeFileSync(path, "\n", { mode: 0o600 });
  const verified = readDecisionLog(path);
  assert.equal(verified.ok, false, "a blank-line ledger must not read as a healthy empty chain");
  assert.equal(verified.brokenKind, "corrupt");
  assert.equal(verified.firstBrokenLine, 1);
  expectRefusal(DECISION_LOG_CODES.corrupt, () => decisionLogHead(path));
  const before = sha256hex(readFileSync(path));
  expectRefusal(DECISION_LOG_CODES.corrupt, () => appendDecisionLogEntry(path, draft()));
  assert.equal(sha256hex(readFileSync(path)), before, "the refused append must not leave a poisoned ledger");
});

test("a leading or interior blank line is corrupt at its own line, not skipped", () => {
  const first = entryLine(0, "");
  const second = entryLine(1, decisionLogEntryHash(JSON.parse(first)));
  // Leading blank: line 1 is empty, the real genesis shifts to line 2.
  assert.equal(verifyDecisionLogText(`\n${first}\n`).firstBrokenLine, 1);
  assert.equal(verifyDecisionLogText(`\n${first}\n`).brokenKind, "corrupt");
  // Interior blank between two valid entries breaks at the blank line.
  assert.equal(verifyDecisionLogText(`${first}\n\n${second}\n`).firstBrokenLine, 2);
  assert.equal(verifyDecisionLogText(`${first}\n\n${second}\n`).brokenKind, "corrupt");
  // A genuinely empty file is still a healthy empty chain.
  assert.deepEqual(verifyDecisionLogText(""), { ok: true, entries: [] });
  assert.equal(readDecisionLog(ledgerPath()).entries.length, 0, "a missing ledger reads as an empty chain");
});

test("replacing the tail with a valid-but-unlinked entry is reported as a chain break", () => {
  const path = ledgerPath();
  appendDecisionLogEntry(path, draft());
  const forged = buildDecisionLogEntry(draft(), { sequence: 1, prevEntryHash: "0".repeat(64) });
  writeFileSync(path, `${readFileSync(path, "utf8")}${serializeDecisionLogEntry(forged)}\n`);
  const verified = readDecisionLog(path);
  assert.equal(verified.ok, false);
  assert.equal(verified.brokenKind, "chain");
  assert.equal(verified.firstBrokenLine, 2);
  expectRefusal("KERNEL_E_DECISION_LOG_CHAIN", () => appendDecisionLogEntry(path, draft()));
});

test("dropping the tail keeps a valid prefix — which is why the append returns its hash", () => {
  const path = ledgerPath();
  appendDecisionLogEntry(path, draft());
  const second = appendDecisionLogEntry(path, draft());
  const third = appendDecisionLogEntry(path, draft());
  const lines = readFileSync(path, "utf8").trimEnd().split("\n");
  writeFileSync(path, `${lines.slice(0, 2).join("\n")}\n`);
  const verified = readDecisionLog(path);
  assert.equal(verified.ok, true, "the chain is internally consistent up to the cut");
  assert.equal(verified.entries.length, 2);
  assert.equal(third.entry.prevEntryHash, second.hash, "an out-of-band record of the hash is what proves the cut");
});

test("relative paths, empty paths and a missing directory are refused with a remedy", () => {
  expectRefusal("KERNEL_E_DECISION_LOG_PATH", () => appendDecisionLogEntry("decisions.jsonl", draft()));
  expectRefusal("KERNEL_E_DECISION_LOG_PATH", () => appendDecisionLogEntry("", draft()));
  expectRefusal("KERNEL_E_DECISION_LOG_LOCATION", () =>
    appendDecisionLogEntry(join(scratchRoot, "no-such-dir", "decisions.jsonl"), draft())
  );
  assert.equal(readDecisionLog(join(scratchRoot, "nothing-here.jsonl")).entries.length, 0, "a missing ledger reads as an empty chain");
});

test("a group/other-writable directory is refused: the chain could be swapped out", () => {
  const path = ledgerPath();
  chmodSync(dirname(path), 0o777);
  try {
    expectRefusal("KERNEL_E_DECISION_LOG_LOCATION", () => appendDecisionLogEntry(path, draft()));
    assertAbsent(path);
  } finally {
    chmodSync(dirname(path), 0o700);
  }
  appendDecisionLogEntry(path, draft());
});

test("an existing ledger that loosened is re-isolated on append", () => {
  const path = ledgerPath();
  appendDecisionLogEntry(path, draft());
  chmodSync(path, 0o644);
  appendDecisionLogEntry(path, draft());
  assert.equal(statSync(path).mode & 0o777, 0o600);
});

// ------------------------------------------------------------------- helpers

test("entry ids match the schema's Crockford ULID, sort by time, and do not repeat", () => {
  const ids = [newDecisionEntryId(0), newDecisionEntryId(1_700_000_000_000)];
  for (let i = 0; i < 400; i += 1) ids.push(newDecisionEntryId());
  for (const id of ids) assert.match(id, /^dl_[0-9A-HJKMNP-TV-Z]{26}$/);
  assert.equal(new Set(ids).size, ids.length, "400 ids in the same millisecond must not collide");
  assert.ok(ids[0].slice(3, 13) < ids[1].slice(3, 13), "the 10-char time prefix sorts");
  // A bad timestamp is a *coded* refusal, like every other in this package — not a
  // bare `RangeError`, which carries no `code` and so is indistinguishable from a
  // genuine bug to a caller that dispatches on `err.code`.
  for (const bad of [1.5, 2 ** 48, -1]) {
    let caught;
    try {
      newDecisionEntryId(bad);
    } catch (error) {
      caught = error;
    }
    assert.ok(caught, `newDecisionEntryId(${bad}) must refuse`);
    assert.equal(caught.name, "KernelDecisionLogError", "coded, not a bare RangeError");
    assert.equal(caught.code, DECISION_LOG_CODES.entryId, "carries the stable entryId code");
    assert.ok(caught.remedy.length > 0, "carries a remedy");
  }
  assert.equal(validateAjv({ ...draft(), sequence: 0, prevEntryHash: "" }), true, "generated ids satisfy the JSON Schema too");
});

test("buildDecisionLogEntry omits operationId rather than writing null", () => {
  const without = buildDecisionLogEntry(draft(), { sequence: 0, prevEntryHash: "" });
  assert.equal(Object.prototype.hasOwnProperty.call(without, "operationId"), false);
  assert.equal(serializeDecisionLogEntry(without).includes("operationId"), false);
  const withOp = buildDecisionLogEntry(
    { ...draft(), operationId: `op_${without.entryId.slice(3)}` },
    { sequence: 0, prevEntryHash: "" }
  );
  assert.match(withOp.operationId, /^op_[0-9A-HJKMNP-TV-Z]{26}$/);
  assert.equal(serializeDecisionLogEntry(withOp).includes('"operationId"'), true);
});

test("decisionLogHead returns exactly the fields the next append will use", () => {
  const path = ledgerPath();
  const first = appendDecisionLogEntry(path, draft());
  const head = decisionLogHead(path);
  assert.deepEqual(head, { sequence: 1, prevEntryHash: first.hash });
  const second = appendDecisionLogEntry(path, draft());
  assert.equal(second.entry.sequence, head.sequence);
  assert.equal(second.entry.prevEntryHash, head.prevEntryHash);
});

test("canonical bytes do not depend on key insertion order", () => {
  const path = ledgerPath();
  const appended = appendDecisionLogEntry(path, draft());
  const scrambled = {};
  for (const key of Object.keys(appended.entry).reverse()) scrambled[key] = appended.entry[key];
  assert.equal(canonicalJson(scrambled), serializeDecisionLogEntry(appended.entry));
  assert.equal(decisionLogEntryHash(scrambled), appended.hash, "hash is over the canonical form, not the object literal");
});

// ── The producer-vocabulary fields, in the chain itself ───────────────────────
//
// Scenario 3 only converges if an iterate record and a fork tool-execution can sit in the SAME
// ledger. Two properties are load-bearing and neither is visible in the type: the extended
// fields must participate in the hash (or a writer could swap a kind without breaking the
// chain), and an entry that does not use them must store no nulls (or widening the shape would
// re-hash every chain that predates it).

test("a fork entry and a transcribed iterate entry share one verifiable chain", () => {
  const path = ledgerPath();
  const forkEntry = appendDecisionLogEntry(path, draft());
  const iterateEntry = appendDecisionLogEntry(
    path,
    draft({
      summary: "round 3 review: 2 findings, 1 blocking, across 2 dimensions",
      outcome: "fail",
      kind: "review_result",
      round: 3,
      dimension: "ui-consistency",
      payload: { blocking: 1, findings: [{ severity: "blocking" }] }
    })
  );
  assert.equal(iterateEntry.line, 2);

  const verified = readDecisionLog(path);
  assert.equal(verified.ok, true, verified.reason);
  assert.equal(verified.entries.length, 2);
  assert.equal(verified.entries[1].kind, "review_result");
  assert.equal(verified.entries[1].round, 3);
  assert.equal(verified.entries[1].dimension, "ui-consistency");
  assert.deepEqual(verified.entries[1].payload, { blocking: 1, findings: [{ severity: "blocking" }] });
  assert.equal(verified.entries[1].prevEntryHash, forkEntry.hash, "the extended entry still links to the plain one");

  // Independent digest: the stored bytes, hashed by openssl, must equal what the chain claims.
  const line2 = readFileSync(path, "utf8").split("\n")[1];
  assert.equal(opensslSha256(Buffer.from(line2, "utf8")), iterateEntry.hash);
});

test("an entry that uses none of the new fields stores no nulls and keeps its old bytes", () => {
  const path = ledgerPath();
  const appended = appendDecisionLogEntry(path, draft());
  const line = readFileSync(path, "utf8").trim();
  for (const field of ["kind", "round", "dimension", "payload"]) {
    assert.equal(line.includes(`"${field}"`), false, `${field} must be absent from the stored form`);
  }
  assert.equal(line.includes("null"), false, "absent is spelled by omission, never by null");
});

test("buildDecisionLogEntry carries every optional field into the entry", () => {
  const built = buildDecisionLogEntry(
    draft({ kind: "validation", round: 0, dimension: "api-contract", payload: { command: "pytest -q" } }),
    { sequence: 0, prevEntryHash: "" }
  );
  assert.equal(built.kind, "validation");
  assert.equal(built.round, 0, "round 0 is a real round and must not be treated as absent");
  assert.equal(built.dimension, "api-contract");
  assert.deepEqual(built.payload, { command: "pytest -q" });
});

test("a payload over the canonical bound refuses the draft and writes nothing", () => {
  const path = ledgerPath();
  const oversized = draft({ kind: "report", payload: { blob: "x".repeat(9000) } });
  assert.throws(
    () => appendDecisionLogEntry(path, oversized),
    (error) => {
      assert.ok(error instanceof KernelDecisionLogError, `got ${error}`);
      assert.equal(error.code, DECISION_LOG_CODES.draft);
      assert.match(error.message, /payload/);
      return true;
    }
  );
  assert.equal(statExists(path), false, "a refused draft must not leave a torn line on disk");
});

function statExists(path) {
  try {
    statSync(path);
    return true;
  } catch {
    return false;
  }
}

// ------------------------------------------------------- values the form cannot name

/**
 * `JSON.stringify` is total and invents tokens: `undefined`, a function and a
 * symbol all print as the bare word `undefined`, and `NaN`/`Infinity` print as
 * `null`. A ledger line containing the word `undefined` is not JSON, so the
 * entry could never be verified again — and the append discovered that only
 * after writing, which left every later append refusing a history it had just
 * damaged. The refusal has to happen before the file is opened.
 */
test("a payload value with no JSON representation is refused before the ledger is opened", () => {
  for (const [label, value] of [
    ["undefined", undefined],
    ["a function", () => 1],
    ["a symbol", Symbol("s")],
    ["NaN", NaN],
    ["Infinity", Infinity],
    ["a bigint", 10n],
    ["a Date", new Date(0)]
  ]) {
    const path = ledgerPath();
    expectRefusal(DECISION_LOG_CODES.draft, () =>
      appendDecisionLogEntry(path, draft({ kind: "report", payload: { note: value } }))
    );
    assert.equal(statExists(path), false, `${label}: refusing after writing is not refusing`);
  }
});

test("a payload nested value with no JSON representation is refused too", () => {
  const path = ledgerPath();
  expectRefusal(DECISION_LOG_CODES.draft, () =>
    appendDecisionLogEntry(path, draft({ kind: "report", payload: { findings: [{ id: "a", detail: undefined }] } }))
  );
  assert.equal(statExists(path), false);
});

test("a payload nested past the canonical depth bound is a coded refusal, not a stack overflow", () => {
  // Before the bound existed, a deep record reached `canonicalJson`'s own
  // recursion and a bare `RangeError` came out of the validator — the one failure
  // a caller catching coded errors would not see.
  let deep = { end: 1 };
  for (let i = 0; i < CANONICAL_JSON_MAX_DEPTH + 40; i += 1) {
    deep = { nested: deep };
  }
  const path = ledgerPath();
  expectRefusal(DECISION_LOG_CODES.draft, () => appendDecisionLogEntry(path, draft({ kind: "report", payload: deep })));
  assert.equal(statExists(path), false);
  assert.throws(
    () => buildDecisionLogEntry(draft({ payload: { list: new Array(1000) } }), { sequence: 0, prevEntryHash: "" }),
    (error) => {
      assert.ok(error instanceof KernelDecisionLogError, `got ${error?.name}`);
      assert.equal(error.code, DECISION_LOG_CODES.draft);
      return true;
    },
    "a sparse array in a payload is refused, not printed with a hole"
  );
});

test("NaN and null no longer share one digest because NaN cannot be recorded at all", () => {
  const nullPath = ledgerPath();
  const recorded = appendDecisionLogEntry(nullPath, draft({ kind: "report", payload: { measured: null } }));
  const poisoned = ledgerPath();
  expectRefusal(DECISION_LOG_CODES.draft, () =>
    appendDecisionLogEntry(poisoned, draft({ kind: "report", payload: { measured: NaN } }))
  );
  assert.equal(statExists(poisoned), false);
  assert.notEqual(
    decisionLogEntryHash(recorded.entry),
    undefined,
    "the entry that could be recorded still hashes; the one that could not never reaches a digest"
  );
});

test("a payload key JavaScript reinterprets instead of storing is refused, not dropped", () => {
  const path = ledgerPath();
  const payload = {};
  // Built the way a JSON reader hands it over: as an own property, not an assignment.
  Object.defineProperty(payload, "__proto__", { value: { polluted: 1 }, enumerable: true, writable: true, configurable: true });
  payload.recorded = 2;
  expectRefusal(DECISION_LOG_CODES.draft, () => appendDecisionLogEntry(path, draft({ kind: "report", payload })));
  assert.equal(statExists(path), false, "refusing after writing is not refusing");
});

test("the keys that only look dangerous are carried as data, not refused", () => {
  // A plain object has no inherited accessor named `prototype` or `constructor`,
  // so those keys round-trip. Refusing them would be refusing real records.
  for (const key of ["prototype", "constructor"]) {
    const path = ledgerPath();
    const appended = appendDecisionLogEntry(path, draft({ kind: "report", payload: { [key]: "a class name" } }));
    assert.equal(appended.entry.payload[key], "a class name", key);
    assert.ok(readFileSync(path, "utf8").includes(`"${key}":"a class name"`), key);
    assert.equal(readDecisionLog(path).ok, true, key);
  }
});

test("the same key on a stored line is refused by the validator rather than silently vanishing", () => {
  const raw = {
    entryId: "dl_0123456789ABCDEFGHJKMNPQRT",
    sequence: 0,
    prevEntryHash: "",
    summary: "s",
    outcome: "pass",
    createdAt: "2026-11-07T00:00:00.000Z"
  };
  Object.defineProperty(raw.payload = {}, "__proto__", {
    value: { p: 1 },
    enumerable: true,
    writable: true,
    configurable: true
  });
  raw.payload.y = 2;
  const line = canonicalJson(JSON.parse(JSON.stringify(raw)));
  assert.ok(line.includes('"__proto__":'), "the canonicaliser itself keeps a key a JSON reader produced; it is the object model that loses it");
  // A Python or Swift producer can legitimately write this line; reading it must
  // not quietly drop the key and re-hash what is left, which would certify an
  // entry that does not contain what was recorded.
  const verified = verifyDecisionLogText(`${line}\n`);
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 1);
  assert.match(verified.reason, /__proto__/);
});

// ------------------------------------------------------- line splitting of a valid entry

/**
 * U+2028 and U+2029 are legal *raw* inside a JSON string, and `JSON.stringify`
 * leaves them raw (only lone surrogates get escaped). A line counter built from
 * `/^.*$/gm` therefore reads one entry as two lines, reported a successful append
 * as a foreign writer, and left the entry it complained about on disk — so every
 * later append said the same false thing. Producers reach this constantly: a
 * summary copied from a source file, or a note sliced out of an LLM answer.
 */
test("an entry whose text carries U+2028 or U+2029 appends, verifies, and counts as one line", () => {
  for (const [label, text] of [
    ["summary with U+2028", "line one\u2028line two"],
    ["summary with U+2029", "paragraph one\u2029paragraph two"],
    ["payload note with U+2028", "copied from a source file\u2028with a paragraph separator"]
  ]) {
    const path = ledgerPath();
    const draft2 = label.startsWith("payload")
      ? draft({ kind: "report", payload: { note: text } })
      : draft({ summary: text });
    const appended = appendDecisionLogEntry(path, draft2);
    assert.equal(appended.line, 1, label);
    assert.equal(readFileSync(path, "utf8").split("\n").filter((line) => line.length > 0).length, 1, label);
    const verified = readDecisionLog(path);
    assert.equal(verified.ok, true, `${label}: ${verified.reason}`);
    const second = appendDecisionLogEntry(path, draft());
    assert.equal(second.line, 2, `${label}: the next append must see one earlier entry, not two`);
    assert.equal(readDecisionLog(path).ok, true, label);
  }
});

// ------------------------------------------------------- the sequence guard, per branch

/**
 * The chain rule is "sequence equals the line index, starting at 0, rising by
 * one". Deleting that check used to leave every existing test green: the forged
 * tail in the suite carried `sequence: 1` on line 2, which satisfies it.
 */
function ledgerWith(lines) {
  const path = ledgerPath();
  writeFileSync(path, lines.join("\n") + "\n", { mode: 0o600 });
  return path;
}

function entryLine(sequence, prevEntryHash, overrides = {}) {
  return serializeDecisionLogEntry(
    buildDecisionLogEntry(draft(overrides), { sequence, prevEntryHash })
  );
}

test("a repeated sequence is reported as a chain break on the line that repeats it", () => {
  const first = entryLine(0, "");
  const duplicate = entryLine(0, decisionLogEntryHash(JSON.parse(first)), { outcome: "fail" });
  const verified = verifyDecisionLogText(`${first}\n${duplicate}\n`);
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 2);
  assert.equal(verified.brokenKind, "chain");
  assert.match(verified.reason, /sequence 0, expected 1/);
});

test("a gap in the sequence is reported, not accepted as a longer chain", () => {
  const first = entryLine(0, "");
  const skipped = entryLine(2, decisionLogEntryHash(JSON.parse(first)), { outcome: "fail" });
  const verified = verifyDecisionLogText(`${first}\n${skipped}\n`);
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 2);
  assert.match(verified.reason, /sequence 2, expected 1/);
});

test("a non-genesis line with an empty prevEntryHash is refused by the link check", () => {
  const first = entryLine(0, "");
  const restarted = entryLine(1, "", { outcome: "fail" });
  const verified = verifyDecisionLogText(`${first}\n${restarted}\n`);
  assert.equal(verified.ok, false);
  assert.equal(verified.firstBrokenLine, 2);
  assert.match(verified.reason, /links to , but/);
});

test("an append onto a gapped ledger refuses and leaves the bytes as found", () => {
  const first = entryLine(0, "");
  const skipped = entryLine(2, decisionLogEntryHash(JSON.parse(first)), { outcome: "fail" });
  const path = ledgerWith([first, skipped]);
  const before = sha256hex(readFileSync(path));
  expectRefusal(DECISION_LOG_CODES.chain, () => appendDecisionLogEntry(path, draft()));
  assert.equal(sha256hex(readFileSync(path)), before, "a refused append must not mutate the ledger");
});

/**
 * A ledger whose final entry lacks the trailing newline is still *verifiable*
 * (`ledgerLines` accepts it), so `decisionLogHead` approves the append — and then
 * `line + "\n"` lands directly after the unterminated entry, fusing two JSON objects
 * onto one physical line. The read-back below catches it, but only after the file is
 * already poisoned: a previously valid chain is now unparseable at that line, permanently.
 * The guard must refuse before the fd is opened. A foreign writer or a torn write that
 * dropped the terminator is exactly the interleaving this refuses to build on.
 */
test("an append onto an unterminated ledger refuses before any write", () => {
  const path = ledgerPath();
  appendDecisionLogEntry(path, draft());
  writeFileSync(path, readFileSync(path, "utf8").replace(/\n$/, ""), { mode: 0o600 });
  const before = sha256hex(readFileSync(path));
  assert.equal(verifyDecisionLogText(readFileSync(path, "utf8")).ok, true, "the unterminated ledger is still a valid chain");
  expectRefusal(DECISION_LOG_CODES.corrupt, () => appendDecisionLogEntry(path, draft()));
  assert.equal(sha256hex(readFileSync(path)), before, "the refused append must not fuse two entries into one line");
  // and once the terminator is repaired the honest path works again
  writeFileSync(path, `${readFileSync(path, "utf8")}\n`, { mode: 0o600 });
  const second = appendDecisionLogEntry(path, draft());
  assert.equal(second.entry.sequence, 1);
});




// ---------------------------------------------------------------- unhashable summary
// `verifyDecisionLogText` documents itself as "Never throws: a broken chain is a
// result". A foreign producer can hand-write a canonical-shaped line whose free-text
// `summary` carries an unpaired surrogate: `JSON.parse` accepts the `\ud83d` escape and
// the schema accepts it (`z.string().max` counts UTF-16 code units, not characters), but
// the entry has no canonical form — `canonicalJson` refuses a lone surrogate. The
// comparison against the stored bytes therefore must be reported as a `corrupt` line, not
// thrown out of a reader that promised to say where the ledger broke.
test("a summary carrying an unpaired surrogate is a reported result, not a throw", () => {
  const genesis = JSON.stringify({
    entryId: newDecisionEntryId(0),
    sequence: 0,
    prevEntryHash: "",
    summary: "\ud83d",
    outcome: "pass",
    createdAt: "2026-01-01T00:00:00.000Z",
  });
  const verified = verifyDecisionLogText(`${genesis}\n`);
  assert.equal(verified.ok, false, "an entry with no canonical form cannot verify");
  assert.equal(verified.brokenKind, "corrupt");
  assert.equal(verified.firstBrokenLine, 1);
  assert.match(verified.reason ?? "", /canonical/i);
});

// ------------------------------------------------------ total on non-string text
// `verifyDecisionLogText` is documented "Never throws". A `Buffer` (what
// `readFileSync` without an encoding returns) or any non-string reaches `endsWith`/
// `split` and would raise a bare `TypeError` — `code` undefined, no `remedy` — the one
// failure a caller dispatching on `err.code` cannot see, on the path promised to be total.
// It must report a `corrupt` result instead.
test("verifyDecisionLogText reports a non-string as corrupt instead of throwing", () => {
  for (const bad of [Buffer.from("x"), 123, null, undefined, {}, ["x"]]) {
    const verified = verifyDecisionLogText(bad);
    assert.equal(verified.ok, false, `a ${typeof bad} is not ledger text`);
    assert.equal(verified.brokenKind, "corrupt");
    assert.ok(typeof verified.reason === "string" && verified.reason.length > 0, "a result must carry a reason");
  }
});

// ------------------------------------------------------ buildDecisionLogEntry guards its draft
// The public boundary: a JS caller can pass anything. `null`/`undefined`/a primitive would
// make the first field access raise a bare `TypeError` with `code === undefined` — escaping
// the coded-error contract every other refusal here keeps. It must refuse with a code.
test("buildDecisionLogEntry refuses a null/undefined/non-object draft with a coded error", () => {
  for (const bad of [null, undefined, 42, "draft", true]) {
    expectRefusal(DECISION_LOG_CODES.draft, () => buildDecisionLogEntry(bad, { sequence: 0, prevEntryHash: "" }));
  }
});

// ---------------------------------------------------------------- symlinked ledger path
// The location check only inspects `dirname(logPath)`. A symlink *at* the path would be
// followed by the append open, so a link placed in a safe (0700) dir but pointing into a
// group/other-writable one passes the directory check and lets the append — and the 0600
// chmod — land on whatever file the link names. `lstat` + `O_NOFOLLOW` refuse it before
// any write, so the target is never touched.
test("a symlinked ledger path is refused and its target is left untouched", () => {
  const safeDir = join(scratchRoot, `symlink-safe-${(counter += 1)}`);
  mkdirSync(safeDir, { recursive: true, mode: 0o700 });
  const worldDir = join(scratchRoot, `symlink-world-${counter}`);
  mkdirSync(worldDir, { recursive: true, mode: 0o777 });
  const victim = join(worldDir, "victim.jsonl");
  writeFileSync(victim, "", { mode: 0o644 });
  const link = join(safeDir, "ledger.jsonl");
  symlinkSync(victim, link);

  expectRefusal(DECISION_LOG_CODES.location, () => appendDecisionLogEntry(link, draft()));

  // The victim is untouched: still empty, still 0644 (the append must not have followed the
  // link, written 146 bytes into it, or reset its mode to 0600).
  assert.equal(readFileSync(victim).length, 0, "the symlink target must not receive the append");
  assert.equal(statSync(victim).mode & 0o777, 0o644, "the symlink target's mode must not be changed");
});
