/**
 * Unified-diff string -> `DiffRow[]` parser.
 *
 * `ProposalDetail.diff` (and `ProposalRow.diff`) arrive over the wire as a raw
 * unified-diff string (see types.ts). The console's diff viewer
 * (`components/console/viewmodel.ts` — `buildDiff` / `tokenize`) was built
 * against a pre-parsed `DiffRow[]` shape: a flat list of `[kind, text]` tuples
 * where `kind` is one of `"hunk" | "ctx" | "add" | "del"`.
 *
 * This module is the one place that bridges the two: `parseUnifiedDiff`
 * turns the wire string into exactly that shape, so the console can consume
 * live diffs without changing a line of `MaestroConsole.tsx` or `viewmodel.ts`.
 *
 * The `DiffKind`/`DiffRow` aliases are deliberately re-declared here rather
 * than imported, so this file stays dependency-free.
 */

export type DiffKind = "hunk" | "ctx" | "add" | "del";
export type DiffRow = [DiffKind, string];

const HUNK_HEADER_RE = /^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*$/;
const NO_NEWLINE_MARKER = "\\ No newline at end of file";

/**
 * Parse a raw unified-diff string into the console's `DiffRow[]` shape.
 *
 * Handles:
 * - Multiple hunks (each `@@ ... @@` header becomes its own `"hunk"` row).
 * - `+`/`-`/` ` (context) line prefixes, stripped from the row's text.
 * - The `\ No newline at end of file` marker (dropped — it carries no
 *   renderable diff content).
 * - `---`/`+++` file-header lines that sometimes precede the *first* hunk in
 *   a `git diff`-style unified diff (dropped for the same reason — the file
 *   identity already lives in the hunk header text in this codebase's
 *   diffs). Only lines seen before the first `@@ ... @@` header are treated
 *   as file headers — once inside hunk content, a line starting with `-`
 *   (even one whose own text happens to start with `- ` or `+ `, e.g. a
 *   removed SQL comment `-- foo` or an added `++x` expression) is always a
 *   removal/addition, never a skipped header.
 * - `null` / `undefined` / empty input -> `[]`.
 *
 * Lines that don't match a known prefix (`+`, `-`, ` `, `@@ ... @@`, a
 * pre-hunk `---`/`+++` header, or the no-newline marker) are treated as
 * context lines verbatim — lenient handling for diffs whose generator omits
 * the leading space on blank context lines.
 */
export function parseUnifiedDiff(raw: string | null | undefined): DiffRow[] {
  if (!raw) return [];

  // Normalize line endings and drop a single trailing newline so we don't
  // emit a spurious empty final row.
  const normalized = raw.replace(/\r\n/g, "\n").replace(/\n$/, "");
  if (normalized === "") return [];

  const lines = normalized.split("\n");
  const rows: DiffRow[] = [];
  let sawHunk = false;

  for (const line of lines) {
    if (line === NO_NEWLINE_MARKER) continue;

    if (HUNK_HEADER_RE.test(line)) {
      sawHunk = true;
      rows.push(["hunk", line]);
      continue;
    }

    // `---`/`+++` file-header lines only ever precede the first hunk in a
    // unified diff. Once we're inside hunk content, a line starting with
    // `-`/`+` is always a removal/addition — never a header — no matter
    // what the rest of its text looks like.
    if (!sawHunk && (line.startsWith("--- ") || line.startsWith("+++ "))) {
      continue;
    }

    if (line.startsWith("+")) {
      rows.push(["add", line.slice(1)]);
    } else if (line.startsWith("-")) {
      rows.push(["del", line.slice(1)]);
    } else if (line.startsWith(" ")) {
      rows.push(["ctx", line.slice(1)]);
    } else {
      // No recognized prefix (e.g. a generator-emitted blank context line
      // with no leading space) — treat as context, verbatim.
      rows.push(["ctx", line]);
    }
  }

  return rows;
}
