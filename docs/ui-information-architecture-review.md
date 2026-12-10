# Metamorph UI — critical review and information architecture

**Scope:** the React application in `parcimonie/metamorph/frontend`  
**Date:** 2026-12-09  
**Role:** senior UI / ergonomics review, then re-articulation  
**Status:** findings implemented; this document is the rationale and the route contract

---

## 1. Method

I enumerated every route (`App.tsx`), every navigation entry (`NavBar.tsx`), every
page under `src/pages`, and the API each page calls. I then asked four questions of
each screen:

1. **Which job does it serve** — reading, curating, configuring, or administering?
2. **What is its scope** — the whole platform, or one knowledge base?
3. **Is it reachable**, and if not, why does it still exist?
4. **Is it visually consistent** with the design system in
   `parcimonie/docs/parcimonie-design-system-agent-spec-v1.md`?

Two findings from step 4 changed the diagnosis: the apparent "inconsistency across
screens" is not a matter of taste, it is two concrete defects — two design
languages, and one of them never compiled.

---

## 2. Findings

Severity: **S1** blocks or misleads a user; **S2** makes work slower or ambiguous;
**S3** maintenance debt.

### S1 — Screens built on a design language that was never compiled

The legacy pipeline screens (`WebsiteManagement`, `UserManagement`,
`TeamManagement`, `TopicManagement`, `ValidationDashboard`, `ValidationDetail`,
`DiscussionPage`) are written with Tailwind utility class names. Tailwind is in
`package.json` but there is **no `tailwind.config.js`, no PostCSS config, and no
`@tailwind` directive** — nothing is generated.

The classes are inert. Concretely, across those files:

- 68 uses of `flex`, 61 of `space-y-2`, 59 of `text-muted-foreground`, 54 of
  `text-sm`, 45 of `items-center`, 39 of `gap-2`, 19 of `grid`, 13 of `rounded-md`;
- none of them had any effect.

The result is exactly what an operator sees: headings that render as body text,
grids that collapse into vertical runs, cards with no spacing, colour-coded
statuses that never receive their colour. It reads as sloppiness; it is actually
a missing build step.

*Resolution:* a token-mapped utility bridge (`styles/legacy-bridge.css`) implements
the subset those screens use. It maps to design tokens rather than Tailwind
defaults, so it **resolves the conflict in favour of the design system**: radius 0
everywhere, no text below 14 px (the original asked for 12 px in places), state
colours from semantic tokens, `prefers-reduced-motion` respected. It is labelled a
bridge, not a second design language, and is meant to shrink as legacy screens are
retired.

### S1 — Search and "agent context" called endpoints that do not exist

- `SearchPage` called `/api/v1/search?type=…&q=…`. The mounted router is
  `/api/v1/search/bm25|semantic|hybrid|advanced` (POST). The GET never existed.
- `AgentContextView` called `/mcp/get_context_pack`, which is not mounted anywhere.

Neither page was routed, so both were dead code that looked like features.
`SearchPage` has been replaced with a working, instance-scoped search;
`AgentContextView` is parked.

### S1 — Navigation carried eleven flat links across four different jobs

The top bar read: Knowledge bases · Knowledge cards · Wiki · Websites · Users ·
Teams · Topics · Scraping · Ingestion · Settings · About.

That list mixes:

- a knowledge base (a container),
- two consultation surfaces (cards, wiki),
- a document-acquisition pipeline (websites, scraping, ingestion),
- platform administration (users, teams, topics, settings),
- and an about page.

Nothing told the user which of these operate on **one knowledge base** and which
operate on **the whole platform**. That is the root cause of the duplication the
user reported: the same verbs (add a source, ingest a document, see status) existed
in several places with different data underneath.

### S2 — Four sources of truth for card templates

1. `backend/app/services/wiki/card_templates.py` — Python classes (`KC1DonorCard`…).
2. `docs/guide/knowledge-card.yaml` — the authored templates.
3. `frontend/src/pages/Settings.tsx` — a hard-coded copy of the six templates.
4. `frontend/src/pages/Wiki.tsx` — a second hard-coded copy, with different section
   names and word limits from (3).

Editing "the templates" in one place changed nothing anywhere else. The
knowledge-base instance templates (from the YAML) are now the only editable set,
and `/cards` renders them from the active instance. (3) and (4) are retired.

### S2 — Two competing wiki surfaces

`Wiki.tsx` rendered a "wiki" from `localStorage` topics and hard-coded templates,
with no instance scope. The knowledge-base workspace has its own Wiki tab that
renders real cards with provenance. `/wiki` now redirects to `/cards`; the old
page is parked. There is one wiki, and it belongs to an instance.

### S2 — Settings that were neither settings nor persistent

`Settings.tsx` ("Settings - Topics Configuration") wrote a topic list to
`localStorage` and printed the hard-coded template reference. The topic list was
never sent to the server, so it disagreed with `/topics` (database-backed), and it
reset per browser. It is replaced by:

- `/admin/system` — real platform status;
- the instance **Settings** tab — identity, thresholds, storage, lifecycle.

### S2 — Global actions presented without scope

`WebsiteManagement` creates rows in `websites`, which is a platform table. The
knowledge-base registry creates rows in `kb_registry_documents`, inside the
instance database. Both look like "add a source" and neither said which world it
belongs to. First they were quarantined under **Administration → Legacy pipeline**;
they have since been removed, because declaring a source belongs to an instance.

### S2 — Status information that was fabricated

`Dashboard.tsx` displayed `{ scraping: 3, ingestion: 2, wiki: 3, curation: 2 }` as
a pipeline dashboard, hard-coded, with a `TODO` to fetch real values. It was not
routed, but the risk is obvious: a number on a dashboard is read as fact.
`About.tsx` said "Demo mode: All data is simulated", which is false for ingestion,
graph, and knowledge-base code. Both are corrected: the overview shows real
instance metrics, and About describes the actual architecture and guarantees.

### S3 — i18n that covered the chrome only

`Lang` switching translates roughly ten strings (nav, login, auth). Every page
body is English-only. The toggle therefore promises a bilingual product and
delivers a bilingual menu. This is flagged, not fixed: translating the domain
vocabulary (ontology, suggestions, provenance) is a product decision, not a
mechanical one.

### S3 — Two component idioms

