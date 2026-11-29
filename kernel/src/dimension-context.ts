import { z } from "zod";

import { KernelSchemaError, schemaErrorFrom } from "./errors.js";

/**
 * Dimension context: what a run *said* it would review, set against what it
 * actually recorded.
 *
 * WHY THIS LIVES IN THE KERNEL. The two shells keep losing the same
 * information in the same two places — a compaction summary that keeps the
 * story and drops which dimensions were covered, and a run report that lists
 * findings without saying which planned dimension had *none*. Both are
 * arithmetic over two lists the caller already holds. Doing it here means both
 * shells report the same numbers for the same run, and it is checkable against
 * a fixture instead of argued about in review.
 *
 * WHY THERE IS NO LIST OF DIMENSIONS IN HERE. The dimension ids are a
 * *vocabulary*, and the vocabulary is owned by the iterate config
 * (`config/config.schema.json` `$defs.dimension.enum`, kept in lockstep with
 * `config/dimensions.yaml` and the wizard constants by
 * `tests/test_dimension_lock.py` across six sources). A hard-coded copy in this
 * package would be a seventh source that CI does not compare against the other
 * six — the exact failure that lock exists to prevent. So the caller passes the
 * ids it was configured with, and this module only does the accounting. A
 * dimension the engine adds tomorrow works here without a kernel release; a
 * dimension that is *not* in the caller's list is reported as unplanned, not
 * silently accepted.
 *
 * WHAT THIS REFUSES TO DO. It never infers coverage. Coverage is a count of
 * recorded decisions against a planned dimension, and a dimension with no
 * decisions is `unverified` — never "probably fine", never dropped. Ordering is
 * the caller's planned order, and unplanned ids follow sorted, so the same
 * inputs produce the same bytes in any language.
 */

/** Ids are kebab-case, non-empty, and bounded — validated, never enumerated. */
export const DIMENSION_ID_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
export const DIMENSION_ID_MAX_LENGTH = 64;

export const DIMENSION_LABEL_MAX_LENGTH = 256;
/** A `focus` blob is prose copied from config; bounded so it cannot become a payload. */
export const DIMENSION_FOCUS_MAX_LENGTH = 4096;

export const DIMENSION_MIN_PLANNED = 1;
export const DIMENSION_MAX_PLANNED = 64;

/**
 * One dimension the run declared it would review, as configured. `id` is the
 * vocabulary key; `label` and `focus` are the human-facing text from the same
 * config entry, carried through so a report can name the dimension without
 * re-reading the config.
 */
export const PlannedDimensionSchema = z.strictObject({
  id: z.string().regex(DIMENSION_ID_PATTERN).max(DIMENSION_ID_MAX_LENGTH),
  label: z.string().min(1).max(DIMENSION_LABEL_MAX_LENGTH).optional(),
  focus: z.string().max(DIMENSION_FOCUS_MAX_LENGTH).optional()
});
export type PlannedDimension = z.infer<typeof PlannedDimensionSchema>;

/**
 * What the engine recorded for one dimension. `decisions` is a count of ledger
 * entries, not a list: the point of this structure is to survive compaction,
 * and a list of hashes would be the thing compaction drops. `operationIds` is
 * the optional back-pointer to the evidence, capped small for the same reason.
 */
export const DIMENSION_MAX_OPERATION_IDS = 32;

export const DimensionEvidenceSchema = z.strictObject({
  decisions: z.number().int().min(0),
  operationIds: z.array(z.string().min(1)).max(DIMENSION_MAX_OPERATION_IDS).optional()
});
export type DimensionEvidence = z.infer<typeof DimensionEvidenceSchema>;


/**
 * A dimension's state, and the only three words this module will use:
 *
 *   - `verified`   — planned, and the engine recorded at least one decision
 *   - `unverified` — planned, and the engine recorded none
 *   - `unplanned`  — recorded, but the run never declared it
 *
 * There is no `skipped` and no `passed`. Those are judgements about *why* a
 * dimension is empty, and the engine is the only thing entitled to make one;
 * a reporter that guesses is how "we reviewed correctness" ends up in a summary
 * when nothing was checked.
 */
export const DimensionStatusSchema = z.enum(["verified", "unverified", "unplanned"]);
export type DimensionStatus = z.infer<typeof DimensionStatusSchema>;

