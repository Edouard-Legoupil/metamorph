"""Word export: a brief assembled from approved cards.

Metamorph's stated goal is proposal context, and until now there was no way to get
it out. This module produces a `.docx` with a clickable contents page and each
citation rendered as a numbered reference linked to its source.

Two rules carry the curation invariant into the export:

* **A card that is not approved is excluded by default.** `draft` and `stale` are
  exactly the states that mean "not yet vouched for"; including them silently
  would put unvetted claims into a document a human hands to a donor. The caller
  can override, and then each such section is visibly marked.
* **A section with a dangling citation is listed in the appendix**, not quietly
  dropped. The reader can see that a claim cites nothing.
"""

from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import KBInstance, KBRegistryDocument, KBWikiPage

log = logging.getLogger(__name__)

# Reading order: situation, then evidence, then capability, then donor framing
# last, matching how a proposal actually reads.
CARD_ORDER = ("Country", "Situation", "InterventionType", "ImplementingPartner", "Operation", "Donor")

STATUS_LABELS = {
    "approved": "approved",
    "draft": "DRAFT — not approved",
    "stale": "STALE — needs re-curation",
}


def _ordered_pages(db: Session, instance_id: str, *, exclude_ids=None) -> List[KBWikiPage]:
    pages = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id)
        .order_by(KBWikiPage.updated_at.desc())
        .all()
    )
    rank = {name: index for index, name in enumerate(CARD_ORDER)}
    pages = [p for p in pages if p.id not in (exclude_ids or set())]
    return sorted(pages, key=lambda p: (rank.get(p.entity_type, 99), (p.title or "").lower()))


def _citation_links(page: KBWikiPage, db: Session) -> List[Dict[str, Any]]:
    """Every resolved citation in a card, as (number, title, url) for the appendix."""
    links: List[Dict[str, Any]] = []
    seen = set()
    for key, section in (page.sections or {}).items():
        mapping = (section or {}).get("citation_map") or {}
        for pair in mapping.get("pairs") or []:
            marker = pair.get("marker")
            doc_id = pair.get("document_id")
            if marker is None or (page.id, marker) in seen:
                continue
            seen.add((page.id, marker))
            document = db.get(KBRegistryDocument, doc_id) if doc_id else None
            links.append(
                {
                    "number": marker,
                    "title": (document.title if document else pair.get("title")) or "source",
                    "url": (document.canonical_url if document else pair.get("url")) or "",
                    "page_id": page.id,
                }
            )
    return links


def _dangling_pages(db: Session, pages: List[KBWikiPage]) -> List[Dict[str, Any]]:
    flagged: List[Dict[str, Any]] = []
    for page in pages:
        for key, section in (page.sections or {}).items():
            mapping = (section or {}).get("citation_map") or {}
            dangling = mapping.get("dangling") or []
            check = (section or {}).get("citation_check") or {}
            if dangling or check.get("status") in {"partial", "unverified"}:
                flagged.append(
                    {
                        "page": page.title,
                        "section": key,
                        "dangling": dangling,
                        "verification": check.get("status"),
                    }
                )
    return flagged


