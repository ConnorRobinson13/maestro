import { describe, expect, it } from "vitest";
import { parseUnifiedDiff } from "../diff";

describe("parseUnifiedDiff", () => {
  it("returns [] for empty / null / undefined input", () => {
    expect(parseUnifiedDiff("")).toEqual([]);
    expect(parseUnifiedDiff(null)).toEqual([]);
    expect(parseUnifiedDiff(undefined)).toEqual([]);
  });

  it("parses a single hunk with add/remove/context lines", () => {
    // Each context/add/del line is prefixed with exactly one diff-marker
    // character (" ", "+", "-"); any further leading whitespace after that
    // marker belongs to the original source line's own indentation and is
    // preserved verbatim.
    const raw = [
      "@@ -8,4 +8,6 @@ process_records.ts",
      " for (const r of records) {",
      "+  if (!r.id) continue",
      " const age = daysSince(r.updated_at)",
      "+  if (due < 0) continue",
      " nudges.push({ id: c.id, email: c.email, due })",
      " }",
    ].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toEqual([
      ["hunk", "@@ -8,4 +8,6 @@ process_records.ts"],
      ["ctx", "for (const r of records) {"],
      ["add", "  if (!r.id) continue"],
      ["ctx", "const age = daysSince(r.updated_at)"],
      ["add", "  if (due < 0) continue"],
      ["ctx", "nudges.push({ id: c.id, email: c.email, due })"],
      ["ctx", "}"],
    ]);
  });

  it("parses multiple hunks, each starting its own hunk header row", () => {
    const raw = [
      "@@ -1,3 +1,4 @@ a.ts",
      " const a = 1",
      "+const b = 2",
      " const c = 3",
      "@@ -20,3 +21,3 @@ a.ts",
      " export function f() {",
      "-  return a",
      "+  return a + b",
      " }",
    ].join("\n");

    const rows = parseUnifiedDiff(raw);

    const hunkRows = rows.filter(([kind]) => kind === "hunk");
    expect(hunkRows).toEqual([
      ["hunk", "@@ -1,3 +1,4 @@ a.ts"],
      ["hunk", "@@ -20,3 +21,3 @@ a.ts"],
    ]);
    expect(rows).toEqual([
      ["hunk", "@@ -1,3 +1,4 @@ a.ts"],
      ["ctx", "const a = 1"],
      ["add", "const b = 2"],
      ["ctx", "const c = 3"],
      ["hunk", "@@ -20,3 +21,3 @@ a.ts"],
      ["ctx", "export function f() {"],
      ["del", "  return a"],
      ["add", "  return a + b"],
      ["ctx", "}"],
    ]);
  });

  it("parses a pure-addition hunk (no removed lines)", () => {
    const raw = ["@@ -22,5 +22,8 @@ save_invoice.ts", "  const id = invoice.external_id", "+  const idemKey = `inv:${id}`", "+  if (await seen(idemKey)) return", "  await db.insert('invoices', invoice)"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows.filter(([kind]) => kind === "del")).toEqual([]);
    expect(rows.filter(([kind]) => kind === "add")).toHaveLength(2);
    expect(rows[0]).toEqual(["hunk", "@@ -22,5 +22,8 @@ save_invoice.ts"]);
  });

  it("parses a pure-removal hunk (no added lines)", () => {
    const raw = ["@@ -10,4 +10,2 @@ rebuild_features.sql", "  -- rebuild feature table", "-  TRUNCATE warehouse.churn_features;", "-  VACUUM warehouse.churn_features;"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows.filter(([kind]) => kind === "add")).toEqual([]);
    expect(rows.filter(([kind]) => kind === "del")).toEqual([
      ["del", "  TRUNCATE warehouse.churn_features;"],
      ["del", "  VACUUM warehouse.churn_features;"],
    ]);
  });

  it("interleaves add/remove/context lines within a hunk in source order", () => {
    const raw = [
      "@@ -1,6 +1,6 @@ f.ts",
      " line1",
      "-line2",
      "+line2-fixed",
      " line3",
      "-line4",
      "+line4-fixed",
      " line5",
    ].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows.map(([kind]) => kind)).toEqual([
      "hunk",
      "ctx",
      "del",
      "add",
      "ctx",
      "del",
      "add",
      "ctx",
    ]);
  });

  it("drops the 'no newline at end of file' marker", () => {
    const raw = ["@@ -1,1 +1,1 @@ f.ts", "-old", "+new", "\\ No newline at end of file"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toEqual([
      ["hunk", "@@ -1,1 +1,1 @@ f.ts"],
      ["del", "old"],
      ["add", "new"],
    ]);
  });

  it("drops git-style --- / +++ file header lines preceding the first hunk", () => {
    const raw = ["--- a/f.ts", "+++ b/f.ts", "@@ -1,1 +1,1 @@", "-old", "+new"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toEqual([
      ["hunk", "@@ -1,1 +1,1 @@"],
      ["del", "old"],
      ["add", "new"],
    ]);
  });

  it("tolerates a trailing newline without emitting a spurious empty row", () => {
    const raw = "@@ -1,1 +1,1 @@ f.ts\n-old\n+new\n";
    const rows = parseUnifiedDiff(raw);
    expect(rows).toEqual([
      ["hunk", "@@ -1,1 +1,1 @@ f.ts"],
      ["del", "old"],
      ["add", "new"],
    ]);
  });

  // Regression: a removed/added line whose own content starts with "-- "/"++ "
  // (SQL comment, YAML "---" separator, etc.) must never be mistaken for a
  // `---`/`+++` git-style file header once we're inside hunk content — only
  // lines *before* the first `@@` header are file headers.
  it("preserves a removed line whose content starts with a SQL comment ('-- ...')", () => {
    const raw = [
      "@@ -10,4 +10,3 @@ rebuild_features.sql",
      " -- rebuild feature table from scratch",
      "-- rebuild feature table from scratch (dead comment)",
      " SELECT * FROM staging.features_v2;",
    ].join("\n");

    const rows = parseUnifiedDiff(raw);

    // The removal line on the wire is "-" (diff marker) + "- rebuild feature
    // table from scratch (dead comment)" (the SQL comment's own leading "-"),
    // i.e. "--- rebuild feature table from scratch (dead comment)" — this
    // must NOT be treated as a `---` file header and dropped.
    expect(rows).toContainEqual([
      "del",
      "- rebuild feature table from scratch (dead comment)",
    ]);
    expect(rows.some(([, text]) => text.includes("dead comment"))).toBe(true);
  });

  it("preserves an added line whose content starts with '++ ' (mirrors the '-- ' case for additions)", () => {
    const raw = [
      "@@ -1,3 +1,4 @@ f.ts",
      " const a = 1",
      "++ this looks like a file header but is added content",
      " const b = 2",
    ].join("\n");

    const rows = parseUnifiedDiff(raw);

    // Wire line is "+" (diff marker) + "++ this looks like a file header..."
    // = "+++ this looks like a file header...", which must NOT be treated as
    // a `+++` file header and dropped.
    expect(rows).toContainEqual([
      "add",
      "+ this looks like a file header but is added content",
    ]);
  });

  it("preserves a removed line whose content is exactly '--' (double-dash, no trailing text)", () => {
    const raw = ["@@ -1,2 +1,1 @@ f.ts", "---", " kept line"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toContainEqual(["del", "--"]);
  });

  it("still drops --- / +++ file header lines that precede the first hunk, even with this fix", () => {
    const raw = ["--- a/f.ts", "+++ b/f.ts", "@@ -1,1 +1,1 @@", "-old", "+new"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toEqual([
      ["hunk", "@@ -1,1 +1,1 @@"],
      ["del", "old"],
      ["add", "new"],
    ]);
  });

  it("parses a count-less hunk header ('@@ -1 +1 @@', single-line hunk)", () => {
    const raw = ["@@ -1 +1 @@ f.ts", "-old", "+new"].join("\n");

    const rows = parseUnifiedDiff(raw);

    expect(rows).toEqual([
      ["hunk", "@@ -1 +1 @@ f.ts"],
      ["del", "old"],
      ["add", "new"],
    ]);
  });
});
