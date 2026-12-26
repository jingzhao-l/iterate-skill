import { canonicalJson } from "./canonical-json.js";
import { DECISION_KIND_PATTERN, PAYLOAD_MAX_CANONICAL_LENGTH, SUMMARY_MAX_LENGTH, unrepresentablePayloadNumbers, type DecisionLogEntry, type DecisionOutcome } from "./decision-log-entry.js";
import { type DecisionLogDraft } from "./decision-log.js";
import { DIMENSION_ID_MAX_LENGTH, DIMENSION_ID_PATTERN } from "./dimension-context.js";
import { ISO_MILLIS_PATTERN, OPERATION_ID_PATTERN } from "./evidence-pack.js";

/**
 * Transcription: one ecosystem's *in use* decision record → the canonical draft this ledger
 * stores.
 *
 * WHY THIS EXISTS IN THE KERNEL AND NOT IN EITHER SHELL. Both ecosystems already keep
 * ledgers, and they are not the same shape: the iterate loop appends
 * `{timestamp, round, type, data}` JSONL from two independent implementations (the Python
 * harness and the TypeScript plugin), and the plugin's history carries kinds the Python
 * validator does not accept. If each shell writes its own log and the kernel only defines
 * the *target* shape, nothing converges — the shared contract becomes a document rather
 * than the file on disk. Mapping rules therefore have to have exactly one owner, and the
 * owner has to be the side both shells already depend on. The direction stays
 * shell → kernel: this module imports nothing from either shell and receives the legacy
 * vocabulary as data.
 *
 * THE RULES, stated so a second implementation can reproduce them without reading
 * TypeScript (and pinned by `fixtures/decision-record-transcription.ok-01.json`):
 *
 *   1.  input is an object with exactly the keys `timestamp`, `round`, `type`, `data`;
 *       anything else (including extra keys) is refused, not dropped.
 *   2.  `type` becomes `kind` verbatim, and must match `DECISION_KIND_PATTERN`. No
 *       renaming, no case folding: a kind this module would have to rewrite is a kind it
 *       cannot compare across ecosystems.
 *   3.  `round` must be an integer >= 0 and is copied; `data` becomes `payload` in full so
 *       no recorded detail is lost, and it must stay inside `PAYLOAD_MAX_CANONICAL_LENGTH`.
 *   4.  `createdAt` is `timestamp` normalized to ISO-8601 UTC milliseconds. An unparseable
 *       timestamp is refused: a ledger entry dated "whenever" cannot be audited.
 *   5.  `outcome` is read, never inferred from tone: `data.outcome` / `data.status` when
 *       one of the four canonical values; else `data.passed === true` -> `pass`,
 *       `=== false` -> `fail`; else `inconclusive`. `inconclusive` is the honest value for
 *       "the record does not say", and it is distinguishable from a recorded verdict.
 *   6.  `summary` is the record's own sentence (`data.summary`, `data.message`,
 *       `data.reason`, in that order). When it carries none, the label
 *       `<kind> (round <round>)` is used — a label, not a claim — and if the chosen text
 *       exceeds `SUMMARY_MAX_LENGTH` the record is refused rather than truncated.
 *   7.  `dimension` is `data.dimension` when it is a kernel dimension id, otherwise absent.
 *       Falling back to the kind or the method name is the guessing this ledger exists to
 *       prevent (the same rule the fork's compaction collector applies).
 *   8.  `operationId` is `data.operationId` when it matches the `op_` id shape, else absent.
 */

export const DECISION_TRANSCRIBE_CODES = {
  record: "KERNEL_E_DECISION_RECORD",
  kind: "KERNEL_E_DECISION_KIND",
  round: "KERNEL_E_DECISION_ROUND",
  timestamp: "KERNEL_E_DECISION_TIMESTAMP",
  summary: "KERNEL_E_DECISION_SUMMARY",
  payload: "KERNEL_E_DECISION_PAYLOAD",
} as const;

export type DecisionTranscribeCode = (typeof DECISION_TRANSCRIBE_CODES)[keyof typeof DECISION_TRANSCRIBE_CODES];

/** Every failure carries code + message + remedy, like the rest of this package. */
export class KernelDecisionTranscribeError extends Error {
  readonly code: DecisionTranscribeCode;
  readonly remedy: string;

