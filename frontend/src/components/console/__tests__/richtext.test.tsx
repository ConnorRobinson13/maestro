/**
 * U-17 richtext renderer — expanded markdown subset (bold/italic/headings/
 * ordered lists) added after dogfooding hosted Claude, which emits richer
 * markdown than the original fenced/inline-code + bullets subset.
 *
 * SECURITY-CRITICAL: every new structural path must stay as inert as the old
 * ones — markdown markers choose the wrapping element, but the content is
 * always a React text node, so an HTML/script payload inside a bold run, a
 * heading, or a list item can NEVER become live DOM.
 */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { inlineNodes, parseRichBlocks, RichText } from "../richtext";

afterEach(() => cleanup());

describe("emphasis", () => {
  it("renders **bold** as <strong>", () => {
    render(<RichText text="the fix is **critical** now" />);
    const el = screen.getByText("critical");
    expect(el.tagName).toBe("STRONG");
  });

  it("renders *italic* as <em>", () => {
    render(<RichText text="this is *subtle* behavior" />);
    expect(screen.getByText("subtle").tagName).toBe("EM");
  });

  it("leaves underscore markers literal — snake_case and __dunders__ are NOT emphasis", () => {
    // Asterisk-only emphasis on purpose: this is a Python-fix domain, so
    // `user_id_field` / `__init__` must survive verbatim, never mangled.
    const { container } = render(<RichText text="patch user_id_field in __init__ and _private" />);
    expect(container.querySelector("em")).toBeNull();
    expect(container.querySelector("strong")).toBeNull();
    expect(container.textContent).toBe("patch user_id_field in __init__ and _private");
  });

  it("does NOT italicise prose arithmetic (space-flanked asterisks)", () => {
    const { container } = render(<RichText text="compute a * b * c here" />);
    expect(container.querySelector("em")).toBeNull();
    expect(container.textContent).toContain("a * b * c");
  });

  it("keeps inline `code` alongside bold", () => {
    render(<RichText text="set **`RSS_URL`** in config" />);
    const code = screen.getByText("RSS_URL");
    expect(code.tagName).toBe("CODE");
    // ...wrapped by the bold run.
    expect(code.closest("strong")).not.toBeNull();
  });
});

describe("headings", () => {
  it("renders # / ## / ### heading text", () => {
    render(<RichText text={"# Root cause\n## Details\n### Fix"} />);
    expect(screen.getByText("Root cause")).toBeInTheDocument();
    expect(screen.getByText("Details")).toBeInTheDocument();
    expect(screen.getByText("Fix")).toBeInTheDocument();
  });

  it("a bigger heading level renders larger than a smaller one", () => {
    const { container } = render(<RichText text={"# Big\n### Small"} />);
    const big = screen.getByText("Big");
    const small = screen.getByText("Small");
    expect(parseFloat(big.style.fontSize)).toBeGreaterThan(parseFloat(small.style.fontSize));
    expect(container).toBeTruthy();
  });
});

describe("ordered lists", () => {
  it("renders 1./2./3. as an <ol> with items", () => {
    const { container } = render(<RichText text={"Steps:\n1. read the source\n2. draft the fix\n3. apply"} />);
    const ol = container.querySelector("ol");
    expect(ol).not.toBeNull();
    const items = ol!.querySelectorAll("li");
    expect(items).toHaveLength(3);
    expect(items[1].textContent).toBe("draft the fix");
  });

  it("bullet and numbered lists in one reply stay separate", () => {
    const { container } = render(<RichText text={"- a\n- b\n1. one\n2. two"} />);
    expect(container.querySelectorAll("ul")).toHaveLength(1);
    expect(container.querySelectorAll("ol")).toHaveLength(1);
    expect(container.querySelector("ul")!.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("ol")!.querySelectorAll("li")).toHaveLength(2);
  });
});

describe("regression — original subset still works", () => {
  it("bullet lists and inline code", () => {
    const { container } = render(<RichText text={"Two:\n- the `URL` was empty\n- upstream 503"} />);
    expect(container.querySelectorAll("ul li")).toHaveLength(2);
    expect(screen.getByText("URL").tagName).toBe("CODE");
  });

  it("fenced code renders in a <pre>", () => {
    const { container } = render(<RichText text={"fix:\n```ts\nconst x = 1\n```"} />);
    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre!.textContent).toContain("const x = 1");
  });
});

