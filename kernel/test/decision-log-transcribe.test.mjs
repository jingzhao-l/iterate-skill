import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DecisionLogDraftSchema,
  DECISION_TRANSCRIBE_CODES,
  KernelDecisionTranscribeError,
  canonicalJson,
  decisionLogDraftFromRecord,
  isLegacyDecisionRecord,
  parseDecisionLogEntry
} from "../dist/index.js";
import { readFixture } from "./helpers.mjs";

/**
 * The transcription rules are the contract scenario 3 turns on: the iterate ledgers already
 * on disk (`{timestamp, round, type, data}` JSONL, written independently in Python and
 * TypeScript) have to become THIS shape, or the two ecosystems keep two logs and the shared
 * contract is a document. So the cases come from `fixtures/decision-record-transcription.ok-01.json`
 * — the same file the Python port is coded from — and this suite asserts the TypeScript side
 * against it rather than against itself.
 */

const corpus = readFixture("decision-record-transcription.ok-01.json");

function expand(caseItem) {
  const record = structuredClone(caseItem.record);
  if (typeof caseItem.blobRepeat === "number") {
    record.data[caseItem.blobKey ?? "blob"] = "x".repeat(caseItem.blobRepeat);
  }
  if (typeof caseItem.summaryRepeat === "number") {
    record.data.summary = "s".repeat(caseItem.summaryRepeat);
  }
  return record;
}

/** Absent in the expectation means ABSENT in the result, not null: the canonical bytes the
 *  chain hashes are sensitive to the difference, and a `null` here would re-hash history. */
function assertExactDraft(actual, expected, label) {
  for (const [field, value] of Object.entries(expected)) {
    assert.deepEqual(actual[field], value, `${label}: ${field}`);
  }
  for (const field of ["entryId", "summary", "outcome", "createdAt", "kind", "round", "dimension", "operationId", "payload"]) {
    if (!(field in expected)) {
      assert.equal(field in actual, false, `${label}: ${field} must be absent, not null/undefined-valued`);
      assert.equal(actual[field], undefined, `${label}: ${field} present as undefined-valued`);
    }
  }
}

function captureError(run) {
  try {
    run();
  } catch (error) {
    return error;
  }
  return undefined;
}

for (const caseItem of corpus.cases) {
  if (caseItem.expectError !== undefined) {
    test(`refuses ${caseItem.id} with ${caseItem.expectError}`, () => {
      const err = captureError(() => decisionLogDraftFromRecord(expand(caseItem), caseItem.entryId));
      assert.ok(err instanceof KernelDecisionTranscribeError, `${caseItem.id}: expected a KernelDecisionTranscribeError, got ${err}`);
      assert.equal(err.code, caseItem.expectError, `wrong code for ${caseItem.id}`);
      assert.equal(typeof err.remedy, "string");
      assert.ok(err.remedy.length > 0, `${caseItem.id}: a refusal without a remedy is not actionable`);
    });
    continue;
  }

  test(`transcribes ${caseItem.id}`, () => {
    const draft = decisionLogDraftFromRecord(expand(caseItem), caseItem.entryId);
    assertExactDraft(draft, caseItem.expect, caseItem.id);
    // Closure check: the whole point is that the transcribed record can be appended. A draft
    // that the ledger's own schema refuses means the convergence is decorative.
    assert.doesNotThrow(() => DecisionLogDraftSchema.parse(draft), `${caseItem.id}: draft not accepted by the ledger`);
  });
}

test("a transcribed record reaches the ledger with its vocabulary intact", () => {
  const full = corpus.cases.find((item) => item.id === "review-result-full");
  const draft = decisionLogDraftFromRecord(expand(full), full.entryId);
  const entry = { ...draft, sequence: 0, prevEntryHash: "" };
  const parsed = parseDecisionLogEntry(entry);
  assert.equal(parsed.kind, "review_result");
  assert.equal(parsed.round, 3);
  assert.equal(parsed.dimension, "ui-consistency");
  assert.equal(parsed.payload.findings.length, 2);
  // Nothing about the record is dropped on the way in, and the payload survives structured.
  assert.equal(canonicalJson(parsed.payload), canonicalJson(full.record.data));
});

