# Metamorph: Open-Source, Cloud-Agnostic Knowledge Graph + Website-to-Knowledge Intelligence System

---

## 1. Executive Summary

**Metamorph** is an **open-source, cloud-agnostic knowledge operating system** that converts **document collections (PDF, DOCX, HTML, email exports, spreadsheets)** and **website content** into a **curated, evidence-backed knowledge layer** for human and agentic workflows.

The system is designed for **high-trust knowledge environments**, such as humanitarian operations, policy analysis, protection planning, research synthesis, donor intelligence, and knowledge management. 

The system prioritizes **explainability, provenance, stability, and conflict resolution** over raw recall. 


Metamorph is a **knowledge curation system first, and a retrieval system second**. A pure vector store is insufficient for domains requiring:

- Explainability and provenance
- Stable entity definitions
- Conflict resolution
- Temporal validity
- Reusable summaries

The platform supports:

- **Human workflows**: Curators, analysts, field staff, reviewers
- **Agentic workflows**: Retrieval, reasoning, drafting, monitoring, contradiction surfacing, and knowledge card refresh

The system is:

- Fully open source
- Cloud agnostic (deployable on-prem or in any cloud)
- Model-provider agnostic
- Auditable and source-traceable by design

---

## 2. Scope

### 2.1 Input Sources

- **Website Content**: User-defined URLs, auto-discovered files, and scraped content
- **Document Collections**: PDF, DOCX, HTML, email exports, spreadsheets

### 2.2 Outputs

1. **Canonical source assets** (original documents + normalized Markdown)
2. **Atomic claims and evidence spans** with provenance
3. **An ontology-guided knowledge graph** with temporal and confidence-aware facts
4. **Auto-generated wiki pages / knowledge cards** as the primary curation interface
5. **Hybrid retrieval** (graph + lexical + vector) for downstream assistants and agents
6. **A trusted context assembly layer** for any agentic process including but not limited to proposal drafting, reporting, policy analysis, and operational support

---

## 3. System Layers

Metamorph is structured into **7 layers**, each responsible for a specific aspect of the knowledge pipeline:


| **Layer**   | **Name**                         | **Purpose**                                        | **Key Components**                                                                 |
| ----------- | -------------------------------- | -------------------------------------------------- | ---------------------------------------------------------------------------------- |
| **Layer 0** | **Discovery Layer**              | Identifies and ingests source materials            | Website crawler, file discovery, `DiscoveredFile`, `ScrapeSession`, `IngestionJob` |
| **Layer 1** | **Source of Record Layer**       | Stores original documents and normalized Markdown  | Canonical assets, versioning, URL path versioning                                  |
| **Layer 2** | **Document Normalization Layer** | Converts documents to a standardized format        | Markdown normalization, metadata extraction                                        |
| **Layer 3** | **Evidence and Claim Layer**     | Extracts atomic claims and evidence spans          | Claims, evidence provenance, confidence scores                                     |
| **Layer 4** | **Knowledge Graph Layer**        | Organizes facts into a structured, queryable graph | Ontology, entity resolution, temporal validity                                     |
| **Layer 5** | **Curation and Wiki Layer**      | Provides interfaces for human and agentic curation | Wiki blocks, knowledge cards, validation cards, discussion, audit                  |
| **Layer 6** | **Retrieval Layer**              | Enables hybrid search and retrieval                | Graph + lexical + vector search, trust routing                                     |
| **Layer 7** | **Context Assembly Layer**       | Assembles trusted context for agents and humans    | Hierarchical context, token budget management, dynamic retrieval                   |


---

## 4. Requirements

### 4.1 Functional Requirements

#### **Discovery and Ingestion**

- **FR-001**: The system shall allow users to input a **website URL** for crawling.

```gherkin
Scenario: Valid HTTPS URL submission
  Given the system is operational
  When I POST /api/v1/websites with {"url": "https://example.org/docs"}
  Then response status is 202 Accepted
  And response contains scrape_session_id
  And a ScrapeSession record is created with status "pending"
```

- **FR-002**: The system shall **auto-discover and index** all accessible files (PDF, DOCX, HTML, etc.) from the provided URL.

```gherkin
Scenario: Discover PDF and HTML files from a sitemap
  Given a scrape session for "https://example.org"
  When crawling completes
  Then discovered files include at least all entries from /sitemap.xml
  And each discovered file has type, size, last_modified, and URL
```