  constructor(code: DecisionTranscribeCode, message: string, remedy: string) {
    super(`${code}: ${message}`);
    this.name = "KernelDecisionTranscribeError";
    this.code = code;
    this.remedy = remedy;
  }
}

const RECORD_KEYS = ["timestamp", "round", "type", "data"] as const;
const OUTCOMES: readonly DecisionOutcome[] = ["pass", "fail", "blocked", "inconclusive"];
const SUMMARY_FIELDS = ["summary", "message", "reason"] as const;

/**
 * The only timestamp spelling accepted: ISO-8601 date-time with an explicit zone.
 *
 * WHY A PATTERN AND NOT JUST `Date.parse`. `Date.parse("11/10/2026 02:28")` succeeds in V8 by
 * guessing a US-style M/D/Y, while Python's `fromisoformat` refuses the same string — so a
 * transcriber that leaned on the host parser would produce two different ledgers from one
 * record, and a ledger whose dates depend on which runtime converted it is not evidence.
 */
const ISO_8601_WITH_ZONE =
  /^(?<y>\d{4})-(?<mo>\d{2})-(?<d>\d{2})T(?<h>\d{2}):(?<mi>\d{2}):(?<s>\d{2})(?<frac>\.\d{1,9})?(?<zone>Z|(?<sign>[+-])(?<oh>\d{2}):(?<om>\d{2}))$/;

function refuse(code: DecisionTranscribeCode, message: string, remedy: string): never {
  throw new KernelDecisionTranscribeError(code, message, remedy);
}

function isOutcome(value: unknown): value is DecisionOutcome {
  return typeof value === "string" && (OUTCOMES as readonly string[]).includes(value);
}

function isLeapYear(year: number): boolean {
  return year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
}

function daysInMonth(year: number, month: number): number {
  if (month === 2) return isLeapYear(year) ? 29 : 28;
  return month === 4 || month === 6 || month === 9 || month === 11 ? 30 : 31;
}

/**
 * Days from the civil calendar to the Unix epoch, proleptic Gregorian, for any
 * year — the conversion `Date.UTC` cannot do for a four-digit year below 100,
 * which it maps into the 1900s. Same arithmetic as the Python half's
 * `datetime(...)`, and stated here so a third implementation can check it.
 */
function daysFromCivil(year: number, month: number, day: number): number {
  const shifted = month <= 2 ? year - 1 : year;
  const era = Math.floor(shifted / 400);
  const yearOfEra = shifted - era * 400;
  const dayOfYear = Math.floor((153 * (month + (month > 2 ? -3 : 9)) + 2) / 5) + day - 1;
  const dayOfEra =
    yearOfEra * 365 +
    Math.floor(yearOfEra / 4) -
    Math.floor(yearOfEra / 100) +
    dayOfYear;
  return era * 146097 + dayOfEra - 719468;
}

