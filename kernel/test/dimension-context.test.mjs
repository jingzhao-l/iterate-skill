import assert from "node:assert/strict";
import { test } from "node:test";

import {
  DIMENSION_CONTEXT_CODES,
  KernelDimensionError,
  dimensionContext,
  formatDimensionContext,
  parseDimensionContext,
  parseDimensionContextInput,
  KernelSchemaError
} from "../dist/index.js";
import { readFixture } from "./helpers.mjs";

/** The nine ids the iterate config owns; the kernel validates their shape, not this list. */
const CANONICAL = [
  "correctness",
  "security",
  "performance",
  "architecture",
  "style-tests",
  "tech-debt",
  "spec-compliance",
  "frontend-backend",
  "ui-ux"
];

function plan(...ids) {
  return ids.map((id) => ({ id }));
}

test("the nine canonical ids parse and account for correctly", () => {
  const context = dimensionContext({
    planned: plan(...CANONICAL),
    recorded: { correctness: { decisions: 4 }, security: { decisions: 1 } }
  });

  assert.equal(context.totals.planned, 9);
  assert.equal(context.totals.verified, 2);
  assert.equal(context.totals.unverified, 7);
  assert.equal(context.totals.unplanned, 0);
  assert.equal(context.totals.decisions, 5);
  // verified + unverified === planned is the invariant a consumer may assert.
  assert.equal(context.totals.verified + context.totals.unverified, context.totals.planned);
  // Planned order is the caller's, not sorted: the report should read like the plan.
  assert.deepEqual(
    context.planned.map((entry) => entry.id),
    CANONICAL
  );
});

test("an absent recorded id and a recorded zero are the same fact", () => {
  const absent = dimensionContext({ planned: plan("security"), recorded: {} });
  const zero = dimensionContext({ planned: plan("security"), recorded: { security: { decisions: 0 } } });

  assert.equal(absent.planned[0].status, "unverified");
  assert.equal(zero.planned[0].status, "unverified");
  // The evidence is normalised to the same shape so a consumer reading
  // `.evidence.decisions` does not have to handle undefined.
  assert.deepEqual(absent.planned[0].evidence, { decisions: 0 });
  assert.deepEqual(zero.planned[0].evidence, { decisions: 0 });
  assert.deepEqual(absent, zero);
});

test("a recorded dimension the run never planned is reported, not dropped", () => {
  const context = dimensionContext({
    planned: plan("correctness"),
    recorded: { correctness: { decisions: 2 }, "not-a-real-dimension": { decisions: 7 } }
  });

  assert.equal(context.totals.planned, 1);
  assert.equal(context.totals.unplanned, 1);
  // The unplanned decision still counts: totals.decisions is every decision
  // recorded, counted once — not only the ones the plan predicted.
  assert.equal(context.totals.decisions, 9);
  assert.equal(context.unplanned[0].id, "not-a-real-dimension");
  assert.equal(context.unplanned[0].status, "unplanned");
});

test("a duplicate planned id throws rather than silently collapsing", () => {
  assert.throws(
    () => dimensionContext({ planned: plan("security", "security"), recorded: {} }),
    (error) => {
      assert.ok(error instanceof KernelDimensionError);
      assert.equal(error.code, DIMENSION_CONTEXT_CODES.duplicate);
      assert.equal(error.dimension, "security");
      // code + message + remedy: a caller can act without reading the source.
      assert.match(error.message, /KERNEL_E_DIMENSION_DUPLICATE/);
      assert.ok(error.remedy.length > 0);
      return true;
    }
  );
});

test("an id that is not kebab-case is refused — the kernel does not enumerate ids", () => {
  for (const bad of ["Security", "correctness_", "-leading", "with space", "double--dash"]) {
    assert.throws(
      () => parseDimensionContextInput({ planned: [{ id: bad }], recorded: {} }),
      KernelSchemaError,
      `should refuse ${JSON.stringify(bad)}`
    );
  }
});

