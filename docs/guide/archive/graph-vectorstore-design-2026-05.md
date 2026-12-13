> **Status: archived design proposal (2026-05-16, superseded).**
>
> Written when the knowledge graph was expected to run on Neo4j. It does not
> describe the running system, and two of its premises were abandoned:
>
> * the graph is **relational PostgreSQL**, not Neo4j — `kb_entities` /
>   `kb_relationships` for a knowledge base, traversed with recursive CTEs
>   (`app/services/kb/service.py`, `graph_store.py` for the legacy path);
> * there is **no static card artifact cache**. A card is a row
>   (`kb_wiki_pages`) regenerated from evidence, not a rendered Markdown file
>   written beside a graph.
>
> It is kept because the reasoning about graph cost, provenance and cached
> artifacts still informs the design. Read it as rationale, not as documentation.
>
> What actually runs: [../ARCHITECTURE.md](../ARCHITECTURE.md),
> [../DATABASE.md](../DATABASE.md), [../graph-and-vectors.md](../graph-and-vectors.md).

spec_version: "1.0"  
name: "Knowledge Card Generation System"  
description: |  
  A **SpecDriven** architecture for generating high-accuracy knowledge cards by combining:

- **Asynchronous graph processing** (Neo4j) for complex relationship extraction.
- **Vector store indexing** (PostgreSQL/pgvector or FAISS) for semantic search.
- **Static knowledge card artifacts** (Markdown/JSON) as cached graph query results.
  **Key Intuition**:
- Graph processing (Neo4j) is **ephemeral** (triggered on demand for updates).
- Vector store is **always-on** for low-latency queries.
- Knowledge cards **pre-compute graph insights** into portable, queryable artifacts.

type: "architecture"  
domain: "AI/ML, Knowledge Management"  
status: "proposed"  
last_updated: "2026-05-16"

---

## **1. System Overview**

### **1.1 Purpose**

- **Problem Statement**:  
Users need **high-accuracy answers** (requiring graph-based reasoning) but **low-latency responses** (requiring vector search).  
Traditional hybrid systems (dynamic routing) add **complexity and cost**.
- **Solution**:  
Pre-compute graph insights into **knowledge cards** (structured summaries of complex relationships).  
Index knowledge cards in a vector store for semantic search.  
Serve all queries from the vector store, which already contains graph-derived insights.

### **1.2 High-Level Architecture**

```mermaid
graph TD
    A[PDFs] -->|Batch Ingestion| B[Blob Storage]
    B -->|Trigger| C[Neo4j: Ephemeral Graph Processing]
    C -->|Generates| D[Knowledge Cards: Markdown/JSON]
    D -->|Indexed| E[Vector Store: PostgreSQL/pgvector]
    E -->|Serves Queries| F[User/Chatbot]
    F -->|Fallback (Rare)| C
```

### **1.3 Key Principles**


| **Principle**                       | **Description**                                                                                 |
| ----------------------------------- | ----------------------------------------------------------------------------------------------- |
| **Asynchronous Processing**         | Graph processing (Neo4j) runs **on-demand** (e.g., weekly) to update knowledge cards.           |
| **Static Artifacts**                | Knowledge cards are **immutable** between updates, enabling caching and vector indexing.        |
| **Vector Store as Source of Truth** | All user queries are resolved via the vector store, which contains pre-computed graph insights. |
| **Cost Optimization**               | Neo4j is **only active during updates** (~8h/month), reducing costs by ~90% vs. always-on.      |
| **Quality Preservation**            | Knowledge cards **retain graph-derived relationships** (e.g., "MiFID II applies to France").    |


---

## **2. Components**

### **2.1 Data Sources**


| **Component**       | **Type**   | **Description**                                                                         | **Example Technologies**     |
| ------------------- | ---------- | --------------------------------------------------------------------------------------- | ---------------------------- |
| **PDF Repository**  | Storage    | Raw documents (100K PDFs).                                                              | Azure Blob Storage, S3       |
| **Graph Database**  | Processing | Ephemeral Neo4j instance for **relationship extraction** and knowledge card generation. | Neo4j (Community/Enterprise) |
| **Vector Store**    | Indexing   | Hosts embeddings of knowledge cards + raw chunks for semantic search.                   | PostgreSQL + pgvector, FAISS |
| **Knowledge Cards** | Artifacts  | Structured summaries (Markdown/JSON) of graph insights.                                 | Markdown, JSON               |


