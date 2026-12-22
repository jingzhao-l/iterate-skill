import { createHash, randomBytes } from "node:crypto";
import { closeSync, constants as fsConstants, fchmodSync, fstatSync, fsyncSync, lstatSync, openSync, readFileSync, readSync, statSync, writeSync } from "node:fs";
import { dirname } from "node:path";

import { canonicalJson } from "./canonical-json.js";
import { DecisionLogEntrySchema, reservedPayloadKeys, type DecisionLogEntry, type DecisionOutcome } from "./decision-log-entry.js";
import { parseDecisionLogEntry } from "./parse.js";

/**
 * The decision log: an append-only JSONL ledger whose entries are linked by
 * `prevEntryHash` — the opID↔decision one-way audit chain that
 * `kernel/schemas/decision-log-entry.schema.json` describes at the entry level.
 *
 * Chain rule, stated so an auditor can recompute it without reading TypeScript:
 *
 *   line i        = canonical JSON of entry i (keys sorted, no whitespace)
 *   sequence      = i (genesis is 0, strictly +1 — no gaps, no reuse)
 *   prevEntryHash = "" for i = 0, otherwise sha256_hex(canonical JSON of entry i-1)
 *
 * Because a line's bytes *are* the canonical form,
 * `printf '%s' "$(sed -n '2p' ledger.jsonl)" | sha256sum` reproduces the
 * `prevEntryHash` that entry 3 must carry. A chain only one language can
 * recompute is a claim, not evidence.
 *
 * The write discipline copies the ledgers this ecosystem already runs
 * (`ApprovalGate.swift`, `mcp-shell/src/project-registry.ts`) instead of
 * inventing a third: validate before touching disk, refuse on a corrupt tail
 * rather than "repairing" it, keep the file 0600 in a directory that is not
 * group/other-writable, fsync, then read back and verify — and never truncate,
 * because the ledger's job is to record what happened, including a failed write.
 */

export const DECISION_LOG_CODES = {
  path: "KERNEL_E_DECISION_LOG_PATH",
  corrupt: "KERNEL_E_DECISION_LOG_CORRUPT",
  chain: "KERNEL_E_DECISION_LOG_CHAIN",
  location: "KERNEL_E_DECISION_LOG_LOCATION",
  write: "KERNEL_E_DECISION_LOG_WRITE",
  draft: "KERNEL_E_DECISION_LOG_DRAFT",
  entryId: "KERNEL_E_DECISION_LOG_ENTRY_ID",
} as const;

export type KernelDecisionLogCode = (typeof DECISION_LOG_CODES)[keyof typeof DECISION_LOG_CODES];

/**
 * Every failure carries `code` + `message` + `remedy`, the same three-field shape
 * the engine's error frames use: whoever catches this must be able to act on it
 * without reading this file.
 */
export class KernelDecisionLogError extends Error {
  readonly code: KernelDecisionLogCode;
  readonly path: string;
  readonly line?: number;
  readonly remedy: string;

  constructor(
    code: KernelDecisionLogCode,
    path: string,
    message: string,
    remedy: string,
    line?: number
  ) {
    super(`${code}: ${message}`);
    this.name = "KernelDecisionLogError";
    this.code = code;
    this.path = path;
    this.remedy = remedy;
    if (line !== undefined) this.line = line;
  }
}

/** What a producer supplies; the chain fields are derived from the ledger itself. */
export interface DecisionLogDraft {
  readonly entryId: string;
  readonly summary: string;
  readonly outcome: DecisionOutcome;
  readonly createdAt: string;
  readonly operationId?: string;
  readonly kind?: string;
  readonly round?: number;
  readonly dimension?: string;
  readonly payload?: Record<string, unknown>;
}

/**
 * The draft contract, strict. An unknown key is refused rather than dropped:
 * a producer that spells a field wrong (`operation_id`) would otherwise lose
 * that information silently into a ledger whose whole purpose is to say what
 * was decided and why. `sequence`/`prevEntryHash` are deliberately *not*
 * accepted here — the ledger owns them (see `appendDecisionLogEntry`).
 */
export const DecisionLogDraftSchema = DecisionLogEntrySchema.omit({
  sequence: true,
  prevEntryHash: true,
});

