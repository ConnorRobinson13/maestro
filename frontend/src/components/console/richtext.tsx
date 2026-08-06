/**
 * Sanitized rich rendering for converse replies (U-17).
 *
 * SECURITY-CRITICAL: the reply text is influenced by attacker-controllable
 * content (failure messages, runnable source), so nothing here may open an
 * HTML-injection path. Everything renders through React TEXT nodes — no
 * dangerouslySetInnerHTML, no HTML parsing — so any markup in the reply
 * displays as literal text. Markdown markers are parsed only for STRUCTURE
 * (which node wraps which run); the content between them is always rendered as
 * React children, so an HTML/script payload inside `**…**`, `# …`, a list item,
 * etc. can never become live DOM. Fenced code reuses the U-07 diff tokenizer
 * (viewmodel.ts `srcLines`) to highlight code as colored text segments.
 *
 * Supported markdown subset (deliberately small — no heavy dependency):
 * fenced code blocks (```), `inline code`, **bold**, *italic*, `#`–`######`
 * headings, "-"/"*" bullet lists, and "1." ordered lists. Emphasis is
 * ASTERISK-ONLY on purpose: underscores are left literal so `snake_case` and
 * `__dunder__` identifiers (everywhere in this Python-fix domain) never get
 * mangled into emphasis. Everything else is plain text, line breaks kept.
 */

import React from "react";
import { srcLines } from "./viewmodel";

const MONO = "'JetBrains Mono', monospace";

export interface RichBlock {
  type: "code" | "text";
  body: string;
  lang?: string;
}

/** Split a reply into fenced-code and plain-text blocks. An unterminated
 * fence is left as literal text (safe, honest) rather than guessed at.
 *
 * Deliberately NOT a regex: on "```" followed by a long line with no newline
 * and no closer, the old `/```([^\n`]*)\n?([\s\S]*?)```/g` greedily ate the
 * line as lang, then backtracked one char at a time with the lazy body
 * re-scanning to end-of-input on every retry — O(n²) on attacker-controllable
 * reply text (measured 2.0s at 200k chars; quadratic scaling). This indexOf
 * scan is one forward pass: fence opener, then a lang run (chars that are
 * neither newline nor backtick, matching the regex's `[^\n`]*`), an optional
 * newline, then the next "```" closes the block. No closer anywhere ahead ⇒
 * no further match is possible, so the rest is one text block — same output
 * as the regex, linear time. */
export function parseRichBlocks(text: string): RichBlock[] {
  const blocks: RichBlock[] = [];
  let last = 0;
  for (;;) {
    const open = text.indexOf("```", last);
    if (open === -1) break;
    let langEnd = open + 3;
    while (langEnd < text.length && text[langEnd] !== "\n" && text[langEnd] !== "`") langEnd++;
    const bodyStart = text[langEnd] === "\n" ? langEnd + 1 : langEnd;
    const close = text.indexOf("```", bodyStart);
    if (close === -1) break; // unterminated — the tail stays literal text
    if (open > last) blocks.push({ type: "text", body: text.slice(last, open) });
    const lang = text.slice(open + 3, langEnd).trim();
    blocks.push({ type: "code", body: text.slice(bodyStart, close).replace(/\n$/, ""), ...(lang ? { lang } : {}) });
    last = close + 3;
  }
  if (last < text.length) blocks.push({ type: "text", body: text.slice(last) });
  return blocks;
}