test("label and focus are carried through verbatim and stay optional", () => {
  const context = dimensionContext({
    planned: [{ id: "ui-ux", label: "UI/UX", focus: "Layout, focus order" }, { id: "security" }],
    recorded: { "ui-ux": { decisions: 1 } }
  });

  assert.equal(context.planned[0].label, "UI/UX");
  assert.equal(context.planned[0].focus, "Layout, focus order");
  assert.equal("label" in context.planned[1], false);
  assert.equal("focus" in context.planned[1], false);
});

test("the formatted line names what was not checked", () => {
  const context = dimensionContext({
    planned: plan("correctness", "security", "ui-ux"),
    recorded: { correctness: { decisions: 4 }, "ui-ux": { decisions: 1 }, "tech-debt": { decisions: 2 } }
  });

  assert.equal(
    formatDimensionContext(context),
    "2/3 dimensions verified, 1 unverified (security), 1 unplanned (tech-debt), 7 decisions"
  );
});

test("a run where nothing was verified still says so", () => {
  const line = formatDimensionContext(
    dimensionContext({ planned: plan("correctness", "security"), recorded: {} })
  );

  // The line a naive reporter would omit entirely is the one that matters most.
  assert.equal(line, "0/2 dimensions verified, 2 unverified (correctness, security), 0 decisions");
});

test("a single decision is singular", () => {
  const line = formatDimensionContext(
    dimensionContext({ planned: plan("security"), recorded: { security: { decisions: 1 } } })
  );

  assert.equal(line, "1/1 dimensions verified, 1 decision");
});

test("parseDimensionContext round-trips a built context", () => {
  const context = dimensionContext({
    planned: plan("correctness", "security"),
    recorded: { correctness: { decisions: 2, operationIds: ["op_1"] } }
  });

  const parsed = parseDimensionContext(JSON.parse(JSON.stringify(context)));
  assert.deepEqual(parsed, context);
  // and the formatter agrees on the re-parsed value
  assert.match(formatDimensionContext(parsed), /1\/2 dimensions verified/);
});

test("an empty plan is refused — 'I reviewed nothing' is not a valid context", () => {
  assert.throws(
    () => parseDimensionContextInput({ planned: [], recorded: {} }),
    KernelSchemaError
  );
});

test("a negative decision count is refused", () => {
  assert.throws(
    () => parseDimensionContextInput({ planned: plan("security"), recorded: { security: { decisions: -1 } } }),
    KernelSchemaError
  );
});

test("a built context satisfies its own schema", () => {
  const context = dimensionContext({
    planned: plan("correctness", "security", "ui-ux"),
    recorded: { correctness: { decisions: 2 }, "tech-debt": { decisions: 1, operationIds: ["op_a", "op_b"] } }
  });

  // Guards the one thing a pure function can get wrong: emitting a shape the
  // published schema would then reject in a consumer.
  assert.doesNotThrow(() => parseDimensionContext(context));
});


test("the cross-implementation fixture reproduces byte for byte", () => {
  const fixture = readFixture("dimension-context.ok-01.json");
  const context = dimensionContext(parseDimensionContextInput(fixture.input));

  assert.deepEqual(context, fixture.expected);
  assert.equal(formatDimensionContext(context), fixture.expectedLine);
  // And the expected block satisfies the published schema, so the fixture
  // cannot encode a shape the kernel would refuse in a consumer.
  assert.doesNotThrow(() => parseDimensionContext(fixture.expected));
  // 7 verified + 2 unverified === 9 planned: the invariant the fixture asserts
  // by construction, checked so a future edit to the fixture cannot break it.
  assert.equal(context.totals.verified + context.totals.unverified, context.totals.planned);
});