- **FR-003**: The system shall present discovered files to the user for **selection and ingestion**.

```gherkin
Scenario: List discovered files after crawl
  Given a completed scrape session with id "sess_123"
  When I GET /api/v1/websites/sess_123/files
  Then response includes an array of DiscoveredFile objects
  And each object has id, url, file_type, and discovered_at
```

- **FR-004**: The system shall **automatically trigger ingestion** for selected files.

```gherkin
Scenario: Bulk ingestion trigger
  Given I have selected file_ids ["f1","f2","f3"]
  When I POST /api/v1/ingest with {"file_ids": ["f1","f2","f3"]}
  Then response status is 202 Accepted
  And an IngestionJob is created for each file_id
  And each job initially has status "queued"
```

- **FR-005**: The system shall support **manual upload** of document collections.

```gherkin
Scenario: Upload a single PDF
  Given I have a file "report.pdf" of type application/pdf
  When I POST /api/v1/documents with multipart/form-data
  Then a SourceDocument record is created
  And the original file is stored in blob storage
```

#### **Document Normalization**

- **FR-006**: The system shall convert all ingested documents to **normalized Markdown**.
- **FR-007**: The system shall preserve **original document metadata** (e.g., author, date, source URL).
- **FR-008**: The system shall generate **normalized document metadata** (e.g., aligned with the schema/ontology).

```gherkin
Scenario: PDF to Markdown conversion
  Given an ingested PDF with 3 pages
  When normalization completes
  Then the output Markdown preserves headings as #, ##, ###
  And original metadata (author, date, source URL) is stored in document.metadata
  And normalized metadata (ontology class, language) is added
```

#### **Evidence and Claim Extraction**

- **FR-009**: The system shall extract **atomic claims** from normalized documents.
- **FR-010**: The system shall associate each claim with **evidence spans** and provenance.
- **FR-011**: The system shall assign **confidence scores** to claims based on source reliability and validation status.

```gherkin
Scenario: Claim extraction from a paragraph
  Given a normalized Markdown paragraph: "UNHCR operates 12 shelters in Lviv as of March 2025."
  When claim extraction runs
  Then an atomic claim with text "UNHCR operates 12 shelters in Lviv" is created
  And evidence_span_start = character 0, evidence_span_end = 48
  And confidence_score is computed using the defined formula (Section 7.2)
```

#### **Knowledge Graph**

- **FR-012**: The system shall resolve **entities** (e.g., people, organizations, locations) and canonicalize them.
- **FR-013**: The system shall detect and flag **contradictions** between claims.
- **FR-014**: The system shall support **temporal validity** for facts (e.g., "valid as of [date]").

```gherkin
Scenario: Entity canonicalisation
  Given claims mentioning "UN", "United Nations", and "U.N."
  When entity resolution runs
  Then all three are linked to a single canonical entity "United Nations"
  And the canonical entity has aliases: ["UN","U.N."]

Scenario: Contradiction detection
  Given claim A: "Funding for programme X is $5M in 2025"
  And claim B: "Funding for programme X is $3M in 2025", from a different source
  When contradiction detection runs
  Then a ConflictCard is created linking claim A and claim B
  And the conflict status is "detected"
```


#### **Curation and Wiki**

- **FR-015**: The system shall auto-generate **wiki pages** and **knowledge cards** from validated claims.
- **FR-016**: The system shall support **manual curation** of wiki pages and knowledge cards.
- **FR-017**: The system shall provide **validation cards** for claims requiring review.
- **FR-018**: The system shall enable **discussion threads** for resolving conflicts or clarifying claims.
- **FR-019**: The system shall track **audit trails** for all curation actions.

```gherkin
Scenario: Auto‑generation of a Topic Card
  Given 5 validated claims about "Humanitarian Response in Ukraine"
  When the wiki generation job runs
  Then a TopicCard with title "Humanitarian Response in Ukraine" is created
  And it aggregates all 5 claims with their evidence links

Scenario: Manual curation and audit trail
  Given a curator modifies a claim’s confidence score from 0.7 to 0.9
  When the action is saved
  Then an audit log entry is created with user_id, timestamp, old_value, new_value
```


#### **Retrieval**