// ---- complexity harness --------------------------------------------------- //
// What these guards protect is a COMPLEXITY property — the scans below must
// stay sub-quadratic in the length of attacker-controllable reply text — so
// that is what they measure. They used to assert a wall-clock ceiling instead,
// which made them a function of ambient machine load: they went red at 1.07s,
// 1.25s and 1.45s on branches that never touched richtext.tsx, and green in
// isolation every time (#165). Growth between two input sizes is the load-proof
// measurement, because a constant-factor slowdown inflates both sizes and
// cancels in the ratio.

/** Growth ceiling for a 4x bigger input: log-midway between linear (4x the
 * work) and quadratic (16x), so a healthy scan and a regressed one each sit a
 * clear factor of two away. Measured: ~4.2 healthy, ~15 quadratic. */
const MAX_GROWTH_PER_4X = 8;

/** The ratio only means something while the smaller measurement is clear of
 * timer resolution (~0.006ms here). Deliberately a floor near that resolution
 * rather than near today's readings (0.13ms fence, 6ms bold) — it exists to
 * catch a measurement that has decayed into quantization noise, not to fail on
 * a machine or an implementation that got faster. */
const MEASURABLE_MS = 0.02;

/** Repeating stops once this much wall clock has gone into a single guard. It
 * is a cap on REPEATS, not an assertion and not a timeout — it cannot cut a
 * call already in flight, so a genuinely quadratic scan still runs its large
 * input to completion once (seconds) before failing on the ratio.
 *
 * Sized well above the healthy guards (measured 258ms for bold, 8ms for fence,
 * all 7 reps) on purpose: if the cap engaged under load it would thin the
 * min-of-7 estimator down toward min-of-2 exactly when contention is what the
 * estimator is there to absorb. At 4s the bold guard would need ~15x slowdown
 * before it dropped a single rep, so in practice only a regression trips it. */
const BAIL_MS = 4000;

/** Assert that `work` stays sub-quadratic: run it on an input of size `n` and
 * on one of size `4n`, and require the runtime to grow by less than
 * {@link MAX_GROWTH_PER_4X}. Linear ≈ 4, quadratic ≈ 16.
 *
 * Two things make this survive a busy box where a single wall-clock sample did
 * not. Each size is timed as the FASTEST of several runs — contention only ever
 * ADDS time, so the minimum is the estimator noise cannot inflate. And the
 * sizes are interleaved run-by-run, so a sustained load episode is seen by both
 * measurements instead of landing on the larger one alone. */
function expectSubQuadratic(build: (size: number) => string, work: (input: string) => void, n: number) {
  const small = build(n);
  const large = build(n * 4);
  let bestSmall = Infinity;
  let bestLarge = Infinity;
  let spent = 0;
  for (let i = 0; i < 7 && spent < BAIL_MS; i++) {
    let t = performance.now();
    work(small);
    const smallMs = performance.now() - t;
    t = performance.now();
    work(large);
    const largeMs = performance.now() - t;
    bestSmall = Math.min(bestSmall, smallMs);
    bestLarge = Math.min(bestLarge, largeMs);
    spent += smallMs + largeMs;
  }
  expect(bestSmall).toBeGreaterThan(MEASURABLE_MS);
  expect(bestLarge / bestSmall).toBeLessThan(MAX_GROWTH_PER_4X);
}

