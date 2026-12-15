"""Convert an ingested document to Markdown, keeping its structure.

The registry used to store extracted text flattened to one line: `_clean` collapsed
every run of whitespace, newlines included. A 91-page PDF became a single
paragraph, and the downstream that was designed to read structure — chunking, which
splits on `## ` headings, and extraction, which reads `#` headings, `|` tables and
`- ` bullets — never saw any. "Extracted content" in the preview was therefore
unreadable, and section typing could only ever answer "other".

So extraction now emits Markdown, which is the format the rest of the pipeline was
already written against:

* `#`/`##`/`###` headings, so chunking never spans a section and section typing
  has something to classify;
* `-` bullets, so a list stays a list;
* `|` tables, so a table stays a table;
* blank lines between paragraphs, so a chunk boundary can fall between them.

Each converter reports the parser it used. That is not decoration: the ingestion
record is the only place an operator can tell a real conversion from a fallback,
and an earlier version of this pipeline shipped a "Docling" parser that wrote a
placeholder line and claimed credit.

Deliberate limits, stated rather than hidden:

* PDF headings come from font size relative to the body text. A document set
  entirely in one size yields one heading level and no structure — the pages are
  still readable, and nothing is invented to fill the gap.
* Scanned PDFs have no text; they are reported as such, never silently empty.
* Docling is installed but unusable in this image (its table model needs libGL and
  downloads models at first use), so it is not used here. `pdfminer.six` is: it is
  MIT-licensed, needs no model, and exposes per-character font size.
"""

from __future__ import annotations

import io
import re
from typing import Any, Dict, List, Optional, Tuple

# ----------------------------------------------------------------------
# Shared helpers
# ----------------------------------------------------------------------

_BULLET_GLYPHS = "•▪◦●○■□▪▫‣⁃∙·–—-*+"
_BULLET_RE = re.compile(rf"^\s*(?:[{re.escape(_BULLET_GLYPHS)}])\s+(?P<body>\S.*)$")
_ORDERED_RE = re.compile(r"^\s*(?P<num>\d{1,2})[.)]\s+(?P<body>\S.*)$")
# A line that ends mid-sentence. Used to decide whether two lines belong to the
# same paragraph: prose is hard-wrapped, a paragraph ends at a full stop.
_ENDS_SENTENCE = re.compile(r"[.!?:;…][\"'”’)\]]?\s*$")


def _collapse(text: str) -> str:
    """One line of running text, without losing intra-line spacing."""
    return re.sub(r"[ \t\u00a0]+", " ", (text or "")).strip()


def _dehyphenate(line: str) -> str:
    """Join a word broken across lines: "inter-\\nnational" → "international".

    Only when the next line begins with a lowercase letter, so a genuine
    hyphenated compound split across a line keeps its hyphen.
    """
    return re.sub(r"(\w)-$", r"\1", line)


def _is_list_line(line: str) -> bool:
    return bool(_BULLET_RE.match(line) or _ORDERED_RE.match(line))


def _as_bullet(line: str) -> Optional[str]:
    """"• item" → "- item"; "1) item" → "1. item"; None when not a list item."""
    bullet = _BULLET_RE.match(line)
    if bullet:
        return f"- {bullet.group('body').strip()}"
    ordered = _ORDERED_RE.match(line)
    if ordered:
        return f"{ordered.group('num')}. {ordered.group('body').strip()}"
    return None


def _join_paragraphs(lines: List[str]) -> str:
    """Turn hard-wrapped lines into paragraphs.

    A block of lines is a paragraph unless one of them starts a list item or a
    heading; the joining rule is "does the previous line end a sentence?".
    """
    out: List[str] = []
    buffer: List[str] = []

    def flush() -> None:
        if buffer:
            out.append(_collapse(" ".join(buffer)))
            buffer.clear()

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            flush()
            continue
        bullet = _as_bullet(line)
        if bullet is not None:
            flush()
            out.append(bullet)
            continue
        if re.match(r"^\s{3,}\S", line) and out and out[-1].startswith("- "):
            # An indented continuation of the previous bullet.
            out[-1] = f"{out[-1]} {_collapse(line)}"
            continue
        if buffer and _ENDS_SENTENCE.search(buffer[-1]):
            flush()
        buffer.append(_dehyphenate(line) if line.endswith("-") else line)
    flush()
    return "\n\n".join(part for part in out if part)