test("isLegacyDecisionRecord classifies by shape, so a migrated log can mix formats", () => {
  assert.equal(isLegacyDecisionRecord({ timestamp: "x", round: 1, type: "decision", data: {} }), true);
  assert.equal(isLegacyDecisionRecord({ timestamp: "x", type: "decision" }), true);
  assert.equal(isLegacyDecisionRecord({ entryId: "dl_0", sequence: 0, prevEntryHash: "", summary: "s", outcome: "pass", createdAt: "x" }), false);
  assert.equal(isLegacyDecisionRecord({ timestamp: "x", type: "decision", extra: 1 }), false, "unknown key is not a legacy record either");
  assert.equal(isLegacyDecisionRecord(null), false);
  assert.equal(isLegacyDecisionRecord("{}"), false);
});

test("every documented refusal has a named code", () => {
  const used = corpus.cases.map((item) => item.expectError).filter((code) => code !== undefined);
  for (const code of used) {
    assert.ok(Object.values(DECISION_TRANSCRIBE_CODES).includes(code), `${code} is not a code this module emits`);
  }
  // The bound cases must refuse with codes, not crash: a blob and an over-long sentence are
  // both ordinary producer mistakes, and a stack trace gives the caller nothing to act on.
  assert.ok(used.includes(DECISION_TRANSCRIBE_CODES.payload));
  assert.ok(used.includes(DECISION_TRANSCRIBE_CODES.summary));
  assert.ok(used.includes(DECISION_TRANSCRIBE_CODES.timestamp));
});

/**
 * A legacy JSONL line can carry a payload value with no JSON representation at all —
 * `JSON.parse('{"s":"\\ud83d"}')` decodes to a string holding an unpaired surrogate, and the
 * record carries no schema that would refuse it upstream. Transcription must refuse it with a
 * code and a remedy like every other producer mistake, NOT let the canonicaliser's foreign
 * error escape: a caller migrating a log dispatches on `KernelDecisionTranscribeError` to
 * decide what to do with a line, and this one case would otherwise be the single refusal it
 * cannot catch by class.
 */
test("refuses a payload with no JSON representation as a payload refusal, not a foreign error", () => {
  const record = JSON.parse(
    '{"timestamp":"2026-01-01T00:00:00.000Z","round":1,"type":"decision","data":{"s":"\\ud83d"}}'
  );
  const err = captureError(() => decisionLogDraftFromRecord(record, "dl_0123456789ABCDEFGHJKMNPQRT"));
  assert.ok(err instanceof KernelDecisionTranscribeError, `expected a KernelDecisionTranscribeError, got ${err}`);
  assert.equal(err.code, DECISION_TRANSCRIBE_CODES.payload, "a canonicaliser failure on `data` is a payload refusal");
  assert.ok(typeof err.remedy === "string" && err.remedy.length > 0, "a refusal without a remedy is not actionable");
});

/**
 * The pattern in rule 4 bounds the SPELLING; the calendar is the other half, and
 * `Date.parse` silently rolls an impossible date over instead of refusing it
 * (2026-02-31 becomes 2026-03-03) while the Python half constructs the date and
 * raises. The two implementations then transcribe one record into two different
 * instants — which is the exact failure the pattern was written to prevent.
 */
function transcribeTimestamp(timestamp) {
  return decisionLogDraftFromRecord(
    { timestamp, round: 1, type: "validation", data: { passed: true } },
    "dl_0123456789ABCDEFGHJKMNPQRT"
  ).createdAt;
}