export const DimensionContextEntrySchema = z.strictObject({
  id: z.string().regex(DIMENSION_ID_PATTERN).max(DIMENSION_ID_MAX_LENGTH),
  status: DimensionStatusSchema,
  label: z.string().min(1).max(DIMENSION_LABEL_MAX_LENGTH).optional(),
  focus: z.string().max(DIMENSION_FOCUS_MAX_LENGTH).optional(),
  evidence: DimensionEvidenceSchema
});
export type DimensionContextEntry = z.infer<typeof DimensionContextEntrySchema>;

/**
 * The per-dimension summary plus the counts a caller asserts out loud. The
 * totals are stored rather than recomputed by every consumer so that a
 * consumer that reports `verified: 3` and one that iterates the entries cannot
 * disagree — a disagreement there is a bug in one of them, and this is where it
 * becomes visible.
 */
export const DimensionContextTotalsSchema = z.strictObject({
  planned: z.number().int().min(0),
  verified: z.number().int().min(0),
  unverified: z.number().int().min(0),
  unplanned: z.number().int().min(0),
  decisions: z.number().int().min(0)
});
export type DimensionContextTotals = z.infer<typeof DimensionContextTotalsSchema>;

export const DimensionContextSchema = z
  .strictObject({
    planned: z.array(DimensionContextEntrySchema),
    unplanned: z.array(DimensionContextEntrySchema),
    totals: DimensionContextTotalsSchema
  })
  .superRefine((context, ctx) => {
    // The totals are a claim ABOUT the lists, not free-standing fields: a stored
    // `totals` that disagrees with the entries it summarises is a context that
    // certifies coverage it does not have. `dimensionContext()` always emits
    // self-consistent totals, so only the read path (`parseDimensionContext`)
    // can receive a lie — which is exactly the untrusted path this validator
    // exists to guard. `verified + unverified === planned` is the invariant the
    // module doc promises a caller may assert, so the validator asserts it.
    const { planned, unplanned, totals } = context;
    if (totals.planned !== planned.length) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals", "planned"],
        message: `totals.planned is ${totals.planned} but the planned list holds ${planned.length} dimension(s)`
      });
    }
    if (totals.verified + totals.unverified !== totals.planned) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals"],
        message: `verified (${totals.verified}) + unverified (${totals.unverified}) must equal planned (${totals.planned})`
      });
    }
    if (totals.unplanned !== unplanned.length) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals", "unplanned"],
        message: `totals.unplanned is ${totals.unplanned} but the unplanned list holds ${unplanned.length} dimension(s)`
      });
    }
    // The verified/unverified counts must be the counts of the status words on
    // the planned entries, not just numbers that happen to sum to planned. A
    // totals block claiming two verified dimensions while only one planned entry
    // is marked verified overstates coverage that was never recorded.
    const verifiedStatuses = planned.filter((entry) => entry.status === "verified").length;
    const unverifiedStatuses = planned.filter((entry) => entry.status === "unverified").length;
    if (totals.verified !== verifiedStatuses) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals", "verified"],
        message: `totals.verified is ${totals.verified} but ${verifiedStatuses} planned dimension(s) carry status "verified"`
      });
    }
    if (totals.unverified !== unverifiedStatuses) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals", "unverified"],
        message: `totals.unverified is ${totals.unverified} but ${unverifiedStatuses} planned dimension(s) carry status "unverified"`
      });
    }
    const recordedDecisions =
      planned.reduce((sum, entry) => sum + entry.evidence.decisions, 0) +
      unplanned.reduce((sum, entry) => sum + entry.evidence.decisions, 0);
    if (totals.decisions !== recordedDecisions) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["totals", "decisions"],
        message: `totals.decisions is ${totals.decisions} but the entries record ${recordedDecisions} decision(s) in total`
      });
    }
    // Every planned entry named `verified` must actually carry a recorded
    // decision, and every `unverified` must carry none — otherwise the status
    // word and the evidence it is read from disagree, and a reporter reading the
    // status prints coverage the evidence refutes.
    planned.forEach((entry, index) => {
      const hasDecision = entry.evidence.decisions >= 1;
      if (entry.status === "verified" && !hasDecision) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["planned", index, "status"],
          message: `dimension "${entry.id}" is marked verified but records ${entry.evidence.decisions} decision(s)`
        });
      }
      if (entry.status === "unverified" && hasDecision) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["planned", index, "status"],
          message: `dimension "${entry.id}" is marked unverified but records ${entry.evidence.decisions} decision(s)`
        });
      }
    });
    unplanned.forEach((entry, index) => {
      if (entry.status !== "unplanned") {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["unplanned", index, "status"],
          message: `an entry in the unplanned list must carry status "unplanned", got "${entry.status}"`
        });
      }
    });
  });