// ---- inline spans -------------------------------------------------------- //
// Precedence: bold → code → italic. Bold is parsed FIRST so **`code`** wraps
// correctly; code contents are then literal; italic is the leaf. Each split
// regex has EXACTLY ONE capturing group wrapping the whole token (lookaheads
// are non-capturing), so a String.split puts tokens at odd indices. Inner
// classes exclude the delimiter and newline, keeping matching linear (no
// catastrophic backtracking) and stopping a span from swallowing past its
// close. Emphasis is asterisk-only and requires a non-space char adjacent to
// the markers, so prose arithmetic ("a * b") and `snake_case`/`__dunder__`
// identifiers never become emphasis.
// The bold inner class can't exclude `*` (bold may contain code/italic), so it
// is LENGTH-BOUNDED ({0,400}) to keep matching linear: without a bound, many
// unclosed `**` on one line scan to end-of-line each time — O(n²), a ReDoS on
// attacker-controllable reply text. A >400-char bold run is implausible and
// simply degrades to literal text. (CODE/ITALIC are already linear — their
// inner classes exclude their own delimiter.)
const CODE_SPLIT = /(`[^`\n]+`)/;
const BOLD_SPLIT = /(\*\*(?=\S)[^\n]{0,400}?\S\*\*)/;
const ITALIC_SPLIT = /(\*(?=\S)[^*\n]*?\S\*)/;

const codeStyle: React.CSSProperties = {
  fontFamily: MONO, fontSize: "0.92em", background: "#1C1C22",
  border: "1px solid #2A2A30", borderRadius: "4px", padding: "1px 5px",
};

/** Split `text` on `re` (one capture group), rendering matched tokens via
 * `onMatch` and recursing into plain runs via `onPlain`. */
function splitTokens(
  text: string,
  re: RegExp,
  keyBase: string,
  onMatch: (token: string, key: string) => React.ReactNode,
  onPlain: (plain: string, key: string) => React.ReactNode[],
): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  text.split(re).forEach((part, i) => {
    if (part === "") return;
    if (i % 2 === 1) out.push(onMatch(part, `${keyBase}-t${i}`));
    else out.push(...onPlain(part, `${keyBase}-p${i}`));
  });
  return out;
}

function italicNodes(text: string, keyBase: string): React.ReactNode[] {
  return splitTokens(
    text, ITALIC_SPLIT, keyBase,
    (tok, key) => <em key={key}>{tok.slice(1, -1)}</em>,
    (plain) => [plain],
  );
}

/** Code spans (contents literal), with italic in the surrounding runs. */
function codeNodes(text: string, keyBase: string): React.ReactNode[] {
  return splitTokens(
    text, CODE_SPLIT, keyBase,
    (tok, key) => <code key={key} style={codeStyle}>{tok.slice(1, -1)}</code>,
    (plain, key) => italicNodes(plain, key),
  );
}

/** Inline markdown inside one text run — bold (outermost), then code, then
 * italic. Everything stays a React text node; markers only choose the
 * wrapping element, so a markup payload between them can't become live DOM.
 *
 * Exported as a test seam for the ReDoS complexity guard in richtext.test.tsx:
 * that guard measures how the SCAN grows with input size, and going through a
 * full `render()` would drown the scan in React/jsdom work (which is what made
 * the old wall-clock version of that test load-sensitive). */
export function inlineNodes(text: string, keyBase: string): React.ReactNode[] {
  return splitTokens(
    text, BOLD_SPLIT, keyBase,
    (tok, key) => (
      <strong key={key} style={{ fontWeight: 600, color: "#EFEFEF" }}>
        {codeNodes(tok.slice(2, -2), `${key}-c`)}
      </strong>
    ),
    (plain, key) => codeNodes(plain, key),
  );
}

// ---- block structure ----------------------------------------------------- //
const BULLET_RE = /^\s*[-*]\s+/;
const ORDERED_RE = /^\s*\d+\.\s+/;
const HEADING_RE = /^(#{1,6})\s+(.+)$/;

function headingStyle(level: number): React.CSSProperties {
  return {
    margin: level <= 2 ? "10px 0 4px" : "7px 0 3px",
    fontWeight: 600,
    color: "#EFEFEF",
    fontSize: level === 1 ? "16px" : level === 2 ? "14.5px" : "13px",
    lineHeight: 1.3,
  };
}

interface PendingList { ordered: boolean; items: string[] }

function textBlockNodes(body: string, keyBase: string): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  const lines = body.split("\n");
  let list: PendingList | null = null;

  const flush = (key: string) => {
    if (!list || list.items.length === 0) { list = null; return; }
    const { ordered, items } = list;
    list = null;
    const style: React.CSSProperties = {
      margin: "4px 0", paddingLeft: "22px", display: "flex",
      flexDirection: "column", gap: "3px",
      listStyle: ordered ? "decimal" : "disc",
    };
    const children = items.map((it, j) => <li key={j}>{inlineNodes(it, `${key}-${j}`)}</li>);
    out.push(React.createElement(ordered ? "ol" : "ul", { key, style }, children));
  };

  lines.forEach((line, i) => {
    if (BULLET_RE.test(line)) {
      if (list?.ordered) flush(`${keyBase}-l${i}`);
      if (!list) list = { ordered: false, items: [] };
      list.items.push(line.replace(BULLET_RE, ""));
      return;
    }
    if (ORDERED_RE.test(line)) {
      if (list && !list.ordered) flush(`${keyBase}-l${i}`);
      if (!list) list = { ordered: true, items: [] };
      list.items.push(line.replace(ORDERED_RE, ""));
      return;
    }
    flush(`${keyBase}-l${i}`);
    const heading = line.match(HEADING_RE);
    if (heading) {
      const level = heading[1].length;
      out.push(
        <div key={`${keyBase}-h${i}`} style={headingStyle(level)}>
          {inlineNodes(heading[2], `${keyBase}-h${i}`)}
        </div>,
      );
      return;
    }
    if (line.trim() === "") return; // blank line = paragraph gap (via div margins)
    out.push(
      <div key={`${keyBase}-p${i}`} style={{ margin: "2px 0" }}>
        {inlineNodes(line, `${keyBase}-p${i}`)}
      </div>,
    );
  });
  flush(`${keyBase}-lend`);
  return out;
}

/** One fenced block — highlighted as TEXT segments, never parsed as HTML.
 * Scrolls in both axes so a huge reply can't blow the chat layout up. */
function CodeBlock({ body }: { body: string }) {
  return (
    <pre
      style={{ margin: "6px 0", padding: "10px 12px", background: "#0D0D0F", border: "1px solid #24242B", borderRadius: "7px", overflowX: "auto", maxHeight: "260px", overflowY: "auto" }}
    >
      {srcLines(body).map((l, i) => (
        <div key={i} style={{ fontFamily: MONO, fontSize: "12px", lineHeight: 1.55, whiteSpace: "pre" }}>
          {l.segs.length === 0 ? " " : l.segs.map((s, j) => (
            <span key={j} style={{ color: s.color }}>{s.v}</span>
          ))}
        </div>
      ))}
    </pre>
  );
}

/** Sanitized rich renderer for an agent reply. */
export function RichText({ text }: { text: string }) {
  const blocks = parseRichBlocks(text);
  return (
    <>
      {blocks.map((b, i) =>
        b.type === "code" ? (
          <CodeBlock key={i} body={b.body} />
        ) : (
          <React.Fragment key={i}>{textBlockNodes(b.body, `b${i}`)}</React.Fragment>
        ),
      )}
    </>
  );
}