test("the calendar is checked: day counts, leap years, and offsets convert instead of rolling over", () => {
  for (const [timestamp, expected] of [
    ["2026-02-28T23:59:59.999Z", "2026-02-28T23:59:59.999Z"],
    ["2028-02-29T00:00:00Z", "2028-02-29T00:00:00.000Z"],
    ["2100-02-28T00:00:00Z", "2100-02-28T00:00:00.000Z"],
    ["2026-04-30T00:00:00Z", "2026-04-30T00:00:00.000Z"],
    ["2026-01-31T00:00:00Z", "2026-01-31T00:00:00.000Z"],
    // West of UTC: the +08:00 case in the fixture is only one direction, and an
    // implementation that accepted a literal "+-" sign would pass it and fail here.
    ["2026-10-11T02:28:11.042-05:00", "2026-10-11T07:28:11.042Z"],
    ["2026-10-11T02:28:11.0425+05:45", "2026-10-10T20:43:11.042Z"],
    ["2026-10-11T00:00:00+00:00", "2026-10-11T00:00:00.000Z"]
  ]) {
    assert.equal(transcribeTimestamp(timestamp), expected, timestamp);
  }

  for (const impossible of [
    "2026-02-29T00:00:00Z", // 2026 is not a leap year
    "2100-02-29T00:00:00Z", // century rule: 2100 is divisible by 100 and not 400
    "2026-02-31T00:00:00Z",
    "2026-04-31T00:00:00Z",
    "2026-06-31T00:00:00Z",
    "2026-00-01T00:00:00Z",
    "2026-13-01T00:00:00Z",
    "2026-01-00T00:00:00Z",
    "0000-01-01T00:00:00Z", // the year the Python half cannot construct either
    "2026-10-11T24:00:00Z",
    "2026-10-11T00:60:00Z",
    "2026-10-11T00:00:60Z",
    "2026-10-11T00:00:00+24:00",
    "2026-10-11T00:00:00+00:60"
  ]) {
    const error = captureError(() => transcribeTimestamp(impossible));
    assert.ok(error instanceof KernelDecisionTranscribeError, `${impossible}: expected a refusal, got ${error}`);
    assert.equal(error.code, DECISION_TRANSCRIBE_CODES.timestamp, impossible);
  }
});

/**
 * The blank-summary decision uses PYTHON's whitespace set, not JavaScript's.
 *
 * `String.prototype.trim` and Python `str.strip` strip different code points: JS keeps U+0085
 * (NEL) and U+001C..U+001F, which Python strips; JS strips U+FEFF, which Python does not. A
 * summary that is only NEL is "blank, fall through to `message`" in the Python port and "keep
 * the NEL" here — two ledgers from one record, over a field the chain hashes. These cases pin
 * the two sets that differ in each direction so a future "just use trim()" cannot pass.
 */
test("the blank-summary test uses Python's whitespace set, not JavaScript's trim()", () => {
  const entryId = "dl_0123456789ABCDEFGHJKMNPQRT";
  const base = { timestamp: "2026-11-07T00:00:00Z", round: 1, type: "decision" };
  // NEL (U+0085) is whitespace to Python (blank -> use message) but NOT to JS trim().
  assert.equal(
    decisionLogDraftFromRecord({ ...base, data: { summary: "\u0085", message: "realmsg" } }, entryId).summary,
    "realmsg",
    "a NEL-only summary is blank in Python, so the message must be chosen"
  );
  // U+001C (file separator) likewise: Python strips it, JS trim() keeps it.
  assert.equal(
    decisionLogDraftFromRecord({ ...base, data: { summary: "\u001c", message: "realmsg" } }, entryId).summary,
    "realmsg",
    "a U+001C-only summary is blank in Python, so the message must be chosen"
  );
  // U+FEFF (BOM) is the opposite direction: JS trim() strips it, Python does NOT. So a BOM-only
  // summary is a real (non-blank) sentence to Python and must be kept here, not skipped.
  assert.equal(
    decisionLogDraftFromRecord({ ...base, data: { summary: "\uFEFF", message: "realmsg" } }, entryId).summary,
    "\uFEFF",
    "a BOM-only summary is NOT blank in Python, so it must be kept rather than replaced"
  );
  // An ordinary non-breaking space U+00A0 is whitespace on both sides.
  assert.equal(
    decisionLogDraftFromRecord({ ...base, data: { summary: "\u00a0", message: "realmsg" } }, entryId).summary,
    "realmsg",
    "a NBSP-only summary is blank on both sides"
  );
});

/**
 * The summary bound counts CODE POINTS, the unit zod, JSON Schema `maxLength`, and Python `len`
 * all count — not UTF-16 units. `String.length` would refuse 1100 astral characters (2200 units)
 * that the schema and the Python port both accept (1100 points). Pin both sides of the boundary.
 */