describe("SECURITY — ReDoS resistance", () => {
  it("the inline bold scan stays sub-quadratic as the payload grows", () => {
    // Attacker-controllable reply text, all openers, none of which ever close
    // (every `**` is space-preceded). Without a bounded bold quantifier each
    // opener re-scans to end-of-line — O(n²), a render-thread freeze. The
    // {0,400} bound makes each opener's scan constant-width, i.e. linear.
    expectSubQuadratic(
      (size) => "**x ".repeat(size), // 5k → 20k openers, ~20KB → ~80KB
      (payload) => inlineNodes(payload, "k"),
      5000,
    );
  });

  it("many unclosed **bold** markers stay literal — nothing bolds", () => {
    const { container } = render(<RichText text={"**x ".repeat(2000)} />);
    expect(container.querySelector("strong")).toBeNull();
  });

  it("a bold run past the length bound is not matched — the bound that keeps the scan linear", () => {
    // The length bound (currently 400 chars) is the whole reason the bold scan
    // is linear, and it is directly observable: a run past it never becomes a
    // bold token. Drop the bound and this run bolds again — which is exactly
    // the quadratic regression. A deliberate change to the bound should update
    // the size here along with the reason.
    const huge = "x".repeat(2000);
    const { container } = render(<RichText text={`**${huge}**`} />);
    expect(container.querySelector("strong")).toBeNull();
    // The inner asterisk pair is still picked up as *italic* — equally inert,
    // and beside the point: what is pinned is that the BOLD run past the bound
    // is left alone, with every character preserved.
    expect(container.textContent).toContain(huge);
  });

  it("a bold run within the length bound still bolds", () => {
    // The other half of the pin above: the bound degrades long runs, it has not
    // quietly broken bold outright.
    const ordinary = "x".repeat(100);
    const { container } = render(<RichText text={`**${ordinary}**`} />);
    expect(container.querySelector("strong")!.textContent).toBe(ordinary);
  });

  it("the fence parse stays sub-quadratic on a pathological unterminated fence (F5)", () => {
    // The killer input is an unterminated fence with NO newline after ```:
    // the old FENCE_RE's greedy lang class ([^\n`]*) ate the whole line, then
    // backtracked one char at a time with the lazy body re-scanning to
    // end-of-input on every retry — O(n²) on attacker-controllable reply text
    // (reproduced: 130ms at 25k chars, 2070ms at 100k, quadratic scaling; the
    // indexOf scan does 200k in ~0.6ms). A NEWLINE-containing unterminated
    // fence was never quadratic (one linear failed scan), so this exact shape
    // is the regression pin.
    expectSubQuadratic(
      (size) => "```" + "x ".repeat(size), // 50k → 200k chars, one line, no closer
      (payload) => parseRichBlocks(payload),
      50000,
    );
  });

  it("a pathological unterminated fence stays ONE literal text block (F5)", () => {
    const payload = "```" + "x ".repeat(20000); // one line, no closing fence
    const blocks = parseRichBlocks(payload);
    // Never guessed into a code block — the whole tail stays literal text.
    expect(blocks).toHaveLength(1);
    expect(blocks[0].type).toBe("text");
    expect(blocks[0].body).toBe(payload);
  });

  it("a closed fence followed by an unterminated one: first parses, tail stays literal", () => {
    const blocks = parseRichBlocks("before\n```ts\nconst x = 1\n```\nafter\n```py\nno close");
    expect(blocks).toEqual([
      { type: "text", body: "before\n" },
      { type: "code", body: "const x = 1", lang: "ts" },
      { type: "text", body: "\nafter\n```py\nno close" },
    ]);
  });

  it("multiple closed fences still parse identically to the old regex", () => {
    const blocks = parseRichBlocks("a\n```\nplain\n```\nmid\n```python\ncode\n```\nz");
    expect(blocks).toEqual([
      { type: "text", body: "a\n" },
      { type: "code", body: "plain" },
      { type: "text", body: "\nmid\n" },
      { type: "code", body: "code", lang: "python" },
      { type: "text", body: "\nz" },
    ]);
  });
});

describe("SECURITY — every new path stays inert", () => {
  it("an HTML payload inside **bold** is literal text, never DOM", () => {
    const { container } = render(<RichText text={'the **<img src=x onerror="alert(1)">** payload'} />);
    expect(container.querySelector("img[src='x']")).toBeNull();
    // It's inside a <strong>, as text.
    const strong = container.querySelector("strong");
    expect(strong).not.toBeNull();
    expect(strong!.textContent).toBe('<img src=x onerror="alert(1)">');
  });

  it("an HTML payload inside a # heading is literal text", () => {
    const { container } = render(<RichText text={'# <script>alert(1)</script>'} />);
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText("<script>alert(1)</script>")).toBeInTheDocument();
  });

  it("an HTML payload inside an ordered-list item is literal text", () => {
    const { container } = render(<RichText text={'1. <img src=x onerror="alert(1)">'} />);
    expect(container.querySelector("img[src='x']")).toBeNull();
    expect(container.querySelector("ol li")!.textContent).toBe('<img src=x onerror="alert(1)">');
  });

  it("an HTML payload inside *italic* is literal text", () => {
    const { container } = render(<RichText text={'*<b>nope</b>*'} />);
    expect(container.querySelector("em > b")).toBeNull();
    expect(container.querySelector("em")!.textContent).toBe("<b>nope</b>");
  });
});