---

### **2.2 Component Details**

#### **2.2.1 PDF Repository**

```yaml
name: "PDF Repository"
type: "storage"
description: |
  Stores raw PDF documents (100K+). Acts as the **source of truth** for knowledge extraction.
  - **Access Pattern**: Batch reads during Neo4j processing.
  - **Retention**: Long-term (years).
  - **Cost**: ~€3.60/month (200GB, Azure Blob Storage Standard).
properties:
  - format: "PDF"
  - size: "50GB–200GB"
  - access_frequency: "low (batch only)"
  - encryption: "enabled (AES-256)"
  - lifecycle_policy: "move to cool storage after 30 days"
```

#### **2.2.2 Graph Database (Neo4j)**

```yaml
name: "Neo4j Graph Processor"
type: "processing"
description: |
  **Ephemeral** Neo4j instance activated **on-demand** (e.g., weekly) to:
  1. Ingest PDFs from Blob Storage.
  2. Extract **entities, relationships, and hierarchies** (e.g., "MiFID II → applies_to → France").
  3. Generate **knowledge cards** (Markdown/JSON) with structured insights.
  4. Output artifacts to the vector store.

  **Cost Optimization**:
  - **Runtime**: ~8h/month (e.g., every Sunday at 2 AM).
  - **Hardware**: 8 vCPU / 32GB RAM (Azure D8s_v3).
  - **Cost**: ~€16–20/month (pay-as-you-go VM).
properties:
  - runtime: "ephemeral (on-demand)"
  - query_language: "Cypher"
  - plugins: ["APOC", "Graph Data Science Library"]
  - persistence: "temporary (no long-term storage)"
  - output_format: ["Markdown", "JSON"]
```

#### **2.2.3 Knowledge Cards**

```yaml
name: "Knowledge Cards"
type: "artifact"
description: |
  **Static artifacts** generated by Neo4j, representing **pre-computed graph insights**.
  - **Content**: Structured summaries of documents, relationships, and metadata.
  - **Format**: Markdown (human-readable) + JSON (machine-readable).
  - **Example**:
    ```markdown
    # MiFID II
    **Type**: Financial Regulation
    **Applies To**: [France, Germany, EU]
    **Related To**: [GDPR, AIFMD]
    **Summary**:
      MiFID II (Markets in Financial Instruments Directive II) is an EU directive...
    **Sources**:
      - regulation_mifid_ii.pdf (pages 12-45)
    ---
    **Relationships**:
      - [MiFID II] --> (applies_to) --> [France]
      - [MiFID II] --> (related_to) --> [GDPR]
    ```
properties:
  - format: ["Markdown", "JSON"]
  - size: "1–10KB per card"
  - update_frequency: "weekly"
  - metadata: ["tags", "last_updated", "source_pdfs"]
```

#### **2.2.4 Vector Store**

```yaml
name: "Vector Store"
type: "indexing"
description: |
  **Always-on** vector database hosting:
  1. **Embeddings of knowledge cards** (for semantic search).
  2. **Optional: Raw text chunks** (for edge-case queries not covered by cards).

  **Query Flow**:
  - User query → **vectorized** → **similarity search** → returns top knowledge cards.
  - **Fallback**: If no relevant card is found (score < threshold), trigger Neo4j for a live graph query (rare).

  **Cost**: ~€80/month (PostgreSQL Flexible Server, 4 vCPU / 16GB RAM).
properties:
  - embedding_model: "sentence-transformers/all-MiniLM-L6-v2 (384d)"
  - index_type: "IVF (PostgreSQL) or Flat (FAISS)"
  - query_latency: "<100ms"
  - supported_queries: ["semantic search", "hybrid search (vector + metadata)"]
```

---

## **3. Workflows**

### **3.1 Knowledge Card Generation (Batch)**