- **FR-020**: The system shall support **hybrid retrieval** (lexical + vector and graph traversal specifically for the knowledge cards in the wiki).
- **FR-021**: The system shall implement **trust routing** to prioritize reliable sources.
- **FR-022**: The system shall allow **dynamic context assembly** for agent queries.

```gherkin
Scenario: Hybrid search query
  Given the query "Who coordinates shelter in Lviv?"
  When I POST /api/v1/search with {"query": "...", "filters": {"trust_min": 0.7}}
  Then results are a weighted blend of graph (entities), vector (semantic), lexical (keyword)
  And the top result has source reliability >= 0.7
```


#### **Context Window Management for Agents**

- **FR-023**: The system shall **modularize context** into chunks, summaries, and validation cards.
- **FR-024**: The system shall **prioritize context** by trust score, recency, and relevance.
- **FR-025**: The system shall **enforce token budgets** for agent context windows (e.g., 50% validation cards, 30% wiki blocks, 20% raw excerpts).
- **FR-026**: The system shall **cache intermediate results** (e.g., validated claims) to avoid redundant processing.

#### **Agentic Workflows**

- **FR-027**: The system shall support **agent-driven drafting** (e.g., reports, proposals).
- **FR-028**: The system shall enable **agent-driven monitoring** (e.g., tracking changes in knowledge cards).
- **FR-029**: The system shall allow agents to **surface contradictions** and flag low-confidence claims.
- **FR-030**: The system shall output **high quality training dataset for models fine tuning**.

```gherkin
Scenario: Agent‑driven report drafting
  Given an agent task: "Draft a situation report on conflict in Goma"
  When the context assembler builds context (Section 8.4)
  Then the assembled context uses 50% validation cards, 30% wiki blocks, 20% raw excerpts
  And token budget (measured with tiktoken cl100k_base) is enforced
```


---

### 4.2 Non-Functional Requirements


| **ID**      | **Requirement**            | **Description**                                                          |
| ----------- | -------------------------- | ------------------------------------------------------------------------ |
| **NFR-001** | **Cloud Agnostic**         | Deployable on-prem or in any cloud environment                           |
| **NFR-002** | **Model Agnostic**         | Compatible with any LLM or embedding model provider                      |
| **NFR-003** | **Scalability**            | Horizontal scaling to handle unlimited document/website sizes            |
| **NFR-004** | **Auditable**              | All actions (ingestion, curation, retrieval) must be traceable to source |
| **NFR-005** | **WCAG 2.1 AA Compliance** | Web Content Accessibility Guidelines 2.1 Level AA                        |
| **NFR-006** | **API Versioning**         | URL path versioning (e.g., `/api/v1/`)                                   |
| **NFR-007** | **Error Handling**         | Dedicated UI for crawling/ingestion errors with detailed logs            |
| **NFR-008** | **Performance**            | Sub-500ms response time for 95% of retrieval queries                     |
| **NFR-009** | **Website Crawling**       | Support for recursive crawling with configurable depth limits            |
| **NFR-010** | **File Discovery**         | Automatic identification of relevant files from websites                 |


### 4.3Success Criteria *(mandatory)*


#### Metadata Classification Success Criteria

- **SC-001**: Metadata classification achieves 95% accuracy on controlled vocabulary prediction
- **SC-002**: Multi-label prediction provides confidence scores with 90% calibration accuracy
- **SC-003**: Taxonomy drift handling maintains 98% backward compatibility with legacy tags
- **SC-004**: Human correction feedback loop reduces classification errors by 50% within 3 iterations
- **SC-005**: Per-language evaluation shows consistent performance across all supported languages

#### Multilingual Processing Success Criteria

- **SC-006**: Language detection achieves 99% accuracy at document and chunk level
- **SC-007**: OCR processing handles multilingual PDFs with 98% character accuracy
- **SC-008**: Cross-lingual classification maintains 95% of monolingual performance
- **SC-009**: Source language summaries preserve 90% of original document meaning
- **SC-010**: UN language translations achieve BLEU score of 40+ for all language pairs
- **SC-011**: Per-language validation dashboards reduce translation errors by 60%
- **SC-012**: UNHCR terminology constraints achieve 99% compliance in translations

#### Dual-Store Architecture Success Criteria

- **SC-013**: Vector store achieves 95% recall on semantic search queries
- **SC-014**: Graph store maintains 100% consistency in entity relationships
- **SC-015**: Store synchronization completes within 1 second for 99% of updates
- **SC-016**: Unified query interface routes 99% of queries to appropriate store
- **SC-017**: Dual-store architecture handles 1000+ concurrent queries without degradation


