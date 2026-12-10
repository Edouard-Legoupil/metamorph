# Metamorph frontend

React + TypeScript SPA, built with Vite. In the default deployment the bundle is
built into the backend image and served by FastAPI as static files, so there is
one origin and no CORS surface in production.

## Scripts

```bash
npm run dev              # Vite dev server with hot reload
npm run build            # production bundle into dist/
npm run typecheck        # tsc --noEmit — the type gate CI runs
npm run test:unit        # vitest
npm run test:unit:watch
npm run test:e2e         # playwright (chromium)
```

## Layout

```
src/
  App.tsx                    routing
  pages/
    KnowledgeCards.tsx       card list (Consult)
    KnowledgeCardDetail.tsx  one card: sections, history, discussion
    SearchPage.tsx           hybrid search
    Login.tsx                session sign-in
    admin/                   users, teams, taxonomy, system
    kb/
      InstancesPage.tsx      knowledge-base list and creation
      WorkspacePage.tsx      the per-instance workspace (tab host)
      panels/                one panel per tab — see below
      kbApi.ts               the typed client for /api/v1/kb
      activeInstance.ts      the selected instance, persisted
  components/               NavBar, InstanceSwitcher, ui primitives
  styles/                   design-system tokens
```

### Workspace panels

| Panel | Layer | Purpose |
|---|---|---|
| `OverviewPanel` | Manage | Journey, counts, next action |
| `RegistryPanel` | Manage | Reference sites, discovery runs, documents |
| `SuggestionsPanel` | Manage | The suggestion queue |
| `WikiPanel` | Consult | Cards for this instance |
| `OntologyPanel` | Configure | The ontology, its population, unmapped signals |
| `TemplatesPanel` / `TemplateEditor` | Configure | Card templates, under compliance control |
| `SettingsPanel` | Configure | Governance, search weights, model providers |
| `PageHistory` / `PageDiscussion` | Consult | Diff-style history, section-anchored comments |

## Conventions

- **`src/pages/kb/kbApi.ts` is the only place that builds KB URLs.** It resolves
  them against the runtime API base (`/config.js`), which is what prevents the
  doubled `/api/v1/api/v1` prefix that once made every workspace request 404.
- **The design system is token-driven.** Sizes and spacing come from
  `src/styles/`; no component hard-codes a colour. The card measure (65–75
  characters) and a 14px minimum font are maintained across 360–1920px.
- **Degradation is shown, not hidden.** A section without a narrative is labelled
  `facts only`; a missing one is a `coverage gap`. The UI never renders an empty
  card as though nothing were wrong.
- **Unit tests sit beside the code** where the logic is pure (`diff.test.ts`,
  `activeInstance.test.ts`).

## Development against a running backend

```bash
npm run dev            # http://localhost:3000, proxying /api and /mcp to :8000
```

`vite.config.ts` proxies `/api` and `/mcp` to `http://localhost:8000`; change
the target there if your backend is elsewhere.
