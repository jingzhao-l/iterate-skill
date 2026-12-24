/**
 * Canonical JSON serialization — the cross-language form used by the C35
 * dual-binding gate.
 *
 * Rules (identical to `engine/Sources/GlassPaneEngine/CanonicalJSON.swift`,
 * which is the independent Swift implementation; divergence between the two
 * shows up as a fixture mismatch, not as a silently different digest):
 *   - object keys sorted by UTF-16 code unit order;
 *   - no insignificant whitespace;
 *   - numbers in the host's shortest roundtrip form (integral values print
 *     without a fraction on both sides);
 *   - scalars quoted exactly as `JSON.stringify` does (control chars as
 *     `\u00xx`, `/` and non-ASCII left raw).
 *
 * THE FORM IS PARTIAL, AND SAYS SO. `JSON.stringify` accepts anything and
 * silently invents a token for it: `undefined`, a function and a symbol all
 * print as the bare word `undefined`, `NaN` and `Infinity` print as `null`, a
 * `Date` prints as a quoted string, a class instance prints as `{}`. Each of
 * those would be a digest over bytes that are not JSON — the ledger line no
 * reader can `JSON.parse`, two different values sharing one digest, and a
 * Swift or Python recomputation that disagrees with the bytes on disk. So a
 * value with no JSON representation is refused with a code and a remedy
 * instead of being re-imagined, which is the same rule the Python half of this
 * contract already implements (`canonical_json.py` raises
 * `CANONICAL_JSON_E_VALUE` for anything it cannot name).
 *
 * The decision log hashes this form (see `decision-log.ts`), so the digest of
 * an entry is reproducible from TypeScript, Swift, or `printf … | sha256sum`
 * given the same bytes. That property is the point: an audit chain nobody else
 * can recompute is a claim, not evidence.
 */

export const CANONICAL_JSON_CODES = {
  value: "KERNEL_E_CANONICAL_VALUE",
  depth: "KERNEL_E_CANONICAL_DEPTH",
  keyOrder: "KERNEL_E_CANONICAL_KEY_ORDER"
} as const;

export type KernelCanonicalJsonCode = (typeof CANONICAL_JSON_CODES)[keyof typeof CANONICAL_JSON_CODES];

/**
 * Every failure carries `code` + `message` + `remedy`, like the rest of this package.
 */
export class KernelCanonicalJsonError extends Error {
  readonly code: KernelCanonicalJsonCode;
  readonly remedy: string;

  constructor(code: KernelCanonicalJsonCode, message: string, remedy: string) {
    super(`${code}: ${message}`);
    this.name = "KernelCanonicalJsonError";
    this.code = code;
    this.remedy = remedy;
  }
}

/**
 * Ceiling on nesting depth. The bound exists so that "too deep to canonicalise"
 * is a refusal with a remedy rather than a `RangeError` from the call stack: the
 * deepest document any contract here can carry is a `payload` inside the 8192
 * character canonical bound, and the shortest way to spend 8192 characters is
 * one key per level, which is under 4100 levels — 512 is comfortably above
 * anything the contracts describe and far below what overflows a stack.
 */
export const CANONICAL_JSON_MAX_DEPTH = 512;

/**
 * The integer range this form can print identically everywhere.
 *
 * Above it, ECMAScript renders `1e21` as `1e+21` while Python prints
 * `1000000000000000000000`: one document, two byte sequences, two digests. The
 * published schemas state this as `minimum`/`maximum` on every integer field and
 * the zod mirrors enforce it with `.int()`, so a schema-only reader and a
 * validator-based one refuse the same document.
 */
export const KERNEL_SAFE_INTEGER_MAX = Number.MAX_SAFE_INTEGER;
export const KERNEL_SAFE_INTEGER_MIN = -Number.MAX_SAFE_INTEGER;

export function canonicalJson(value: unknown): string {
  return write(value, 0);
}

/**
 * Length of a string in Unicode code points — the unit every published bound counts in.
 *
 * The JSON Schema `maxLength` keyword counts code points (per the spec), zod 4's `.max`
 * counts code points, and Python's `len(str)` counts code points. JavaScript's
 * `String.prototype.length` counts UTF-16 code units instead, so for text outside the BMP
 * (an emoji in a summary, a reason, a payload value) `.length` reports twice the count the
 * contract means. A bound measured with `.length` therefore refuses a string the schema,
 * the Python half and the JSON-Schema validator all accept — and a clamp measured with it
 * truncates a string the Python half leaves whole, so the two halves render different bytes
 * for one pack. Measure bounds with this, never with `.length`.
 */
export function codePointLength(value: string): number {
  let count = 0;
  for (const _ of value) count++;
  return count;
}

/**
 * A string carrying an unpaired surrogate has no UTF-8 representation. `JSON.stringify`
 * escapes it (`"\ud83d"`), and the bytes hashed here are the six ASCII characters of that
 * escape — but no UTF-8 reader agrees with those bytes, and a Python producer of the same
 * string raises `UnicodeEncodeError` outright. So the two sides cannot share a digest for a
 * value that is not a character at all. Refused, in the same "no token for it" class as
 * `NaN`/`Infinity`/`Date`, rather than hashed over bytes only one runtime can reproduce.
 */
