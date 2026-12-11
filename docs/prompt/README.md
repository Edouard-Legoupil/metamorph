# Specification prompts

The numbered prompts this project was built from, in order. Each is a
specification written before the code, and the code was retro-engineered against
it afterwards — see *Vibe coding* in the [top-level README](../../README.md).

The filenames are URL-safe slugs so the directory can be published by a static
site generator; the original titles are the first heading in each file.

## Foundations

| Prompt | Subject |
|---|---|
| [0.0 — Project setup & Docker environment](0.0-project-setup-docker-environment.md) | The compose stack, services and volumes |
| [0.1 — Graph database schema](0.1-graph-database-schema.md) | Node and edge kinds, the first schema |
| [0.2 — Semantic triplet extraction schema](0.2-semantic-triplet-extraction-schema.md) | Subject → predicate → object, with provenance |

## Ingestion and extraction

| Prompt | Subject |
|---|---|
| [1.1 — Document ingestion with parser routing](1.1-document-ingestion-with-parser-routing.md) | Choosing a parser per file type |
| [1.2 — Semantic triplet extraction with an LLM](1.2-semantic-triplet-extraction-with-llm.md) | Structured extraction against the schema |
| [1.3 — Entity resolution with GLinker](1.3-entity-resolution-with-glinker-integration.md) | Linking mentions to canonical nodes |

## Reconciliation and cards

| Prompt | Subject |
|---|---|
| [2.1 — Delta engine with conflict detection](2.1-delta-engine-with-conflict-detection.md) | What changed, what confirms, what contradicts |
| [2.2 — Wiki block assembly from graph queries](2.2-wiki-block-assembly-from-graph-queries.md) | Turning the graph into card sections |
| [2.3 — Knowledge card template implementation](2.3-knowledge-card-template-implementation.md) | The six card templates and their sections |

## Trust, curation and the loop

| Prompt | Subject |
|---|---|
| [3.1 — Three-tier routing system](3.1-three-tier-routing-system.md) | Automated, assisted and expert review |
| [3.2 — Community trust and implicit verification](3.2-community-trust-implicit-verification.md) | Confidence from use, not only from review |
| [3.3 — Curation interface](3.3-curation-interface-in-wiki-queue.md) | In-wiki decisions and the review queue |
| [4.1 — Curator workspace for knowledge cards](4.1-curator-workspace-for-knowledge-cards.md) | The editing surface |
| [4.2 — Delta alert system for card updates](4.2-delta-alert-system-for-card-updates.md) | Telling a curator when evidence moves |
| [5.1 — Model Context Protocol server](5.1-model-context-protocol-mcp-server.md) | Read-only agent access |
| [5.2 — UNHCR scraper](5.2-unhcr-scraper.md) | Crawling the source corpus |
| [6.1 — Human curation retroaction loop](6.1-human-curation-retroaction-loop.md) | Decisions feeding back into the graph |

Also here: [prompt as specification template](prompt_as_spect_template.md), the
shape every prompt above follows.

> These are the *original* specifications, kept for provenance. Where the shipped
> system differs — the graph is PostgreSQL rather than Neo4j, and extraction runs
> rules-first — the current behaviour is described in
> [the documentation](../guide/README.md), not here.