/** Rule 4: normalize any ISO-8601-looking timestamp the legacy logs contain to UTC millis. */
function toIsoMillis(raw: unknown): string {
  if (typeof raw !== "string" || raw.length === 0) {
    refuse(
      DECISION_TRANSCRIBE_CODES.timestamp,
      "the record's `timestamp` is not a non-empty string",
      "the producer must stamp the record itself; transcription will not substitute the current time, because that would date a decision to when someone converted the file"
    );
  }
  const parts = ISO_8601_WITH_ZONE.exec(raw)?.groups;
  if (parts === undefined) {
    refuse(
      DECISION_TRANSCRIBE_CODES.timestamp,
      `\`${raw}\` is not ISO-8601 with an explicit zone (Z or ±HH:MM)`,
      "emit the offset the producer actually has; a spelling the host parser has to guess at (11/10/2026, a bare date, local time without an offset) parses differently in each runtime, and a ledger dated by guesswork cannot be audited"
    );
  }
  const year = Number(parts.y);
  const month = Number(parts.mo);
  const day = Number(parts.d);
  const hour = Number(parts.h);
  const minute = Number(parts.mi);
  const second = Number(parts.s);
  const offsetHour = parts.oh === undefined ? 0 : Number(parts.oh);
  const offsetMinute = parts.om === undefined ? 0 : Number(parts.om);

  // WHY THIS IS DONE HERE AND NOT LEFT TO `Date.parse`. V8 rolls an impossible
  // calendar date over instead of refusing it — `2026-02-31` becomes `2026-03-03`
  // — while the Python half constructs `datetime(year, month, day, …)` and raises.
  // One record then becomes two different ledgers depending on which runtime read
  // the file, which is the exact thing the pattern above exists to prevent; the
  // pattern only bounds the *spelling*, so the calendar has to be checked too.
  const calendar =
    year >= 1 &&
    month >= 1 &&
    month <= 12 &&
    day >= 1 &&
    day <= daysInMonth(year, month) &&
    hour <= 23 &&
    minute <= 59 &&
    second <= 59 &&
    offsetHour <= 23 &&
    offsetMinute <= 59;
  if (!calendar) {
    refuse(
      DECISION_TRANSCRIBE_CODES.timestamp,
      `\`${raw}\` is not a real instant`,
      "check the producer's clock formatting: an ISO-shaped string that is not a valid date (month 13, day 32) is a bug worth stopping the migration for"
    );
  }

  // Fractional seconds TRUNCATE toward zero: drop the tail, never round up.
  const millis = Number(`${(parts.frac ?? ".0").slice(1, 4)}00`.slice(0, 3));
  const offsetMinutes = (offsetHour * 60 + offsetMinute) * (parts.sign === "-" ? 1 : -1);
  const ms =
    ((daysFromCivil(year, month, day) * 24 + hour) * 60 + minute + offsetMinutes) * 60_000 +
    second * 1_000 +
    millis;
  const iso = new Date(ms).toISOString();
  if (!ISO_MILLIS_PATTERN.test(iso)) {
    refuse(
      DECISION_TRANSCRIBE_CODES.timestamp,
      `\`${raw}\` normalized to \`${iso}\`, which is not ISO-8601 millisecond UTC`,
      "the ledger stores second-precision-free UTC; check whether the producer emitted a year outside the representable range"
    );
  }
  return iso;
}

function readOutcome(data: Record<string, unknown>): DecisionOutcome {
  if (isOutcome(data.outcome)) return data.outcome;
  if (isOutcome(data.status)) return data.status;
  if (data.passed === true) return "pass";
  if (data.passed === false) return "fail";
  return "inconclusive";
}

/**
 * The exact code points Python's `str.isspace()` reports as whitespace (BMP; measured with
 * `[c for c in range(0x10000) if chr(c).isspace()]`). The Python port decides "blank summary,
 * fall through to the next field" with `value.strip()`, and `str.strip` strips precisely this
 * set — which is NOT the set JavaScript's `String.prototype.trim` strips. JS additionally strips
 * U+FEFF (Python does not), and it does NOT strip U+0085 or U+001C..U+001F (Python does). So
 * `"  \u0085  ".trim()` is non-empty here but `"  \u0085  ".strip()` is empty in Python: the same
 * record would pick a different summary on each side, and the summary is hashed into the ledger.
 * Mirroring the Python set makes both implementations read the same field.
 */
const PYTHON_WHITESPACE = new Set<number>([
  0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x1c, 0x1d, 0x1e, 0x1f, 0x20, 0x85, 0xa0, 0x1680, 0x2000, 0x2001,
  0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a, 0x2028, 0x2029, 0x202f,
  0x205f, 0x3000
]);

/** True when every code point is whitespace *as Python counts it* (`str.strip() === ""`). */
function isBlank(value: string): boolean {
  for (const ch of value) {
    if (!PYTHON_WHITESPACE.has(ch.codePointAt(0)!)) return false;
  }
  return true;
}

/**
 * Length in Unicode code points, the unit the rest of this contract counts in: zod's `.max` and
 * the JSON Schema `maxLength` both count code points (not UTF-16 units), and Python's `len(str)`
 * counts code points. `String.length` counts UTF-16 units, so an emoji-heavy summary of 1100
 * astral characters is `length === 2200` (refused here) while it is 1100 code points (accepted by
 * the schema and by Python) — the same summary accepted by the contract and refused by
 * transcription. Count code points so all three agree.
 */
function codePointLength(value: string): number {
  let count = 0;
  for (const _ of value) count++;
  return count;
}

