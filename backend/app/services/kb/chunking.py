"""Chunking that respects tokens, footnote evidence, and minimum substance.

Replaces a paragraph splitter that cut at 900 characters. Three problems with
characters as the unit:

* **Not the model's unit.** An embedding model's context is measured in tokens;
  900 characters is ~230 tokens for prose and ~450 for a table, so one document
  produced wildly uneven chunks.
* **Footnotes carry the evidence.** A UN evaluation puts the finding in the
  footnote and "see 12" in the body. A chunk containing only "see 12" retrieves
  nothing; the footnote text must travel with the sentence that cites it.
* **Stray short blocks pollute the index.** A page footer or a bare heading
  becomes a chunk that matches everything weakly and nothing well.

So this module chunks by token budget, inlines footnote text into the chunk that
cites it, merges blocks below a substance floor, and reports what it did so an
ingest can be compared against a previous one.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from app.core import runtime_settings

log = logging.getLogger(__name__)

DEFAULT_MAX_TOKENS = int(os.getenv("KB_CHUNK_MAX_TOKENS", "450"))
DEFAULT_MIN_TOKENS = 50


def _refresh_settings() -> None:
    global DEFAULT_MAX_TOKENS
    DEFAULT_MAX_TOKENS = runtime_settings.get_int("KB_CHUNK_MAX_TOKENS", 450)


runtime_settings.register(_refresh_settings)
MAX_FOOTNOTE_CHARS = 600

# Inline citation markers a document might use for a footnote reference.
_MARKER_RE = re.compile(r"(?:\^(\d{1,3})|\[(\d{1,3})\]|\((\d{1,3})\))")
# A footnote definition line: "12. Text…", "12) Text…", "[12] Text…", "^12 Text…".
#
# The punctuation is not optional in the bare-number form, and that is the whole
# point of the pattern. `\d{1,3}` followed by whitespace matches far too much
# ordinary text: a table row ("1 Contingency Plan …"), a budget line, a year at
# the start of a title. Accepting those as footnote definitions deleted the
# document -- 53 PDFs in one corpus were marked ingested with zero chunks because
# a single line beginning "1 Contingency Plan" was taken for footnote 1.
_DEFINITION_RE = re.compile(
    r"^\s*(?:\[(\d{1,3})\]\s+|\^(\d{1,3})\s+|(\d{1,3})[.)]\s+)(\S.*)$"
)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def count_tokens(text: str) -> int:
    """Token count, preferring tiktoken and falling back to a word estimate.

    The encoder is chosen once and cached; ``cl100k_base`` is a reasonable proxy
    for the models this deployment uses and is far better than character count.
    """
    global _ENCODER
    if _ENCODER is None:
        try:
            import tiktoken

            _ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:  # library absent or offline
            _ENCODER = False
    if _ENCODER:
        try:
            return len(_ENCODER.encode(text or ""))
        except Exception:
            pass
    return max(1, len((text or "").split()) * 4 // 3)


_ENCODER = None


def starts_with_heading(text: str) -> bool:
    first = (text or "").strip().splitlines()
    return bool(first and _is_heading_line(first[0]))


@dataclass
class ChunkSpec:
    text: str
    token_count: int
    footnotes_inlined: List[str] = field(default_factory=list)
    merged: bool = False
    # The section heading this chunk belongs to. A section that overflows into
    # several chunks carried its heading only in the first: the rest arrived as
    # orphan prose the reader — or the model — could not place. The text is left
    # alone (an embedding should not repeat a heading six times) and the heading
    # travels beside it instead.
    heading: str = ""

    def as_dict(self) -> Dict[str, object]:
        return {
            "text": self.text,
            "token_count": self.token_count,
            "footnotes_inlined": self.footnotes_inlined,
            "merged": self.merged,
            "heading": self.heading,
        }


# ----------------------------------------------------------------------
# Footnotes
# ----------------------------------------------------------------------
def extract_footnotes(text: str) -> Tuple[Dict[str, str], str]:
    """Split out footnote definitions; return (definitions by number, body).

    A definition is a line beginning with its number ("12. …", "[12] …",
    "^12 …"). Definitions are removed from the body so they are not chunked as
    prose — they are re-attached to the chunks that cite them.
    """
    definitions: Dict[str, str] = {}
    body_lines: List[str] = []
    for line in (text or "").splitlines():
        match = _DEFINITION_RE.match(line)
        if match:
            number = match.group(1) or match.group(2) or match.group(3)
            content = (match.group(4) or "").strip()
            # Only treat it as a footnote if it looks like prose, not a numbered
            # heading ("1. Introduction" stays in the body).
            if number and content and len(content) > 20:
                key = str(int(number))
                definitions[key] = content[:MAX_FOOTNOTE_CHARS]
                continue
        body_lines.append(line)
    return definitions, "\n".join(body_lines)


def markers_in(text: str) -> List[str]:
    found: List[str] = []
    for match in _MARKER_RE.finditer(text or ""):
        number = match.group(1) or match.group(2) or match.group(3)
        if number and number not in found:
            found.append(number)
    return found


def _inline_footnotes(chunk: str, definitions: Dict[str, str]) -> Tuple[str, List[str]]:
    inlined: List[str] = []
    appended: List[str] = []
    for number in markers_in(chunk):
        definition = definitions.get(number)
        # Guard on the definition TEXT, not on the marker: the marker ("[12]")
        # is what the citation looks like, so checking for it would always be
        # true and the footnote would never be inlined.
        if definition and definition not in chunk:
            appended.append(f"[{number}] {definition}")
            inlined.append(number)
    if not appended:
        return chunk, inlined
    return chunk.rstrip() + "\n\n" + "\n".join(appended), inlined


# ----------------------------------------------------------------------
# Chunking
# ----------------------------------------------------------------------
_HEADING_LINE = re.compile(r"^\s{0,3}(#{1,6})\s+\S")

# The Markdown converter renders a section label that was not a semantic
# heading — a Word style, an HTML <strong> paragraph — as a paragraph that is
# entirely bold: "**Executive Summary**". It is a heading in the document's own
# structure, so the chunker has to treat it as a section boundary like an ATX
# heading; otherwise it and the prose it introduces stay glued to the previous
# section. The guards keep inline emphasis out: the bold must be the whole line,
# the text short and not a sentence, and there must be no second bold run.
_BOLD_HEADING_LINE = re.compile(
    r"^\s{0,3}(?P<mark>\*\*|__)(?P<text>[^\n]{1,80}?)(?P=mark)\s*$"
)


def _bold_heading_text(line: str) -> Optional[str]:
    """The text of a bold pseudo-heading line, or ``None``."""
    match = _BOLD_HEADING_LINE.match(line or "")
    if not match:
        return None
    text = match.group("text").strip()
    if not text or len(text) > 80:
        return None
    if match.group("mark") in text:
        # Two bold runs on one line are prose ("**a** and **b**"), not a title.
        return None
    if text.endswith((".", "!", "?")):
        return None
    return text


def _heading_text(line: str) -> Optional[str]:
    """The heading text for a line, ATX or bold pseudo-heading, else None."""
    if _HEADING_LINE.match(line or ""):
        return line.strip()
    return _bold_heading_text(line)


def _is_heading_line(line: str) -> bool:
    return _heading_text(line) is not None


def _blocks(text: str) -> List[str]:
    """Split into paragraph blocks, starting a new block at every heading.

    Two separators matter. A blank line ends a paragraph (the obvious case), and
    a **heading always starts a new block**, because a heading is a section
    boundary: letting one sit mid-chunk collapsed a short document's four
    sections into a single chunk labelled by whichever heading happened to be
    last. A bold pseudo-heading ("**Executive Summary**") counts when it opens
    a paragraph — the converter writes it on its own line, so requiring the
    block to be empty keeps a bold run inside prose from splitting a sentence.
    """
    blocks: List[str] = []
    current: List[str] = []

    def flush() -> None:
        if current:
            joined = "\n".join(current).strip()
            if joined:
                blocks.append(joined)
        current.clear()

    for line in (text or "").splitlines():
        if _HEADING_LINE.match(line) or (
            not current and _bold_heading_text(line) is not None
        ):
            flush()
            current.append(line)
            continue
        if not line.strip():
            flush()
            continue
        current.append(line)
    flush()
    return blocks


# Below this, a piece produced by splitting an oversized block is a fragment
# rather than content.
_SPLIT_SLIVER_CHARS = 80

# A pipe-table row, and the `| --- |` row that separates a header from its body.
_TABLE_SEPARATOR_ROW = re.compile(r"^\s*\|?\s*:?-{3,}")


def _is_table_block(block: str) -> bool:
    """Whether a block is a Markdown pipe table.

    The converter writes tables as `| a | b |` with a `| --- |` separator. A
    table is one record set: each row means what its header row says, so a
    chunk that starts halfway through a table — or carries body rows without
    the header — is not a smaller fact, it is an unusable one. The previous
    splitter treated a table as prose: it cut at sentence punctuation and then
    at word boundaries, which on a spreadsheet split rows mid-cell and left 33
    of 66 chunks starting in the middle of a row with no header anywhere.
    """
    lines = [line for line in (block or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    if not lines[0].lstrip().startswith("|"):
        return False
    if not _TABLE_SEPARATOR_ROW.match(lines[1].strip().strip("|").strip()):
        return False
    # A converted cell can contain a newline, which produces a line inside the
    # table that does not begin with `|`. That is still one table: count the
    # block as a table when its header is a table header and most of its lines
    # are rows, rather than demanding every line be pipe-prefixed.
    pipe_lines = sum(1 for line in lines if line.lstrip().startswith("|"))
    return pipe_lines >= max(2, int(len(lines) * 0.7))


def _split_table_block(block: str, max_tokens: int) -> List[str]:
    """Split an oversized table at row boundaries, repeating its header.

    Every piece starts with the header row (and its separator) so the columns
    keep their meaning in each chunk. A single row that exceeds the budget is
    kept whole: cutting a record in half is exactly the failure this replaces,
    and the budget is a retrieval granularity rather than a model limit.
    """
    lines = block.splitlines()
    header_count = 2 if len(lines) > 1 and "---" in lines[1] else 1
    header = lines[:header_count]
    # A line that does not start with `|` is a wrapped continuation of the row
    # above it (a cell newline survived conversion), not a new record. Keeping
    # it on its row is what makes row-boundary splitting the only cut.
    rows: List[str] = []
    for line in lines[header_count:]:
        if rows and not line.lstrip().startswith("|"):
            rows[-1] = f"{rows[-1].rstrip()}\n{line}"
        else:
            rows.append(line)
    if not rows:
        return [block]

    pieces: List[str] = []
    current = list(header)
    for row in rows:
        candidate = current + [row]
        if len(current) > header_count and count_tokens("\n".join(candidate)) > max_tokens:
            pieces.append("\n".join(current))
            current = list(header) + [row]
        else:
            current = candidate
        if len(current) == header_count + 1 and count_tokens("\n".join(current)) > max_tokens:
            # This single row cannot fit with the header; keep the row whole
            # rather than cutting a record, and start the next piece clean.
            pieces.append("\n".join(current))
            current = list(header)
    if len(current) > header_count:
        pieces.append("\n".join(current))
    return pieces or [block]



def _split_oversize(block: str, max_tokens: int) -> List[str]:
    """Split one block into pieces under the budget, preferring sentence ends."""
    if count_tokens(block) <= max_tokens:
        return [block]
    if _is_table_block(block):
        return _split_table_block(block, max_tokens)
    pieces: List[str] = []
    current = ""
    for sentence in _SENTENCE_RE.split(block):
        candidate = f"{current} {sentence}".strip()
        if current and count_tokens(candidate) > max_tokens:
            pieces.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        pieces.append(current)

    # A single sentence longer than the budget still has to be cut. Greedily pack
    # words until the next one would exceed the budget — a fixed half-split
    # produced two oversized pieces for a very long sentence, which then never
    # fit and were never re-split.
    out: List[str] = []
    for piece in pieces:
        if count_tokens(piece) <= max_tokens:
            out.append(piece)
            continue
        current: List[str] = []
        for word in piece.split():
            candidate = current + [word]
            if current and count_tokens(" ".join(candidate)) > max_tokens:
                out.append(" ".join(current))
                current = [word]
            else:
                current = candidate
        if current:
            out.append(" ".join(current))

    # A split can end on a tail too short to stand alone — "2025-12-31)" out of
    # a bullet the budget cut through. It is not a fact, and a chunk made of it
    # is noise in the index, so a sliver rides with the piece before it. The
    # piece becomes slightly larger than the budget, which costs nothing: the
    # budget is a retrieval granularity, not a model limit.
    merged: List[str] = []
    for piece in (p for p in out if p.strip()):
        if merged and len(piece.strip()) < _SPLIT_SLIVER_CHARS:
            merged[-1] = f"{merged[-1]} {piece.strip()}"
        else:
            merged.append(piece)
    return merged


def _sections(text: str) -> List[List[str]]:
    """Group blocks into sections; a heading block opens a new section.

    A section is the unit a card section or a search filter cares about, so
    chunking never spans two of them. Text before the first heading is its own
    implicit section.

    A section that is nothing but headings is folded into the section it
    introduces. Left alone it becomes a chunk that says only "### Global", or
    "### budget-line (400)" — one IATI export produced 1,183 sub-50-token
    chunks that way, each embedded as a document with no content. Two headings in
    a row are a title and its subtitle; the substance they announce is below
    them, so that is where they belong. A heading-only tail is appended to the
    section above it, and a document that is one heading keeps that heading.
    """
    sections: List[List[str]] = []
    current: List[str] = []
    for block in _blocks(text):
        if starts_with_heading(block):
            if current:
                sections.append(current)
            current = [block]
            continue
        current.append(block)
    if current:
        sections.append(current)

    merged: List[List[str]] = []
    pending: List[str] = []
    for section in sections:
        if all(_heading_only(block) for block in section):
            # Hold it until the content it introduces arrives.
            pending.extend(section)
            continue
        merged.append(pending + section if pending else section)
        pending = []
    if pending:
        if merged:
            merged[-1].extend(pending)
        else:
            merged.append(pending)
    return merged


def _section_heading(section: List[str]) -> str:
    """The heading line a section opens with, if any.

    Sections are produced by ``_sections`` with heading-only blocks first, so
    checking the first lines of the opening blocks is enough; text before any
    heading has none.
    """
    for block in section[:2]:
        lines = [line for line in block.splitlines() if line.strip()]
        if lines:
            heading = _heading_text(lines[0])
            if heading:
                return heading
    return ""


def _heading_only(text: str) -> bool:
    """Whether a block carries nothing but its heading line(s).

    Such a block must never become a chunk on its own: it would be embedded as a
    document that says "### document-link (18)" and returned by search with no
    content behind it. Structured XML exposed this — every repeated group opens
    with a heading, so a record file produced a thousand heading-only chunks.
    """
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return bool(lines) and all(_is_heading_line(line) for line in lines)


_FRAGMENT_NOISE = re.compile(r"[#*_>`~|\-–—+=]+")
_WORD = re.compile(r"[^\W\d_]{2,}", re.UNICODE)


def _is_fragment(text: str) -> bool:
    """Whether a piece is typographic debris rather than content.

    OCR of a stamped or tabular page yields pieces like "📌", "1", "E." and
    "# ±": they contain no word, they are too short to answer anything, and a
    chunk made of one is noise in the index and a meaningless vector. A real
    short section — a heading plus a sentence — contains words and is kept.
    """
    body = _FRAGMENT_NOISE.sub(" ", text or "")
    return not _WORD.search(body) and len((text or "").strip()) < 200


def chunk_text(
    text: str,
    *,
    max_tokens: Optional[int] = None,
    min_tokens: int = DEFAULT_MIN_TOKENS,
    inline_footnotes: bool = True,
) -> List[ChunkSpec]:
    """Chunk a document's text, never spanning a section boundary.

    Within a section, blocks are packed up to the token budget and split when a
    single block is larger. A short section stays one short chunk on purpose: it
    is a real section, and merging it into its neighbour would file its content
    under the wrong heading — which is the bug that made a "Recommendations"
    label land on an executive summary.
    """
    if not (text or "").strip():
        return []
    if max_tokens is None:
        max_tokens = runtime_settings.get_int("KB_CHUNK_MAX_TOKENS", 450)
    max_tokens = max(50, int(max_tokens))
    min_tokens = max(0, int(min_tokens))

    definitions: Dict[str, str] = {}
    body = text
    if inline_footnotes:
        definitions, body = extract_footnotes(text)
        # A heuristic that guessed wrong must not delete the document. If the
        # lines it called definitions account for essentially all of the text, it
        # mistook numbered prose for footnotes -- which produced documents marked
        # `ingested` with zero chunks, invisible to search and to the graph.
        # Keeping the original costs a duplicate footnote at worst; trusting a
        # bad parse costs the whole document.
        #
        # The threshold is deliberately catastrophic rather than "most": a short
        # document where the footnote really is a large share of the text is
        # normal, and stripping its body would break inlining for exactly the
        # documents that need it.
        if not body.strip() or len(body.strip()) < 0.05 * len(text.strip()):
            definitions, body = {}, text

    pieces: List[str] = []
    # Tracks whether a piece absorbed a block below the substance floor, so the
    # spec's ``merged`` flag means exactly that.
    absorbed_sliver: Dict[int, bool] = {}
    # The heading each piece belongs to, so a section that overflows into several
    # chunks carries its heading beside every chunk rather than only the first.
    piece_headings: List[str] = []
    for section in _sections(body):
        section_heading = _section_heading(section)
        # The opening block may itself be larger than the budget (a heading
        # followed by a wall of text with no blank line), so it is split first.
        opening = _split_oversize(section[0], max_tokens)
        current = opening[0]
        merged_here = False
        for extra in opening[1:]:
            pieces.append(current)
            piece_headings.append(section_heading)
            absorbed_sliver[len(pieces) - 1] = merged_here
            current = extra
            merged_here = False
        for block in section[1:]:
            short = count_tokens(block) < min_tokens
            for part in _split_oversize(block, max_tokens):
                candidate = f"{current}\n\n{part}"
                if count_tokens(candidate) > max_tokens:
                    if _heading_only(current):
                        # Put the heading at the top of its first block rather
                        # than flushing it alone. Slightly over budget is the
                        # better trade: a heading with no text is not a section.
                        current = candidate
                        merged_here = merged_here or short
                        continue
                    pieces.append(current)
                    piece_headings.append(section_heading)
                    absorbed_sliver[len(pieces) - 1] = merged_here
                    current = part
                    merged_here = short
                else:
                    current = candidate
                    merged_here = merged_here or short
        pieces.append(current)
        piece_headings.append(section_heading)
        absorbed_sliver[len(pieces) - 1] = merged_here

    specs = [
        ChunkSpec(
            text=piece.strip(),
            token_count=count_tokens(piece),
            merged=absorbed_sliver.get(index, False),
            heading=piece_headings[index] if index < len(piece_headings) else "",
        )
        for index, piece in enumerate(pieces)
        if piece.strip()
    ]

    # A piece that is only debris rides with the chunk before it, or with the
    # chunk after it when it is the first. Merging is the lesser evil: a vector
    # for "📌" matches nothing real, and deleting the text would lose what little
    # it was.
    folded: List[ChunkSpec] = []
    leading: List[str] = []
    for spec in specs:
        if _is_fragment(spec.text):
            if folded:
                folded[-1].text = f"{folded[-1].text}\n\n{spec.text}".strip()
                folded[-1].token_count = count_tokens(folded[-1].text)
            else:
                leading.append(spec.text)
            continue
        if leading:
            spec.text = "\n\n".join(leading + [spec.text]).strip()
            spec.token_count = count_tokens(spec.text)
            leading = []
        folded.append(spec)
    if leading:
        # A document that is nothing but debris still has to be representable.
        folded.append(
            ChunkSpec(text="\n\n".join(leading), token_count=count_tokens("\n\n".join(leading)))
        )
    specs = folded
    # A section whose opening block alone exceeded the budget was split above;
    # a residual sliver is kept rather than dropped, because nothing is lost.
    for spec in specs:
        if spec.token_count == 0:
            spec.token_count = count_tokens(spec.text)

    if inline_footnotes and definitions:
        for spec in specs:
            spec.text, spec.footnotes_inlined = _inline_footnotes(spec.text, definitions)
            spec.token_count = count_tokens(spec.text)
    return specs


def chunk_text_plain(text: str, *, max_tokens: Optional[int] = None) -> List[str]:
    """The old ``_chunk_text`` shape: just the strings."""
    return [spec.text for spec in chunk_text(text, max_tokens=max_tokens)]


def footnote_stats(text: str) -> Dict[str, int]:
    """How many footnotes a document has and how many are cited somewhere."""
    definitions, body = extract_footnotes(text)
    cited = set(markers_in(body))
    return {
        "definitions": len(definitions),
        "cited": len(cited & set(definitions)),
        "uncited": len(set(definitions) - cited),
    }