`ds-*` classes (design-system contract) and shadcn-style primitives that wrap them
(`components/ui/*`). The wrappers are thin and delegate to `ds-*`, which is fine —
but the legacy pages bypass them with raw Tailwind names. With the bridge in
place, both idioms now render on the same tokens; the remaining debt is that the
legacy screens still call utilities rather than the contract.

---

## 3. Target model: four layers

The separation the UI needs is not "more menus". It is a rule about **what kind of
change a screen makes**, and about **scope**.

**Consult** — reading. No state change. A card, a search result, a graph
neighbour. Safe to open for anyone with access; safe for an agent to read through
MCP.

**Manage** — curating. Accepting a document, resolving a suggestion, arbitrating
a contradiction. Changes knowledge, is attributed, and is reversible where the
schema allows.

**Configure** — defining the instance. Ontology, templates, reference sites,
thresholds, storage, lifecycle. Changes the rules under which Managing happens;
consequential and versioned.

**Administer** — the platform. People, teams, taxonomy, model endpoints. Not
about one knowledge base at all.

Two invariants follow, and they are what actually removes the duplication:

- **Every screen has exactly one scope**: one instance, or the platform. A screen
  never silently switches between the two.
- **Every verb appears once.** "Add a source" now exists only in Configure →
  Reference sites, scoped to one instance; the platform-level duplicate was
  removed with the legacy screens.

---

## 4. Route contract

Primary navigation is five entries, one per job:

- **Knowledge bases** → `/kb` — list, create, archive. Scope: platform.
- **Cards** → `/cards` — the active instance's card index. Scope: active instance.
- **Curate** → `/curate` — resolves to the active instance's suggestion queue.
- **Search** → `/search` — semantic passages plus graph entities. Scope: active
  instance.
- **Admin** → `/admin` — the platform hub.

The active instance is chosen in the top-menu switcher and persisted; it is the
single value that Cards, Curate, Search and the workspace all read.

### Workspace (`/kb/:instanceId`)

A grouped secondary navigation replaces the flat seven-tab strip:

- **Overview** — Health & journey.
- **Consult** — Cards & search.
- **Manage** — Document registry, Candidate review, Suggestion queue.
- **Configure** — Reference sites, Ontology, Card templates, Settings.

Tabs are deep-linkable (`?tab=suggestions`), and counts come from the instance.

### Administration (`/admin`)

- Users → `/admin/users`
- Teams → `/admin/teams`
- Taxonomy → `/admin/taxonomy`
- System status → `/admin/system`
- About → `/about`

### Redirects (old links keep working)

`/wiki`, `/wiki/:topicId` → `/cards`; `/users` → `/admin/users`; `/teams` →
`/admin/teams`; `/topics` → `/admin/taxonomy`; `/settings` → `/admin/system`.
`/websites`, `/websites/:id/files`, `/scraping`, `/ingestion`,
`/ingestion/progress/:id` and `/admin/legacy/*` → `/kb`: the screens they named
no longer exist, and the capability they offered now lives inside a knowledge
base (Configure → Reference sites; Manage → Candidate review).

---

## 5. What changed, file by file

Navigation and routing:

- `components/NavBar.tsx` — five entries; brand links to `/kb`.
- `App.tsx` — layered route table plus legacy redirects.
- `pages/CurateRedirect.tsx` — `/curate` resolves the active instance.
- `pages/SearchPage.tsx` — rewritten against the instance search endpoint, with
  graph entity matches and an explicit degraded state.
- `pages/KnowledgeCards.tsx`, `KnowledgeCardDetail.tsx` — read the active
  instance; show its configured templates and instantiated cards.

Workspace:

- `pages/kb/WorkspacePage.tsx` — grouped secondary navigation; Settings tab.
- `pages/kb/panels/SettingsPanel.tsx` — identity, threshold, storage/MCP,
  archive and typed-confirmation delete.
- `pages/kb/panels/RegistryPanel.tsx` — three distinct views: sites (Configure),
  registry and candidates (Manage).

Administration:

- `pages/admin/AdminHome.tsx`, `SystemPage.tsx`, `LegacyHome.tsx`.
- `backend/app/api/v1/endpoints/system.py` — read-only platform status: database,
  model endpoints (probed, credentials stripped), instances and their databases,
  legacy table counts.
- `pages/About.tsx` — accurate description of layers and guarantees.

Styling:

- `styles/legacy-bridge.css` — the token-mapped utility bridge.
- `styles/components.css` — `.kb-workspace` layout, sticky grouped nav that
  becomes a horizontal strip under 900 px.

**Deleted outright** (revision 2, once the separation was in place):

- Pages: `WebsiteManagement.tsx`, `Scraping.tsx`, `Ingestion.tsx`,
  `FileSelectionPage.tsx`, `IngestionProgressPage.tsx`, `admin/LegacyHome.tsx`.
- The whole `pages/_deprecated/` folder from the first pass: `Wiki.tsx`,
  `WikiRedirect.tsx`, `Settings.tsx`, `Dashboard.tsx`, `AgentContextView.tsx`,
  `ValidationDashboard.tsx`, `ValidationDetail.tsx`, `DiscussionPage.tsx`.
- Components that existed only to serve those screens: `FileSelection/`,
  `Ingestion/`, `Curator/`, `CuratorWorkspace/`, `Search/`, `Wiki/`,
  `Discussion/`, `Analytics/`, `PipelineStepper.tsx`.
- `tests/e2e/curator-workspace.spec.ts`, which drove a `/curation` flow that was
  never routed and does not exist.
- `utils/api.ts` reduced to `apiFetch`: its nine screen-specific helpers had no
  remaining caller.

The bundle went from 420.6 kB to 367.5 kB (gzip 110.6 → 100.2 kB) with no route
lost. Kept because the admin screens still use them: `components/icons.tsx`,
`components/ui/*`, and the utility bridge.

---

## 6. Ergonomics decisions worth stating

- **The switcher is session state, not per-page state.** Choosing a knowledge base
  in one screen changes what every other screen shows. A per-page selector would
  reintroduce the ambiguity this work removes.
- **Counts are on the navigation, not in a dashboard.** Pending suggestions,
  candidates, unmapped signals: the number is where the user decides to go, not on
  a separate page they must remember to check.
- **Destructive actions require typing the slug.** Archive is reversible and is a
  single click; deletion drops a database and requires intent.
- **Empty states say what to do next**, and the overview surfaces the next journey
  phase with the action that advances it.
