"""What the registry should and should not contain.

Two measured defects, both of which turned into graph noise:

* 295 of 3,471 stored rows were not documents at all — 22 RSS feeds (stored
  because ``.xml`` is a document extension), 226 listing pages such as
  ``/country/kenya``, site chrome, and near-empty map scans. Each carried a
  chunk, an embedding and a mention of every country it listed, so one
  navigation page manufactured hundreds of "the corpus talks about X" signals.
* 1,314 files were stored twice, converted by two pipelines. Neither conversion
  is uniformly better: one reversed Arabic, the other letter-spaced the English.
  Choosing on length picked the reversed Arabic, which is how this was found.

The tests are the decision table: what a document is, and which of two
conversions of one file is better.
"""

from __future__ import annotations

import pytest

from app.services.kb.document_quality import classify, conversion_quality, link_density


def verdict(**kwargs):
    return classify(**kwargs)


# ----------------------------------------------------------------------
# Not a document
# ----------------------------------------------------------------------
def test_an_rss_feed_is_not_a_document():
    result = verdict(
        content_type="application/rss+xml",
        url="https://reliefweb.int/updates/rss.xml",
        title="rss.xml",
        text="<rss><channel>" + "<item><title>x</title></item>" * 500,
    )
    assert not result["is_document"]
    assert "feed" in result["reason"]


def test_a_feed_is_rejected_by_extension_when_the_type_is_wrong():
    result = verdict(
        content_type="text/xml",
        url="https://reliefweb.int/training/rss.xml",
        title="rss.xml",
        text="long text " * 100,
    )
    assert not result["is_document"]


def test_a_country_listing_page_is_not_a_document():
    """ReliefWeb /country/ken is an index of links, not a document about Kenya."""
    links = "".join(f"[Report {i} on Kenya](/report/kenya/{i}) " for i in range(60))
    result = verdict(
        content_type="text/html",
        url="https://reliefweb.int/country/ken",
        title="Kenya",
        text=links,
    )
    assert not result["is_document"]
    assert "listing" in result["reason"]


def test_site_chrome_is_not_a_document():
    for path, title in (
        ("https://reliefweb.int/help", "Help"),
        ("https://reliefweb.int/terms-conditions", "Terms & Conditions"),
        ("https://reliefweb.int/", "ReliefWeb"),
        ("https://civil-protection-humanitarian-aid.ec.europa.eu/accessibility", "Accessibility"),
    ):
        result = verdict(
            content_type="text/html", url=path, title=title, text="word " * 2000
        )
        assert not result["is_document"], (path, result["reason"])


def test_an_error_page_is_not_a_document():
    result = verdict(
        content_type="text/html",
        url="http://eur-lex.europa.eu/smartapi/cgi/sga_doc",
        title="JavaScript is disabled",
        text="JavaScript is disabled",
    )
    assert not result["is_document"]


def test_a_pdf_with_no_text_layer_is_not_a_document():
    result = verdict(
        content_type="application/pdf",
        url="https://reliefweb.int/attachments/x/map.pdf",
        title="map.pdf",
        text="Country map 2024",
    )
    assert not result["is_document"]
    assert "no text" in result["reason"]


# ----------------------------------------------------------------------
# A document, and the false positives that would cost real content
# ----------------------------------------------------------------------
def test_a_real_report_is_a_document():
    result = verdict(
        content_type="application/pdf",
        url="https://reliefweb.int/report/kenya/kenya-wash-evaluation-2024",
        title="Kenya WASH Programme Evaluation 2024",
        text="Household sanitation coverage in Kakuma rose from 62% to 78% " * 40,
    )
    assert result["is_document"]


def test_a_short_advisory_note_is_still_a_document():
    """Measured: a 378-character page holds real content and the only mention
    of two settlements. A length threshold high enough to look tidy deletes it."""
    result = verdict(
        content_type="text/html",
        url="https://reporting.unhcr.org/operations/kenya/funding-2025",
        title="Kenya Refugee Response Plan 2025 — Funding Overview",
        text=(
            "The 2025 Kenya Refugee Response Plan requests USD 320 million to support "
            "refugees and host communities. WASH and health sectors remain underfunded. "
            "The European Union funds the Kakuma WASH Project 2024, implemented by a "
            "Kenyan NGO partner. Funding shortfalls risk interrupting water trucking and "
            "sanitation services in Dadaab."
        ),
    )
    assert result["is_document"]