export interface AppendedDecisionLogEntry {
  readonly entry: DecisionLogEntry;
  /** sha256 of the entry's canonical JSON — what the *next* entry must carry as `prevEntryHash`. */
  readonly hash: string;
  /** 1-based line the entry now occupies. */
  readonly line: number;
  readonly bytesWritten: number;
}

export interface DecisionLogVerification {
  readonly ok: boolean;
  readonly entries: readonly DecisionLogEntry[];
  /** 1-based line of the first problem, when there is one. */
  readonly firstBrokenLine?: number;
  /** `corrupt` = bytes that are not a valid entry; `chain` = a valid entry that does not link. */
  readonly brokenKind?: "corrupt" | "chain";
  readonly reason?: string;
}

/** Canonical JSON of an entry — the exact bytes that are hashed and stored. */
export function serializeDecisionLogEntry(entry: DecisionLogEntry): string {
  return canonicalJson(entry);
}

/** sha256 over `serializeDecisionLogEntry`, lowercase full hex. */
export function decisionLogEntryHash(entry: DecisionLogEntry): string {
  return createHash("sha256").update(serializeDecisionLogEntry(entry), "utf8").digest("hex");
}

const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

/**
 * Crockford-base32 ULID (26 chars; alphabet excludes I/L/O/U) with the `dl_`
 * prefix the schema requires: 48-bit ms timestamp + 80-bit randomness. Same
 * shape as the engine's `op_` ids so a reader can sort and compare them.
 */
export function newDecisionEntryId(timestampMs: number = Date.now()): string {
  if (!Number.isInteger(timestampMs) || timestampMs < 0 || timestampMs > 0xffffffffffff) {
    // Coded, not a bare RangeError: every other refusal in this package carries
    // `code` + `message` + `remedy` so a caller can act without reading this
    // file, and a caller that dispatches on `err.code` gets `undefined` for a
    // raw RangeError — unable to tell a bad timestamp from a genuine bug.
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.entryId,
      "",
      `entryId timestamp must be an integer in [0, 2^48): got ${timestampMs}`,
      "pass the millisecond instant the decision was made (Date.now() or an event time); the id's 48-bit timestamp field cannot carry a negative, fractional, or >= 2^48 value"
    );
  }
  let out = "";
  let value = timestampMs;
  for (let i = 0; i < 10; i++) {
    out = CROCKFORD.charAt(value & 0x1f) + out;
    value = Math.floor(value / 32);
  }
  for (const byte of randomBytes(10)) {
    out += CROCKFORD.charAt((byte & 0xe0) >> 5) + CROCKFORD.charAt(byte & 0x1f);
  }
  return `dl_${out.slice(0, 26)}`;
}

function broken(
  entries: readonly DecisionLogEntry[],
  kind: "corrupt" | "chain",
  line: number,
  reason: string
): DecisionLogVerification {
  return { ok: false, entries, firstBrokenLine: line, brokenKind: kind, reason };
}

/**
 * The one line rule for a ledger: entries are separated by "\n", and a single
 * trailing newline terminates the last one rather than starting an empty entry.
 * Any *other* blank line — a leading one, or two consecutive newlines in the
 * middle — is a line of nothing, and nothing is not a valid entry. It is kept
 * here as an empty string so verification reports it `corrupt` and a reader (and
 * `decisionLogHead`, before any append) refuses, instead of silently reading a
 * blank-ledger file as a healthy empty chain and then writing onto it.
 *
 * Only one trailing newline is stripped, and only when it is the final byte: an
 * entry is stored as canonical JSON followed by "\n", so the terminator must not
 * be read back as an extra empty entry.
 *
 * Deliberately not `/^.*$/gm`: `.` and `$` also break at U+2028 and U+2029, both
 * of which `JSON.stringify` leaves raw because both are legal inside a JSON
 * string. A counter that disagreed with this split would tell a caller their
 * valid append was a foreign writer's interleaving — and keep the entry it was
 * complaining about, so every later append reports the same false collision.
 */
function ledgerLines(text: string): string[] {
  if (text === "") return [];
  const body = text.endsWith("\n") ? text.slice(0, -1) : text;
  return body.split("\n");
}

/**
 * Parse and verify ledger *text* — the pure half, so a reader can verify a string
 * obtained anywhere (a CI artifact, a pasted excerpt, a Swift-written file).
 * Never throws: a broken chain is a result, because the auditor's job is to say
 * where it broke.
 */
