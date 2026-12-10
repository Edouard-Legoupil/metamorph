# ADR-0002 — Reaching a protected document: service tokens, viewers, and block classification

**Status:** accepted
**Date:** 2026-12-10
**Context:** proposing-drafter (`proposal_drafter/backend/utils/scraper.py`) reads
UNHCR reports that sit behind Cloudflare. Metamorph has two scraping paths — the
knowledge-base discovery crawler and the legacy website crawler — and they
disagreed about how to authenticate.

---

## Decision

1. **One implementation of the Cloudflare Access credential**:
   `app/services/document_access.py`. Both crawlers call it.

2. **A service token is presented as two headers**, `CF-Access-Client-Id` and
   `CF-Access-Client-Secret`, on every request. No token exchange is involved in
   that mechanism.

3. **An OAuth2 bearer is minted only when the operator supplies a `token_url`.**
   The endpoint belongs to the deployment's own Access domain
   (`https://<team>.cloudflareaccess.com/...`), so there is no correct default and
   none is invented.

4. **A PDF.js viewer URL resolves to the document it displays**, before fetching.
   The `file` parameter is decoded; an absolute value is used as-is; a relative
   one resolves against the viewer page's own directory, which is how a browser
   resolves it.

5. **A block is classified, and the remedy follows from the classification**:
   `challenge` (bot management — a browser, not a credential), `access` (a service
   token), `throttled` (slow down). The crawler retries with a credential only for
   `access`.

6. **A site's credential wins, and the deployment's is the fallback.** The
   environment (`cfAccessClientId` / `cfAccessClientSecret` — the names
   proposal-drafter uses) is read through `resolve_credentials`, so a deployment
   is configured once. A *half* site credential is not completed from the
   environment: an id with no secret is a typo, and pairing it with a secret that
   belongs to a different token turns a mistake into a mystery.

---

## Why

Measured 2026-12-10: `curl https://www.unhcr.org/evaluation` returns

```
HTTP/2 403
cf-mitigated: challenge
server: cloudflare
```

A service token does **not** satisfy that. The previous discovery message —
"the site is protected. Configure Cloudflare Access credentials" — sends an
operator to fix something that cannot fix this, and the failure looks like an
empty site rather than a refused one.

The legacy crawler had a second, separate defect: it minted a bearer from a
hardcoded global URL (`https://www.cloudflare.com/cdn-cgi/access/cfaccess`) and
sent only `Authorization: Bearer`, so a *working* service token was never
presented at all. Two paths, two wrong answers.

The viewer problem is the same shape: `/media/123/pdf.js/web/viewer.html?file=/a.pdf`
is a shell. Fetching it yields a toolbar and no report text, which the pipeline
cannot distinguish from a document with no content. Proposal-drafter resolves the
`file` parameter for this reason; Metamorph now does the same, in one place.

## Consequences

- A site behind an Access policy works once its service token is configured on
  the reference site (both `kb_reference_sites` and `websites` already carry the
  columns; only the application changed).
- A site behind bot management still fails, but the run report says why and what
  would help. That is a deliberate non-goal: solving a challenge needs a browser
  and an arrangement with the publisher, not a crawler setting.
- A viewer link and a direct link to the same report deduplicate to one document,
  because both resolve to the same URL before entering the queue.
- `CloudflareConfig.token_url` defaults to empty, and so does
  `settings.cf_token_url`. Deployments that set it keep the exchange, and the
  bearer is added *alongside* the service token rather than instead of it.
- A site list reports two separate facts, because a single "configured" badge was
  ambiguous: `has_cloudflare_credentials` (this site carries a secret — what the
  edit form needs) and `cloudflare_source` / `cloudflare_effective` (will a fetch
  be authenticated, and by whom). A bare site on a configured deployment reads as
  "Cloudflare Access (deployment credential)" rather than "not configured".
- The discovery report carries `credential_source`, so a run that finds nothing
  says whether a credential was even in play.

---

## Verification (2026-12-10)

**Live, no credential configured** — `discovery.discover("https://www.unhcr.org/evaluation")`:

```
seed_status: 403
block: {"kind": "challenge",
        "reason": "HTTP 403: Cloudflare bot challenge (cf-mitigated: challenge)",
        "remedy": "A bot challenge is solved by a browser, not by a credential..."}
viewer_unwrapped: 0
```

**Live, viewer resolution** — the stock PDF.js viewer URL
`https://mozilla.github.io/pdf.js/web/viewer.html?file=compressed.tracemonkey-pldi-09.pdf`
resolved to `.../web/compressed.tracemonkey-pldi-09.pdf` and fetched as
`application/pdf`, 1 016 315 bytes, `%PDF-` magic.

**End-to-end credential path, against a simulated Access application** (a local
server that answers 403 unless both service-token headers are present; no real
Cloudflare credential exists in this deployment):

| | resolved source | crawl `auth` | block | candidates |
|---|---|---|---|---|
| without a credential | `None` | `None` | `access` — "Configure the site's Cloudflare Access service token" | 0 |
| with `cfAccessClientId` / `cfAccessClientSecret` set | `deployment` | `service token` | `None` | 2 (page + PDF) |

**Site payload against the real database** — with a deployment credential set in
the environment, every bare reference site reports
`cloudflare_source=deployment, cloudflare_effective=true` while
`has_cloudflare_credentials` stays `false` (the site row itself carries no
secret). Without one, all three report `source=None, effective=false`.

What is *not* proven: the credential against a real Cloudflare Access policy,
because this deployment has none configured, and any bot challenge, which no
credential can solve.