export type DimensionContext = z.infer<typeof DimensionContextSchema>;

/** What a caller supplies: the plan, plus what the engine recorded per id. */
export const DimensionContextInputSchema = z.strictObject({
  planned: z.array(PlannedDimensionSchema).min(DIMENSION_MIN_PLANNED).max(DIMENSION_MAX_PLANNED),
  recorded: z.record(
    z.string().regex(DIMENSION_ID_PATTERN).max(DIMENSION_ID_MAX_LENGTH),
    DimensionEvidenceSchema
  )
});
export type DimensionContextInput = z.infer<typeof DimensionContextInputSchema>;

export const DIMENSION_CONTEXT_CODES = {
  duplicate: "KERNEL_E_DIMENSION_DUPLICATE",
  empty: "KERNEL_E_DIMENSION_EMPTY"
} as const;

export type KernelDimensionCode = (typeof DIMENSION_CONTEXT_CODES)[keyof typeof DIMENSION_CONTEXT_CODES];

/**
 * Every failure carries `code` + `message` + `remedy`, matching
 * `KernelDecisionLogError`: whoever catches this must be able to act on it
 * without reading this file.
 */
export class KernelDimensionError extends Error {
  readonly code: KernelDimensionCode;
  readonly dimension?: string;
  readonly remedy: string;

  constructor(code: KernelDimensionCode, message: string, remedy: string, dimension?: string) {
    super(`${code}: ${message}`);
    this.name = "KernelDimensionError";
    this.code = code;
    this.remedy = remedy;
    if (dimension !== undefined) this.dimension = dimension;
  }
}

/**
 * Build the dimension context.
 *
 * The rules, stated so a second implementation can be written against this
 * paragraph rather than against the TypeScript:
 *
 *   1. `planned` entries appear in `context.planned` in the caller's order.
 *      Their status is `verified` when `recorded[id].decisions >= 1`, else
 *      `unverified`. `evidence` is the recorded value verbatim, defaulting to
 *      `{ decisions: 0 }` when the id is absent — an absent id and a recorded
 *      zero are the same fact, and both mean `unverified`.
 *   2. An id present in `recorded` but not in `planned` becomes one `unplanned`
 *      entry, status `unplanned`, sorted by id ascending (UTF-16 code unit
 *      order, the same rule `canonicalJson` uses). This is the case that must
 *      not be dropped: the engine checked something the run never declared.
 *   3. `totals.decisions` is the sum over planned entries **plus** unplanned
 *      ones — every recorded decision, counted once. `totals.planned` is the
 *      length of the planned list, so `verified + unverified === planned`
 *      always holds and a caller can assert it.
 *   4. A duplicate id in `planned` throws. Silently keeping the last one would
 *      make the planned count disagree with the list a caller printed, which is
 *      the class of quiet drift this whole structure exists to catch.
 */
/**
 * Refuses a `recorded` key the object model reinterprets rather than stores, on
 * the raw input — before `z.record` copies it and the dimension silently drops
 * out of the accounting. Exported because the public validator path
 * (`parseDimensionContextInput`) runs the schema directly and would otherwise
 * bypass this check: the copy that `z.record` produces has already lost the key,
 * so only the raw value can catch it.
 */
export function refuseReservedRecordedKeys(input: unknown): void {
  const recorded = (input as { recorded?: unknown } | null)?.recorded;
  if (recorded !== null && typeof recorded === "object" && !Array.isArray(recorded)) {
    const reserved = Object.keys(recorded as Record<string, unknown>).filter((key) => key === "__proto__");
    if (reserved.length > 0) {
      throw new KernelSchemaError("dimension context input", [
        {
          path: "recorded",
          message: `carries ${reserved.map((key) => `"${key}"`).join(", ")}, a key JavaScript reinterprets instead of storing, so the dimension it names would disappear from the totals`
        }
      ]);
    }
  }
}

