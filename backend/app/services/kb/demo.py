"""Deterministic fixture for the demonstration knowledge base.

The demo is intentionally honest: every fact below is synthetic but shaped like
the real artefacts a curator would ingest (operation overview, evaluation,
population statistics). It exists so the journey can be walked end-to-end
without network access, and so the seeded card is populated from graph facts
with document provenance rather than lorem ipsum.

Documents marked ``ingested`` are validated, chunked, embedded, and indexed at
seed time. The rest remain candidates so Phase 5 (candidate validation) is
visible on a fresh demo instance.
"""

from __future__ import annotations

from typing import Any, Dict, List

DEMO_SITES: List[Dict[str, Any]] = [
    {
        "key": "operations",
        "name": "UNHCR Operations Website",
        "url": "https://reporting.unhcr.org/operations",
        "scope": {"sections": ["/operations/kenya"], "url_patterns": ["*kenya*"]},
        "discovery_mode": "recurring",
        "schedule": "weekly",
    },
    {
        "key": "evaluation",
        "name": "UNHCR Evaluations Library",
        "url": "https://www.unhcr.org/evaluation",
        "scope": {"sections": ["/evaluation"], "url_patterns": ["*kenya*"]},
        "discovery_mode": "one_shot",
        "schedule": None,
    },
    {
        "key": "population",
        "name": "UNHCR Population Data",
        "url": "https://www.unhcr.org/population-data.html",
        "scope": {"sections": ["/population-data.html"]},
        "discovery_mode": "recurring",
        "schedule": "monthly",
    },
]


