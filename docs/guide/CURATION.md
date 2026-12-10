# Metamorph Curation & Review

## 1. Curation Overview

Metamorph empowers curators, reviewers, and analysts to keep knowledge clean, current, and trustworthy. Micro-tasks, conflict queues, in-wiki review, and a robust audit/retroaction pipeline make quality control seamless and auditable.

A Wiki with built-in Logic Engine for Delta & Contradiction Detection: to o transform a messy, growing collection of PDFs into a single source of truth, you need to solve two distinct problems: Deduplication (preventing the graph from becoming a tangled mess) and Transcription (turning that graph back into a clean, human-readable Wiki). When a new document is parsed into triplets, the engine runs a comparison ending in either expansion, update or contradiction identification

Wiki structure

 *  The "Living Knowledge" Layer: Instead of reading a 100-page PDF, a user goes to the wiki reference page. The page is composed of "Blocks" pulled from the latest reviewed publications.  If a new publication is approved, the specific "Block" on the Wiki updates automatically.

 *  The Conflict Resolution Layer: When a contradiction is detected and not yet resolved by a human, the Wiki displays Both Truths: "Global Policy suggests X, but according to ...., Y is the current operational standard for this region.". Within this The Review Dashboard, contributors are presented with the "Deltas." They don't check the text; they check the Logic Changes. Once approved, the knowledge graph , the wiki and the semantic index are all updated.

 *  The Deep Reference Trace: Every paragraph has a "View Original" button. Clicking it opens the exact Markdown snippet of the source file, with a link to the original PDF hosted on the UNHCR server.



To prevent human curation from becoming a bottleneck, you need to transition from a "Review Everything" model to an "Uncertainty-Driven Exception" model.

The goal is to let the AI handle 90% of the "routine" knowledge (updates to stats, known entities) while routing only the 10% of "high-stakes" or "ambiguous" information to humans. Such disambiguation should use specific rules on what constitutes a "Critical Conflict" vs. a "Minor Variation." dpending on the information type (quantitative data, Legal.Normative elements with Change in keywords like "Mandatory," "Shall," or "Right." or Simplement amendement in Contact)

This implies a tri-stage routing system based on the AI's self-assessment of its own extraction.

 *  Auto-Accept (Green): High confidence (e.g., >95%). The AI successfully linked the entity via GLinker and the data matches the expected schema.  Action: Expand or Update the Graph/Wiki immediately, but add a 🤖 icon to show it was machine-generated.

 * Shadow Update (Yellow): Medium confidence or a slight "Delta" (e.g., a statistic changed by 5%).  Action: Update the Wiki, but flag it as "Pending Verification." It is visible to users but marked as unverified.

 *Human Escalation (Red): Low confidence, a direct policy contradiction, or a "New Entity" discovery. Action: This enters the Curation Queue.
 
 Smart "Anti-Bottleneck" Mechanics

 *The Shadow Update: During the human review wait-time, the Wiki displays the new info with a "Pending Verification" tag, so the knowledge is available but marked for caution.

 *Implicit Verification: If a human "reads" a page and doesn't flag it, the system increments a "Community Trust Score," eventually auto-verifying the content.
 
 
Break the curation into micro-tasks through dual channels:

 *Atomic Validation: Send the curator a single card: "The 2026 report says Shelter Ratio in Camp X is 1:15. Our Wiki says 1:20. Update?" [Approve] [Reject] [Edit].

 * In-Wiki Curation: Instead of a separate dashboard, place "Edit/Verify" buttons directly on the Wiki page. When a staff member is reading a page, they can click "Verify" on a specific paragraph to clear its 🤖 status. 
 
 Ensure Tiered Curation through Hierarchy of Trust:

 * AI (Tier 0): Handles the bulk of ingestion.

 * Field Data Focal Point (Tier 1): Approve operational data (demographics, camp stats, local maps).

 * Regional Focal Point (Tier 2): Approve regional SOPs and strategy.

 * ThematicHQ (Tier 3): Only summoned for Global Policy contradictions.


---

## 2. Curation Workflows

### 2.1 Validation Cards
- Every conflict/claim presents a validation card (`ValidationCard`) with:
  - Current accepted value
  - Incoming/proposed update
  - Evidence, provenance, extraction metadata
  - Buttons: Approve, Reject, Merge/Edit, Escalate

### 2.2 In-Wiki Curation
- Every wiki block can be verified, flagged, edited, or resolved.
- Conflict banners, freshness indicators, and provenance modals are always visible.
- Reviewer actions trigger backend workflows, immediate wiki/card/graph update, and audit logging. All accepted or rejected actions flow into the canonical graph and claim store via the retroaction loop.

### 2.3 Trust Routing and Verification States
- **Auto-Accept**: High confidence, eligible by policy—becomes accepted and visible
- **Shadow/Pending**: Moderate confidence—pending badge, queue for review
- **Escalation**: Low confidence, contradiction, sensitive domain—human review only

### 2.4 Community Trust
- Community verification: If trusted users read a block and do not flag, trust score increases, fresh status may be promoted.

---

## 3. Human Retroaction Feedback Loop
When a curator or reviewer performs any in-wiki or dashboard action—approving, editing, merging, escalating, or rejecting—a new entry is instantly recorded in the audit log and curation table with actor, rationale, and timestamp. The canonical claim, fact, or entity record is updated in both the relational and graph database and previous states are preserved with full provenance. Changes trigger block/card refresh in the UI and update verification badges/banners. All retroaction is bidirectionally traceable via API for both human and agentic use. This ensures that every curation action permanently alters the trusted knowledge base in an auditable and reproducible way. For detailed API contracts, see API.md.

---

## 4. Conflict Handling
- Conflicts queued by contradiction detection (quantitative, normative, contact, structural, temporal, classification)
- Each conflict record (`review.conflicts`) contains:
  - Existing value, incoming value
  - Evidence and scope note
  - Severity and tier assignment
  - Status: unresolved, under review, resolved, escalated, dismissed
  - Micro-task for reviewer

---

## 5. Review Tiers & Escalation

- **Tier 1—Field/local:** domain/operational data
- **Tier 2—Regional:** regional SOP/strategy/conflicts
- **Tier 3—HQ/Thematic:** policy/legal/global, high-impact decisions
- Each tier has its own review queues, escalation paths, and audit policies.

---

## 6. Audit & QA
- All reviewer actions are audit-trailed and appear in immutable logs
- Curation actions update block/claim/fact status and provenance, and are propagated via the human retroaction feedback loop
- All state transitions are documented for trust, governance, and reproducibility
- The API and QA dashboards must reflect all live and historic decisions

---

See [PIPELINE.md](./PIPELINE.md) for knowledge flow and retroaction summary, [ARCHITECTURE.md](./ARCHITECTURE.md) for system context, and [API.md](./API.md) for ValidationCard/curation endpoints. 