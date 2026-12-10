/**
 * Candidate-table ordering, kept out of the component so it can be tested.
 *
 * Two behaviours here have bitten this kind of screen before:
 *
 * * **Sorting must not mutate the array.** `documents` is React state; sorting
 *   it in place reorders state a later render depends on, and the bug shows up
 *   as rows appearing to "stick" to a position.
 * * **An empty date is not the oldest date.** Sorting newest-first put
 *   undated candidates at the top, where a curator reads them as the most
 *   recent — the opposite of what is known about them.
 */

export type SortKey =
  | "title"
  | "type"
  | "status"
  | "publication_date"
  | "discovered_at";

export interface SortableRow {
  title?: string | null;
  content_type?: string | null;
  status?: string | null;
  publication_date?: string | null;
  discovered_at?: string | null;
}

/**
 * A short, human label for a content type.
 *
 * A curator deciding what to keep cares that a candidate is a 40-page PDF
 * rather than a 2 KB landing page. The raw MIME string says that badly
 * ("application/vnd.openxmlformats-officedocument.wordprocessingml.document").
 */
export function typeLabel(contentType: string | null | undefined): string {
  const value = (contentType || "").toLowerCase();
  if (!value) return "unknown";
  if (value.includes("pdf")) return "PDF";
  if (value.includes("wordprocessing") || value.includes("msword")) return "Word";
  if (value.includes("csv")) return "CSV";
  if (value.includes("spreadsheet") || value.includes("excel")) return "Excel";
  if (value.includes("presentation") || value.includes("powerpoint")) return "PowerPoint";
  if (value.includes("epub")) return "EPUB";
  if (value.includes("rtf")) return "RTF";
  if (value.includes("json")) return "JSON";
  if (value.includes("xml")) return "XML";
  if (value.includes("text/plain") || value.includes("markdown")) return "Text";
  if (value.includes("html")) return "HTML";
  return value.split(";")[0].replace("application/", "").slice(0, 18) || "unknown";
}

function sortValue(row: SortableRow, key: SortKey): string {
  switch (key) {
    case "title":
      return row.title || "";
    case "type":
      return typeLabel(row.content_type);
    case "status":
      return row.status || "";
    case "publication_date":
      return row.publication_date || "";
    case "discovered_at":
    default:
      return row.discovered_at || "";
  }
}

/**
 * A sorted copy. Rows with no value for the sort column always sort last,
 * whatever the direction, because "unknown" carries no ordering information.
 */
export function sortRows<T extends SortableRow>(
  rows: T[],
  key: SortKey,
  dir: "asc" | "desc"
): T[] {
  const direction = dir === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const av = sortValue(a, key);
    const bv = sortValue(b, key);
    if (!av && !bv) return 0;
    if (!av) return 1;
    if (!bv) return -1;
    return av.localeCompare(bv, undefined, { numeric: true }) * direction;
  });
}

/** The first direction a person expects when they click a column. */
export function initialDirection(key: SortKey): "asc" | "desc" {
  return key === "title" || key === "type" || key === "status" ? "asc" : "desc";
}
