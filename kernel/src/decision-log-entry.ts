import { z } from "zod";
import { canonicalJson, KERNEL_SAFE_INTEGER_MAX, KERNEL_SAFE_INTEGER_MIN } from "./canonical-json.js";
import { DIMENSION_ID_MAX_LENGTH, DIMENSION_ID_PATTERN } from "./dimension-context.js";
import { ISO_MILLIS_PATTERN, OPERATION_ID_PATTERN } from "./evidence-pack.js";

export const DECISION_ENTRY_ID_PATTERN = /^dl_[0-9A-HJKMNP-TV-Z]{26}$/;

/** SHA-256 full hex (64 lowercase chars), or the empty string for the genesis entry. */
export const PREV_ENTRY_HASH_PATTERN = /^([0-9a-f]{64})?$/;

export const SUMMARY_MAX_LENGTH = 2048;

/**
 * What kind of decision an entry records — snake_case producer vocabulary, deliberately
 * NOT an enum here.
 *
 * WHY IT IS NOT ENUMERATED. Each ecosystem has its own set of event kinds and each is
 * the authority on its own list: the iterate loop records `round_start`, `review_result`,
 * `atomic_fix`, `architectural_fix`, `revert`, `validation`, `decision`, `report` (and the
 * plugin's history adds `round_failed`, `resume`), while the GlassPane fork records tool
 * executions. Enumerating them in this package would make the kernel the owner of two
 * vocabularies it does not maintain, and every new kind would need a kernel release —
 * the same reason there is no dimension list in `dimension-context.ts`. The kernel's job
 * is to make the field *comparable* (shape, bound, no silent free-text drift), not to
 * decide what counts as a decision.
 */
export const DECISION_KIND_PATTERN = /^[a-z][a-z0-9_]{0,31}$/;

/**
 * Upper bound on the canonical-JSON length of `payload`. The legacy logs this shape
 * replaces put an unbounded `data` object on every line; an unbounded field in a
 * hash-chained ledger is a line whose bytes — and therefore whose digest — can grow
 * without limit, so the bound is part of the contract even though JSON Schema cannot
 * state it (see the documented divergence in `schemas/decision-log-entry.schema.json`).
 */
export const PAYLOAD_MAX_CANONICAL_LENGTH = 8192;

/**
 * Payload keys the JavaScript object model reinterprets instead of storing.
 *
 * `{"__proto__": …}` is a key a JSON reader can hand this package — Python's
 * `json.loads` produces it as an own property, and a Swift decoder names it the
 * same way — but `z.record` copies values with `out[k] = value`, which invokes
 * the `Object.prototype.__proto__` accessor rather than defining the property:
 * the key silently vanishes from the entry, and so from the bytes the digest
 * covers. `prototype` and `constructor` are NOT in this list on purpose — a plain
 * `{}` has no inherited accessor by either name, so assigning them defines an own
 * property and they survive as data. Only the key that is actually lost is refused.
 *
 * Rule 3 of the transcription contract says the payload is carried in full, so the
 * honest alternatives were to preserve the key or refuse it. Refusing is what this
 * package does everywhere else with a field it cannot carry (`DecisionLogDraftSchema`
 * refuses an unknown key rather than dropping it), and it is the only one of the two
 * that does not put a key named `__proto__` back into an object another consumer
 * will merge.
 */
export const PAYLOAD_RESERVED_KEYS = ["__proto__"] as const;

/**
 * Which keys of a RAW payload value this package cannot carry as data, at any
 * nesting depth.
 *
 * The check has to see the input before `z.record` copies it: zod 4's record
 * assigns with `out[key] = value` and, for `__proto__` specifically, does not even
 * run the key schema — the key disappears from the parsed object, so a refinement
 * placed after it can only ever see the two keys that assignment does store.
 * `buildDecisionLogEntry` and `parseDecisionLogEntry` therefore check the raw
 * value, and this module's schema keeps the refinement for the rest.
 *
 * The walk is recursive because Rule 3 ("the payload is carried in full") does not
 * stop at the top level: a key JavaScript reinterprets is lost — and the value it
 * named is silently dropped from the bytes the digest covers — no matter how deeply
 * it nests. `Object.keys` skips symbol keys, so a symbol can never carry one of
 * these names past the guard.
 */
export function reservedPayloadKeys(value: unknown, path = ""): string[] {
  if (value === null || typeof value !== "object") return [];
  if (Array.isArray(value)) {
    const out: string[] = [];
    value.forEach((item, index) => {
      out.push(...reservedPayloadKeys(item, `${path}[${index}]`));
    });
    return out;
  }
  const record = value as Record<string, unknown>;
  const out: string[] = [];
  for (const key of Object.keys(record)) {
    if ((PAYLOAD_RESERVED_KEYS as readonly string[]).includes(key)) {
      out.push(path === "" ? key : `${path}.${key}`);
    }
    out.push(...reservedPayloadKeys(record[key], path === "" ? key : `${path}.${key}`));
  }
  return out;
}