---

## 5. User Stories


| **ID**     | **Role**           | **Story**                                                                                                                         | **Priority** |
| ---------- | ------------------ | --------------------------------------------------------------------------------------------------------------------------------- | ------------ |
| **US-001** | Website Scraper    | As a user, I want to input a website URL so that the system can auto-discover and index all relevant files.                       | High         |
| **US-002** | Curator            | As a curator, I want to select files from discovered sources so that I can trigger ingestion.                                     | High         |
| **US-003** | Analyst            | As an analyst, I want to view atomic claims with evidence spans so that I can verify their accuracy.                              | High         |
| **US-004** | Field Staff        | As field staff, I want to search the knowledge base using natural language so that I can find relevant information quickly.       | High         |
| **US-005** | Agent              | As an agent, I want to assemble trusted context from validation cards so that I can generate accurate reports.                    | High         |
| **US-006** | Reviewer           | As a reviewer, I want to discuss and resolve conflicts in claims so that the knowledge base remains consistent.                   | Medium       |
| **US-007** | Donor Intelligence | As a donor intelligence officer, I want to track temporal validity of facts so that I can rely on up-to-date information.         | Medium       |
| **US-008** | Policy Analyst     | As a policy analyst, I want to generate wiki pages from validated claims so that I can share curated knowledge with stakeholders. | Medium       |


---

## 6. Knowledge Cards

### 6.1 Types of Knowledge Cards


| **Type**            | **Description**                                               | **Use Case**                                                    |
| ------------------- | ------------------------------------------------------------- | --------------------------------------------------------------- |
| **Topic Card**      | Aggregates claims and evidence about a specific topic         | High-level overviews (e.g., "Humanitarian Response in Ukraine") |
| **Entity Card**     | Describes a canonical entity (e.g., person, organization)     | Reference for key actors (e.g., "UNHCR")                        |
| **Claim Card**      | Represents an atomic claim with evidence and confidence score | Verification and citation                                       |
| **Conflict Card**   | Flags contradictions between claims                           | Conflict resolution                                             |
| **Validation Card** | Requires review and validation by a human curator             | Quality assurance                                               |
| **Wiki Block**      | Modular component of a wiki page                              | Reusable content (e.g., "Definition of Refugee Status")         |


### 6.2 Knowledge Card Workflow

1. **Creation**: Automatically generated from claims or manually curated.
2. **Validation**: Reviewed by curators (Validation Cards).
3. **Conflict Resolution**: Conflicts are flagged and discussed.
4. **Publication**: Approved cards are published to the wiki.
5. **Refresh**: Periodically updated based on new evidence.

---

## 7. Technical Constraints and Architecture

### 7.1 Architecture Overview

Metamorph follows a **modular, layered architecture** to ensure scalability and maintainability:

```
┌───────────────────────────────────────────────────────┐
│                    User Interfaces                      │
│  (Web UI, API, Agent Interfaces)                        │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                 Context Assembly Layer                  │
│  (Hierarchical context, token budget management)       │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                    Retrieval Layer                      │
│  (Hybrid search: graph + lexical + vector)              │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                  Curation and Wiki Layer                 │
│  (Wiki blocks, knowledge cards, validation cards)       │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                 Knowledge Graph Layer                   │
│  (Ontology, entity resolution, temporal validity)      │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│               Evidence and Claim Layer                  │
│  (Atomic claims, evidence spans, confidence scores)     │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│              Document Normalization Layer               │
│  (Markdown conversion, metadata extraction)             │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                 Source of Record Layer                  │
│  (Original documents, versioning)                       │
└───────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────┐
│                  Discovery Layer                         │
│  (Website crawler, file discovery, ingestion jobs)      │
└───────────────────────────────────────────────────────┘
```

### 7.2 Technology Stack

- **Backend**: Python (FastAPI), Node.js (for frontend)
- **Database**:
  - **Vector Store**: pgvector extension of PostgreSQL
  - **Graph Database**: Neo4j 
  - **Document Store**: PostgreSQL 
  - **Metadata Store**: PostgreSQL 
- **LLMs**: Compatible with any provider (OpenAI, Anthropic, Mistral, local models)
- **Cloud**: Docker/Kubernetes for deployment (AWS, GCP, Azure, or on-prem)