```yaml
name: "Knowledge Card Generation"
type: "workflow"
trigger: "time-based (weekly) or event-based (new PDFs)"
description: |
  **Asynchronous pipeline** to update knowledge cards:
  1. **Trigger**: New PDFs in Blob Storage or scheduled (e.g., every Sunday).
  2. **Start Neo4j**: Spin up a VM/ACI with Neo4j (if not running).
  3. **Ingest PDFs**:
     - Extract text using `pdfplumber`/`PyPDF2`.
     - Chunk text into paragraphs/sentences.
  4. **Graph Processing**:
     - Load chunks into Neo4j.
     - Run Cypher queries to extract **entities, relationships, and hierarchies**.
  5. **Generate Knowledge Cards**:
     - Use **LLMs (optional)** to summarize chunks into structured cards.
     - Output: Markdown/JSON files.
  6. **Index in Vector Store**:
     - Embed cards using `sentence-transformers`.
     - Store in PostgreSQL/pgvector or FAISS.
  7. **Shutdown Neo4j**: Terminate the VM/ACI to save costs.
  8. **Cleanup**: Archive processed PDFs (move to `archive/` in Blob Storage).

steps:
  - name: "Start Neo4j"
    action: "provision VM/ACI"
    tool: "Azure CLI / Terraform"
    cost: "€0.20/hour (ACI) or €0.10/hour (Spot VM)"

  - name: "Ingest PDFs"
    action: "extract text + chunk"
    tool: "Python (pdfplumber, langchain)"
    output: "raw text chunks"

  - name: "Graph Processing"
    action: "Cypher queries for relationships"
    tool: "Neo4j + APOC"
    output: "structured knowledge (nodes/relationships)"

  - name: "Generate Knowledge Cards"
    action: "summarize chunks into cards"
    tool: "Python + LLM (optional: Mistral-7B)"
    output: "Markdown/JSON files"

  - name: "Index in Vector Store"
    action: "embed + store"
    tool: "PostgreSQL/pgvector or FAISS"
    output: "searchable vector index"

  - name: "Shutdown Neo4j"
    action: "deprovision VM/ACI"
    tool: "Azure CLI"
    cost_savings: "~90% vs. always-on"
```

### **3.2 User Query Handling (Real-Time)**

```yaml
name: "User Query Handling"
type: "workflow"
trigger: "user request (REST API / chatbot)"
description: |
  **Real-time workflow** for answering user queries:
  1. **Receive Query**: User submits a question (e.g., "What is MiFID II?").
  2. **Vectorize Query**: Encode using the same embedding model as knowledge cards.
  3. **Semantic Search**:
     - Query the vector store for the **top-K most similar knowledge cards**.
  4. **Return Results**:
     - Format: Markdown/JSON (e.g., for a chatbot or API response).
  5. **Fallback (Optional)**:
     - If **no relevant card** is found (similarity < threshold, e.g., 0.7):
       1. Start Neo4j (if not running).
       2. Run a **live graph query** (Cypher).
       3. Return results (and optionally generate a new knowledge card for future queries).

steps:
  - name: "Vectorize Query"
    action: "encode text to embedding"
    tool: "sentence-transformers"
    output: "384d vector"

  - name: "Semantic Search"
    action: "query vector store"
    tool: "PostgreSQL/pgvector or FAISS"
    output: "top-K knowledge cards"

  - name: "Format Response"
    action: "convert to Markdown/JSON"
    tool: "Python (Jinja2 for templates)"
    output: "user-facing response"

  - name: "Fallback to Graph (Rare)"
    action: "start Neo4j + run Cypher query"
    tool: "Neo4j + APOC"
    condition: "if max_similarity < 0.7"
    cost: "~€0.20 per query (ACI startup)"
```

---

## **4. Data Model**

### **4.1 Knowledge Card Schema (JSON)**

```yaml
name: "Knowledge Card Schema"
description: |
  Structured format for knowledge cards, designed for **both human readability (Markdown)** and **machine processing (JSON)**.
example:
  markdown: |
    # MiFID II
    **Type**: Financial Regulation
    **Applies To**: [France, Germany, EU]
    **Related To**: [GDPR, AIFMD]
    **Summary**:
      MiFID II (Markets in Financial Instruments Directive II) is an EU directive...
    **Sources**:
      - regulation_mifid_ii.pdf (pages 12-45)
    ---
    **Relationships**:
      - [MiFID II] --> (applies_to) --> [France]
      - [MiFID II] --> (related_to) --> [GDPR]

  json: |
    {
      "id": "mifid_ii",
      "title": "MiFID II",
      "type": "Financial Regulation",
      "applies_to": ["France", "Germany", "EU"],
      "related_to": ["GDPR", "AIFMD"],
      "summary": "MiFID II is an EU directive...",
      "sources": [
        {"document": "regulation_mifid_ii.pdf", "pages": [12, 45]},
        {"document": "guide_financier_ue.pdf", "pages": [89]}
      ],
      "relationships": [
        {"type": "applies_to", "target": "France"},
        {"type": "related_to", "target": "GDPR"}
      ],
      "metadata": {
        "last_updated": "2026-05-16",
        "tags": ["finance", "regulation", "EU"],
        "embedding": [0.12, 0.45, ...]
      }
    }
```