test("the summary length bound counts code points, matching zod, JSON Schema and Python", () => {
  const entryId = "dl_0123456789ABCDEFGHJKMNPQRT";
  const base = { timestamp: "2026-11-07T00:00:00Z", round: 1, type: "decision" };
  const astral = (n) => "\u{1F600}".repeat(n); // 1 code point, 2 UTF-16 units each
  // 1100 astral chars = 2200 UTF-16 units (>2048) but 1100 code points (<2048): ACCEPT.
  assert.equal(decisionLogDraftFromRecord({ ...base, data: { summary: astral(1100) } }, entryId).summary, astral(1100));
  // Exactly 2048 astral chars = 2048 code points: at the bound, still ACCEPT.
  assert.equal(decisionLogDraftFromRecord({ ...base, data: { summary: astral(2048) } }, entryId).summary, astral(2048));
  // 2049 astral chars = 2049 code points: one past the bound, REFUSE by code.
  const error = captureError(() => decisionLogDraftFromRecord({ ...base, data: { summary: astral(2049) } }, entryId));
  assert.ok(error instanceof KernelDecisionTranscribeError, `expected a refusal, got ${error}`);
  assert.equal(error.code, DECISION_TRANSCRIBE_CODES.summary);
});

/**
 * The payload bound is on the canonical JSON's *character* count, and the Python half measures it
 * with `len(canonical_json(...))` — code points. Measured in UTF-16 units instead, an astral-heavy
 * payload is refused here while Python accepts it: one record, two verdicts, and only one of them
 * writes a ledger line. So the bound must count code points here too, exactly as the summary bound
 * does.
 */
test("the payload length bound counts code points, matching the Python half, not UTF-16 units", () => {
  const entryId = "dl_0123456789ABCDEFGHJKMNPQRT";
  const base = { timestamp: "2026-11-07T00:00:00Z", round: 1, type: "decision" };
  const astral = (n) => "\u{1F600}".repeat(n); // 1 code point, 2 UTF-16 units each
  // canonical `{"s":"<astral>"}` = 7 + n code points. 8000 astral = 8007 code points (<=8192)
  // but 16007 UTF-16 units: ACCEPT (Python accepts it).
  const within = decisionLogDraftFromRecord({ ...base, data: { s: astral(8000) } }, entryId);
  assert.equal(within.payload.s, astral(8000));
  // 9000 astral = 9007 code points: one past the bound, REFUSE by code.
  const error = captureError(() => decisionLogDraftFromRecord({ ...base, data: { s: astral(9000) } }, entryId));
  assert.ok(error instanceof KernelDecisionTranscribeError, `expected a refusal, got ${error}`);
  assert.equal(error.code, DECISION_TRANSCRIBE_CODES.payload);
});

/**
 * Transcription must not emit a draft the ledger's own builder refuses. `round: -0` and a
 * float-spelled integer (`round: 3.0` is `3` after `JSON.parse`, so this is really about `-0`)
 * pass a naive `Number.isInteger(round) && round >= 0`, but `buildDecisionLogEntry` rejects `-0`
 * (it canonicalises to `0` while a Python reader refuses the spelling `-0.0`, so no digest
 * reproduces). Transcribe refuses it at the same field, so the two are consistent — a draft that
 * reaches the ledger is always one the ledger accepts.
 */
test("transcription refuses a round of -0 at the round field, not later at the ledger", () => {
  const error = captureError(() =>
    decisionLogDraftFromRecord(
      { timestamp: "2026-11-07T00:00:00Z", round: -0, type: "decision", data: { summary: "s" } },
      "dl_0123456789ABCDEFGHJKMNPQRT"
    )
  );
  assert.ok(error instanceof KernelDecisionTranscribeError, `expected a refusal, got ${error}`);
  assert.equal(error.code, DECISION_TRANSCRIBE_CODES.round);
  // A genuine 0 is still accepted and reaches the ledger.
  const draft = decisionLogDraftFromRecord(
    { timestamp: "2026-11-07T00:00:00Z", round: 0, type: "decision", data: { summary: "s" } },
    "dl_0123456789ABCDEFGHJKMNPQRT"
  );
  assert.equal(draft.round, 0);
  assert.doesNotThrow(() => parseDecisionLogEntry({ ...draft, sequence: 0, prevEntryHash: "" }));
});