DEMO_DOCUMENTS: List[Dict[str, Any]] = [
    {
        "key": "kenya-operation",
        "site_key": "operations",
        "title": "UNHCR Kenya Operation Overview 2025",
        "url": "https://reporting.unhcr.org/operations/kenya",
        "content_type": "text/html",
        "publication_date": "2025-01-15",
        "status": "ingested",
        "snippet": (
            "Kenya hosts refugees and asylum-seekers in Kakuma and Dadaab. The 2025 "
            "response prioritises protection, WASH, health and livelihoods."
        ),
        "content_text": (
            "UNHCR Kenya Operation Overview 2025\n\n"
            "Kenya hosts a large refugee and asylum-seeker population, concentrated in "
            "Kakuma and Dadaab. The operation responds to the Sudan Situation and "
            "continuing displacement from the region. Kakuma is located in Turkana "
            "County, in the north-west of Kenya. Dadaab is located in Garissa County, "
            "in the east of Kenya.\n\n"
            "The 2025 Kenya Refugee Response Plan coordinates protection, WASH, health "
            "and nutrition, education and livelihoods. UNHCR leads the protection "
            "response together with government authorities and implementing partners. "
            "The Kenya Refugee Act 2021 provides the legal framework for registration, "
            "documentation and access to services.\n\n"
            "Operational risks include flooding and road access constraints during the "
            "rainy season, funding shortfalls, and pressure on water and sanitation "
            "services in the camps. Cash-based WASH vouchers were introduced as a "
            "pilot in 2024."
        ),
        "triples": [
            # subject, subject_type, predicate, object, object_type
            ("Kakuma", "Settlement", "locatedIn", "Kenya", "Country", 0.97),
            ("Dadaab", "Settlement", "locatedIn", "Kenya", "Country", 0.97),
            ("Kenya", "Country", "locatedIn", "East Africa", "Region", 0.95),
            ("UNHCR Kenya Operation", "Operation", "respondsTo", "Sudan Situation", "Situation", 0.94),
            ("Kakuma Population Group", "PopulationGroup", "hasProfile", "Kakuma vulnerability profile", "VulnerabilityProfile", 0.86),
            ("UNHCR", "UNAgency", "coordinatesWith", "Kenya Red Cross", "NGOPartner", 0.88),
            ("Kakuma Population Group", "PopulationGroup", "protectedBy", "Kenya Refugee Act 2021", "LegalFramework", 0.9),
            ("Flooding and access constraints", "AccessConstraint", "constrainsAccessTo", "Kenya", "Country", 0.86),
            ("Sudan Situation", "Situation", "affects", "Kenya", "Country", 0.9),
            ("Kenya Refugee Act 2021", "LegalFramework", "appliesTo", "Kakuma Population Group", "PopulationGroup", 0.9),
        ],
        "properties": [
            ("Kenya", "Country", "iso3", "KEN", "string", "2025-01-15", 0.99),
            ("Kakuma", "Settlement", "populationFigure", 285000, "integer", "2025-01-15", 0.9),
            ("Kakuma", "Settlement", "settlementType", "refugee camp", "string", "2025-01-15", 0.95),
            ("Dadaab", "Settlement", "populationFigure", 240000, "integer", "2025-01-15", 0.9),
            ("UNHCR Kenya Operation", "Operation", "operationCode", "KEN-2025", "string", "2025-01-15", 0.95),
        ],
    },
    {
        "key": "kenya-wash-eval",
        "site_key": "evaluation",
        "title": "Kenya WASH Programme Evaluation 2024",
        "url": "https://www.unhcr.org/evaluation/kenya-wash-2024",
        "content_type": "application/pdf",
        "publication_date": "2024-11-30",
        "status": "ingested",
        "snippet": (
            "Evaluation of UNHCR's WASH programme in Kakuma and Dadaab, 2021–2024. "
            "Coverage improved but sustainability and water quality remain constrained."
        ),
        "content_text": (
            "Kenya WASH Programme Evaluation 2024\n\n"
            "This evaluation assesses UNHCR's WASH programme in Kakuma and Dadaab "
            "between 2021 and 2024. Access to safe water improved, and household "
            "sanitation coverage rose from 62% to 78% in Kakuma. The evaluation "
            "produces evidence that cash-based WASH vouchers improved household "
            "dignity and choice, but increased the risk of market price distortion.\n\n"
            "The evaluation finds that sustainability is constrained by the absence of "
            "a costed handover plan to county water authorities. Lessons learned "
            "include the need to pair voucher assistance with market monitoring and to "
            "phase out subsidies gradually. The evaluation recommends establishing a "
            "joint monitoring framework with the county government."
        ),
        "triples": [
            ("Kenya WASH Programme Evaluation 2024", "Evaluation", "produces", "WASH coverage finding", "EvidenceFinding", 0.95),
            ("Kenya WASH Programme Evaluation 2024", "Evaluation", "evaluates", "Kenya WASH Programme", "Programme", 0.92),
            ("Cash-based WASH vouchers", "InterventionType", "appliesIn", "Protracted refugee context", "ContextCondition", 0.84),
            ("Kakuma WASH activity", "Activity", "hasInterventionType", "WASH", "InterventionType", 0.9),
            ("Kakuma WASH activity", "Activity", "targets", "Kakuma Population Group", "PopulationGroup", 0.88),
            ("Kakuma WASH activity", "Activity", "deliversIn", "Kakuma", "Settlement", 0.9),
            ("WASH focal point", "FocalPoint", "focalFor", "Kakuma WASH activity", "Activity", 0.85),
        ],
        "properties": [
            (
                "WASH coverage finding",
                "EvidenceFinding",
                "textValue",
                "Household sanitation coverage in Kakuma rose from 62% to 78% (2021–2024).",
                "string",
                "2024-11-30",
                0.94,
            ),
            (
                "Cash-based WASH vouchers",
                "InterventionType",
                "hasTag",
                "Cash-based WASH vouchers improved dignity and choice but risked market price distortion.",
                "string",
                "2024-11-30",
                0.86,
            ),
        ],
    },
    {
        "key": "kenya-population",
        "site_key": "population",
        "title": "Kenya Refugee Population Statistics, February 2025",
        "url": "https://www.unhcr.org/population-data.html#kenya-2025-02",
        "content_type": "text/csv",
        "publication_date": "2025-02-01",
        "status": "ingested",
        "snippet": "Monthly population statistics for Kakuma and Dadaab, February 2025.",
        "content_text": (
            "Kenya Refugee Population Statistics — February 2025\n\n"
            "Kakuma settlement: 310,000 registered persons of concern. Dadaab "
            "settlement: 245,000 registered persons of concern. The population "
            "includes refugees, asylum-seekers and other persons of concern. Figures "
            "are rounded to the nearest thousand and are subject to verification "
            "during registration."
        ),
        "triples": [
            ("Kakuma Population Group", "PopulationGroup", "hostedBy", "Kakuma", "Settlement", 0.93),
            ("Dadaab Population Group", "PopulationGroup", "hostedBy", "Dadaab", "Settlement", 0.93),
        ],
        "properties": [
            ("Kakuma", "Settlement", "populationFigure", 310000, "integer", "2025-01-15", 0.91),
            ("Dadaab", "Settlement", "populationFigure", 245000, "integer", "2025-02-01", 0.91),
        ],
    },
    {
        "key": "kenya-funding",
        "site_key": "operations",
        "title": "Kenya Refugee Response Plan 2025 — Funding Overview",
        "url": "https://reporting.unhcr.org/operations/kenya/funding-2025",
        "content_type": "text/html",
        "publication_date": "2025-03-10",
        "status": "validated",
        "snippet": "Funding overview for the 2025 Kenya Refugee Response Plan; WASH and health are underfunded.",
        "content_text": (
            "Kenya Refugee Response Plan 2025 — Funding Overview\n\n"
            "The 2025 Kenya Refugee Response Plan requests USD 320 million to support "
            "refugees and host communities. WASH and health sectors remain underfunded. "
            "The European Union funds the Kakuma WASH Project 2024, implemented by a "
            " Kenyan NGO partner. Funding shortfalls risk interrupting water trucking "
            "and sanitation services in Dadaab."
        ),
        "triples": [
            ("European Union", "Donor", "funds", "Kakuma WASH Project 2024", "Project", 0.94),
            ("Kenya Red Cross", "NGOPartner", "implementsProject", "Kakuma WASH Project 2024", "Project", 0.9),
            ("Kenya WASH Programme", "Programme", "includes", "Kakuma WASH Project 2024", "Project", 0.9),
            ("Kakuma WASH Project 2024", "Project", "implementedBy", "Kenyan NGO partner", "ImplementingPartner", 0.92),
            ("Kakuma WASH Project 2024", "Project", "partOf", "Kenya WASH Programme", "Programme", 0.9),
        ],
        "properties": [
            ("Kenya Refugee Response Plan 2025", "FundingAppeal", "hasTag", "requested USD 320 million for 2025", "string", "2025-03-10", 0.9),
        ],
    },
    {
        "key": "kenya-health-advisory",
        "site_key": "operations",
        "title": "Kenya: Health and Nutrition Advisory Note",
        "url": "https://reporting.unhcr.org/operations/kenya/health-advisory",
        "content_type": "text/html",
        "publication_date": "2025-04-02",
        "status": "candidate",
        "snippet": "Advisory note on health and nutrition services in Kakuma and Dadaab.",
        "content_text": (
            "Kenya: Health and Nutrition Advisory Note\n\n"
            "Health and nutrition services in Kakuma and Dadaab face staffing gaps and "
            "supply interruptions. The note recommends integrating nutrition screening "
            "into community health outreach and strengthening referral pathways."
        ),
        "triples": [],
        "properties": [],
    },
    {
        "key": "kenya-news",
        "site_key": "operations",
        "title": "News: Flooding affects access to Kakuma",
        "url": "https://reporting.unhcr.org/operations/kenya/news-flooding",
        "content_type": "text/html",
        "publication_date": "2024-05-20",
        "status": "rejected",
        "snippet": "News item on seasonal flooding and road access.",
        "content_text": "Seasonal flooding affected road access to Kakuma in May 2024.",
        "triples": [],
        "properties": [],
        "rejection_reason": "News item superseded by the 2025 operation overview; out of scope for the registry.",
    },
]

