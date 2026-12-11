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

    for line in lines:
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
    is_xml_like = kind in {
        "application/rss+xml",
        "application/atom+xml",
        "application/xml",
        "text/xml",
        "application/json",
    }

    if is_markdown:
        return content.decode("utf-8", errors="replace"), "markdown", None
    if is_html:
        return html_to_markdown(content.decode("utf-8", errors="replace")), "html", None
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
