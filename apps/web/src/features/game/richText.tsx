import type { ReactNode } from "react";

/**
 * Markdown emphasis the model sometimes writes in story text: **重点** or __重点__ (bold) and
 * *语气* (italic). A marker with nothing to close it stays as typed. Built from React elements,
 * never raw HTML, so story text cannot inject markup.
 */
const EMPHASIS = /\*\*(.+?)\*\*|__(.+?)__|\*(?![\s*])(.+?)(?<![\s*])\*/g;

export function renderInline(text: string, key = "em"): ReactNode[] {
  const parts: ReactNode[] = [];
  let last = 0;
  let index = 0;
  for (const match of text.matchAll(EMPHASIS)) {
    const start = match.index ?? 0;
    if (start > last) parts.push(text.slice(last, start));
    const partKey = `${key}-${index++}`;
    const bold = match[1] ?? match[2];
    parts.push(bold !== undefined
      ? <strong key={partKey}>{renderInline(bold, partKey)}</strong>
      : <em key={partKey}>{match[3]}</em>);
    last = start + match[0].length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}