/** Is a raw number one that only some readers can reproduce the bytes of? */
function unrepresentableNumber(value: number): boolean {
  // `-0` canonicalises to `0` here, but Python's `json.loads` decodes the
  // source spelling `-0.0` as a *float* and refuses it (`CANONICAL_JSON_E_VALUE`),
  // so a digest over the stored bytes cannot be recomputed from the recorded value
  // by every reader. Same "no form both readers print alike" class as a float.
  if (Object.is(value, -0)) return true;
  if (!Number.isInteger(value)) return true;
  return value > KERNEL_SAFE_INTEGER_MAX || value < KERNEL_SAFE_INTEGER_MIN;
}

/** Paths of every raw number in a payload that only some readers can reproduce. */
function unrepresentablePayloadNumbers(value: unknown, path = ""): string[] {
  if (typeof value === "number") {
    return unrepresentableNumber(value) ? [path === "" ? "<root>" : path] : [];
  }
  if (typeof value !== "object" || value === null) return [];
  const out: string[] = [];
  if (Array.isArray(value)) {
    value.forEach((item, index) => out.push(...unrepresentablePayloadNumbers(item, `${path}[${index}]`)));
    return out;
  }
  for (const key of Object.keys(value as Record<string, unknown>)) {
    const child = `${path === "" ? "" : path + "."}${key}`;
    out.push(...unrepresentablePayloadNumbers((value as Record<string, unknown>)[key], child));
  }
  return out;
}

export const DecisionOutcomeSchema = z.enum(["pass", "fail", "blocked", "inconclusive"]);
export type DecisionOutcome = z.infer<typeof DecisionOutcomeSchema>;

/**
 * One line of the audit chain.
 *
 * `kind`, `round`, `dimension` and `payload` are all optional so the entries the GlassPane
 * fork already wrote keep parsing and keep their recorded digests: an omitted field is
 * absent from the canonical bytes, not `null`, so widening this shape does not retroactively
 * break a chain. They exist because the ledgers this shape is meant to replace carry that
 * information, and a canonical form that cannot state "which round, what kind, which
 * dimension, against what finding" would force each ecosystem to keep its own log beside
 * the shared one — which is the divergence this entry exists to end.
 */
export const DecisionLogEntrySchema = z.strictObject({
  entryId: z.string().regex(DECISION_ENTRY_ID_PATTERN),
  sequence: z.number().int().min(0),
  prevEntryHash: z.string().regex(PREV_ENTRY_HASH_PATTERN),
  operationId: z.string().regex(OPERATION_ID_PATTERN).optional(),
  summary: z.string().max(SUMMARY_MAX_LENGTH),
  outcome: DecisionOutcomeSchema,
  createdAt: z.string().regex(ISO_MILLIS_PATTERN),
  kind: z.string().regex(DECISION_KIND_PATTERN).optional(),
  round: z.number().int().min(0).optional(),
  dimension: z.string().regex(DIMENSION_ID_PATTERN).max(DIMENSION_ID_MAX_LENGTH).optional(),
  // `z.record` copies values with `out[key] = value`, which for `__proto__`
  // invokes the `Object.prototype` accessor: the key is stripped from the parsed
  // object *before* any refinement runs, so a guard placed after `.record` can
  // never see it. The rule therefore has to run on the RAW input — a
  // `preprocess` that fires before the record copies — and at every depth, or it
  // only looks like coverage while silently dropping the key from an audit line.
  payload: z
    .preprocess((raw, ctx) => {
      if (raw === undefined || raw === null) return raw;
      for (const at of reservedPayloadKeys(raw)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["payload", at],
          message: `\`payload\` cannot carry the key "${at}": assigning it in JavaScript rewrites the object instead of storing a value, so the key would disappear from the canonical bytes this entry is hashed over`
        });
      }
      return raw;
    }, z.record(z.string(), z.unknown()))
    .optional()
    .superRefine((value, ctx) => {
      if (value === undefined) return;
      // The canonical form is partial, and a value it cannot name has to be
      // refused here rather than at write time: `canonicalJson` would raise, but
      // by then the ledger is what carries the news.
      let canonical: string;
      try {
        canonical = canonicalJson(value);
      } catch (error) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["payload"],
          message: error instanceof Error ? error.message : "payload contains a value with no JSON representation"
        });
        return;
      }
      if (canonical.length > PAYLOAD_MAX_CANONICAL_LENGTH) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["payload"],
          message: `payload must stay within ${PAYLOAD_MAX_CANONICAL_LENGTH} characters of canonical JSON`
        });
      }
      for (const intPath of unrepresentablePayloadNumbers(value)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["payload"],
          message: `\`payload.${intPath}\` carries a number no single byte form represents — an integer outside ±2^53−1, a non-integral float, or \`-0\` — which ECMAScript and Python print as two different byte sequences (or, for \`-0\`, Python refuses outright as a float): a digest over it could not be recomputed by every reader`
        });
      }
    })
});
export type DecisionLogEntry = z.infer<typeof DecisionLogEntrySchema>;