// The totals are a claim ABOUT the lists, and the read validator enforces it.
// `dimensionContext()` always emits self-consistent totals, so only a stored
// context read back through `parseDimensionContext` can carry a lie — which is
// exactly the untrusted path the `parse*` functions exist to guard.
test("a totals.verified count that overstates the verified entries is refused", () => {
  // Two planned dimensions but only one carries status "verified", while the
  // totals claim two: the arithmetic (verified + unverified === planned) and the
  // per-entry evidence checks both hold, so only tying the count to the status
  // words catches it.
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [
          { id: "a", status: "verified", evidence: { decisions: 1 } },
          { id: "b", status: "unverified", evidence: { decisions: 0 } }
        ],
        unplanned: [],
        totals: { planned: 2, verified: 2, unverified: 0, unplanned: 0, decisions: 1 }
      }),
    KernelSchemaError
  );
});

test("a totals block that overstates verified coverage is refused on the read path", () => {
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [
          { id: "a", status: "verified", evidence: { decisions: 1 } },
          { id: "b", status: "unverified", evidence: { decisions: 0 } }
        ],
        unplanned: [],
        totals: { planned: 2, verified: 2, unverified: 0, unplanned: 0, decisions: 1 }
      }),
    KernelSchemaError
  );
});

test("a totals.decisions that disagrees with the entries is refused", () => {
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [
          { id: "a", status: "verified", evidence: { decisions: 1 } },
          { id: "b", status: "unverified", evidence: { decisions: 0 } }
        ],
        unplanned: [],
        totals: { planned: 2, verified: 1, unverified: 1, unplanned: 0, decisions: 99 }
      }),
    KernelSchemaError
  );
});

test("a totals.planned that disagrees with the list length is refused", () => {
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [{ id: "a", status: "verified", evidence: { decisions: 1 } }],
        unplanned: [],
        totals: { planned: 5, verified: 1, unverified: 4, unplanned: 0, decisions: 1 }
      }),
    KernelSchemaError
  );
});

test("a totals.unplanned that disagrees with the unplanned list is refused", () => {
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [{ id: "a", status: "verified", evidence: { decisions: 1 } }],
        unplanned: [{ id: "b", status: "unplanned", evidence: { decisions: 2 } }],
        totals: { planned: 1, verified: 1, unverified: 0, unplanned: 3, decisions: 3 }
      }),
    KernelSchemaError
  );
});

test("a status word that contradicts its own evidence is refused", () => {
  // marked verified but recorded nothing — a reporter reading the status prints
  // coverage the evidence refutes
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [{ id: "a", status: "verified", evidence: { decisions: 0 } }],
        unplanned: [],
        totals: { planned: 1, verified: 0, unverified: 1, unplanned: 0, decisions: 0 }
      }),
    KernelSchemaError
  );
  // marked unverified but recorded a decision — the inverse lie
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [{ id: "a", status: "unverified", evidence: { decisions: 2 } }],
        unplanned: [],
        totals: { planned: 1, verified: 1, unverified: 0, unplanned: 0, decisions: 2 }
      }),
    KernelSchemaError
  );
});

test("an unplanned-list entry that is not status unplanned is refused", () => {
  assert.throws(
    () =>
      parseDimensionContext({
        planned: [{ id: "a", status: "verified", evidence: { decisions: 1 } }],
        unplanned: [{ id: "b", status: "verified", evidence: { decisions: 1 } }],
        totals: { planned: 1, verified: 2, unverified: 0, unplanned: 0, decisions: 2 }
      }),
    KernelSchemaError
  );
});


test("unplanned ids are sorted so two implementations emit the same bytes", () => {
  const first = dimensionContext({
    planned: plan("security"),
    recorded: { zeta: { decisions: 1 }, alpha: { decisions: 1 }, mu: { decisions: 1 } }
  });
  const second = dimensionContext({
    planned: plan("security"),
    recorded: { mu: { decisions: 1 }, zeta: { decisions: 1 }, alpha: { decisions: 1 } }
  });

  assert.deepEqual(
    first.unplanned.map((entry) => entry.id),
    ["alpha", "mu", "zeta"]
  );
  // Insertion order of the record must not change the result.
  assert.deepEqual(first, second);
});