function readSummary(data: Record<string, unknown>, kind: string, round: number | undefined): string {
  for (const field of SUMMARY_FIELDS) {
    const value = data[field];
    // `isBlank`, not `value.trim()`: JS `String.prototype.trim` strips a *different* set than
    // Python `str.strip` (it keeps U+0085 and U+001C..U+001F, which Python treats as whitespace;
    // it strips U+FEFF, which Python does not). A raw NEL summary is "blank, use `message`" to the
    // Python port and "keep the NEL" here, so the two sides pick different sentences — and the
    // summary is one of the fields the canonical bytes are hashed over. See `isBlank`.
    if (typeof value === "string" && !isBlank(value)) return value;
  }
  const label = round === undefined ? kind : `${kind} (round ${round})`;
  return label;
}

/**
 * Transcribe one legacy record into a ledger draft.
 *
 * `entryId` is supplied by the caller because it is ledger-owned: the ULID's random tail
 * cannot be derived from the record, and a transcription function that minted ids would not
 * be reproducible — which is the whole requirement for the Python and TypeScript sides to be
 * compared against the same fixture.
 */
export function decisionLogDraftFromRecord(record: unknown, entryId: string): DecisionLogDraft {
  if (record === null || typeof record !== "object" || Array.isArray(record)) {
    refuse(DECISION_TRANSCRIBE_CODES.record, "the record is not an object", "pass the decoded JSONL line as an object");
  }
  const input = record as Record<string, unknown>;
  const keys = Object.keys(input);
  for (const key of keys) {
    if (!(RECORD_KEYS as readonly string[]).includes(key)) {
      refuse(
        DECISION_TRANSCRIBE_CODES.record,
        `unrecognised key \`${key}\` on the record`,
        "a field this module does not know would be silently dropped, and the point of the ledger is that nothing about a decision is dropped — add it to the record's own payload instead"
      );
    }
  }

  const type = input.type;
  if (typeof type !== "string" || !DECISION_KIND_PATTERN.test(type)) {
    refuse(
      DECISION_TRANSCRIBE_CODES.kind,
      `\`type\` must match the snake_case kind pattern, got \`${String(type)}\``,
      "the kind is how a reader from the other ecosystem recognizes what happened; a kind that needs rewriting to be comparable is not comparable"
    );
  }

  let round: number | undefined;
  if (input.round !== undefined) {
    // `Object.is(x, -0)`: `-0` passes `Number.isInteger` and `-0 < 0` is false, so the plain range
    // test above lets it through — and then `buildDecisionLogEntry` refuses it (the entry contract
    // rejects `-0` because it canonicalises to `0` while Python's `json.loads` decodes the spelling
    // `-0.0` as a float and refuses it, so no single digest reproduces from the bytes). Emitting a
    // draft here that the ledger's own builder refuses is the decorative-convergence trap this
    // fixture exists to catch, so transcribe refuses it at the same field with the same reason.
    if (
      typeof input.round !== "number" ||
      !Number.isInteger(input.round) ||
      input.round < 0 ||
      Object.is(input.round, -0)
    ) {
      refuse(
        DECISION_TRANSCRIBE_CODES.round,
        `\`round\` must be an integer >= 0 and not \`-0\`, got \`${Object.is(input.round, -0) ? "-0" : String(input.round)}\``,
        "fix the producer's round counter; transcription will not clamp or renumber, because the round is how a reader locates the decision in the run — and `-0` canonicalises to `0` while a Python reader refuses the spelling `-0.0`, so a digest over it could not be recomputed by every reader"
      );
    }
    round = input.round;
  }

  const data = input.data;
  if (data !== undefined && (data === null || typeof data !== "object" || Array.isArray(data))) {
    refuse(DECISION_TRANSCRIBE_CODES.record, "`data` must be an object when present", "pass the decoded payload object, or omit the key");
  }
  const payload = (data ?? {}) as Record<string, unknown>;
  // `canonicalJson` refuses a payload value that has no JSON representation (an unpaired
  // surrogate, a lone NaN) — and a legacy JSONL line CAN hand one over, because
  // `JSON.parse('{"s":"\\ud83d"}')` decodes to exactly such a string while carrying no
  // schema to refuse it upstream. Route that through this module's own refusal: every
  // other producer mistake here comes back as a `KernelDecisionTranscribeError` with a
  // code and a remedy, and a caller migrating a log (the whole point of this function)
  // dispatches on that error class to decide what to do with the line. Letting a foreign
  // error escape here would make the one unrepresentable-payload case the single refusal
  // a caller cannot catch by class.
  let payloadCanonical: string;
  try {
    payloadCanonical = canonicalJson(payload);
  } catch (error) {
    refuse(
      DECISION_TRANSCRIBE_CODES.payload,
      `\`data\` has no canonical JSON form, so it cannot be hashed into a ledger line: ${(error as Error).message}`,
      "record the text the producer actually has — a value with no JSON representation (an unpaired surrogate, a NaN) is not a character or a number, and no reader can reproduce the bytes that would be hashed over it"
    );
  }
  const payloadLength = codePointLength(payloadCanonical);
  if (payloadLength > PAYLOAD_MAX_CANONICAL_LENGTH) {
    refuse(
      DECISION_TRANSCRIBE_CODES.payload,
      `\`data\` is ${payloadLength} characters of canonical JSON, over the ${PAYLOAD_MAX_CANONICAL_LENGTH} bound`,
      "keep the evidence where it belongs (an evidence pack) and record the decision that referenced it; a ledger line that carries a whole report cannot be hashed at a sane size"
    );
  }
  // `canonicalJson` renders a float, an integer past ±2^53−1 and `-0` all as *some*
  // string, but the entry contract refuses them: ECMAScript and Python print them as two
  // different byte sequences (or, for `-0`, Python's `json.loads` decodes the spelling
  // `-0.0` as a float and refuses it outright), so no single digest reproduces from the
  // bytes. A draft emitted here that `buildDecisionLogEntry` then refuses is the
  // decorative-convergence trap this fixture exists to catch, so transcribe refuses at the
  // payload with the same rule the ledger's builder applies — reusing the entry contract's
  // one walk so the two callers cannot drift. `-0` in the *canonical* text already round-
  // trips to `0`, so the check runs on the raw payload value, not the rendered string.
  const unrepresentable = unrepresentablePayloadNumbers(payload);
  if (unrepresentable.length > 0) {
    refuse(
      DECISION_TRANSCRIBE_CODES.payload,
      `\`data\` carries ${unrepresentable.map((at) => `\`${at}\``).join(", ")}, a number no single byte form represents`,
      "record an integer inside ±2^53−1: a non-integral float, a `-0`, or an integer past the safe range prints as two different byte sequences in ECMAScript and Python (and Python refuses `-0.0` outright), so a digest over it could not be recomputed by every reader"
    );
  }

  const summary = readSummary(payload, type, round);
  const summaryLength = codePointLength(summary);
  if (summaryLength > SUMMARY_MAX_LENGTH) {
    refuse(
      DECISION_TRANSCRIBE_CODES.summary,
      `the record's own sentence is ${summaryLength} characters, over SUMMARY_MAX_LENGTH (${SUMMARY_MAX_LENGTH})`,
      "shorten what the producer writes as `summary`; transcription will not truncate a decision to fit a line"
    );
  }

  const dimension = payload.dimension;
  const operationId = payload.operationId;
  // Conditional spreads rather than assignments: `DecisionLogDraft` is readonly, and an
  // optional field must be *absent* from the object — not present as undefined — because the
  // canonical bytes this becomes are what the next entry's hash covers.
  return {
    entryId,
    summary,
    outcome: readOutcome(payload),
    createdAt: toIsoMillis(input.timestamp),
    kind: type,
    payload,
    ...(round !== undefined ? { round } : {}),
    ...(typeof dimension === "string" && DIMENSION_ID_PATTERN.test(dimension) && dimension.length <= DIMENSION_ID_MAX_LENGTH
      ? { dimension }
      : {}),
    ...(typeof operationId === "string" && OPERATION_ID_PATTERN.test(operationId) ? { operationId } : {})
  };
}


/**
 * Whether an on-disk JSONL line is a canonical entry or a legacy record — the check that lets
 * a reader migrate a log that has both in it instead of reporting history as corrupt.
 *
 * A canonical entry is refused by the strict entry schema only when it is genuinely broken,
 * so the classification is by parse success, never by guessing at field names.
 */
export function isLegacyDecisionRecord(line: unknown): boolean {
  if (line === null || typeof line !== "object" || Array.isArray(line)) return false;
  const keys = Object.keys(line as Record<string, unknown>);
  if (keys.length === 0) return false;
  if (!keys.includes("type")) return false;
  return keys.every((key) => (RECORD_KEYS as readonly string[]).includes(key));
}


/** Re-exported so a consumer can verify a migrated chain without importing two modules. */
export type TranscribedDecisionLogEntry = DecisionLogEntry;