- **Degraded states are explicit.** If the embedding server is down, search says
  so and falls back to graph entities rather than showing "no results".
- **No fabricated numbers.** Metrics come from the instance; the platform page
  probes endpoints and reports failure.

---

## 7. Remaining work (deliberately not done here)

- **Translate the body copy**, or scope the language switch to the chrome and say
  so. Half-translated UI is worse than a clear boundary.
- **Backend surface for the retired pipeline still exists.** `websites`,
  `discovered_files`, `scrape_sessions`, `ingestion_jobs` and their endpoints
  (`/api/v1/websites`, `/api/v1/scraping`, `/api/v1/ingestion`) are now
  unreachable from the UI. Removing them is a data-and-API change, not a screen
  change, and was held back deliberately; the tables are empty on this
  deployment except for rows a legacy import may have left.
- **The utility bridge can go once the admin screens are migrated** to the
  `ds-*` contract. Until then it is what keeps them legible.
- **Discussion threads** need real user identity before they can be re-enabled;
  the current stub user would make attribution meaningless.
- **Dynamic (non-`ds-`) utilities** should be removed from the legacy screens as
  they are touched, shrinking the bridge until it can be deleted.
- **Visual regression coverage.** There is no automated check that a page renders
  with the design tokens; the bridge would have caught the Tailwind defect only
  by inspection.

---

## 8. Editing surfaces (revision 3)

A screen that shows a fact should be able to correct it, where the correction
belongs to the same job. Three gaps were closed:

**Instance name and description.** The write path already existed and worked;
what was missing was reach. It was only available inside Configure → Settings,
two navigations away from the name the user was reading. Editing is now offered
in three places, all through one component (`InstanceDetailsForm`), because a
second copy of the same form is how the two drift:

- **Edit details** on each card in `/kb` — the inline case, where the name and
  description are the first thing on screen;
- Configure → **Settings** → Identity, inside the knowledge base.

An earlier revision also put an inline editor in the workspace header. It was
removed: the header is where the instance is *identified*, and having a second
place to change the same fields made it ambiguous which one was authoritative.
Editing an instance's name and description now happens in exactly one place —
Settings, within that knowledge base.

The slug is displayed read-only: it names the database and the MCP unit, so
renaming it would orphan both.

**Reference sites.** These could only be added or removed. Correcting a URL typo
or widening a scope meant deleting the site and re-adding it — which nulls
`site_id` on every document already discovered there and severs the link between
a document and the source it came from. `PATCH /instances/{id}/sites/{site_id}`
now edits name, URL, scope patterns, discovery mode and schedule in place, and
the documents stay attached. Two rules are enforced server-side rather than in
the form: a site must keep a non-empty URL, and a `one_shot` site cannot carry a
schedule (switching mode clears it).

**Source text.** The text a document contributed to the graph was immutable. A
PDF that parsed with scrambled columns, or a table that lost its headings, could
only be fixed by deleting the document — and with it every fact derived from it.
Documents now have **Edit source text** in their preview pane:

- saving creates a new version with a computed diff, never an overwrite;
- the stored chunks and their vectors are dropped, so the next ingest re-reads
  rather than reporting "already ingested";
- the status policy is explicit, and never advances a document: validated /
  ingested / stale become `validated` (the human who edited it has reviewed it),
  while **rejected and failed re-open as `candidate`** — the correction is
  precisely the reason to look at the document again, and it returns to the
  review queue rather than straight to ingestion. The previous
  `rejection_reason` is kept as history, and the audit event records
  `reopened_for_review: true`;
- **Re-ingest & re-index** runs the pipeline for that one document, so the
  correction reaches the graph without reprocessing the queue.

The audit trail records `reference_site_updated`, `document_content_edited` and
the version bump, with the diff kept in the document's crawl metadata.

---

## 9. Card content is summarisation, not extraction (revision 4)

A card section used to render one line per graph edge:

```
- via **Kakuma** ← **hostedBy** PopulationGroup: **Kakuma Population Group**
- ← **locatedIn** Settlement: **Dadaab**
```

That is a truthful dump of the graph and a useless card. An approved Field
Context Card held 43 words of edge notation for *Protection & Legal Landscape* —
metadata where a reader expects a paragraph. The template's own `instructions`
(1,277 characters of authored guidance for that section alone) were never used.

### What now happens

`services/kb/narrative.py` builds a numbered evidence set per section — graph
facts phrased as sentences, plus source passages ranked by section overlap — and
asks the reasoning model to write prose that cites each one. The template's
`instructions` and `curation_note` are passed as the brief.

Three guarantees, each with a mechanism rather than a promise:

- **Grounding.** A post-generation check recomputes every sentence. It is kept
  only if it cites at least one evidence item, introduces no number that its
  cited items lack, and does not speak about "this proposal" or "this card".
  Measured on a full card: 0 fabricated numbers, and uncited assertions fell from
  ~18% of sentences to ~7% — and the remainder are explicit gap statements.
- **Honesty about failure.** Each section carries `mode`: `narrative`,
  `evidence` (deterministic fallback, model unavailable), or `gap` (no evidence at
  all). The UI badges it, so a fallback is never mistaken for a summary.
- **Bounded cost.** Generation is per section. Card creation and suggestion
  acceptance stay deterministic and instant; prose is written immediately after,
  one request per section, with visible progress. A single bulk call took 3m13s
  for ten sections, which no proxy will hold open.

### What a section reads like now

> Kenya's legal landscape for displaced populations is anchored by the Kenya
> Refugee Act 2021, which establishes the statutory framework for registration,
> documentation, and access to services [4]. This legislation underpins the
> operational response coordinated by the Kenya Refugee Response Plan 2025, which
> integrates protection with WASH, health, nutrition, education, and livelihoods
> [4]. …

Whereas a section with genuinely thin evidence says so in one sentence rather
than padding: *"The evidence does not cover voluntary return conditions, local
integration legal frameworks, resettlement quotas, or complementary pathways."*

### Controls

- **Regenerate** on any section, and **Summarise all sections** on a card.
- Hand-edited sections are preserved; regenerating one asks for confirmation
  first (`force: true`), and a bulk run skips them and reports how many it kept.
- The evidence list behind every section is disclosed under the text, and the
  number of sentences removed by the grounding check is shown when non-zero.

### Remaining limits

