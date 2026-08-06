"use client";

/**
 * Small UI primitives for the console.
 *
 * The design uses custom `style-hover` / `style-focus` attributes (a Claude
 * Design feature) that React inline styles can't express. These components
 * reproduce that behaviour with local hover/focus state, merging the extra
 * style object only while hovered/focused.
 */

import React, { useState } from "react";

type DivProps = React.HTMLAttributes<HTMLDivElement> & { hoverStyle?: React.CSSProperties };
type BtnProps = React.ButtonHTMLAttributes<HTMLButtonElement> & { hoverStyle?: React.CSSProperties };
type SpanProps = React.HTMLAttributes<HTMLSpanElement> & { hoverStyle?: React.CSSProperties };
type InputProps = React.InputHTMLAttributes<HTMLInputElement> & { focusStyle?: React.CSSProperties };

/** Expand a `border` shorthand into longhands. Call sites set a base
 * `border: "1px solid …"` and toggle only `borderColor` on hover/focus —
 * React warns when a rerender mixes the shorthand with a longhand. Expanding
 * on every render keeps the style object shorthand-free, so they never mix.
 * Longhands spread AFTER the expansion, so an explicit longhand still wins. */
function expandBorder(s: React.CSSProperties): React.CSSProperties {
  if (typeof s.border !== "string") return s;
  const m = /^(\S+)\s+(\S+)\s+(\S[\s\S]*)$/.exec(s.border.trim());
  if (!m) return s;
  const rest = { ...s };
  delete rest.border;
  return { borderWidth: m[1], borderStyle: m[2], borderColor: m[3], ...rest };
}

export function HoverButton({ hoverStyle, style, ...rest }: BtnProps) {
  const [h, setH] = useState(false);
  return (
    <button
      {...rest}
      style={expandBorder({ ...style, ...(h && !rest.disabled ? hoverStyle : undefined) })}
      onMouseEnter={() => setH(true)}
      onMouseLeave={() => setH(false)}
    />
  );
}

export function HoverDiv({ hoverStyle, style, ...rest }: DivProps) {
  const [h, setH] = useState(false);
  return (
    <div
      {...rest}
      style={{ ...style, ...(h ? hoverStyle : undefined) }}
      onMouseEnter={() => setH(true)}
      onMouseLeave={() => setH(false)}
    />
  );
}

export function HoverSpan({ hoverStyle, style, ...rest }: SpanProps) {
  const [h, setH] = useState(false);
  return (
    <span
      {...rest}
      style={{ ...style, ...(h ? hoverStyle : undefined) }}
      onMouseEnter={() => setH(true)}
      onMouseLeave={() => setH(false)}
    />
  );
}

export function FocusInput({ focusStyle, style, ...rest }: InputProps) {
  const [f, setF] = useState(false);
  return (
    <input
      {...rest}
      style={expandBorder({ ...style, ...(f ? focusStyle : undefined) })}
      onFocus={(e) => { setF(true); rest.onFocus?.(e); }}
      onBlur={(e) => { setF(false); rest.onBlur?.(e); }}
    />
  );
}

/** Inline icon — pass an SVG path `d`. */
export function Icon({ d, size = 16, stroke = "currentColor", width = 1.9, paths }: { d?: string; size?: number; stroke?: string; width?: number; paths?: string[] }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={stroke} strokeWidth={width} strokeLinecap="round" strokeLinejoin="round">
      {paths ? paths.map((p, i) => <path key={i} d={p} />) : <path d={d} />}
    </svg>
  );
}

/**
 * Ronin logomark — the real brand asset imported from the design project
 * (assets/ronin-logomark-transparent.png, served from /public/assets).
 * `width` sets the box width; `height` defaults to auto so the aspect ratio is
 * preserved (pass an explicit height for a fixed square box, e.g. the masthead).
 */
export function RoninMark({ width, height, style }: { width?: number; height?: number; style?: React.CSSProperties }) {
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src="/assets/ronin-logomark-transparent.png"
      alt="Ronin"
      style={{ width: width ?? "auto", height: height ?? "auto", objectFit: "contain", ...style }}
    />
  );
}

/** Masthead lockup: the white ("light") logo — white figure, red eyes, detail intact. */
export function RoninMarkWhite({ height = 40, style }: { height?: number; style?: React.CSSProperties }) {
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src="/assets/ronin-logomark-light.png"
      alt="Ronin"
      style={{ width: "auto", height, objectFit: "contain", ...style }}
    />
  );
}