def test_a_map_pdf_with_a_little_text_is_a_document():
    result = verdict(
        content_type="application/pdf",
        url="https://reliefweb.int/attachments/y/ken_map.pdf",
        title="Kenya: Population density by county",
        text=(
            "Kenya Population density by county 2024 Legend Persons per square "
            "kilometre 0-25 26-100 101-500 501-1000 1000+ Source OCHA 2024 "
            "Administrative boundaries from the Kenya National Bureau of Statistics. "
            "The boundaries and names shown do not imply official endorsement."
        ),
    )
    assert result["is_document"]


def test_link_density_separates_a_listing_from_an_article():
    listing = " ".join(
        f"[Kenya: WASH update {i}](/report/kenya/{i})" for i in range(1, 6)
    )
    article = "The report describes conditions in Kakuma in detail, at length, for readers."
    assert link_density(listing) > 0.9
    assert link_density(article) < 0.1


# ----------------------------------------------------------------------
# Which conversion of the same file is better
# ----------------------------------------------------------------------
_ARABIC_INTACT = (
    "من مخلفات الحرب والعبوات الناسفة بدائية الصنع دليل السالمة "
    "ال تتحمل األمم المتحدة والمنظمات أي مسؤولية عن أي مشاركة في "
) * 20

# The corruption, reproduced faithfully: each word's characters reversed, which
# is what one conversion pipeline did to Arabic. Written as a transformation so
# the fixture cannot drift from the description.
_ARABIC_REVERSED = " ".join(word[::-1] for word in _ARABIC_INTACT.split())


def test_intact_arabic_beats_a_reversed_conversion_even_when_shorter():
    """The live failure: reversed Arabic is a few hundred characters *longer*,
    so a length rule chose it and the card quoted gibberish."""
    assert len(_ARABIC_REVERSED) >= len(_ARABIC_INTACT) - 100
    assert conversion_quality(_ARABIC_INTACT) > conversion_quality(_ARABIC_REVERSED)


def test_clean_text_beats_letter_spaced_text():
    spaced = "A  e n  o n : This email is from an external sender. Please be careful"
    clean = "Aenon: This email is from an external sender. Please be careful"
    assert conversion_quality(clean) > conversion_quality(spaced)


def test_more_text_wins_when_both_conversions_are_sound():
    short = "A sound sentence about Kenya and its refugee settlements."
    long = "A sound sentence about Kenya and its refugee settlements. " * 20
    assert conversion_quality(long) > conversion_quality(short)


def test_an_iati_record_file_served_as_text_xml_is_a_document():
    """`text/xml` means "this is XML", not "this is a feed".

    UNHCR serves its IATI activity and organisation files as `text/xml`. Treating
    the MIME type as a feed signal made a rebuild reject both of them and delete
    8,956 chunks of the only structured programme data in the corpus. All 22 real
    feeds in the same registry arrive as `application/rss+xml`, so the dialect is
    the signal and the generic type is not.
    """
    iati = (
        "## UNHCR Regional Bureau for the Americas (2025)\n\n"
        "- **iati-identifier**: XM-DAC-41121-2025-AME-RB\n"
        "- **title**\n  - **narrative** (lang: en): Regional Bureau for the Americas\n"
        "- **budget** (status: 2, type: 1)\n"
        "  - **value** (currency: USD, value-date: 2025-12-31): 17397020\n"
    ) * 40
    result = verdict(
        content_type="text/xml",
        url="https://files.unhcr.org/en/reporting/unhcr-activities-2025-reloaded.xml",
        title="unhcr-activities-2025-reloaded.xml",
        text=iati,
    )
    assert result["is_document"], result["reason"]


def test_a_feed_is_still_a_feed_when_it_arrives_as_text_xml():
    """The path suffix is the fallback for a feed served under a generic type."""
    result = verdict(
        content_type="text/xml",
        url="https://reliefweb.int/updates/rss.xml",
        title="rss.xml",
        text="### item (400)\n\n- **title**: Floods in Niger\n" * 40,
    )
    assert not result["is_document"]
    assert "feed" in result["reason"]