- Sections still repeat shared facts (population totals recur across three
  sections) because the evidence genuinely contains them once and the model
  reuses them. Splitting evidence per section by extraction rather than by
  ranking is the next improvement.
- Section generation costs ~15–20 s each on the local 30B model; a card is
  therefore a ~3-minute operation, which is why it is chunked.
- The grounding check is syntactic (citations and numbers). It catches
  fabrication of figures and unattributed claims, not subtly wrong reasoning.

---

## 10. Reference sites: credentials, real discovery, and section-scoped evidence (revision 5)

Three defects behind one complaint — "the candidate list is not refreshed, and I
cannot add a Cloudflare token".

### 10.1 Discovery was not discovering

The old path fetched the declared page once, kept same-origin links, and stored
each link's **anchor text as the document body**. Two consequences, both visible
on screen:

- every candidate had a content hash of its *title*, so the registry filled with
  rows that carried no text and could never be ingested;
- re-running discovery recomputed the same hashes, so every candidate was
  suppressed as a duplicate — the list genuinely never changed.

`services/kb/discovery.py` replaces it with a bounded crawl:

- the seed page plus its same-scope links, fetched concurrently (6 workers),
  capped at 24 pages;
- each page reduced to text with `script`/`style`/`nav`/`footer`/`form` removed;
- metadata extracted per document: title (`og:title` → `<title>` → `<h1>`),
  description (`og:description` → `meta description`), canonical URL, content
  type from the response header (not the file extension), publication date
  (`article:published_time` → `dc.date` → `<time>` → date in the URL), language;
- binary documents (PDF, DOCX, XLSX, CSV) parsed with PyPDF2 / python-docx /
  openpyxl, so a discovered PDF is *ingestible* rather than a title with no body;
- a hash of the extracted text, so **changed content produces a new version** and
  unchanged content is a genuine duplicate.

Discovery now returns a report — `fetched`, `links_found`, `blocked`, `errors`,
`auth` — and the UI states it. A site that answers 403 to an unauthenticated
request used to yield an unchanged empty list; it now says *"1 blocked (no
Cloudflare credentials)"*.

### 10.2 Cloudflare Access on the site

`kb_reference_sites` gains `cf_access_client_id`, `cf_access_client_secret` and
`cf_token_url`, editable in both the add and the edit form.

- Both mechanisms are supported: a **service token** (`CF-Access-Client-Id` /
  `CF-Access-Client-Secret`) and, when a token URL is set, an **OAuth2
  client-credentials bearer token**, which is what the legacy crawler used.
- The secret is **write-only**. It is stored, never returned by any endpoint;
  `as_dict` reports `has_cloudflare_credentials` instead. Sending `""` clears it,
  omitting the field keeps it.
- Detection is explicit: a sign-in or challenge page served as HTTP 200 is
  recognised and reported as blocked, not stored as a document.

The three columns are added to existing instance databases on startup
(`provisioning.upgrade_all_instances`), because `create_all` never alters an
existing table.

### 10.3 Evidence is partitioned, not re-ranked

Ranking could not stop sections repeating: the population total is the strongest
match for *every* section, so every section quoted it. `narrative.assign` now
partitions the pool:

1. each item goes to the section with the highest token overlap;
2. a section that collected more than its share releases the weakest items back
   (measured: one broad section held 20 of 33 items and six sections got none);
3. the released remainder is distributed round-robin to the starved sections,
   each item consumed once.

The pool itself also expands to the entity's **neighbourhood** (two hops). A
country card draws on its settlements, operation and legal frameworks; with the
entity's own edges alone the pool was 7 items for 10 sections.

Measured on the demo instance: pool 33 items, every section 2–5 items, **zero
items assigned twice**, five of five openings distinct.

### Verified

- Fixture-site crawl: title, `og:description`, `article:published_time`, CSV body,
  external link excluded; re-running produced identical hashes (duplicates), and
  editing a page produced `updated: 1` with a new version.
- Credentials over HTTP: set → `has_cloudflare_credentials: true`, secret absent
  from the response; cleared → false; client ID preserved when only the secret is
  replaced.
- Real site (reporting.unhcr.org) returns 403: reported as `blocked` with
  "Configure Cloudflare Access credentials", not as an empty result.
- 24 backend tests pass, including 11 new ones covering link scoping, metadata
  extraction, login detection, CSV reading, credential headers, and evidence
  partition (no duplicate assignment, no starved section, greedy section capped).

### Still limited

- Crawling is one hop from the seed. A site whose documents sit two clicks deep
  needs a sitemap reader; `robots.txt` is not yet consulted.
- Recurring schedules are still stored, not fired by a worker.
- A scanned PDF with no text layer is reported (`extraction_note`) and stored
  with its bytes-hash, but OCR is not part of the pipeline.

---

## 11. Crawling depth, scheduled discovery, OCR (revision 6)

Three limits named in §10 are closed.

### 11.1 Depth, robots.txt and sitemaps

Crawling was one hop from the seed. A documentation site hides its documents two
or three clicks down, so `discover` is now a bounded breadth-first walk:

- **depth** 0–2, per site (`scope.max_depth`, default 2), selectable in the form;
- **robots.txt** is read first and obeyed per URL. An unreadable robots file is
  treated as permissive — a site that errors on `/robots.txt` must not become
  uncrawlable — and refusals are counted in the report, not silently dropped;
- **sitemaps** are read from the `Sitemap:` lines in robots and from
  `/sitemap.xml` / `/sitemap_index.xml`, following `<sitemapindex>` one level.
  Relative `<loc>` values are resolved against the sitemap's own URL, which is
  how most real sitemaps are written.

Verified against a fixture: `max_depth=1` yields `Home, A`; `max_depth=2` adds
`Deep Doc`; the sitemap-only document is found; the robots-disallowed path is not
fetched; the report counts 1 denial.

Budgets are explicit (`KB_DISCOVERY_MAX_FETCHES` 60, `MAX_DEPTH` 2,
`MAX_SITEMAP_URLS` 200), so a big site cannot turn one click into an hour of
crawling.

### 11.2 Schedules that fire

`discovery_mode=recurring` plus a schedule was stored and displayed, and nothing
ever ran. `services/kb/scheduler.py` closes that with an APScheduler timer
started at boot:

- every `KB_DISCOVERY_TICK_SECONDS` (60) it computes which sites are due from
  their own `last_discovered_at`, so the tick bounds lateness, not frequency;