def build_plan(
    db: Session,
    instance: KBInstance,
    *,
    include_unverified: bool = False,
    page_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """What the export would contain — used by the dry-run endpoint and the writer."""
    pages = _ordered_pages(db, instance.id)
    if page_ids:
        wanted = set(page_ids)
        pages = [p for p in pages if p.id in wanted]

    included: List[KBWikiPage] = []
    excluded: List[Dict[str, Any]] = []
    for page in pages:
        if page.status == "approved" or include_unverified:
            included.append(page)
        else:
            excluded.append({"id": page.id, "title": page.title, "status": page.status})

    return {
        "instance": {"id": instance.id, "name": instance.name, "slug": instance.slug},
        "included": [
            {"id": p.id, "title": p.title, "status": p.status,
             "entity_type": p.entity_type, "sections": list((p.sections or {}).keys())}
            for p in included
        ],
        "excluded": excluded,
        "flagged": _dangling_pages(db, included),
        "include_unverified": include_unverified,
    }


# ----------------------------------------------------------------------
# Writer
# ----------------------------------------------------------------------
def _add_toc(paragraph, entries: List[tuple]) -> None:
    """Insert a Word TOC field, then a static list so it reads before refresh.

    The field is what makes the contents page clickable and updatable in Word;
    the static lines are a fallback for a viewer that does not run fields.
    """
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    run = paragraph.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = r'TOC \o "1-2" \h \z \u'
    fld_separate = OxmlElement("w:fldChar")
    fld_separate.set(qn("w:fldCharType"), "separate")
    placeholder = OxmlElement("w:t")
    placeholder.text = "Right-click and choose Update Field to build the contents page."
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    for element in (fld_begin, instr, fld_separate, placeholder, fld_end):
        run._r.append(element)


def _add_paragraphs(document, text: str, *, style: Optional[str] = None) -> None:
    for block in (text or "").split("\n\n"):
        block = block.strip()
        if block:
            document.add_paragraph(block, style=style)


def write_document(
    db: Session,
    instance: KBInstance,
    *,
    include_unverified: bool = False,
    page_ids: Optional[List[str]] = None,
    title: Optional[str] = None,
) -> bytes:
    """Render the plan as a `.docx` and return its bytes."""
    from docx import Document
    from docx.shared import Pt

    plan = build_plan(
        db, instance, include_unverified=include_unverified, page_ids=page_ids
    )
    pages = {p.id: p for p in _ordered_pages(db, instance.id)}
    included = [pages[item["id"]] for item in plan["included"] if item["id"] in pages]

    document = Document()
    document.add_heading(title or instance.name, level=0)
    document.add_paragraph(
        "Generated from the curated knowledge base on "
        + datetime.now(timezone.utc).strftime("%Y-%m-%d")
        + ". Each claim cites a source document; the appendix lists every source and "
        "any citation that could not be resolved."
    )
    document.add_paragraph(f"Cards included: {len(included)}.")
    if plan["excluded"]:
        document.add_paragraph(
            f"Cards excluded as not approved: {len(plan['excluded'])} "
            "(draft or stale)."
        )

    document.add_heading("Contents", level=1)
    _add_toc(document.paragraphs[-1], [(p.title, 1) for p in included])
    for page in included:
        document.add_paragraph(page.title)

    reference_counter = 0
    references: List[Dict[str, Any]] = []
    for page in included:
        document.add_heading(page.title, level=1)
        status = STATUS_LABELS.get(page.status, page.status)
        meta = f"{page.entity_type} · {status}"
        if page.status != "approved" and include_unverified:
            meta += " · included at the operator's request"
        document.add_paragraph(meta).runs[0].italic = True

        for key, section in (page.sections or {}).items():
            content = (section or {}).get("content") or ""
            if not content.strip():
                continue
            mode = (section or {}).get("mode")
            label = (section or {}).get("name") or key
            if mode and mode != "narrative":
                label = f"{label} ({mode})"
            document.add_heading(label, level=2)
            _add_paragraphs(document, content)

            for link in _citation_links(page, db):
                reference_counter += 1
                references.append({**link, "number": reference_counter})

            check = (section or {}).get("citation_check") or {}
            if check.get("status") in {"partial", "unverified"}:
                flagged = document.add_paragraph(
                    f"Citation check: {check.get('status')} — "
                    f"{check.get('flagged', 0)} of {check.get('checked', 0)} passages "
                    "could not be shown to support their claim."
                )
                flagged.runs[0].italic = True

    document.add_heading("References", level=1)
    if not references:
        document.add_paragraph("No resolved citations.")
    for ref in references:
        paragraph = document.add_paragraph()
        paragraph.add_run(f"[{ref['number']}] ").bold = True
        run = paragraph.add_run(ref["title"])
        if ref["url"]:
            # A hyperlink needs the relationship API rather than a plain run.
            from docx.oxml import OxmlElement
            from docx.oxml.ns import qn

            part = document.part
            r_id = part.relate_to(
                ref["url"],
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                is_external=True,
            )
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("r:id"), r_id)
            new_run = OxmlElement("w:r")
            text = OxmlElement("w:t")
            text.text = f" — {ref['url']}"
            new_run.append(text)
            hyperlink.append(new_run)
            paragraph._p.append(hyperlink)
        for run in paragraph.runs:
            run.font.size = Pt(9)

    if plan["flagged"]:
        document.add_heading("Appendix: sections with unresolved or unverified citations", level=1)
        for item in plan["flagged"]:
            document.add_paragraph(
                f"{item['page']} · {item['section']}: "
                f"dangling markers {item['dangling'] or 'none'}, "
                f"verification {item['verification'] or 'not run'}."
            )

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()