### 7.3 Ontology

Metamorph uses a **domain-specific ontology** to guide the knowledge graph. The ontology is documented in `docs/ontology/unhcr-knowledge-ontology.ttl` and includes:

- **Entities**: People, organizations, locations, events, concepts
- **Relationships**: "works_for", "located_in", "part_of", "causes", "mitigates"
- **Attributes**: Temporal validity, confidence score, source reliability
- **Taxonomies**: Hierarchical classifications (e.g., "Humanitarian Crisis" → "Conflict" → "Armed Conflict")

The ontology is **extensible** and can be customized for specific domains (e.g., humanitarian, policy).

---

## 8. Workflow and Phases

### 8.1 End-to-End Workflows

#### **Workflow 0: Website Scraping and File Discovery**

1. User inputs a **website URL**.
2. System **crawls the website** and discovers accessible files (`DiscoveredFile`).
3. System presents **discovered files** to the user in a **file selector UI**.
4. User **selects files** for ingestion.
5. System **automatically triggers ingestion** (`IngestionJob`).
6. Files are **normalized to Markdown** and stored in the **Source of Record Layer**.

#### **Workflow 1: Document-to-Knowledge**

1. **Ingestion**: Documents are uploaded or selected from discovered files.
2. **Normalization**: Documents are converted to **normalized Markdown** (Layer 1 → Layer 2).
3. **Claim Extraction**: **Atomic claims** and **evidence spans** are extracted (Layer 2 → Layer 3).
4. **Entity Resolution**: Entities are **canonicalized** and linked in the **knowledge graph** (Layer 3 → Layer 4).
5. **Conflict Detection**: **Contradictions** between claims are flagged (Layer 4).
6. **Curation**: Claims are reviewed, validated, and published as **knowledge cards** (Layer 4 → Layer 5).
7. **Wiki Generation**: **Wiki pages** are auto-generated from validated knowledge cards (Layer 5).

#### **Workflow 2: Knowledge Card Refresh**

1. **Monitoring**: Agents or humans **monitor source documents** for updates.
2. **Re-Ingestion**: Updated documents are **re-ingested** and normalized.
3. **Claim Re-Extraction**: New claims are extracted and **compared to existing claims**.
4. **Conflict Resolution**: New contradictions are **flagged and resolved**.
5. **Card Update**: **Knowledge cards** are updated or **validation cards** are created for review.

#### **Workflow 3: Conflict Resolution**

1. **Detection**: Conflicts between claims are **automatically detected** (Layer 4).
2. **Flagging**: Conflicting claims are **flagged as Conflict Cards**.
3. **Discussion**: Curators **discuss conflicts** in dedicated threads.
4. **Resolution**: Conflicts are **resolved** via:
  - **Source prioritization** (trust routing).
  - **Manual review** (validation cards).
  - **Temporal validity checks** (e.g., newer evidence overrides older).
5. **Update**: Resolved claims are **updated in the knowledge graph** and **knowledge cards**.

#### **Workflow 4: Agent Context Assembly**

1. **Query**: Agent submits a **query or task** (e.g., "Draft a report on X").
2. **Context Retrieval**: System retrieves **relevant knowledge cards, wiki blocks, and claims** using **hybrid search** (Layer 6).
3. **Context Prioritization**: Context is **prioritized by trust score, recency, and relevance**.
4. **Token Budget Allocation**:
  - 50% of context window: **Validation Cards** (highest trust).
  - 30% of context window: **Wiki Blocks** (summarized).
  - 20% of context window: **Raw excerpts** (for detail).
5. **Context Assembly**: **Hierarchical context** is assembled (summaries → claims → raw text).
6. **Agent Execution**: Agent uses the **optimized context** to perform the task.

---

## 9. Agent Decision Rules

### 9.1 General Rules

- **Rule 1**: Agents **MUST prioritize Validation Cards** as the primary context source.
- **Rule 2**: For documents exceeding **N tokens**, agents **MUST use Wiki Blocks** as summaries instead of raw text.
- **Rule 3**: Agents **MUST use hybrid retrieval** (lexical + vector) to fetch additional context dynamically.
- **Rule 4**: Agents **MUST respect token budgets** (see Section 8.4).
- **Rule 5**: Agents **MUST cache intermediate results** (e.g., validated claims) to avoid redundant processing.