- an unknown schedule is **never** due — otherwise a typo would crawl on every
  tick;
- one-shot sites and archived sites are never due;
- each run takes a **session-scoped PostgreSQL advisory lock** per site, so four
  workers noticing the same site produce one crawl. The lock is taken and
  released on the same held connection, because `pg_advisory_unlock` on a
  different pooled connection would leak the lock forever;
- `KB_DISCOVERY_SCHEDULER=off` disables it.

Verified: a daily site backdated three days reports as due, one `run_due_sites()`
call created 2 candidates, refreshed `last_discovered_at`, and the site then
reported not-due.

### 11.3 OCR for scanned PDFs

A PDF with no text layer produced an empty document that ingestion could only
reject. The image now installs `tesseract-ocr` and `poppler-utils`, and
`ocr_pdf` renders the first 15 pages at 200 dpi and runs OCR:

- bounded by page count and CPU timeout, because a 200-page scan is minutes of
  work for a document no curator has accepted yet;
- if OCR is unavailable or produces nothing, the document still enters the
  registry but with an `extraction_note` explaining why, so it is visible rather
  than mysteriously empty;
- the note travels to the candidate row in the UI.

Verified on a generated image-only PDF: 0.5 s, correct text including
"62% to 78%", note `OCR (1 page(s))`. The image is ~90 MB larger.

### Still not done

- `robots.txt` `Crawl-delay` is not honoured (pacing is the fixed worker pool).
- A sitemap over 200 URLs is truncated rather than paged.
- OCR is English-only; `tesseract-ocr-<lang>` packages would be needed per
  language, and the language is not yet inferred from `html lang` or the document.

---

## 12. Card anchoring, history, discussion (revision 7)

Three complaints, one cause: a card was a page you could read but not a *place*
you could work. It had no address, no memory of what changed, and nowhere to
argue with it.

### 12.1 A card is now an address

`Edit in workspace` used to drop you at `/kb/<instance>` — the top of the
instance, with the first card selected. Nothing said which card you came from.

The workspace now accepts:

- `?tab=wiki&page=<pageId>` — open that card;
- `&section=<sectionKey>` — scroll to it and outline it briefly;
- `&view=history|discussion` — open that card view.

`/cards/<id>` links to all three, so `Edit in workspace`, `History` and
`Discussion` each land on the right thing. Choosing another card, or a section
badge, writes the anchor back to the URL, so the address bar always describes
what is on screen and a copied link reopens it.

### 12.2 Regeneration keeps your place

Regenerating a section refetched the page *and* the whole card list through a
loader that blanked the panel, then reset scroll to the top. The section you had
just asked about was the one thing you could not see.

Now:

- the response carries the updated page, so it is applied to state directly;
- the page-list refresh is silent (a `silent` flag threaded through both the
  workspace and the panel), so no skeleton replaces the card;
- scroll position is captured and restored, then the regenerated section is
  scrolled back into view and outlined;
- the notice states which mode the section landed in — `narrative`,
  `factors` fallback, or coverage gap.

### 12.3 History as a diff

`kb_page_revisions` records a snapshot on every mutation: creation, manual edit,
single-section regeneration, full regeneration, approval, suggestion applied,
suggestion reverted, restore. Each row carries the change type, the actor, the
sections it touched and the whole section document.

The History tab lists revisions and, for the selected one, diffs **each changed
section against its predecessor** at sentence granularity — a generator rewrites
sentences, so line-wrapping diffs would mark everything as changed. Added and
removed sentences are coloured, counted, and marked in text as well as colour.

`Restore this version` is offered because a history you cannot act on is only a
log. A restore is a **new** version whose content equals the old one; the
history stays append-only, so a mistaken restore is itself reversible.

Cards that predate this feature get a `baseline` revision at their current
version on startup, so an approved card opens with a starting point rather than
"no history yet".

### 12.4 Discussion and issue disambiguation

`kb_page_comments` holds notes on a card, optionally anchored to one section,
with a kind of `note`, `issue` or `decision`. The Discussion tab lists open
notes (resolved ones behind a toggle), and each note can jump to the section it
is about. Resolving a note closes it without deleting it, so the reasoning behind
a decision survives; a `decision` note is where "Kakuma is 310,000, per the
February 2025 statistics" lives next to the section that quotes it.

A comment cannot be anchored to a section that does not exist — the API rejects
it rather than storing a dangling reference.

### Verified

- Full cycle on a seeded instance: baseline v1 → manual edit v2 →
  regenerate v3 → restore v2's content as v4, with v3 still present.
- History API returns the chain `created → section_edited → section_regenerated
  → restored`; diff of the edited section measured 27 → 1,016 characters.
- Comments: issue + decision anchored to a section; resolving one leaves one
  open; unknown section rejected with `Unknown section`.
- Diff utility checked directly: sentence-level add/remove with correct counts.
- 47 backend tests pass, including six new database-backed ones for revision
  append, restore-as-new-version, comment anchoring and idempotent backfill.

### Still limited

- The diff is per section and sentence-based; there is no side-by-side or
  word-level view.
- Comments are flat — no replies or mentions — and not yet shown on the public
  card view, only in the workspace.
- A restore does not reopen a resolved comment that may have justified the state
  being replaced.

---

## 13. Reader width: measured, not assumed (revision 8)

Opening a card in the workspace put three panes side by side — section menu,
card list, card — and the middle of the card came out unreadable. Measured with
headless Chromium against the running app at a 1200 px shell:

| layout | section menu | card list | card column | characters |
|---|---|---|---|---|
| three panes, before | 240 px | 320 px | 454 px | **56** |
| history tab, before | — | — | diff **168 px** | unusable |

Two separate defects:

1. **The prose fell below the design system's 65-character floor.** Three panes
   plus gaps consumed 664 px of an 1104 px shell before any text was drawn.
2. **The History tab nested a second two-column split inside the already-narrow
   card column**, leaving the monospace diff about 168 px wide — narrower than a
   single URL.

### What changed

**Panes are collapsible, at two levels.**

- Workspace menu: `Full` (labels) · `Compact menu` (icon rail, 52 px) · `Focus`
  (no menu). The choice persists per browser and is announced with
  `aria-pressed`; every rail icon keeps its accessible name.
- Card list: `Hide` collapses it, `Show cards (n)` restores it, also persisted.
- Focus mode keeps an always-visible `Show navigation` control, so the menu can
  never be lost.