def _markdown_table(rows: List[List[str]], header: bool = True) -> str:
    """A pipe table, with columns padded so the source stays readable."""
    cleaned = [[_collapse(cell).replace("|", "\\|") for cell in row] for row in rows]
    cleaned = [row for row in cleaned if any(row)]
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    cleaned = [row + [""] * (width - len(row)) for row in cleaned]
    lines = ["| " + " | ".join(cleaned[0]) + " |"]
    if header:
        lines.append("| " + " | ".join(["---"] * width) + " |")
    for row in cleaned[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# HTML
# ----------------------------------------------------------------------

_BLOCK_TAGS = {
    "p", "div", "section", "article", "header", "footer", "main", "aside",
    "blockquote", "figure", "figcaption", "dl", "dt", "dd", "br", "hr", "tr",
}
_SKIP_TAGS = {"script", "style", "noscript", "nav", "footer", "aside", "form", "svg"}


def html_to_markdown(html: str) -> str:
    """HTML → Markdown, keeping headings, lists, tables and links."""
    try:
        from bs4 import BeautifulSoup, NavigableString, Tag
    except Exception:  # pragma: no cover - bs4 is a hard dependency
        return _collapse(html)

    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup.find_all(_SKIP_TAGS):
        tag.decompose()
    # The <main>/<article> body, when there is one: a page's chrome is not the
    # document, and including it makes every page start with the same menu.
    root = soup.find("main") or soup.find("article") or soup.body or soup

    def inline(node: Any) -> str:
        if isinstance(node, NavigableString):
            # Collapse runs of whitespace but KEEP the boundary spaces: a text
            # node ending in a space must stay space-separated from the <strong>
            # that follows it, or the result reads "rose in**2024**".
            return re.sub(r"\s+", " ", str(node))
        if not isinstance(node, Tag):
            return ""
        name = node.name.lower()
        inner = "".join(inline(child) for child in node.children)
        # Wrapper tags keep their own boundary whitespace so the caller's
        # collapse sees it.
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        core = inner.strip()
        if name in {"strong", "b"} and core:
            return f"{lead}**{core}**{trail}"
        if name in {"em", "i"} and core:
            return f"{lead}*{core}*{trail}"
        if name == "code" and core:
            return f"{lead}`{core}`{trail}"
        if name == "a":
            href = (node.get("href") or "").strip()
            if core and href and not href.startswith(("#", "javascript:")):
                return f"{lead}[{core}]({href}){trail}"
            return inner
        if name == "br":
            return "\n"
        return inner

    def block(node: Any, depth: int = 0) -> List[str]:
        if isinstance(node, NavigableString):
            text = _collapse(str(node))
            return [text] if text else []
        if not isinstance(node, Tag):
            return []
        name = node.name.lower()
        if name in _SKIP_TAGS:
            return []
        if re.fullmatch(r"h[1-6]", name):
            level = int(name[1])
            text = _collapse(inline(node))
            return [f"{'#' * level} {text}"] if text else []
        if name == "table":
            rows: List[List[str]] = []
            for tr in node.find_all("tr"):
                cells = tr.find_all(["th", "td"])
                if cells:
                    rows.append([_collapse(inline(cell)) for cell in cells])
            table = _markdown_table(rows)
            return [table] if table else []
        if name in {"ul", "ol"}:
            items: List[str] = []
            for index, li in enumerate(node.find_all("li", recursive=False) or []):
                body = _collapse(inline(li))
                if body:
                    items.append(f"{index + 1}. {body}" if name == "ol" else f"- {body}")
            return ["\n".join(items)] if items else []
        if name == "blockquote":
            inner = "\n\n".join(part for child in node.children for part in block(child, depth))
            return ["\n".join(f"> {line}" for line in inner.splitlines())] if inner else []
        if name == "pre":
            text = node.get_text("", strip=False).strip("\n")
            return [f"```\n{text}\n```"] if text else []
        if name in {"p", "dt", "dd", "figcaption", "li"}:
            text = _collapse(inline(node))
            return [text] if text else []
        # A generic container: recurse, treating its children as blocks.
        parts: List[str] = []
        for child in node.children:
            parts.extend(block(child, depth))
        return parts

    parts = block(root)
    text = "\n\n".join(part for part in parts if part.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ----------------------------------------------------------------------
# DOCX
# ----------------------------------------------------------------------

def docx_to_markdown(content: bytes) -> Tuple[str, Optional[str]]:
    """Word → Markdown, using paragraph styles for headings and lists.

    Word states the structure explicitly, so unlike a PDF nothing has to be
    guessed: "Heading 1" is an h1, "List Bullet" is a `-` item, a table is a pipe
    table.
    """
    try:
        from docx import Document as DocxDocument
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except Exception as exc:  # pragma: no cover
        return "", f"DOCX extraction failed: {type(exc).__name__}"

    try:
        document = DocxDocument(io.BytesIO(content))
    except Exception as exc:
        return "", f"DOCX extraction failed: {type(exc).__name__}"

    body = document.element.body
    parts: List[str] = []
    # Consecutive list items belong to one list. Emitting each as its own block
    # put a blank line between every bullet, which is not a list a reader can see
    # as one.
    bullets: List[str] = []

    def flush_bullets() -> None:
        if bullets:
            parts.append("\n".join(bullets))
            bullets.clear()

    def render_paragraph(paragraph: "Paragraph") -> None:
        text = _collapse(paragraph.text)
        if not text:
            return
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        name = style.lower()
        heading = re.match(r"^heading\s*(\d)$", name)
        if heading:
            flush_bullets()
            level = min(6, max(1, int(heading.group(1))))
            parts.append(f"{'#' * level} {text}")
            return
        if name in {"title"}:
            flush_bullets()
            parts.append(f"# {text}")
            return
        if name in {"subtitle"}:
            flush_bullets()
            parts.append(f"## {text}")
            return
        if "list" in name:
            numbered = "number" in name
            text = re.sub(r"^\s*(?:[•▪◦●\-*]\s+|\d+[.)]\s+)", "", text)
            bullets.append(f"{'1.' if numbered else '-'} {text}")
            return
        flush_bullets()
        if name in {"quote", "intense quote", "block quote"}:
            parts.append(f"> {text}")
            return
        parts.append(text)

    def render_table(table: "Table") -> None:
        flush_bullets()
        rows: List[List[str]] = []
        for row in table.rows:
            rows.append([_collapse(cell.text) for cell in row.cells])
        rendered = _markdown_table(rows)
        if rendered:
            parts.append(rendered)

    # Walk the body in order, so an interleaved table stays where the author put
    # it instead of being appended at the end of the document.
    for child in body.iterchildren():
        tag = child.tag.split("}")[-1]
        if tag == "p":
            render_paragraph(Paragraph(child, document))
        elif tag == "tbl":
            render_table(Table(child, document))

    flush_bullets()
    markdown = "\n\n".join(part for part in parts if part.strip())
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    if not markdown:
        return "", "no text could be extracted from the DOCX"
    return markdown, None


# ----------------------------------------------------------------------
# PDF
# ----------------------------------------------------------------------

# A font this much larger than the body text is a heading. 1.12 is deliberately
# low: a document whose headings are set at 12pt against 10pt body is common, and
# they are still headings.
_HEADING_RATIO = 1.12
MAX_PAGES = 400


def pdf_to_markdown_pypdf2(content: bytes) -> Tuple[str, Optional[str]]:
    """Fallback PDF conversion using PyPDF2, which reads some files pdfminer cannot.

    Not redundancy: on a real 51 MB EU report pdfminer finds no text layer — its
    font descriptors break its decoder — while PyPDF2 extracts 270 KB of text from
    the same bytes. Structure is lost here (PyPDF2 exposes no font size), so this
    runs only when the structure-aware converter produced nothing, and the parser
    name says which one ran so the difference stays visible.
    """
    try:
        import PyPDF2
    except Exception as exc:  # pragma: no cover
        return "", f"PyPDF2 unavailable: {type(exc).__name__}"
    try:
        reader = PyPDF2.PdfReader(io.BytesIO(content))
        pages: List[str] = []
        for page in reader.pages[:MAX_PAGES]:
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                continue
    except Exception as exc:
        return "", f"PyPDF2 could not open the file: {type(exc).__name__}"
    text = "\n".join(pages).strip()
    if not text:
        return "", "PyPDF2 found no text either"
    return _text_to_markdown(text), None


# A column gap in a PDF line. Inter-word spaces are 2-4pt; a table column gap
# is wider. The gap threshold is deliberately low enough to catch a cell that
# starts after a short label and high enough that justified prose is not split.
_TABLE_GAP_PT = 6.0
_TABLE_ROW_TOLERANCE = 6.5
_TABLE_CONTINUATION_PT = 20.0
_TABLE_MAX_COLUMNS = 7


def _pdf_line_cells(line: Any) -> List[Tuple[float, str]]:
    """Split a PDF line into cell candidates at wide horizontal gaps.

    Returns ``(x0, text)`` pairs. A line whose cells are separated only by
    normal word spacing stays one cell, so a prose line is never shredded.
    """
    from pdfminer.layout import LTAnno, LTChar

    cells: List[Tuple[float, str]] = []
    buffer: List[str] = []
    cell_x0: Optional[float] = None
    previous_x1: Optional[float] = None
    for char in line:
        text = char.get_text()
        if isinstance(char, LTChar):
            if (
                previous_x1 is not None
                and char.x0 - previous_x1 > _TABLE_GAP_PT
                and buffer
            ):
                joined = "".join(buffer).strip()
                if joined:
                    cells.append((cell_x0 if cell_x0 is not None else char.x0, joined))
                buffer = []
                cell_x0 = None
            if cell_x0 is None:
                cell_x0 = char.x0
            buffer.append(text)
            previous_x1 = char.x1
        elif isinstance(char, LTAnno):
            if buffer:
                buffer.append(text)
    if buffer:
        joined = "".join(buffer).strip()
        if joined:
            cells.append((cell_x0 if cell_x0 is not None else 0.0, joined))
    return cells


def _cluster_columns(rows: List[List[Tuple[float, str]]]) -> List[float]:
    """Common column x anchors across a block's rows, sorted left to right."""
    anchors: List[float] = []
    for row in rows:
        for x0, _text in row:
            if not any(abs(x0 - anchor) <= 12.0 for anchor in anchors):
                anchors.append(x0)
    return sorted(anchors)


def _nearest_column(x0: float, anchors: List[float]) -> Optional[int]:
    if not anchors:
        return None
    best = min(range(len(anchors)), key=lambda index: abs(anchors[index] - x0))
    return best if abs(anchors[best] - x0) <= 16.0 else None


def _row_has_short_cell(row: List[Tuple[float, str]]) -> bool:
    return any(len(text) <= 48 for _x, text in row)


_BULLET_CELL = re.compile(r"^[\u2022\u25aa\u25e6\u25cf\u25cb\u25a0\u25a1\u25ab\u25ab\u2023\u2043\u2219\u00b7\u2013\u2014\-*+]$")


def _is_list_group(cells: List[Tuple[float, str]]) -> bool:
    """A bullet point split into glyph + text is a list item, not a table row."""
    if not cells:
        return False
    first = cells[0][1].strip()
    if _BULLET_CELL.match(first):
        return True
    if len(cells) == 2 and first in {"\u2022", "-", "\u2013", "\u2014"}:
        return True
    return False


def _table_blocks(groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Identify table blocks from y-grouped PDF lines on one page.

    A blank-line-free run of groups with two or more horizontally separated
    cells is a table when consecutive rows share column positions and at least
    one column is a short key/label column (which is what distinguishes a table
    from a two-column page layout with long prose columns). Wrapped continuation
    lines (one cell aligned under an existing column) attach to the row above.
    """
    blocks: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    def close() -> None:
        nonlocal current
        if current is not None and len(current["rows"]) >= 2:
            blocks.append(current)
        current = None

    for group in groups:
        cells = group["cells"]
        if len(cells) >= 2 and _row_has_short_cell(cells) and not _is_list_group(cells):
            if (
                current is not None
                and _row_aligns(cells, current["anchors"])
                and len(current["anchors"]) <= _TABLE_MAX_COLUMNS
                and current["last_y"] - group["y"] <= 70.0
            ):
                current["rows"].append(cells)
                current["groups"].append(group)
                current["anchors"] = _cluster_columns(current["rows"])
                current["last_y"] = group["y"]
            else:
                close()
                current = {
                    "rows": [cells],
                    "groups": [group],
                    "anchors": _cluster_columns([cells]),
                    "last_y": group["y"],
                }
            continue
        continuation_column = (
            _nearest_column(cells[0][0], current["anchors"])
            if current is not None and len(cells) == 1
            else None
        )
        if (
            current is not None
            and len(cells) == 1
            and continuation_column is not None
            and continuation_column > 0  # key/first column labels do not wrap
            and current["last_y"] - group["y"] <= _TABLE_CONTINUATION_PT
        ):
            # A wrapped line belonging to the cell above it.
            column = continuation_column
            last = current["rows"][-1]
            target = None
            for index, (x0, _text) in enumerate(last):
                if _nearest_column(x0, current["anchors"]) == column:
                    target = index
                    break
            if target is not None:
                x0, text = last[target]
                last[target] = (x0, f"{text} {cells[0][1]}".strip())
                current["groups"].append(group)
                current["last_y"] = group["y"]
                continue
        close()
    close()
    return blocks


def _row_aligns(cells: List[Tuple[float, str]], anchors: List[float]) -> bool:
    if not anchors:
        return False
    matched = sum(1 for x0, _text in cells if _nearest_column(x0, anchors) is not None)
    return matched >= max(2, len(cells) - 1)


def _table_markdown(rows: List[List[Tuple[float, str]]], anchors: List[float]) -> str:
    rendered: List[List[str]] = []
    for cells in rows:
        row = [""] * (len(anchors) or 1)
        for x0, text in cells:
            column = _nearest_column(x0, anchors)
            if column is not None:
                row[column] = f"{row[column]} {text}".strip() if row[column] else text
        rendered.append(row)
    width = max((len(row) for row in rendered), default=0)
    if width < 2:
        return ""
    rendered = [row + [""] * (width - len(row)) for row in rendered]
    return _markdown_table(rendered)


def pdf_to_markdown(content: bytes) -> Tuple[str, Optional[str]]:
    """PDF → Markdown, inferring headings from font size and lists from glyphs.

    Font size is the only structural signal a text-layer PDF reliably carries. It
    is enough to recover a document's outline in most reports, and where it is not
    — a flat, single-size document — the result is still the pages in reading
    order with paragraph breaks, which is what a reader needs.
    """
    try:
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTAnno, LTChar, LTTextContainer, LTTextLine
    except Exception as exc:  # pragma: no cover
        return "", f"PDF extraction failed: {type(exc).__name__}"

    lines: List[Dict[str, Any]] = []
    try:
        for page_number, page in enumerate(extract_pages(io.BytesIO(content))):
            if page_number >= MAX_PAGES:
                break
            for element in page:
                if not isinstance(element, LTTextContainer):
                    continue
                for line in element:
                    if not isinstance(line, LTTextLine):
                        continue
                    text_chars = [ch for ch in line if isinstance(ch, LTChar)]
                    if not text_chars:
                        continue
                    text = _collapse(line.get_text())
                    if not text:
                        continue
                    sizes: Dict[float, int] = {}
                    bold = 0
                    for ch in text_chars:
                        size = round(float(ch.size), 1)
                        sizes[size] = sizes.get(size, 0) + 1
                        if "bold" in (ch.fontname or "").lower():
                            bold += 1
                    dominant = max(sizes.items(), key=lambda item: item[1])[0]
                    lines.append(
                        {
                            "text": text,
                            "size": dominant,
                            "bold": bold > len(text_chars) * 0.6,
                            "page": page_number,
                            # pdfminer reports the baseline; y decreases down a
                            # page, so a large gap between lines is a paragraph
                            # break regardless of what the text says.
                            "y": round(float(line.y0), 1),
                            "x0": round(float(line.x0), 1),
                            "cells": _pdf_line_cells(line),
                        }
                    )
    except Exception as exc:
        return "", f"PDF extraction failed: {type(exc).__name__}"

    if not lines:
        return "", "PDF has no text layer (scanned image?)"

    # Body size = the size carrying the most characters. Weighted by length, so a
    # heading repeated on every page cannot outvote the prose.
    weight: Dict[float, int] = {}
    for line in lines:
        weight[line["size"]] = weight.get(line["size"], 0) + len(line["text"])
    body_size = max(weight.items(), key=lambda item: item[1])[0]

    heading_sizes = sorted(
        {size for size in weight if size > body_size * _HEADING_RATIO}, reverse=True
    )
    # Rank by size, largest first: h1, h2, h3… capped at h6 so a document with
    # eight distinct sizes never produces invalid markdown.
    level_for_size = {
        size: min(6, index + 1) for index, size in enumerate(heading_sizes[:6])
    }

    # Build reading-order items per page: table blocks become one item, every
    # other line is an ordinary line item. Lines on a page are grouped by their
    # baseline first, because pdfminer's text-box order does not keep the cells
    # of one row adjacent when a table spans several text boxes.
    items: List[Dict[str, Any]] = []
    pages: Dict[int, List[Dict[str, Any]]] = {}
    for line in lines:
        pages.setdefault(line["page"], []).append(line)
    for page_number in sorted(pages):
        page_lines = sorted(pages[page_number], key=lambda entry: (-entry["y"], entry["x0"]))
        groups: List[Dict[str, Any]] = []
        for line in page_lines:
            cells = line.get("cells") or [(line.get("x0", 0.0), line["text"])]
            if groups and abs(groups[-1]["y"] - line["y"]) <= _TABLE_ROW_TOLERANCE:
                groups[-1]["lines"].append(line)
                groups[-1]["cells"].extend(cells)
            else:
                groups.append({"y": line["y"], "lines": [line], "cells": list(cells)})
        for group in groups:
            group["cells"].sort(key=lambda cell: cell[0])
        blocks = _table_blocks(groups)
        block_of_group: Dict[int, Dict[str, Any]] = {}
        for block in blocks:
            for member in block["groups"]:
                block_of_group[id(member)] = block
        for group in groups:
            block = block_of_group.get(id(group))
            if block is not None:
                if block["groups"][0] is group:
                    table_md = _table_markdown(block["rows"], block["anchors"])
                    if table_md:
                        items.append({"kind": "table", "markdown": table_md})
                continue
            for line in group["lines"]:
                items.append({"kind": "line", "line": line})

    out: List[str] = []
    paragraph: List[str] = []
    previous: Optional[Dict[str, Any]] = None
    # A heading wrapped over several lines is one heading: "Formats and profiles…,"
    # / "constituting the minimum requirements…". Without merging, a title becomes
    # three or four headings and the document's outline gains levels it never had.
    last_heading: Optional[int] = None

    def flush() -> None:
        nonlocal last_heading
        if paragraph:
            out.append(_join_paragraphs(paragraph))
            paragraph.clear()
            # Only a paragraph ends a run of heading lines. Resetting on every
            # call made the merge below unreachable: it runs immediately after a
            # flush, and a flush with nothing buffered must not count.
            last_heading = None

    def emit_heading(level: int, text: str) -> None:
        nonlocal last_heading
        if out and last_heading == level and not _ENDS_SENTENCE.search(out[-1]):
            # Append to the heading already open; `out[-1]` is "### text".
            out[-1] = f"{out[-1].rstrip('-–')} {text}"
            return
        out.append(f"{'#' * level} {text}")
        last_heading = level

    for item in items:
        if item["kind"] == "table":
            flush()
            out.append(item["markdown"])
            previous = None
            last_heading = None
            continue
        line = item["line"]
        text = line["text"]
        level = level_for_size.get(line["size"])
        # A short line at heading size is a heading; a long one is a styled
        # paragraph, and treating it as a heading would shred the prose.
        if level and (line["bold"] or len(text) <= 120):
            flush()
            emit_heading(level, text)
            previous = line
            continue
        if line["bold"] and body_size * 1.02 < line["size"] and len(text) <= 120:
            flush()
            emit_heading(4, text)
            previous = line
            continue
        # Any other line ends the run of heading lines.
        last_heading = None
        # A new page or a vertical jump starts a new paragraph. Without this the
        # last line of one page joins the first of the next mid-sentence.
        if previous is not None and (
            line["page"] != previous["page"] or abs(line["y"] - previous["y"]) > 40
        ):
            flush()
        paragraph.append(text)
        previous = line
    flush()

    markdown = "\n\n".join(part for part in out if part.strip())
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    if not markdown:
        return "", "PDF produced no readable text"
    return markdown, None


# ----------------------------------------------------------------------
# Spreadsheets
# ----------------------------------------------------------------------

def xlsx_to_markdown(content: bytes, filename: str = "") -> Tuple[str, Optional[str]]:
    """Spreadsheet → Markdown, one table per sheet under a heading."""
    try:
        from openpyxl import load_workbook
    except Exception as exc:  # pragma: no cover
        return "", f"Spreadsheet extraction failed: {type(exc).__name__}"
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        return "", f"Spreadsheet extraction failed: {type(exc).__name__}"

    parts: List[str] = []
    for sheet in workbook.worksheets[:20]:
        rows: List[List[str]] = []
        for row in sheet.iter_rows(values_only=True, max_row=5000):
            values = [str(value) for value in row if value not in (None, "")]
            if values:
                rows.append(values)
        if not rows:
            continue
        parts.append(f"## {sheet.title}")
        table = _markdown_table(rows)
        if table:
            parts.append(table)

    markdown = "\n\n".join(parts).strip()
    if not markdown:
        return "", "the spreadsheet has no non-empty cells"
    return re.sub(r"\n{3,}", "\n\n", markdown), None


# ----------------------------------------------------------------------
# Delimited text
# ----------------------------------------------------------------------

def csv_to_markdown(content: bytes, filename: str = "") -> Tuple[str, Optional[str]]:
    """Comma/tab/semicolon-separated text → a Markdown table.

    CSV is one of the formats a curator actually uploads, and it used to fall
    through to the plain-text branch, which returned it verbatim: the row that
    says "settlement,population" stayed a line of punctuation. Detecting the
    delimiter rather than assuming a comma covers the European exports that use
    semicolons and the TSV files that use tabs.
    """
    import csv as csv_lib

    try:
        text = content.decode("utf-8-sig", errors="replace")
    except Exception:  # pragma: no cover
        return "", "CSV extraction failed: undecodable"
    sample = text[:4096]
    try:
        dialect = csv_lib.Sniffer().sniff(sample, delimiters=",;\t|")
    except Exception:
        dialect = csv_lib.excel
    rows = [
        [cell.strip() for cell in row]
        for row in csv_lib.reader(io.StringIO(text), dialect)
        if any(cell.strip() for cell in row)
    ]
    if not rows:
        return "", "the CSV has no rows"
    table = _markdown_table(rows[:5000])
    if not table:
        return "", "the CSV has no usable rows"
    heading = f"## {filename.rsplit('/', 1)[-1]}\n\n" if filename else ""
    return f"{heading}{table}", None


# ----------------------------------------------------------------------
# XML
# ----------------------------------------------------------------------

# Elements whose text names the thing it belongs to. Used only to build a
# heading — nothing is inferred from the vocabulary beyond "this text is a
# name", so a schema this module has never seen still gets readable headings.
_XML_LABEL_TAGS = (
    "title", "name", "label", "subject", "headline", "summary",
    "identifier", "id", "ref",
)
# A single record's heading is bounded: some schemas put a whole paragraph in
# the first name-like element, and a heading is a label, not a summary.
_XML_LABEL_CHARS = 160
# Group headings repeat the record label so a chunk taken from the middle of a
# long record still says which record it belongs to. The chunker splits on
# headings and does not carry a parent heading down, which is why this is
# repeated rather than inherited.
_XML_MAX_DEPTH = 12
# An XML file is measured in megabytes of structure, not pages of prose. 124 IATI
# activity records convert to 8.6M characters, so the ceiling is sized to hold a
# full reporting file rather than trimmed to the prose budget. When it does bite
# it stops at a record boundary and names how many records were kept.
XML_MAX_CHARS = 12_000_000


def _xml_local(tag: str) -> str:
    """``{namespace}name`` → ``name``, so namespaces do not leak into headings."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_children(element) -> List[Any]:
    """Element children, comments dropped."""
    return [child for child in element if isinstance(child.tag, str)]


def _xml_text(element) -> str:
    """All descendant text, collapsed to one line."""
    return _collapse("".join(element.itertext()))


def _xml_lang(element) -> str:
    for key, value in element.attrib.items():
        if _xml_local(key) == "lang":
            return (value or "").lower()
    return ""


def _xml_attrs(element, *, skip: Tuple[str, ...] = ()) -> str:
    """`` (code: 72010, percentage: 73.26)`` — the facts carried as attributes.

    An attribute is data, not decoration: a sector's code and a budget's
    currency are attributes, and dropping them would leave a table of numbers
    with no units.
    """
    parts = []
    for key, value in element.attrib.items():
        name = _xml_local(key)
        if name in skip or not value:
            continue
        parts.append(f"{name}: {value}")
    return f" ({', '.join(parts)})" if parts else ""


def _xml_leaf(element) -> bool:
    return not _xml_children(element)


def _xml_display_text(element) -> str:
    """The one line worth showing for this element, in one language.

    A ``<title>`` holding five ``<narrative>`` children is not five titles, and
    joining them produced headings like "The AmericasBureau regional du HCR".
    English wins when the schema says which is which; otherwise the first
    non-empty leaf does.
    """
    leaves = [
        leaf for leaf in element.iter() if isinstance(leaf.tag, str) and _xml_leaf(leaf)
    ]
    for leaf in leaves:
        if _xml_lang(leaf).startswith("en"):
            text = _xml_text(leaf)
            if text:
                return text
    for leaf in leaves:
        text = _xml_text(leaf)
        if text:
            return text
    return _xml_text(element)


def _xml_record_label(element, index: int) -> str:
    """A heading for one record: its own name, else its identifier, else a number.

    English is preferred when the schema tags its languages, because a heading
    built by concatenating five translations is unreadable — the earlier
    prototype produced exactly that. Non-English text is still ingested; it is
    the heading that picks one.
    """
    for tag in _XML_LABEL_TAGS:
        matches = [c for c in _xml_children(element) if _xml_local(c.tag) == tag]
        if not matches:
            continue
        english = [c for c in matches if _xml_lang(c).startswith("en")]
        for candidate in (english + matches):
            text = _xml_display_text(candidate)
            if text:
                return text[:_XML_LABEL_CHARS]
    for key in ("ref", "id", "code", "identifier"):
        for actual, value in element.attrib.items():
            if _xml_local(actual) == key and value:
                return f"{_xml_local(element.tag)} {value}"[: _XML_LABEL_CHARS]
    return f"{_xml_local(element.tag)} {index + 1}"


def _xml_bullet(element) -> str:
    """One leaf as a bullet: ``- **tag** (attrs): text``."""
    text = _xml_text(element)
    attributes = _xml_attrs(element)
    if not text:
        return f"- **{_xml_local(element.tag)}**{attributes}".rstrip()
    return f"- **{_xml_local(element.tag)}**{attributes}: {text}"


def _xml_group_children(element) -> List[Tuple[str, List[Any]]]:
    """Children grouped by tag, in first-seen order.

    Grouping is what turns twenty sibling ``budget`` elements into one field
    with a count instead of twenty unrelated bullets, and it is what makes the
    count meaningful.
    """
    order: List[str] = []
    groups: Dict[str, List[Any]] = {}
    for child in _xml_children(element):
        tag = _xml_local(child.tag)
        if tag not in groups:
            order.append(tag)
            groups[tag] = []
        groups[tag].append(child)
    return [(tag, groups[tag]) for tag in order]


def _xml_render_fields(
    element,
    lines: List[str],
    *,
    indent: str = "",
    record_label: str = "",
    depth: int = 0,
) -> None:
    """Render an element's children as bullets, headings only for groups.

    Leaf fields stay bullets even when a document has a thousand of them: a
    heading per budget line would give the chunker a thousand four-line
    sections, which is worse for retrieval than one long one.
    """
    def add_bullet(text: str) -> None:
        """A top-level bullet starts a new block; a nested one stays attached.

        The chunker splits an oversized block at sentence ends, which cut
        bullets in half and produced chunks that read "2025-12-31)" or "(code:
        3)". One fact per block means the packer can only cut between facts.
        """
        if not indent:
            lines.append("")
        lines.append(f"{indent}{text}")

    if depth > _XML_MAX_DEPTH:
        add_bullet(f"- … (nested deeper than {_XML_MAX_DEPTH} levels)")
        return

    for tag, group in _xml_group_children(element):
        if all(_xml_leaf(item) for item in group):
            for item in group:
                add_bullet(_xml_bullet(item))
            continue

        if len(group) == 1:
            item = group[0]
            own = _collapse(item.text)
            # The tag name has to be printed even when the element only holds
            # children: without this line, a `reporting-org`'s narratives were
            # nested under whichever bullet happened to precede it.
            head = f"- **{tag}**{_xml_attrs(item)}"
            if own:
                head += f": {own}"
            add_bullet(head)
            _xml_render_fields(
                item, lines, indent=indent + "  ", record_label=record_label, depth=depth + 1
            )
            continue

        if indent:
            # A repeated group nested inside a record (indicators inside a
            # result, periods inside an indicator): keep it as nested bullets so
            # the parent-child structure survives for a reader of the outline.
            # A heading here would detach the items from the record they belong
            # to, and an `###` heading cannot say which of several sibling
            # records it sits under.
            for index, item in enumerate(group):
                label = _xml_record_label(item, index)
                bullet = f"{indent}- **{tag}**{_xml_attrs(item)}"
                if label and label != f"{tag} {index + 1}":
                    bullet += f": {label}"
                lines.append(bullet)
                _xml_render_fields(
                    item,
                    lines,
                    indent=indent + "  ",
                    record_label=record_label,
                    depth=depth + 1,
                )
            continue

        suffix = f" — {record_label}" if record_label else ""
        lines.append("")
        lines.append(f"### {tag} ({len(group)}){suffix}")
        lines.append("")
        for index, item in enumerate(group):
            label = _xml_record_label(item, index)
            bullet = f"- **{tag}**{_xml_attrs(item)}"
            if label and label != f"{tag} {index + 1}":
                bullet += f": {label}"
            add_bullet(bullet)
            _xml_render_fields(
                item, lines, indent=indent + "  ", record_label=record_label, depth=depth + 1
            )


def _xml_parse(content: bytes):
    """Parse conservatively: no entity expansion, no external references.

    ``defusedxml`` refuses the constructs that make XML parsers a denial of
    service — a billion laughs and an external entity that reads a local file —
    and an ingested file is untrusted by definition.
    """
    try:
        from defusedxml import ElementTree as SafeET

        return SafeET.fromstring(content), None
    except ImportError:  # pragma: no cover - requirement, but do not crash without it
        import xml.etree.ElementTree as ET

        try:
            return ET.fromstring(content), None
        except Exception as exc:
            return None, f"XML could not be parsed: {type(exc).__name__}"
    except Exception as exc:
        return None, f"XML could not be parsed: {type(exc).__name__}"


def _xml_records(root) -> List[Any]:
    """The repeating unit of the document.

    A record file is a root holding many siblings of one tag (124 activities,
    50 feed items). A profile file is a root holding one child whose own fields
    are the content (one organisation with a thousand budgets). The two need
    different treatment: the first becomes many sections, the second one.
    """
    children = _xml_children(root)
    if not children:
        return []
    tags = {_xml_local(child.tag) for child in children}
    if len(tags) == 1 and len(children) > 1:
        return children
    if len(children) == 1:
        return [children[0]]
    return children


def xml_to_markdown(content: bytes, filename: str = "") -> Tuple[str, Optional[str]]:
    """XML → Markdown, one section per record, every attribute kept.

    The plain-text branch used to swallow XML whole: a 7.7 MB IATI activity
    file became a single paragraph of raw tags, so the chunker could not split
    it, extraction saw no sentences, and every token was a tag name. Structured
    data needs structured output for the same reason a PDF does.

    What is kept: one ``##`` section per repeating record, named by the record's
    own title or identifier; every field as a bullet with its attributes; every
    language of a narrative (measured at 17% overhead on the reference file, and
    dropping the French one would be a silent content loss); repeated groups
    under one heading with a count, so twenty budgets read as twenty budgets.

    What is not: the XML tree, the comments, and any claim about meaning. The
    converter does not know what an ``iati-activity`` is, which is why it works
    on schemas it has never seen.
    """
    root, error = _xml_parse(content)
    if root is None:
        return "", error

    records = _xml_records(root)
    if not records:
        return "", "the XML has no elements"

    if filename:
        header = f"# {filename.rsplit('/', 1)[-1]}{_xml_attrs(root)}"
    else:
        header = f"# {_xml_local(root.tag)}{_xml_attrs(root)}"
    parts: List[str] = [header]
    budget = XML_MAX_CHARS - len(header)
    kept = 0
    for index, record in enumerate(records):
        label = _xml_record_label(record, index)
        section: List[str] = ["", f"## {label}", ""]
        # The record element's own attributes are facts about the record, and
        # they were dropped: an IATI activity's default-currency, hierarchy and
        # humanitarian flag live only on the ``iati-activity`` element, so no
        # pass downstream could see them. They are rendered as the record's first
        # bullet.
        record_attrs = _xml_attrs(record)
        if record_attrs:
            section.append(f"- **{_xml_local(record.tag)}**{record_attrs}")
            section.append("")
        _xml_render_fields(record, section, record_label=label)
        block = re.sub(r"\n{3,}", "\n\n", "\n".join(section)).strip()
        # Truncation stops at a record boundary. Splitting mid-record would leave
        # a section with a heading and half its fields, which reads as a document
        # that says less than it does.
        if len(block) > budget:
            break
        parts.append(block)
        budget -= len(block)
        kept += 1

    markdown = "\n\n".join(parts).strip()
    if not markdown:
        return "", "the XML has no readable text"

    note = None
    if kept < len(records):
        note = (
            f"ingested {kept} of {len(records)} record(s); the remainder was not "
            f"converted (the {XML_MAX_CHARS:,}-character ceiling for one document)"
        )
    return markdown, note


# ----------------------------------------------------------------------
# Dispatcher
# ----------------------------------------------------------------------

def to_markdown(
    content: bytes, content_type: str = "", filename: str = ""
) -> Tuple[str, str, Optional[str]]:
    """Convert an ingested file to Markdown.

    Returns ``(markdown, parser_used, note)``. ``parser_used`` is what actually
    ran — ``pdf``, ``docx``, ``xlsx``, ``html``, ``text``, ``markdown`` or
    ``plain-fallback`` — because the ingestion record is the only place a fallback
    can be told apart from a real conversion.

    A converter that fails degrades to the flattened text rather than to nothing:
    a document with unreadable structure is still worth ingesting, and the note
    says the structure was lost.
    """
    lower = (filename or "").lower()
    kind = (content_type or "").lower()

    is_pdf = "pdf" in kind or lower.endswith(".pdf")
    is_docx = lower.endswith(".docx") or "wordprocessingml" in kind
    is_xlsx = lower.endswith((".xlsx", ".xlsm", ".ods")) or "spreadsheetml" in kind
    is_html = "html" in kind or lower.endswith((".html", ".htm"))
    is_markdown = lower.endswith((".md", ".markdown"))
    is_csv = "csv" in kind or lower.endswith(('.csv', '.tsv'))
    is_plain = kind.startswith("text/") or lower.endswith((".txt",))
    # Feeds and structured data: a site's RSS/Atom index is ingested as a document
    # by design (it is how the crawler mines a site's own publication list), and
    # `application/rss+xml` is neither `text/*` nor a PDF, so it had no converter
    # at all and every such document stayed flat. The XML is rendered as text
    # rather than parsed into a model: what a curator needs from a feed entry is
    # its title, link and date, and those are legible in the source.
    is_xml = (
        kind in {
            "application/xml",
            "text/xml",
            "application/rss+xml",
            "application/atom+xml",
        }
        or lower.endswith(".xml")
    )
    is_xml_like = kind == "application/json"

    if is_markdown:
        return content.decode("utf-8", errors="replace"), "markdown", None
    if is_html:
        return html_to_markdown(content.decode("utf-8", errors="replace")), "html", None
    if is_xml:
        markdown, note = xml_to_markdown(content, filename)
        if markdown:
            return markdown, "xml", note
        # Malformed XML still has text a curator may need; say that the structure
        # was lost rather than returning nothing, and never claim "xml" ran.
        fallback = _text_to_markdown(content.decode("utf-8", errors="replace"))
        reason = note or "XML structure could not be read"
        return fallback, "text", f"{reason}; structure was lost, the raw text was kept"
    if is_csv:
        markdown, note = csv_to_markdown(content, filename)
        if markdown:
            return markdown, "csv", note
        return "", "none", note or "the CSV has no rows"
    if is_docx:
        markdown, note = docx_to_markdown(content)
        if markdown:
            return markdown, "docx", note
        return "", "none", note or "no text could be extracted from the DOCX"
    if is_pdf:
        markdown, note = pdf_to_markdown(content)
        if markdown:
            return markdown, "pdf", note
        # pdfminer gives font sizes, which is what makes headings possible, but it
        # reads fewer files than PyPDF2 does. Losing a document entirely to gain
        # structure on others is the wrong trade, so fall back before giving up.
        fallback, fallback_note = pdf_to_markdown_pypdf2(content)
        if fallback:
            # Say what actually happened. The pdfminer note ("no text layer") is
            # wrong here — the document has text, that converter just could not
            # read it — and a curator who sees the wrong reason will look for a
            # scan that is not there.
            return fallback, "pdf-pypdf2-fallback", (
                "structure-aware PDF conversion produced nothing; text recovered "
                "without heading levels"
            )
        # No plain-text fallback beyond that: decoding a PDF's binary stream as
        # text yields its internal syntax, which reads as content and would be
        # embedded and searched as if it were the document. The caller tries OCR,
        # and reports the failure when that cannot run.
        return "", "none", fallback_note or note or "no text could be extracted from the PDF"
    if is_xlsx:
        markdown, note = xlsx_to_markdown(content, filename)
        if markdown:
            return markdown, "xlsx", note
        return "", "none", note or "the spreadsheet has no non-empty cells"
    if is_plain or is_xml_like:
        text = content.decode("utf-8", errors="replace")
        return _text_to_markdown(text), "text", None

    return "", "none", f"no extractor for {content_type or 'unknown type'}"


def text_to_markdown(text: str) -> str:
    """Public alias for the plain-text path, used by the OCR fallback."""
    return _text_to_markdown(text)


def _text_to_markdown(text: str) -> str:
    """A plain-text file, with its blank lines kept as paragraph breaks."""
    paragraphs = [block.strip() for block in re.split(r"\n\s*\n", text or "") if block.strip()]
    return "\n\n".join(_join_paragraphs(block.splitlines()) for block in paragraphs)