### 9.2 Context Window Optimization


| **Context Type**                   | **Token Allocation** | **Priority** | **Fallback Strategy**           |
| ---------------------------------- | -------------------- | ------------ | ------------------------------- |
| Validation Cards                   | 50%                  | Highest      | Use Wiki Blocks if unavailable  |
| Wiki Blocks                        | 30%                  | High         | Use raw excerpts if unavailable |
| Raw Excerpts                       | 20%                  | Low          | Truncate if budget exceeded     |
| Metadata (e.g., confidence scores) | Excluded from budget | N/A          | Always include                  |


### 9.3 Trust Routing

- Agents **MUST** prioritize context from sources with:
  - **Higher trust scores** (e.g., validated by curators).
  - **Higher confidence scores** (e.g., claims with strong evidence).
  - **More recent temporal validity** (e.g., facts valid as of the current date).
- Agents **MUST** flag low-confidence or outdated claims for **human review**.

---

## 10. Security, Governance, and Audit

### 10.1 Security

- **Data Encryption**: All data at rest and in transit must be encrypted.
- **Access Control**: Role-based access control (RBAC) for curators, analysts, and agents.
- **API Security**: OAuth 2.0 or API keys for authentication.

### 10.2 Governance

- **Data Provenance**: Every claim and knowledge card must trace back to its **source document**.
- **Audit Trails**: All actions (ingestion, curation, retrieval) must be logged with timestamps and user/agent IDs.
- **Compliance**: WCAG 2.1 AA, GDPR (if applicable), and domain-specific regulations (e.g., humanitarian data protection).

### 10.3 Audit

- **Audit Logs**: Maintain logs for:
  - Document ingestion and normalization.
  - Claim extraction and validation.
  - Knowledge card creation and updates.
  - Agent queries and context assembly.
- **Review Workflow**: Regular audits by **Review Tier Representatives** (Field, Regional, HQ).

---

## 11. Testing Strategy

### 11.1 Test Types


| **Type**              | **Scope**                                                     | **Tools/Methods**         |
| --------------------- | ------------------------------------------------------------- | ------------------------- |
| **Unit Tests**        | Individual components (e.g., claim extraction, normalization) | pytest, Jest              |
| **Integration Tests** | Layer interactions (e.g., Layer 2 → Layer 3)                  | Docker Compose, Postman   |
| **End-to-End Tests**  | Full workflows (e.g., website scraping → knowledge card)      | Selenium, Cypress         |
| **Agent Tests**       | Agent performance with different context windows              | Custom evaluation scripts |
| **User Tests**        | Usability of curation interfaces                              | User feedback sessions    |


### 11.2 Key Metrics


| **Metric**                    | **Target** | **Measurement Method**                             |
| ----------------------------- | ---------- | -------------------------------------------------- |
| **Provenance Accuracy**       | 100%       | % of claims traceable to source                    |
| **Claim Validation Rate**     | >95%       | % of claims validated by curators                  |
| **Conflict Resolution Time**  | <24 hours  | Average time to resolve conflicts                  |
| **Agent Success Rate**        | >90%       | % of agent tasks completed accurately              |
| **Context Window Efficiency** | >80%       | % of agent tasks successful with optimized context |
| **Retrieval Latency**         | <500ms     | Average response time for retrieval queries        |


### 11.3 Context Window Testing

- **Test 1**: Measure agent success rate with **4K vs. 8K token contexts**.
- **Test 2**: Compare performance using **Validation Cards + Wiki Blocks** vs. **raw text**.
- **Test 3**: Validate **hierarchical context** (summaries → claims → raw text) improves accuracy.

---

## 12. Deployment Plan

### 12.1 Phases


| **Phase**   | **Focus**              | **Deliverables**                                        |
| ----------- | ---------------------- | ------------------------------------------------------- |
| **Phase 0** | Foundations            | Repository setup, SpecKit integration, core data models |
| **Phase 1** | Website Scraping       | Website crawler, file discovery, ingestion UI           |
| **Phase 2** | Document Normalization | Markdown conversion, metadata extraction                |
| **Phase 3** | Claim Extraction       | Atomic claims, evidence spans, confidence scoring       |
| **Phase 4** | Knowledge Graph        | Ontology, entity resolution, contradiction detection    |
| **Phase 5** | Curation and Wiki      | Knowledge cards, validation cards, wiki blocks          |
| **Phase 6** | Hybrid Retrieval       | Graph + lexical + vector search, trust routing          |
| **Phase 7** | Context Assembly       | Hierarchical context, token budget management           |
| **Phase 8** | Agent Integration      | Agent interfaces, decision rules, testing               |