**The default is `Compact menu`, not `Full`.** Measured, three labelled panes
cannot reach 65 characters inside a 1200 px shell; the rail gives 87. `Full`
remains available for readers who prefer labels and still reaches 69 characters
because the pane widths were tightened (menu 15rem → 12.5rem, list 20rem → 16rem).

**Below 1200 px the card list stops being a column** and becomes a selector
above the card. At 1024 px three panes measured 48 characters; with the selector
the card gets 81. The shell also already collapses to one column at ≤900 px.

**The History tab uses a horizontal revision strip**, not a side column. The
diff now measures 704–800 px instead of 168, with 3 removed / 2 added rows
rendered from real revisions.

**Container queries instead of viewport queries.** `ds-table--stack` collapsed
to cards only below a *viewport* width, so a five-column table inside a 440 px
pane stayed a five-column table. The workspace content column is now a
container and stacks its tables and two-up field grids based on its own width.
Verified: at a 704 px column the table header collapses to 1 px and rows render
as labelled cards; at 852 px it stays a table.

**Prose measure enforced.** `.kb-prose` caps card text at the design system's
70-character measure with a 16 px floor and 1.7 leading, instead of filling
whatever width the column happens to have.

### Measured result

Headless Chromium, real `kbp_29c28b9ed181470a`, three layouts × six viewports:

- **zero horizontal overflow** at every combination, including 360 px;
- minimum rendered font **14 px** everywhere (the spec floor);
- card text **69–87 characters** at every desktop width, 35 at 360 px;
- history diff **704–800 px**, revision strip scrolls horizontally rather than
  shrinking, restore control reachable.

### Also fixed

Two type errors the build had been hiding, because Vite does not typecheck:
`scope_depth` was missing from the registry form state, and the evidence type
lacked `url`. Both are real bugs (`ReferenceError` on the add-site form and on
evidence links) that only a typecheck caught.

### Still limited

- `Full` at 1024 px is only reachable by resizing above 1200; below that the
  selector replaces the list, so the label is not offered there.
- No automated visual test runs in CI; these numbers came from a manual headless
  pass and will drift unless someone repeats it.

---

## 14. Template editing under compliance control (revision 9)

Card templates were readable and validated but **not editable**: `update_template`
existed in the API with no screen behind it, so the six authored templates were
effectively immutable. Making them editable is the easy half. A template decides
what every card contains and which ontology fields back each section, so a bad
edit is not a broken screen — it is a stream of cards with empty sections that
nobody notices for weeks.

### The contract

`services/kb/compliance.py` returns three severities with different consequences:

- **error** — refused. Saving is blocked; there is no override, because a
  template mapping to a field the ontology does not have will silently produce
  empty sections forever.
- **warning** — saved, but reported. These catch templates that render and still
  produce poor cards.
- **impact** — the edit changes cards that already exist. Saving is blocked until
  the caller acknowledges it; acknowledging marks those cards `stale`.

### Rules

Errors: unknown entity type; no sections; a section with no name or key; duplicate
keys; duplicate names; a non-positive or non-numeric word limit; and a structured
`fields` entry that is neither a property of the entity type nor a declared
relationship.

Warnings: missing or thin instructions (<80 characters — the generator improvises,
which is how cards go generic); no mapping at all, so nothing can ground the
section; prose `graph_sources` that name no known ontology type; word limits
outside 40–4000; near-duplicate section names (≥0.86 similarity, an editing slip);
and a `live` section that maps no fields to display.

The rules cover both ways a section maps to the ontology, because the authored
templates use prose: `graph_sources: ["LegalFramework nodes"]` is checked softly
(warning if it names no real type), while structured `fields` are checked strictly.
A validator that only looked at `fields` would have passed every shipped template
vacuously — they all have `fields: []`.

### Versioning and consequence

- `kb_card_templates` gains `version` and `updated_by`; every accepted edit
  increments the version and records the actor.
- An edit that removes a section used by cards, or adds one, requires
  `acknowledge_impact: true`; acknowledging sets those cards to `stale` and audits
  `card_marked_stale` with the template version.
- The compliance report is returned with the saved template, so the editor can
  show what was accepted, not only what was rejected.

### The editor

`TemplateEditor.tsx` — reachable from **Edit** on any template card — edits the
name, description, entity type and every section field, with add / remove / reorder.
Compliance is recomputed on each change and shown continuously: errors listed,
warnings collapsible, impact in an acknowledgement block. **Save is disabled while
any error stands or an unacknowledged impact exists.** Section keys regenerate from
the name only while the key is still the auto-derived one; a key a curator settled
on is never silently rewritten, because it is the identity used in URLs and diffs.

### Bug found and fixed

`approve_page` wrote a revision snapshot without incrementing the page version, so
approving a card a second time collided with the existing `(page_id, version)`
revision and returned 500. Approving now bumps the version, and `_snapshot_page`
bumps as a backstop if a revision already exists at that number — a status change
is a change, and the history is append-only.

### Verified

- 22 new compliance tests, including one that asserts **the six authored templates
  pass their own rules** — the shipped set is the reference, so it must comply.
- Live, against the demo instance: the authored KC-2 reports valid with zero
  warnings; an unknown field is refused with a message naming the field; a duplicate
  key is refused; removing a section reports `sections-removed` with 1 affected
  card; saving without acknowledgement is refused; saving with it produces template
  v2 and marks 1 card stale.
- In the browser: the editor opens on KC-2 with 10 sections, compliance shows
  `valid`, save reads "Save as version 4"; blanking a section name produces errors
  and disables save; no page errors.
- 64 backend tests pass across the knowledge-base suites.

### Still limited

- There is no diff between template versions in the UI; the version number and
  actor are recorded, the content change is not shown side by side.
- Impact analysis is per section key. Changing a section's *instructions* affects
  future generation but does not mark existing cards stale, which is deliberate —
  the cards are still valid — but it does mean a curator may not notice that a
  regeneration would now produce different text.
- The compliance rules do not check that `graph_sources` mentions the *right* type
  for the section, only that it mentions some known type. Semantic fit remains a
  curator judgement.

---

## 15. Discovery: visible runs, candidates only, honest provenance (revision 10)

Three expectations, one of which exposed a real data defect.

### 15.1 A run that finds nothing is now a recorded outcome