/**
 * Dimension ids are validated as *shape*, so `constructor`, `prototype` and
 * `toString` are legal ids — and a lookup by bracket syntax answers those from
 * `Object.prototype` when the run recorded nothing under them. The coverage
 * line is read as fact by a compaction summary, so this is the one place where a
 * prototype member has to be treated as absent rather than present.
 */
test("a planned id that names an Object.prototype member is accounted for as recorded nothing", () => {
  // `constructor` is the prototype member that the kebab-case id pattern accepts,
  // and that is what makes it a live hazard rather than a curiosity: an all-lowercase
  // dimension name is a legal id, and `recorded["constructor"]` answers off
  // `Object.prototype` when the run recorded nothing there.
  const context = dimensionContext({ planned: plan("constructor"), recorded: {} });
  assert.equal(context.planned[0].id, "constructor");
  assert.equal(context.planned[0].status, "unverified");
  assert.deepEqual(context.planned[0].evidence, { decisions: 0 });
  assert.equal(context.totals.decisions, 0);
  assert.doesNotThrow(() => parseDimensionContext(context), "the kernel's output must satisfy the kernel's own schema");
  assert.equal(formatDimensionContext(context).includes("1 unverified"), true);

  for (const id of ["toString", "valueOf", "__proto__", "hasOwnProperty"]) {
    // Not legal ids, so they never reach the lookup — asserted here so the
    // prototype-safe `constructor` case above is the whole hazard surface.
    assert.throws(() => dimensionContext({ planned: plan(id), recorded: {} }), KernelSchemaError, id);
  }
});

test("an own key that happens to name a prototype member is still a recorded dimension", () => {
  // Refusing the prototype chain must not throw away data the caller actually put
  // in the record — that is the difference between safe and useless.
  const context = dimensionContext({ planned: plan("security"), recorded: { constructor: { decisions: 2 } } });
  assert.deepEqual(
    context.unplanned.map((entry) => [entry.id, entry.evidence.decisions]),
    [["constructor", 2]]
  );
  assert.equal(context.totals.decisions, 2);
  assert.equal(context.totals.unplanned, 1);
});

test("a recorded count the schema refuses is refused, not summed into a coverage claim", () => {
  for (const bad of [{ security: { decisions: -5 } }, { security: { decisions: 1.5 } }, { "Not-Ke": { decisions: 1 } }]) {
    assert.throws(
      () => dimensionContext({ planned: plan("security"), recorded: bad }),
      KernelSchemaError,
      JSON.stringify(bad)
    );
  }
});

test("a recorded key the object model reinterprets is refused rather than dropped", () => {
  const recorded = JSON.parse('{"__proto__": {"decisions": 3}, "security": {"decisions": 1}}');
  assert.throws(
    () => dimensionContext({ planned: plan("security"), recorded }),
    (error) => {
      assert.ok(error instanceof KernelSchemaError, `got ${error}`);
      assert.match(error.message, /__proto__/);
      return true;
    }
  );
});

test("the public validator path refuses a reinterpreted recorded key, not just dimensionContext", () => {
  // The schema-only entry point runs `z.record` directly, and the copy it
  // produces has already lost the key — so without the raw guard the dimension
  // named by `__proto__` silently vanishes from the totals. Guarded on the raw
  // input, the same way `dimensionContext` is.
  const input = JSON.parse('{"planned":[{"id":"security"}],"recorded":{"__proto__":{"decisions":3},"security":{"decisions":1}}}');
  assert.throws(
    () => parseDimensionContextInput(input),
    (error) => {
      assert.ok(error instanceof KernelSchemaError, `got ${error}`);
      assert.match(error.message, /__proto__/);
      return true;
    }
  );
});

test("planned entries outside the documented shape are refused", () => {
  // An invented key on a planned entry would otherwise be carried into the
  // output as if the contract knew it.
  assert.throws(
    () => dimensionContext({ planned: [{ id: "security", weight: 9 }], recorded: {} }),
    KernelSchemaError
  );
});