### 12.2 Environment

- **Development**: Local Docker containers.
- **Staging**: Cloud-based (AWS/GCP/Azure) for testing.
- **Production**: On-prem or cloud, with horizontal scaling.

---

## 13. API Capabilities

### 13.1 Endpoints


| **Endpoint**       | **Method** | **Description**                          | **Parameters**                         |
| ------------------ | ---------- | ---------------------------------------- | -------------------------------------- |
| `/api/v1/websites` | POST       | Submit a website URL for crawling        | `url` (string)                         |
| `/api/v1/files`    | GET        | List discovered files for a website      | `website_id` (string)                  |
| `/api/v1/ingest`   | POST       | Trigger ingestion for selected files     | `file_ids` (array)                     |
| `/api/v1/claims`   | GET        | Retrieve claims for a document           | `document_id` (string), `limit` (int)  |
| `/api/v1/cards`    | GET        | Retrieve knowledge cards                 | `topic` (string), `type` (string)      |
| `/api/v1/search`   | POST       | Hybrid search (graph + lexical + vector) | `query` (string), `filters` (object)   |
| `/api/v1/context`  | POST       | Assemble context for an agent            | `query` (string), `token_budget` (int) |


### 13.2 Authentication

- **API Keys**: For programmatic access.
- **OAuth 2.0**: For user interfaces.

---

## 14. Glossary


| **Term**             | **Definition**                                                                                      |
| -------------------- | --------------------------------------------------------------------------------------------------- |
| **Atomic Claim**     | A single, verifiable statement extracted from a document, with associated evidence spans.           |
| **Canonical Entity** | A standardized representation of an entity (e.g., "United Nations" vs. "UN").                       |
| **Conflict Card**    | A knowledge card flagging a contradiction between claims.                                           |
| **DiscoveredFile**   | A file identified during website crawling, pending user selection for ingestion.                    |
| **Evidence Span**    | The exact text in a source document that supports a claim.                                          |
| **IngestionJob**     | A background task that processes and normalizes a selected file.                                    |
| **Knowledge Card**   | A curated, auto-generated or manually created card representing a topic, entity, or claim.          |
| **Ontology**         | A structured framework for organizing knowledge, including entities, relationships, and attributes. |
| **ScrapeSession**    | A single run of the website crawler, tracking all discovered and processed files.                   |
| **Trust Routing**    | A mechanism to prioritize reliable sources and claims in retrieval and context assembly.            |
| **Validation Card**  | A knowledge card requiring human review and validation.                                             |
| **Wiki Block**       | A modular, reusable component of a wiki page (e.g., a definition or summary).                       |


---

## 15. Success Metrics


| **Metric**                   | **Description**                                      | **Target** |
| ---------------------------- | ---------------------------------------------------- | ---------- |
| **Knowledge Coverage**       | % of ingested documents converted to knowledge cards | >90%       |
| **Claim Accuracy**           | % of claims validated as accurate by curators        | >95%       |
| **Conflict Resolution Rate** | % of conflicts resolved within 24 hours              | >90%       |
| **Agent Task Success**       | % of agent tasks completed accurately                | >90%       |
| **User Satisfaction**        | Average user rating for curation interfaces          | >4/5       |
| **System Uptime**            | % of time the system is operational                  | >99.9%     |


---

## 16. Common Pitfalls to Avoid

1. **Over-Reliance on Vectors**: Do not treat the system as a "giant PDF vector tomb." Prioritize **structured knowledge** (claims, graph, cards).
2. **Ignoring Provenance**: Every claim and card **must** trace back to its source.
3. **Static Context for Agents**: Avoid passing **entire documents** to agents. Use **modular, hierarchical context**.
4. **Neglecting Conflict Resolution**: Proactively **flag and resolve contradictions** to maintain trust.
5. **Poor Ontology Design**: Invest time in **domain-specific ontology** to ensure meaningful knowledge graphs.
6. **Token Budget Overflows**: Enforce **strict token budgets** for agent context windows.
7. **Lack of Auditing**: All actions **must** be logged for traceability.

---