Refreshing discovery appeared to do nothing. The registry was the only feedback,
and "unchanged" and "blocked" look identical there. `kb_discovery_runs` records
every attempt — manual or scheduled — with the full crawler report:

- `outcome`: `ok` · `empty` · `blocked` · `error`
- counts: discovered, created, updated, duplicates, fetched, blocked,
  robots-denied, duration
- the complete report: seed status, links, sitemaps, redirects, errors

The Sites tab shows the latest outcome per site with a `Log (n)` panel listing the
runs and their details. `empty` is called out specifically, because a working crawl
that surfaces nothing usually means the scope patterns match nothing or every page
was unchanged — a different problem from being blocked.

Measured on a real site (`doc.rust-lang.org/book/`): first run `ok, 6 created`,
second run `empty, 7 duplicates, 7 fetched`. On the demo's protected UNHCR site:
`blocked, seed HTTP 403 — configure Cloudflare credentials`.

### 15.2 Discovery cannot ingest

Pinned structurally and by test: the crawler emits no `status` field at all, so
nothing can arrive pre-approved; `discover_site` inserts candidates only; and the
pipeline ingests only documents a curator set to `validated`. Verified end to end —
two discovered documents stayed `candidate`, and after validating one, the pipeline
ingested exactly one.

The Sites tab states the rule in place, and a finished run that produced documents
offers **Review in registry** rather than leaving the curator on the sites page.

### 15.3 The defect: a foreign canonical became our provenance

While verifying, the registry held *"Home | Qatar Fund for Development"* whose
canonical URL was `as-prd-web25-wfe-qac-01-….azurewebsites.net`. The site publishes
`<link rel="canonical" href="https://as-prd-…azurewebsites.net/">` — a staging host
in its own markup — and `extract_metadata` adopted it verbatim.

That is provenance corruption from a source misconfiguration: the registry, and
later every card citing the document, would point at a host the curator never
declared. Two guards now:

- a canonical is accepted **only when it stays on the same site** (ignoring a
  leading `www.`); otherwise the page's real URL is used and the rejected value is
  kept in `crawl_metadata.canonical_ignored`;
- a link that **redirects off the declared site** is not registered at all — it is
  counted in `offsite_redirects` and named in the run report. A seed that redirects
  off-site is reported as `redirect_off_site` with both URLs, because the declared
  address is then not where the content lives.

The existing bad document was repaired: canonical reset to
`https://www.qatarfund.org.qa/`, status back to `candidate`, and the replaced value
kept in its metadata with an audit event.

### Verified

- 70 backend tests pass, including six new ones for canonical safety and one
  asserting the crawler never emits a registry status.
- Live HTTP: discovery → 6 candidates, 0 ingested, run logged `ok`; second run
  `empty`; run log lists both with counts and duration.
- Browser: the Sites tab shows the "never ingested automatically" statement, the
  per-site outcome and a working `Log (n)` panel showing `blocked` with the cause;
  no page errors.
- Registry tab lists 7 documents with status tabs (`candidate 1`, `validated 1`,
  `ingested 4`, `rejected 1`).

### Still limited

- There is no UI to correct a document's canonical URL; the repair above was done
  through the service. Editing source *text* exists, editing its address does not.
- A `stale` document still hashes as a duplicate, so re-discovering it after a
  soft delete is suppressed by design. Re-adding corrected content requires either
  a changed body or an explicit re-open.
- Run history is capped at the 50 most recent runs per query with no pruning job.

---

## 16. One place to edit an instance (revision 11)

Removed the **Edit name & description** button from the workspace header. The
header now only identifies the instance — name, status, description — plus the
reading-width control.

The reason is the same one that has driven the rest of this work: two controls for
one field make neither authoritative. An inline editor in the header and an
Identity section in Settings both wrote the same two fields through the same
component, so they never disagreed in data, but they did disagree in *expectation*:
a curator could not tell which was the "real" one, and the header carried a
mutation affordance on a screen otherwise dedicated to reading.

Instance name and description are now edited in exactly one place: **Settings →
Identity**, inside that knowledge base. Thresholds remain in **Settings →
Retrieval & review**.

Verified in the browser: the workspace header contains only `Full` / `Compact menu`
/ `Focus`, the description paragraph is intact, "Edit name & description" no longer
appears anywhere, and Settings → Identity still exposes both fields with a working
`Save details`. No page errors.

Still present, and deliberately not touched: **Edit details** on each card of the
`/kb` list. That is a list-management affordance outside any knowledge base, not a
second editor inside one — but if the same "one place" rule should apply there too,
it is a one-line removal.

---

## 17. Finding the PDFs (revision 12)

Measured, not guessed. A fixture site referencing documents in every style real
sites use, crawled by the shipped code, returned **4 of 9** expected PDFs:

```
ok   /docs/plain.pdf          MISS /docs/embedded.pdf   (iframe)
ok   /docs/relative.pdf       MISS /docs/object.pdf     (object)
ok   /docs/section-doc.pdf    MISS /docs/embed.pdf      (embed)
                              MISS /docs/deep-doc.pdf   (depth)
```

Four separate defects, each with a different cause.

### 17.1 Only `<a href>` was read

`<iframe src>`, `<object data>`, `<embed src>`, `<source src>` and
`<link rel="alternate" type="application/pdf">` are how sites embed PDFs in a
viewer rather than link to them. `extract_targets` now reads all of them.

### 17.2 Documents could not be reached beyond the page-depth limit

The worst one, and the direct cause of "all sub pages" failing. Documents were
pushed onto the same queue as pages, so a PDF linked from a page at the depth
limit landed at depth+1 and was never fetched. On the fixture, a PDF two pages
deep was unreachable at the default depth of 2.

Pages and documents are now **separate queues**. A document is a leaf: it is
collected from every fetched page at any depth, and documents drain *before* more
pages are fetched, because they are the reason the site was declared. Depth now
bounds crawling, never discovery.

### 17.3 Documents on a subdomain or CDN were rejected

`_same_scope` compared `netloc`, so `cfpub.epa.gov` was "a different site" from
`www.epa.gov`. That silently discarded every PDF on a `data.` / `cfpub.` / CDN
host — which is where most organisations actually put them.

Off-site rules are now split by kind:

- **pages** are never followed off-site (crawling another site is out of scope);
- **documents** are collected when the host shares the registrable domain
  (`data.unhcr.org` from `www.unhcr.org`) or is explicitly allowlisted per site
  (`scope.document_hosts` — a CDN or data portal);