### **4.2 Vector Store Schema (PostgreSQL)**

```sql
-- Table for knowledge cards + raw chunks (hybrid)
CREATE TABLE knowledge_items (
    id TEXT PRIMARY KEY,
    title TEXT,
    content TEXT,
    embedding vector(384),
    item_type TEXT NOT NULL,
    metadata JSONB,
    last_updated TIMESTAMP DEFAULT NOW()
);

-- Vector index for semantic search
CREATE INDEX ON knowledge_items USING ivfflat (embedding vector_l2_ops) WITH (lists = 1000);
```

---

## **5. Interfaces**

### **5.1 API Endpoints**

```yaml
name: "Knowledge Card API"
description: |
  REST API for querying knowledge cards and managing updates.
endpoints:
  - path: "/query"
    method: "POST"
    description: "Submit a user query and retrieve relevant knowledge cards."
    request:
      content_type: "application/json"
      schema:
        type: "object"
        properties:
          query:
            type: "string"
            description: "User's natural language query."
          max_results:
            type: "integer"
            default: 5
    response:
      content_type: "application/json"
      schema:
        type: "object"
        properties:
          results:
            type: "array"
            items:
              type: "object"
              properties:
                id:
                  type: "string"
                title:
                  type: "string"
                content:
                  type: "string"
                similarity:
                  type: "number"
          source:
            type: "string"
            enum: ["vector_store", "graph_fallback"]

  - path: "/update"
    method: "POST"
    description: "Trigger a knowledge card update (manual override)."
    request:
      content_type: "application/json"
      schema:
        type: "object"
        properties:
          force:
            type: "boolean"
            default: false
    response:
      content_type: "application/json"
      schema:
        type: "object"
        properties:
          status:
            type: "string"
            enum: ["started", "error"]
          job_id:
            type: "string"

  - path: "/health"
    method: "GET"
    description: "Check system health (vector store + Neo4j status)."
    response:
      content_type: "application/json"
      schema:
        type: "object"
        properties:
          vector_store:
            type: "string"
            enum: ["healthy", "unhealthy"]
          neo4j:
            type: "string"
            enum: ["running", "stopped", "starting"]
          last_update:
            type: "string"
            format: "date-time"
```

---

## **6. Non-Functional Requirements**

### **6.1 Performance**


| **Requirement**    | **Target**            | **Measurement Method**          |
| ------------------ | --------------------- | ------------------------------- |
| Query Latency      | <100ms (vector store) | API response time (p95)         |
| Update Latency     | <2h (100K PDFs)       | Time from trigger to completion |
| Throughput         | 100 queries/sec       | Load testing with Locust        |
| Neo4j Startup Time | <5min                 | VM/ACI provisioning time        |


### **6.2 Cost**


| **Component** | **Target Cost (Monthly)** | **Optimization Strategy**     |
| ------------- | ------------------------- | ----------------------------- |
| Neo4j         | €16–20                    | Ephemeral VM (8h/month)       |
| PostgreSQL    | €80                       | Flexible Server (4 vCPU/16GB) |
| Blob Storage  | €3–4                      | Standard tier (200GB)         |
| **Total**     | **€100–120**              | ~90% cheaper than always-on   |


### **6.3 Scalability**


| **Component**   | **Scaling Strategy**            |
| --------------- | ------------------------------- |
| Vector Store    | Vertical scaling or sharding    |
| Neo4j           | Horizontal scaling (Kubernetes) |
| Blob Storage    | Infinite scaling                |
| Knowledge Cards | Partition by domain             |


---

## **7. Deployment**

### **7.1 Infrastructure as Code (Terraform Example)**

