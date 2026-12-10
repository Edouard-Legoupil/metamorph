/**
 * Line diff for card history.
 *
 * A card section is prose, and the useful question after a regeneration is
 * "what text actually changed", not "which version number moved". A longest
 * common subsequence over lines answers that without a dependency: the inputs
 * are a few hundred lines at most, so O(n·m) is irrelevant here.
 *
 * Lines are sentences rather than newlines where the text has no paragraph
 * breaks, because a generator rewrites whole sentences: diffing on wrapped
 * lines would mark every line as changed.
 */

export type DiffOp = "same" | "added" | "removed";

export interface DiffLine {
  op: DiffOp;
  text: string;
}

function toLines(text: string): string[] {
  const normalised = (text || "").replace(/\r\n/g, "\n").trim();
  if (!normalised) return [];
  // Split on paragraphs first; if the section is a single block of prose, split
  // on sentence boundaries so a rewrite shows sentence-level changes.
  const blocks = normalised.split(/\n+/).filter((line) => line.trim().length > 0);
  if (blocks.length > 1) return blocks.map((line) => line.trim());
  return normalised
    .split(/(?<=[.!?])\s+/)
    .map((line) => line.trim())
    .filter(Boolean);
}

export function diffLines(before: string, after: string): DiffLine[] {
  const a = toLines(before);
  const b = toLines(after);

  // Standard LCS table over trimmed lines.
  const rows = a.length + 1;
  const cols = b.length + 1;
  const table: number[][] = Array.from({ length: rows }, () => new Array<number>(cols).fill(0));

  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      table[i][j] =
        a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }

  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      out.push({ op: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (table[i + 1][j] >= table[i][j + 1]) {
      out.push({ op: "removed", text: a[i] });
      i += 1;
    } else {
      out.push({ op: "added", text: b[j] });
      j += 1;
    }
  }
  while (i < a.length) {
    out.push({ op: "removed", text: a[i] });
    i += 1;
  }
  while (j < b.length) {
    out.push({ op: "added", text: b[j] });
    j += 1;
  }
  return out;
}

export function diffStats(lines: DiffLine[]): { added: number; removed: number } {
  return {
    added: lines.filter((line) => line.op === "added").length,
    removed: lines.filter((line) => line.op === "removed").length,
  };
}

/** Section keys whose text differs between two section maps. */
export function changedSectionKeys(
  before: Record<string, { content?: string }> | undefined,
  after: Record<string, { content?: string }> | undefined
): string[] {
  const keys = new Set([...Object.keys(before || {}), ...Object.keys(after || {})]);
  const changed: string[] = [];
  keys.forEach((key) => {
    const left = (before?.[key]?.content || "").trim();
    const right = (after?.[key]?.content || "").trim();
    if (left !== right) changed.push(key);
  });
  return changed;
}