export function verifyDecisionLogText(text: string): DecisionLogVerification {
  // "Never throws" is a promise this function keeps only if it checks the type: a `Buffer`
  // (what `readFileSync` without an encoding hands back) or a non-string would reach
  // `text.endsWith`/`text.slice` and raise a bare `TypeError` — `code` undefined, no
  // `remedy` — the one failure a caller dispatching on `err.code` cannot see, on the path
  // documented to be total. Report it as the corrupt input it is instead.
  if (typeof text !== "string") {
    return broken([], "corrupt", 1, `the ledger text is a ${typeof text}, not a string; decode the bytes to UTF-8 text before verifying`);
  }
  const lines = ledgerLines(text);
  if (lines.length === 0) {
    return { ok: true, entries: [] };
  }
  const entries: DecisionLogEntry[] = [];
  for (let i = 0; i < lines.length; i++) {
    const lineNumber = i + 1;
    const raw = lines[i] ?? "";
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch (error) {
      return broken(entries, "corrupt", lineNumber, `line ${lineNumber} is not valid JSON (${(error as Error).message})`);
    }
    let entry: DecisionLogEntry;
    try {
      entry = parseDecisionLogEntry(parsed);
    } catch (error) {
      return broken(
        entries,
        "corrupt",
        lineNumber,
        `line ${lineNumber} is not a valid DecisionLogEntry: ${(error as Error).message}`
      );
    }
    if (entry.sequence !== i) {
      return broken(
        entries,
        "chain",
        lineNumber,
        `line ${lineNumber} declares sequence ${entry.sequence}, expected ${i} (sequences start at 0 and rise by one)`
      );
    }
    // `canonicalJson` can itself refuse — an entry whose `summary` carries an unpaired
    // surrogate passes the schema (`z.string().max` counts code units, not characters) but
    // has no canonical form, so the comparison below would throw out of a function that
    // promises never to. A line whose bytes cannot be reproduced canonically is exactly a
    // "not stored in canonical form" result, so a refusal here is reported, not thrown.
    let stored: string;
    try {
      stored = canonicalJson(entry);
    } catch (error) {
      return broken(
        entries,
        "corrupt",
        lineNumber,
        `line ${lineNumber} cannot be reproduced in canonical JSON form (${(error as Error).message}), so its hash cannot be recomputed from the bytes on disk`
      );
    }
    if (stored !== raw) {
      return broken(
        entries,
        "corrupt",
        lineNumber,
        `line ${lineNumber} is not stored in canonical JSON form, so its hash cannot be recomputed from the bytes on disk`
      );
    }
    const previous = i === 0 ? undefined : entries[i - 1];
    const expectedPrev = previous === undefined ? "" : decisionLogEntryHash(previous);
    if (entry.prevEntryHash !== expectedPrev) {
      return broken(
        entries,
        "chain",
        lineNumber,
        i === 0
          ? `line 1 is the genesis entry and must carry an empty prevEntryHash, found "${entry.prevEntryHash}"`
          : `line ${lineNumber} links to ${entry.prevEntryHash}, but the entry on line ${lineNumber - 1} hashes to ${expectedPrev}`
      );
    }
    entries.push(entry);
  }
  return { ok: true, entries };
}

/** Read + verify a ledger file. A missing file is an empty chain, not an error. */
export function readDecisionLog(logPath: string): DecisionLogVerification {
  requireAbsolutePath(logPath);
  let text: string;
  try {
    text = readFileSync(logPath, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      return { ok: true, entries: [] };
    }
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.location,
      logPath,
      `cannot read the ledger (${(error as Error).message})`,
      `fix the permissions or ownership on ${logPath} — this is evidence, so repair access rather than deleting the file`
    );
  }
  return verifyDecisionLogText(text);
}

/** The chain fields the next entry must carry, taken from the ledger itself. */
export function decisionLogHead(logPath: string): { sequence: number; prevEntryHash: string } {
  const verified = readDecisionLog(logPath);
  if (!verified.ok) {
    throw new KernelDecisionLogError(
      verified.brokenKind === "chain" ? DECISION_LOG_CODES.chain : DECISION_LOG_CODES.corrupt,
      logPath,
      verified.reason ?? "the ledger is not verifiable",
      `the ledger stops being trustworthy at line ${verified.firstBrokenLine}; preserve the file and investigate — appending on top of a broken link would forge its continuity`,
      verified.firstBrokenLine
    );
  }
  const tail = verified.entries[verified.entries.length - 1];
  return {
    sequence: verified.entries.length,
    prevEntryHash: tail === undefined ? "" : decisionLogEntryHash(tail),
  };
}