```yaml
name: "Terraform Deployment"
description: |
  Infrastructure as Code for deploying the system on Azure.
modules:
  - name: "storage"
    type: "Azure Blob Storage"
    variables:
      account_tier: "Standard"
      replication_type: "LRS"
      containers:
        - name: "pdfs"
          access_level: "Hot"
        - name: "knowledge-cards"
          access_level: "Hot"

  - name: "vector_store"
    type: "Azure Database for PostgreSQL"
    variables:
      sku_name: "B_Standard_B4ms"
      storage_size: "100GB"
      extensions: ["pgvector"]

  - name: "neo4j_processor"
    type: "Azure VM (Ephemeral)"
    variables:
      size: "Standard_D8s_v3"
      os_type: "Linux"
      startup_script: |
        #!/bin/bash
        docker run -d --name neo4j -p 7474:7474 -p 7687:7687 -e NEO4J_AUTH=neo4j/password neo4j:5-community

  - name: "scheduler"
    type: "Azure Logic Apps"
    variables:
      recurrence: "Weekly (Sunday at 2 AM)"
      trigger_url: "https://your-api.azurewebsites.net/update"
```

### **7.2 CI/CD Pipeline (GitHub Actions)**

```yaml
name: "CI/CD Pipeline"
workflows:
  - name: "Test Knowledge Card Generation"
    on: [push, pull_request]
    jobs:
      - name: "Run Tests"
        runs-on: ubuntu-latest
        steps:
          - uses: actions/checkout@v4
          - name: "Set up Python"
            uses: actions/setup-python@v4
            with:
              python-version: "3.11"
          - name: "Test Graph Processing"
            run: pytest tests/test_neo4j_processing.py

  - name: "Deploy Knowledge Cards"
    on:
      schedule:
        - cron: "0 2 * * 0"
      workflow_dispatch:
    jobs:
      - name: "Generate and Index Cards"
        runs-on: ubuntu-latest
        steps:
          - uses: actions/checkout@v4
          - name: "Start Neo4j (ACI)"
            run: |
              az container create --resource-group myGroup --name neo4j-processor --image neo4j:5-community
          - name: "Run Knowledge Card Generation"
            run: python scripts/generate_knowledge_cards.py
          - name: "Stop Neo4j (ACI)"
            run: az container delete --resource-group myGroup --name neo4j-processor --yes
```

---

## **8. Monitoring and Observability**

### **8.1 Metrics**


| **Metric**              | **Tool**             | **Purpose**                         |
| ----------------------- | -------------------- | ----------------------------------- |
| Query Latency           | Prometheus + Grafana | Track vector store performance.     |
| Neo4j Update Duration   | Azure Monitor        | Ensure updates complete within SLA. |
| Vector Store Index Size | PostgreSQL           | Monitor storage growth.             |


### **8.2 Alerts**


| **Alert**            | **Condition**             | **Action**                            |
| -------------------- | ------------------------- | ------------------------------------- |
| High Query Latency   | p95 latency > 200ms       | Scale PostgreSQL or optimize indexes. |
| Neo4j Update Failure | Job fails 2x in a row     | Notify on-call engineer.              |
| Low Coverage         | <80% of queries use cards | Review card generation logic.         |


---

## **9. Risks and Mitigations**


| **Risk**                   | **Likelihood** | **Impact** | **Mitigation Strategy**    |
| -------------------------- | -------------- | ---------- | -------------------------- |
| Neo4j update fails         | Medium         | High       | Retry logic + fallback.    |
| Low-quality vector results | Low            | Medium     | Improve card generation.   |
| Stale knowledge cards      | High           | Medium     | Increase update frequency. |


---

## **10. Future Improvements**


| **Improvement**           | **Priority** | **Description**                  |
| ------------------------- | ------------ | -------------------------------- |
| Incremental Updates       | High         | Update only new/modified PDFs.   |
| Hybrid Search             | Medium       | Combine vector + keyword search. |
| Automated Card Generation | High         | Use LLMs to auto-generate cards. |


---

## **11. Glossary**


| **Term**            | **Definition**                                         |
| ------------------- | ------------------------------------------------------ |
| **Knowledge Card**  | Structured artifact (Markdown/JSON) of graph insights. |
| **Vector Store**    | Database for storing/querying embeddings.              |
| **Ephemeral Neo4j** | Neo4j instance spun up on-demand.                      |
| **Semantic Search** | Search based on meaning (embeddings).                  |


---

## **12. References**

- [Neo4j Documentation](https://neo4j.com/docs/)
- [pgvector](https://github.com/pgvector/pgvector)
- [FAISS](https://github.com/facebookresearch/faiss)
- [SpecKit](https://github.com/spec-kit/spec-kit)
- [Sentence Transformers](https://www.sbert.net/)