- a document that is still not permitted is **reported**, not silently dropped,
  so a curator learns the host and can allowlist it.

Registrable-domain comparison is a small heuristic with a two-part-suffix table
(`co.uk`, `co.ke`, …), deliberately keeping `azurewebsites.net` a different
organisation from whatever is hosted on it — the failure mode found in revision 10.

### 17.4 The per-page link cap starved documents

`MAX_LINKS = 40` took links in document order, so on a page with a 50-item
navigation the documents at the bottom were cut. Documents are now ordered first
in the extraction result, and the cap is raised to 400 because extraction only
enqueues — it does not fetch.

Also: a host comparison bug where `netloc` carried the port, so an allowlisted
`localhost` never matched `localhost:45049`.

### Measured after

- Fixture: **9 of 9** — plain, relative, uppercase (`.PDF`), iframe, object,
  embed, `link rel=alternate`, query-string (`?file=report.pdf`), and a PDF three
  pages deep.
- Real site (`epa.gov/report-environment`, depth 1): previous code **0 PDFs**
  (127 anchors, none matching `.pdf`); now **13 PDFs** and 146 candidates, all
  `candidate`, none ingested. The PDFs are on `cfpub.epa.gov` — the subdomain
  case from 17.3 — and one is `EPAROE_FINAL_2008.PDF`, uppercase.

### UI

The site form gains **Document hosts** (comma separated, optional) with the
statement that the site's own subdomains are automatic. The run log reports
`document(s)` found, `queued`, and `document(s) on other hosts` — the last being
the actionable one.

### Verified

- 26 discovery tests, including eight new: every reference style extracts, pages
  and documents separate, documents ordered first, first-party subdomain allowed,
  foreign host reported, foreign host collected when allowlisted, foreign page
  never crawled, port-insensitive host comparison.
- 72 tests pass across the knowledge-base suites.
- Browser: the Document hosts field renders, no page errors.

### Still limited

- A document served with no document extension *and* no recognisable path hint
  (`/get?id=42` on any host) is only found if it is same-site, because it cannot
  be identified as a document before fetching.
- `application/pdf` served at a URL that looks like a page is classified as a page
  and consumes depth; it is still fetched and stored, just not prioritised.
- `MAX_FETCHES` (150) still bounds a run; a site with 400 PDFs needs a larger
  budget or several runs.

### 17.5 Pacing, discovered on a real site

Re-running discovery on the site that motivated the report (`ec.europa.eu`
funding & evaluations) exposed a second defect, this one introduced by the fix:
**282 of ~400 requests came back HTTP 429**. Six concurrent fetches hammered the
portal, it rate-limited us, and the crawl lost most of the site while behaving
badly toward a public service.

An adaptive `Pacer` now paces every request:

- a minimum interval between request starts, seeded from `robots.txt`
  `Crawl-delay` when the site states one;
- on 429/503 the interval doubles (or takes the site's `Retry-After`), and the
  *whole crawl* slows, not one request; concurrency drops from 6 to 4;
- interval relaxes slowly after successes, never below the floor;
- the ceiling is 1.5 s — measured, an uncapped backoff reached 4.7 s per request
  and turned a 150-page crawl into **24 minutes**.

Because a polite crawl of a large site genuinely needs minutes, a synchronous
request cannot wait for it. A `TIME_BUDGET` (120 s) now bounds a run, enforced
**per request** rather than per batch — checking only between batches overshot to
6 minutes. A truncated run reports a distinct outcome, `partial`, which is not an
error: re-running resumes, because collected documents are deduplicated by hash.
Successive runs on the same site found 77 → 4 → 2 new documents, converging.

Measured after: 150-cap crawl bounded to **2m06s**, outcome `partial` with
`truncated_reason: "time budget of 120s reached"`, and the same 77 PDFs found.

### 17.6 Discovery is a job, not a request (revision 13)

The limits named above were structural, not tuning. A polite crawl of a real site
takes minutes; an HTTP request cannot hold that, so the run was truncated and the
curator was told to press the button again. That is not a workaround, it is a
workflow that cannot finish.

`POST .../sites/{id}/discover` now returns **202 in ~20 ms** with a run id, and
`services/kb/discovery_jobs.py` drains the site in the background:

- **chunks**: each bounded by `KB_DISCOVERY_CHUNK_SECONDS` (45 s), up to
  `MAX_CHUNKS` (40) per job;
- **resumable**: a truncated chunk hands back its frontier — pages, documents and
  the seen set — and the next chunk *continues* instead of re-crawling from the
  seed. Without this the job would re-fetch everything each time and could never
  finish a large site, which is the same failure in a new costume;
- **observable**: the run row carries `status` (`queued` / `running` /
  `completed` / `failed` / `interrupted`), `chunks`, `remaining`, and cumulative
  counts, so the UI shows a run that is still going instead of a spinner;
- **safe**: the same per-site advisory lock as the scheduler, so a manual run and
  a scheduled run of one site cannot fight; a two-worker pool, so sites are still
  crawled politely;
- **honest about death**: `interrupt_stale_runs()` at startup marks runs left
  `running` by a killed process as `interrupted` rather than leaving a permanent
  spinner.

The UI starts the run and polls every 3 s, reporting chunk progress
(*"Crawling “ECHO”: 2 chunk(s), 34 new, 5 URL(s) queued…"*) and then the final
outcome. Navigation away does not stop the crawl, which is the point.

**Verified:** a start returns `202` in 18–37 ms; a real run completed in the
background over 3 chunks with progress visible at each poll; a chunked crawl
against a 40-page / 20-PDF fixture discovered **20 of 20** PDFs across 11 chunks,
identical to a single long run — the resume path loses nothing.

### Still limited (jobs)

- Progress is polled, not pushed; a server-sent event would be tidier.
- A job that hits `MAX_CHUNKS` is reported `partial`; continuing needs another run
  (which resumes cheaply because documents deduplicate by hash).
- Chunk time budget is global, not adaptive to the site's rate limiting.

### Still limited (pacing)

- Discovery is synchronous. A large site cannot finish in one request; the
  curator re-runs. Background execution is the real fix and is not built.
- `Retry-After` given as an HTTP date rather than seconds is ignored.
- Pacing is global to the run, not per host: a crawl that hits documents on a
  CDN is slowed by the main site's limits too.