function requireAbsolutePath(logPath: string): void {
  if (typeof logPath !== "string" || logPath.length === 0) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.path,
      String(logPath),
      "the ledger path must be an explicit non-empty string",
      "pass the resolved absolute path the caller was configured with; this API deliberately has no default location"
    );
  }
  if (!logPath.startsWith("/")) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.path,
      logPath,
      "the ledger path must be absolute",
      `resolve '${logPath}' against a configured data directory first — a CWD-relative ledger silently lands inside whatever repository the agent happened to run from`
    );
  }
}

/**
 * Validate a draft plus its chain fields into a strict `DecisionLogEntry`, before
 * any disk access. `operationId` is omitted rather than written as null, matching
 * the schema and the engine's Codable binding.
 */
export function buildDecisionLogEntry(
  draft: DecisionLogDraft,
  chain: { sequence: number; prevEntryHash: string }
): DecisionLogEntry {
  // A `null`/`undefined`/non-object draft would make the field access below raise a bare
  // `TypeError` (`code` undefined), escaping the coded-error contract every other refusal here
  // keeps. The type says `DecisionLogDraft`, but this is the package's public boundary and a JS
  // caller can pass anything; refuse it with a code the caller can dispatch on.
  if (draft === null || typeof draft !== "object") {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.draft,
      "",
      `refusing to log a decision from a ${draft === null ? "null" : typeof draft} draft, which is not a decision object`,
      "pass the draft object the producer built (entryId, summary, outcome, createdAt, and any optional kind/round/dimension/payload)"
    );
  }
  // Before the schema: a `__proto__` key is not stored by an object assignment, so
  // the value a producer recorded would vanish from the bytes the digest covers.
  const reserved = reservedPayloadKeys((draft as { payload?: unknown }).payload);
  if (reserved.length > 0) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.draft,
      "",
      `refusing to log a decision whose payload carries a key JavaScript cannot store as data: ${reserved.map((key) => `"${key}"`).join(", ")}`,
      "rename the field at the producer (a `proto` or `ctor` key says the same thing and survives the trip); a payload key that is reinterpreted instead of stored would be missing from the canonical bytes this entry is hashed over, and the ledger would certify an entry that does not contain what was decided"
    );
  }
  const checked = DecisionLogDraftSchema.safeParse(draft);
  if (!checked.success) {
    const detail = checked.error.issues
      .map((issue) => `${issue.path.length > 0 ? issue.path.join(".") : "<root>"}: ${issue.message}`)
      .join("; ");
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.draft,
      "",
      `refusing to log a decision whose draft is not schema-valid: ${detail}`,
      "fix the producer — `sequence` and `prevEntryHash` are derived from the ledger and must not be sent, and an unrecognised key means the field name is wrong, not that it is optional"
    );
  }
  const candidate: Record<string, unknown> = {
    entryId: checked.data.entryId,
    sequence: chain.sequence,
    prevEntryHash: chain.prevEntryHash,
    summary: checked.data.summary,
    outcome: checked.data.outcome,
    createdAt: checked.data.createdAt,
  };
  if (checked.data.operationId !== undefined) candidate.operationId = checked.data.operationId;
  // Each optional field is *absent* rather than null when the producer has nothing to say.
  // `canonicalJson` is what gets hashed, so a `null` written here would change the bytes of
  // every new entry — and a chain whose digests depend on how a writer spells "unset" is not
  // recomputable by the Swift engine or by `sha256sum` on the line.
  if (checked.data.kind !== undefined) candidate.kind = checked.data.kind;
  if (checked.data.round !== undefined) candidate.round = checked.data.round;
  if (checked.data.dimension !== undefined) candidate.dimension = checked.data.dimension;
  if (checked.data.payload !== undefined) candidate.payload = checked.data.payload;
  const parsed = DecisionLogEntrySchema.safeParse(candidate);
  if (!parsed.success) {
    const detail = parsed.error.issues
      .map((issue) => `${issue.path.length > 0 ? issue.path.join(".") : "<root>"}: ${issue.message}`)
      .join("; ");
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.draft,
      "",
      `refusing to log a decision that is not schema-valid: ${detail}`,
      "fix the entry at the producer — a ledger line that fails the schema can never be verified again"
    );
  }
  return parsed.data;
}