# Duplicate of the operation overview under a tracking URL: same bytes, new URL.
# It must surface as a duplicate rather than create a second registry row.
DEMO_DUPLICATE = {
    "key": "kenya-operation-mirror",
    "site_key": "population",
    "title": "UNHCR Kenya Operation Overview 2025 (mirror)",
    "url": "https://www.unhcr.org/population-data.html?ref=kenya-operation",
    "content_type": "text/html",
    "publication_date": "2025-01-15",
    "status": "candidate",
    "snippet": "Duplicate of the operation overview discovered under a different URL.",
    "content_text": (
        "UNHCR Kenya Operation Overview 2025\n\n"
        "Kenya hosts a large refugee and asylum-seeker population, concentrated in "
        "Kakuma and Dadaab. The operation responds to the Sudan Situation and "
        "continuing displacement from the region. Kakuma is located in Turkana "
        "County, in the north-west of Kenya. Dadaab is located in Garissa County, "
        "in the east of Kenya.\n\n"
        "The 2025 Kenya Refugee Response Plan coordinates protection, WASH, health "
        "and nutrition, education and livelihoods. UNHCR leads the protection "
        "response together with government authorities and implementing partners. "
        "The Kenya Refugee Act 2021 provides the legal framework for registration, "
        "documentation and access to services.\n\n"
        "Operational risks include flooding and road access constraints during the "
        "rainy season, funding shortfalls, and pressure on water and sanitation "
        "services in the camps. Cash-based WASH vouchers were introduced as a "
        "pilot in 2024."
    ),
    "duplicate_of": "kenya-operation",
}

DEMO_UNMAPPED = [
    {
        "kind": "entity",
        "label": "Cash-Based Intervention",
        "occurrences": 4,
        "examples": ["Kenya WASH Programme Evaluation 2024", "2025 Kenya Refugee Response Plan"],
    },
    {
        "kind": "relationship",
        "label": "protectionMainstreaming",
        "occurrences": 3,
        "examples": ["Kenya WASH Programme Evaluation 2024"],
    },
    {
        "kind": "property",
        "label": "beneficiarySatisfactionScore",
        "occurrences": 2,
        "examples": ["Kenya WASH Programme Evaluation 2024"],
    },
]

# Sections the demo card fills with a short, sourced narrative. The generator
# falls back to a coverage-gap note for anything it cannot ground.
DEMO_CARD = {
    "entity_name": "Kenya",
    "entity_type": "Country",
    "card_code": "KC-2",
}