export function dimensionContext(input: DimensionContextInput): DimensionContext {
  refuseReservedRecordedKeys(input);
  // Validated, not trusted: the counts this function returns are read as fact by
  // reporters and compaction summaries, and an unvalidated `recorded` value can
  // make the arithmetic produce something its own schema refuses. A `decisions`
  // of -5 here is a coverage claim, not a number.
  const checked = DimensionContextInputSchema.safeParse(input);
  if (!checked.success) {
    throw schemaErrorFrom("dimension context input", checked.error);
  }
  const plan = checked.data;
  const seen = new Set<string>();
  for (const dimension of plan.planned) {
    if (seen.has(dimension.id)) {
      throw new KernelDimensionError(
        DIMENSION_CONTEXT_CODES.duplicate,
        `dimension ${JSON.stringify(dimension.id)} is planned more than once`,
        "give each planned dimension exactly one entry; the totals are computed from this list",
        dimension.id
      );
    }
    seen.add(dimension.id);
  }

  const plannedEntries = plan.planned.map((dimension) => {
    // Own property, not a lookup: a dimension id is lowercase-kebab, so "constructor"
    // and "prototype" are *valid ids*, and `recorded["constructor"]` would otherwise
    // answer with something off `Object.prototype` that nobody recorded — the entry
    // then carries the function as its evidence and the totals go to NaN.
    const evidence = Object.hasOwn(plan.recorded, dimension.id)
      ? (plan.recorded[dimension.id] as DimensionEvidence)
      : { decisions: 0 };
    return {
      id: dimension.id,
      status: evidence.decisions >= 1 ? ("verified" as const) : ("unverified" as const),
      ...(dimension.label !== undefined ? { label: dimension.label } : {}),
      ...(dimension.focus !== undefined ? { focus: dimension.focus } : {}),
      evidence
    };
  });

  const unplannedIds = Object.keys(plan.recorded)
    .filter((id) => !seen.has(id))
    .sort();
  const unplannedEntries = unplannedIds.map((id) => {
    const evidence = plan.recorded[id];
    if (evidence === undefined) {
      // Unreachable while `recorded`'s values are validated, but the alternative
      // is a non-null assertion on a value this function then hands to a
      // consumer as fact.
      throw new KernelDimensionError(
        DIMENSION_CONTEXT_CODES.empty,
        `recorded dimension ${JSON.stringify(id)} has no evidence`,
        "every key in `recorded` must carry an evidence object"
      );
    }
    return { id, status: "unplanned" as const, evidence };
  });

  const verified = plannedEntries.filter((entry) => entry.status === "verified").length;
  const decisions = [...plannedEntries, ...unplannedEntries].reduce(
    (total, entry) => total + entry.evidence.decisions,
    0
  );

  return {
    planned: plannedEntries,
    unplanned: unplannedEntries,
    totals: {
      planned: plannedEntries.length,
      verified,
      unverified: plannedEntries.length - verified,
      unplanned: unplannedEntries.length,
      decisions
    }
  };
}

/**
 * The one-line form a compaction summary or a report header can carry: it
 * states coverage as counts, so the reader learns what was *not* checked
 * without the reporter having to characterise it.
 *
 * `3/5 dimensions verified, 2 unverified (security, ui-ux), 1 unplanned (tech-debt), 12 decisions`
 *
 * The unverified ids are named because a bare "2 unverified" is a number
 * nobody can act on; the unplanned ones are named because an undeclared
 * dimension is a finding about the plan, not about the code. A run with nothing
 * verified still produces a sentence — `0/5 dimensions verified, 5 unverified
 * (…), 0 decisions` is a legitimate and useful line, which is why this never
 * collapses to an empty string.
 */
export function formatDimensionContext(context: DimensionContext): string {
  const { totals } = context;
  const parts: string[] = [`${totals.verified}/${totals.planned} dimensions verified`];
  if (totals.unverified > 0) {
    const ids = context.planned
      .filter((entry) => entry.status === "unverified")
      .map((entry) => entry.id);
    parts.push(`${totals.unverified} unverified (${ids.join(", ")})`);
  }
  if (totals.unplanned > 0) {
    const ids = context.unplanned.map((entry) => entry.id);
    parts.push(`${totals.unplanned} unplanned (${ids.join(", ")})`);
  }
  parts.push(`${totals.decisions} ${totals.decisions === 1 ? "decision" : "decisions"}`);
  return parts.join(", ");
}