function refuseUnpairedSurrogates(value: string): void {
  for (let i = 0; i < value.length; i++) {
    const unit = value.charCodeAt(i);
    const isHigh = unit >= 0xd800 && unit <= 0xdbff;
    const isLow = unit >= 0xdc00 && unit <= 0xdfff;
    if (isHigh) {
      const next = value.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) {
        throw new KernelCanonicalJsonError(
          CANONICAL_JSON_CODES.value,
          `string contains an unpaired high surrogate at index ${i}, which has no UTF-8 representation and cannot be digested identically by every reader`,
          "record the text the producer actually has; a lone surrogate is not a character, and a digest over its escape bytes is one a Python or Swift reader cannot reproduce"
        );
      }
      i++;
    } else if (isLow) {
      throw new KernelCanonicalJsonError(
        CANONICAL_JSON_CODES.value,
        `string contains an unpaired low surrogate at index ${i}, which has no UTF-8 representation and cannot be digested identically by every reader`,
        "record the text the producer actually has; a lone surrogate is not a character, and a digest over its escape bytes is one a Python or Swift reader cannot reproduce"
      );
    }
  }
}

function write(value: unknown, depth: number): string {
  if (depth > CANONICAL_JSON_MAX_DEPTH) {
    throw new KernelCanonicalJsonError(
      CANONICAL_JSON_CODES.depth,
      `value is nested deeper than ${CANONICAL_JSON_MAX_DEPTH} levels`,
      "flatten what is being recorded: a digest over a structure this deep cannot be recomputed by a reader that streams the form, and no contract in this package describes nesting this deep"
    );
  }
  if (value === null) return "null";
  switch (typeof value) {
    case "string":
    case "boolean":
      if (typeof value === "string") refuseUnpairedSurrogates(value);
      return JSON.stringify(value);
    case "number":
      if (!Number.isFinite(value)) {
        throw new KernelCanonicalJsonError(
          CANONICAL_JSON_CODES.value,
          `${String(value)} has no JSON representation, and JSON.stringify would print it as \`null\``,
          "record the number the measurement produced, or record the absence of one; a digest that collapses NaN, Infinity and null into the same bytes cannot tell a failed measurement from an absent one"
        );
      }
      return JSON.stringify(value);
    case "object": {
      if (Array.isArray(value)) {
        const items: string[] = [];
        for (let i = 0; i < value.length; i++) {
          if (!Object.hasOwn(value, String(i))) {
            throw new KernelCanonicalJsonError(
              CANONICAL_JSON_CODES.value,
              `array index ${i} is a hole, which JSON has no token for`,
              "fill the position with null or drop it; a sparse array would serialise to a missing element between commas, which is not JSON at all"
            );
          }
          items.push(write(value[i], depth + 1));
        }
        return "[" + items.join(",") + "]";
      }
      if (Object.getPrototypeOf(value) !== Object.prototype && Object.getPrototypeOf(value) !== null) {
        throw new KernelCanonicalJsonError(
          CANONICAL_JSON_CODES.value,
          `a ${value instanceof Date ? "Date" : "value whose prototype is not Object.prototype"} has no place in the canonical form; JSON.stringify would print it as a string or as an empty object`,
          "convert it to the fields the contract states before digesting it — a class instance's own enumerable properties are not a documented shape, so two runtimes would print two different byte sequences for it"
        );
      }
      const record = value as Record<string, unknown>;
      const keys = Object.keys(record);
      for (const key of keys) {
        refuseUnpairedSurrogates(key);
        // Mirror of the Python half's `CANONICAL_JSON_E_KEY_ORDER` guard. `Array.sort`
        // orders by UTF-16 code unit; Python orders by code point. The two agree across
        // the BMP and diverge above it, so a key with a character past U+FFFF would be
        // serialised in a different key order by the two runtimes and the digest over
        // it would disagree — the exact silent divergence this form exists to prevent.
        for (const ch of key) {
          if (ch.codePointAt(0)! > 0xffff) {
            throw new KernelCanonicalJsonError(
              CANONICAL_JSON_CODES.keyOrder,
              `key ${JSON.stringify(key)} contains a character above U+FFFF, which the two implementations order differently`,
              "keep canonicalised keys inside the BMP, where UTF-16 code-unit order and code-point order are the same"
            );
          }
        }
      }
      keys.sort();
      return "{" + keys.map((key) => JSON.stringify(key) + ":" + write(record[key], depth + 1)).join(",") + "}";
    }
    default:
      throw new KernelCanonicalJsonError(
        CANONICAL_JSON_CODES.value,
        `cannot canonicalise ${typeName(value)}: JSON.stringify would print it as the bare word \`undefined\`, which is not JSON`,
        "undefined, functions, symbols and bigints are not values this form can name; omit the key or put the value the producer actually has"
      );
  }
}

function typeName(value: unknown): string {
  switch (typeof value) {
    case "function":
      return "a function";
    case "symbol":
      return "a symbol";
    case "bigint":
      return "a bigint";
    case "undefined":
      return "an undefined value";
    default:
      return `a ${typeof value}`;
  }
}