/**
 * Append one entry and return what was written. The chain fields come from the
 * ledger, so a caller cannot choose them.
 *
 * Single-writer assumption, stated plainly: concurrent appends from two
 * processes can interleave. This function does not pretend to solve that — it
 * detects it (read-back + verify) and reports it, and the next writer refuses to
 * build on the damaged tail.
 */
export function appendDecisionLogEntry(
  logPath: string,
  draft: DecisionLogDraft
): AppendedDecisionLogEntry {
  requireAbsolutePath(logPath);

  // 1. Read and verify first: refuse to append onto a tail we cannot re-hash.
  const head = decisionLogHead(logPath);

  // 2. Validate in memory. Nothing touches the disk if the entry is not valid.
  const entry = buildDecisionLogEntry(draft, head);

  // 3. Location hygiene. The ledger is audit data, so it must not be
  //    group/other-readable, and a group/other-writable *directory* would let
  //    anyone swap the file out from under the chain.
  const parent = dirname(logPath);
  let dirMode: number;
  try {
    dirMode = statSync(parent).mode;
  } catch {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.location,
      logPath,
      `the ledger's directory ${parent} does not exist`,
      "create it (0700) or point the ledger at a directory you control; this API will not create state directories behind the caller's back"
    );
  }
  if ((dirMode & 0o022) !== 0) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.location,
      logPath,
      `${parent} is writable by group or other (mode ${(dirMode & 0o777).toString(8)})`,
      "an audit ledger in a group/other-writable directory can be replaced wholesale; move it, or chmod 0700 the directory"
    );
  }

  const line = serializeDecisionLogEntry(entry);
  const payload = `${line}\n`;
  const expectedBytes = Buffer.byteLength(payload, "utf8");

  // Append mode adds bytes at EOF, so it can only ever produce a well-formed line if
  // the previous entry is newline-terminated. A file whose final entry lacks that
  // terminator is still *verifiable* (ledgerLines accepts it), so decisionLogHead above
  // approves the append — and then `line + "\n"` lands directly after the unterminated
  // entry, fusing two JSON objects onto one physical line. The read-back below detects
  // the mismatch and throws, but by then the file is already poisoned: a previously
  // valid chain is now unparseable at that line, permanently. Refuse before any write,
  // which is this module's "refuse rather than repair" discipline — and consistent with
  // the single-writer assumption (a foreign writer that dropped the terminator is
  // exactly the interleaving this guard refuses to build on).
  let lastByte: number | undefined;
  try {
    const stat = statSync(logPath);
    if (stat.size > 0) {
      const fd0 = openSync(logPath, "r");
      try {
        const buf = Buffer.alloc(1);
        const got = readSync(fd0, buf, 0, 1, stat.size - 1);
        if (got === 1) lastByte = buf[0];
      } finally {
        closeSync(fd0);
      }
    }
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.location,
        logPath,
        `cannot inspect the ledger's tail before appending (${(error as Error).message})`,
        `fix the permissions on ${logPath}; this is evidence, so repair access rather than deleting the file`
      );
    }
  }
  if (lastByte !== undefined && lastByte !== 0x0a) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.corrupt,
      logPath,
      "the ledger's final entry is not newline-terminated, so appending would fuse it with the new entry into one unparseable line",
      `a foreign writer or a torn write dropped the terminator on ${logPath}; preserve the file, re-verify the chain from its last line, and repair the terminator before producing more decisions`
    );
  }

  // Refuse to follow a symlink onto the ledger path. The location check above only inspects
  // `dirname(logPath)`; a symlink *at* the path would be followed by every read and by the
  // append open, so a link placed in a safe (0700) directory but pointing into a group/other-
  // writable one would pass the directory check and let this process append into — and
  // `fchmodSync` to 0600 — an unrelated file the link names. `lstat` sees the link itself
  // (not its target); the open below also carries `O_NOFOLLOW` so the check cannot be raced
  // between here and the write. A symlinked ledger is evidence pointing elsewhere, which an
  // auditor must see, not something to silently write through.
  try {
    const linkStat = lstatSync(logPath);
    if (linkStat.isSymbolicLink()) {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.location,
        logPath,
        `${logPath} is a symbolic link, not a regular ledger file`,
        "point the ledger at a real file in a directory you control; a symlinked audit ledger is followed wherever it points, so an append (and the 0600 chmod) would land on whatever file the link names"
      );
    }
    if (!linkStat.isFile()) {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.location,
        logPath,
        `${logPath} exists but is not a regular file`,
        "a ledger must be a regular file; a directory, socket or device at this path cannot carry an append-only chain"
      );
    }
  } catch (error) {
    if (error instanceof KernelDecisionLogError) throw error;
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.location,
        logPath,
        `cannot inspect ${logPath} before appending (${(error as Error).message})`,
        `fix the permissions on ${logPath}; this is evidence, so repair access rather than deleting the file`
      );
    }
  }

  let fd: number | undefined;
  try {
    // `O_NOFOLLOW`: belt to the `lstat` braces above — if a symlink is swapped in after the
    // check, this open fails with ELOOP instead of writing through it. `O_APPEND` keeps the
    // write at EOF; `O_CREAT` lets a fresh ledger be created 0600.
    fd = openSync(logPath, fsConstants.O_WRONLY | fsConstants.O_APPEND | fsConstants.O_CREAT | fsConstants.O_NOFOLLOW, 0o600);
    // Verify the fd is the regular file we expect before touching it, so a swap between the
    // `lstat` and the open is caught here rather than after a chmod on the wrong inode.
    if (!fstatSync(fd).isFile()) {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.location,
        logPath,
        `${logPath} is not a regular file at the file descriptor this append opened`,
        "a ledger must be a regular file; do not point it at a device, socket, or pipe"
      );
    }
    fchmodSync(fd, 0o600);
    const written = writeSync(fd, payload, null, "utf8");
    fsyncSync(fd);
    if (written !== expectedBytes) {
      throw new KernelDecisionLogError(
        DECISION_LOG_CODES.write,
        logPath,
        `short write: ${written} of ${expectedBytes} bytes reached the fd`,
        `the tail may be torn — do not delete ${logPath}; call readDecisionLog() to see where verification stops, then investigate before producing more decisions`
      );
    }
  } catch (error) {
    if (error instanceof KernelDecisionLogError) throw error;
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.write,
      logPath,
      `append failed: ${(error as Error).message}`,
      `nothing was recorded for ${draft.entryId}; report this as a failed write instead of continuing as if the decision had been logged`
    );
  } finally {
    if (fd !== undefined) closeSync(fd);
  }

  // 4. Read back and verify. A ledger that lies about having been written is
  //    worse than one that refuses; so on mismatch we keep the bytes and shout.
  //    The line count uses the same rule `verifyDecisionLogText` uses — split on
  //    "\n" — because U+2028 and U+2029 are legal *raw* inside a JSON string, and
  //    a `/^.*$/gm` counter reads one entry as two lines and reports a valid
  //    append as a foreign writer.
  const afterText = readFileSync(logPath, "utf8");
  const after = ledgerLines(afterText);
  const lineNumber = after.length;
  const tailLine = after[lineNumber - 1] ?? "";
  if (tailLine !== line) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.write,
      logPath,
      `read-back mismatch at line ${lineNumber}: the bytes on disk are not what this call wrote`,
      `another writer may have interleaved — preserve ${logPath} and re-verify the chain from line ${lineNumber}`,
      lineNumber
    );
  }
  const verified = verifyDecisionLogText(after.join("\n") + "\n");
  if (!verified.ok) {
    throw new KernelDecisionLogError(
      DECISION_LOG_CODES.write,
      logPath,
      `the ledger fails its own verification immediately after a successful append (line ${verified.firstBrokenLine}): ${verified.reason}`,
      `preserve the file; check the file mode (${modeOf(logPath).toString(8)}) and the raw tail before anything else`,
      verified.firstBrokenLine
    );
  }

  return { entry, hash: decisionLogEntryHash(entry), line: lineNumber, bytesWritten: expectedBytes }
}

function modeOf(path: string): number {
  try {
    return statSync(path).mode & 0o777;
  } catch {
    return 0;
  }
}
