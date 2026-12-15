#!/usr/bin/env python3
"""Generate docs/index.html from the design-system template.

The page is self-contained: fonts and screenshots are inlined as data URIs. That
is deliberate rather than lazy — the site it is published on sends
`Content-Security-Policy: img-src data:`, which blocks any file-based image
request, and an inline `script` would be blocked just as readily. So the carousel
is CSS-only and every asset is embedded.

Run after changing the template or recapturing screenshots:

    python scripts/build_index_page.py

Note: the hand-authored architecture section (the runtime-topology and
document-lifecycle inline SVG figures) is not in this template. `main()`
refuses to overwrite `docs/index.html` when the built page would drop those
figures, so running this script is safe: either port the section into BODY/CSS
first, or edit `docs/index.html` directly. The publish path for GitHub Pages
serves `docs/index.html` as committed; it does not run this script.

The source screenshots live in ``docs/images/`` and are inlined as data URIs at
build time, so the published page is one file with no image requests. To refresh
them, capture the application with a headless browser at 1440x900 and downscale
to 1200x750; ``docs/images/README.md`` records the exact steps.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "docs" / "images"
FONT_DIR = ROOT / "frontend" / "dist" / "assets"

SHOT_FILES = {
    "upload": "screen-upload.jpg",
    "registry": "screen-registry.jpg",
    "ontology": "screen-ontology.jpg",
    "cards": "screen-cards.jpg",
    "card": "screen-card.jpg",
}


def data_uri(path: Path, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def assets() -> dict:
    cache = Path("/tmp/index_assets.json")
    if cache.exists():
        return json.loads(cache.read_text())
    built = {
        "images": {
            key: data_uri(SHOTS / name, "image/jpeg") for key, name in SHOT_FILES.items()
        },
        "font400": data_uri(
            next(FONT_DIR.glob("nunito-sans-latin-400-normal-*.woff2")), "font/woff2"
        ),
        "font600": data_uri(
            next(FONT_DIR.glob("nunito-sans-latin-600-normal-*.woff2")), "font/woff2"
        ),
    }
    cache.write_text(json.dumps(built))
    return built


CSS = """
/* Design tokens — a copy of frontend/src/styles/tokens.css, which is the single
   source of truth. Repeated rather than linked because this page is published
   on its own, without the application. Values are identical; if the tokens move,
   this block must move with them. */
:root {
  --color-brand: #2e7d5b;
  --color-brand-hover: #256449;
  --color-brand-contrast: #ffffff;
  --color-primary: #1a1a1a;
  --color-primary-hover: #000000;
  --color-primary-contrast: #ffffff;
  --color-bg: #ffffff;
  --color-surface: #f0f1f2;
  --color-surface-raised: #ffffff;
  --color-surface-sunken: #f7f7f8;
  --color-text-primary: #1a1a1a;
  --color-text-secondary: #4a4a4a;
  --color-text-muted: #5a5a5a;
  --color-border: #e0e1e2;
  --color-border-strong: #b9bbbd;
  --color-focus-ring: #2e7d5b;
  --color-success: #1b7a6b;
  --color-success-bg: #e8f4f1;
  --color-warning: #b36a00;
  --color-warning-bg: #fdf3e3;
  --color-danger: #c7431f;
  --color-danger-bg: #fbeae5;
  --color-info: #20558c;
  --color-info-bg: #e8eef6;

  --font-family-base: "Nunito Sans", system-ui, -apple-system, "Segoe UI", Arial, sans-serif;
  --line-height-body: 1.6;
  --line-height-heading: 1.25;
  --text-body: 1rem;
  --text-lead: 1.125rem;
  --text-h4: 1.25rem;
  --text-h3: 1.5rem;
  --text-h2: 1.75rem;
  --text-h1: 2.25rem;
  --text-display: 3.5rem;
  --text-caption: 0.875rem;
  --measure-prose: 70ch;

  --space-1: 0.25rem;
  --space-2: 0.5rem;
  --space-3: 1rem;
  --space-4: 1.5rem;
  --space-5: 2rem;
  --space-6: 3rem;
  --space-7: 4rem;
  --space-8: 6rem;
  --gap-interactive: 0.75rem;

  --radius: 0px;
  --radius-pill: 999px;
  --border-width: 1px;
  --shadow-overlay: 0 0.5rem 1rem rgba(0, 0, 0, 0.15);

  --dur-hover: 120ms;
  --dur-small: 200ms;
  --dur-page: 300ms;
  --ease-out: cubic-bezier(0.22, 1, 0.36, 1);

  --container-max: 75rem;
  --control-height: 2.75rem;
}

/* Dark palette applied to the page container, so a checkbox can switch it with no
   script. Custom properties inherit, so every descendant follows. */
#theme:checked ~ .page,
[data-theme="dark"] {
  --color-brand: #4caf87;
  --color-brand-hover: #6ec4a2;
  --color-brand-contrast: #06231a;
  --color-primary: #f2f2f2;
  --color-primary-hover: #ffffff;
  --color-primary-contrast: #141414;
  --color-bg: #141414;
  --color-surface: #1e1e1e;
  --color-surface-raised: #242424;
  --color-surface-sunken: #101010;
  --color-text-primary: #f2f2f2;
  --color-text-secondary: #c9c9c9;
  --color-text-muted: #a8a8a8;
  --color-border: #333333;
  --color-border-strong: #4d4d4d;
  --color-focus-ring: #4caf87;
  --color-success: #46b39e;
  --color-success-bg: #122a26;
  --color-warning: #e0913a;
  --color-warning-bg: #2c2113;
  --color-danger: #e56a48;
  --color-danger-bg: #2e1a14;
  --color-info: #5b9bd5;
  --color-info-bg: #14202e;
  --shadow-overlay: 0 0.5rem 1rem rgba(0, 0, 0, 0.6);
}

*, *::before, *::after { box-sizing: border-box; }

html { -webkit-text-size-adjust: 100%; }

body {
  margin: 0;
  color: var(--color-text-primary);
  font-family: var(--font-family-base);
  font-size: var(--text-body);
  line-height: var(--line-height-body);
  font-weight: 400;
  -webkit-font-smoothing: antialiased;
}

h1, h2, h3, h4 {
  line-height: var(--line-height-heading);
  font-weight: 600;
  margin: 0 0 var(--space-3);
  letter-spacing: -0.01em;
  text-wrap: balance;
}
h1 { font-size: clamp(2rem, 5vw, var(--text-display)); }
h2 { font-size: clamp(var(--text-h3), 3vw, var(--text-h2)); }
h3 { font-size: var(--text-h4); }
p  { margin: 0 0 var(--space-3); }

a { color: var(--color-brand); text-underline-offset: 0.18em; }
a:hover { color: var(--color-brand-hover); }

code, .mono { font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size: 0.9em; }
code { background: var(--color-surface); padding: 0.05em 0.35em; border: var(--border-width) solid var(--color-border); }

:focus-visible {
  outline: 2px solid var(--color-focus-ring);
  outline-offset: 2px;
}

.page {
  min-height: 100vh;
  background: var(--color-bg);
  color: var(--color-text-primary);
}

.wrap { width: min(var(--container-max), 100%); margin-inline: auto; padding-inline: clamp(1rem, 4vw, 2rem); }
.measure { max-width: var(--measure-prose); }

section { padding-block: clamp(var(--space-6), 7vw, var(--space-8)); border-top: var(--border-width) solid var(--color-border); }
section:first-of-type { border-top: 0; }

.eyebrow {
  font-size: var(--text-caption);
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--color-text-muted);
  margin: 0 0 var(--space-3);
}

/* ---- header ------------------------------------------------------------ */
.topbar {
  position: sticky; top: 0; z-index: 10;
  background: var(--color-bg);
  border-bottom: var(--border-width) solid var(--color-border);
}
.topbar__inner {
  display: flex; align-items: center; gap: var(--space-4);
  min-height: 4rem; flex-wrap: wrap;
  width: min(var(--container-max), 100%); margin-inline: auto;
  padding-inline: clamp(1rem, 4vw, 2rem);
}
.brand { display: inline-flex; align-items: center; gap: var(--space-2); font-weight: 600; text-decoration: none; color: var(--color-text-primary); }
.brand svg { width: 28px; height: 28px; display: block; color: var(--color-text-primary); }
.topbar nav { display: flex; gap: var(--space-4); flex-wrap: wrap; }
.topbar nav a {
  color: var(--color-text-secondary); text-decoration: none;
  font-weight: 600; font-size: var(--text-caption); padding-block: 0.4rem;
  border-bottom: 2px solid transparent;
}
.topbar nav a:hover { color: var(--color-text-primary); border-bottom-color: var(--color-brand); }
.theme { margin-left: auto; display: flex; align-items: center; gap: var(--space-2); }
.theme label { font-size: var(--text-caption); font-weight: 600; color: var(--color-text-secondary); cursor: pointer; }

/* A checkbox drives the theme with no script: the page must work under a CSP
   that forbids inline JavaScript, which this host's policy does. The input is
   visually hidden but stays focusable, and focus is shown on its label. */
.theme-toggle { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
#theme:focus-visible ~ .page .theme .switch { outline: 2px solid var(--color-focus-ring); outline-offset: 2px; }
.theme .switch {
  display: inline-flex; align-items: center; gap: var(--space-2);
  border: var(--border-width) solid var(--color-border-strong);
  padding: 0.35rem 0.7rem; min-height: 2.25rem;
  font-size: var(--text-caption); font-weight: 600; color: var(--color-text-secondary);
  cursor: pointer; background: var(--color-bg);
}
.theme input:focus-visible + .switch { outline: 2px solid var(--color-focus-ring); outline-offset: 2px; }

/* An icon-only control: a 44px target, so it is as easy to hit as the button
   beside it, with a visible border that matches the theme switch's weight. */
.icon-link {
  display: inline-flex; align-items: center; justify-content: center;
  width: 2.75rem; height: 2.75rem;
  border: var(--border-width) solid var(--color-border-strong);
  color: var(--color-text-secondary); background: var(--color-bg);
  text-decoration: none;
  transition: color var(--dur-hover) var(--ease-out), border-color var(--dur-hover) var(--ease-out);
}
.icon-link:hover { color: var(--color-text-primary); border-color: var(--color-text-primary); }
.icon-link svg { width: 1.15rem; height: 1.15rem; display: block; }

/* ---- hero -------------------------------------------------------------- */
.hero { padding-block: clamp(var(--space-6), 7vw, var(--space-8)) clamp(var(--space-5), 5vw, var(--space-7)); }
.lede { font-size: var(--text-lead); color: var(--color-text-secondary); max-width: 52ch; margin-bottom: var(--space-5); text-wrap: pretty; }
.actions { display: flex; flex-wrap: wrap; gap: var(--gap-interactive); margin-bottom: var(--space-5); }

.btn {
  display: inline-flex; align-items: center; justify-content: center;
  min-height: var(--control-height); padding: 0 1.25rem;
  font-family: inherit; font-size: var(--text-body); font-weight: 600;
  text-decoration: none; border: var(--border-width) solid transparent;
  border-radius: var(--radius); cursor: pointer;
  transition: background var(--dur-hover) var(--ease-out), color var(--dur-hover) var(--ease-out),
              border-color var(--dur-hover) var(--ease-out);
}
.btn--primary { background: var(--color-primary); color: var(--color-primary-contrast); }
.btn--primary:hover { background: var(--color-primary-hover); color: var(--color-primary-contrast); }
.btn--brand { background: var(--color-brand); color: var(--color-brand-contrast); }
.btn--brand:hover { background: var(--color-brand-hover); color: var(--color-brand-contrast); }
.btn--ghost { border-color: var(--color-border-strong); color: var(--color-text-primary); background: var(--color-bg); }
.btn--ghost:hover { border-color: var(--color-text-primary); }

/* ---- facts ------------------------------------------------------------- */
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr)); gap: 0; border: var(--border-width) solid var(--color-border); margin: 0; }
.facts > div { padding: var(--space-3) var(--space-4); border-right: var(--border-width) solid var(--color-border); }
.facts > div:last-child { border-right: 0; }
.facts dt { font-size: var(--text-caption); color: var(--color-text-muted); font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: var(--space-1); }
.facts dd { margin: 0; font-weight: 600; }

/* ---- cards / grids ----------------------------------------------------- */
.grid { display: grid; gap: 0; border: var(--border-width) solid var(--color-border); }
.grid > * { padding: clamp(var(--space-4), 3vw, var(--space-5)); border-right: var(--border-width) solid var(--color-border); border-bottom: var(--border-width) solid var(--color-border); background: var(--color-bg); }
.grid > *:last-child { border-right: 0; }

/* Two columns: the four trust principles read as two rows of two. */
.grid--2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
/* Six stages: one row on a wide screen, never fewer than two per row on a narrow
   one, because six unreadable slivers are worse than three pairs. */
.grid--6 { grid-template-columns: repeat(6, minmax(0, 1fr)); }
.grid--3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }

@media (max-width: 64rem) {
  .grid--6 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .grid--3 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 44rem) {
  .grid--2, .grid--3, .grid--6 { grid-template-columns: minmax(0, 1fr); }
  .grid > * { border-right: 0; }

  /* Two tidy rows instead of a nav that wraps under a stray toggle:
     brand and theme first, navigation beneath them. */
  .topbar__inner { gap: var(--space-2); padding-block: var(--space-2); }
  .brand { order: 1; }
  .theme { order: 2; margin-left: auto; }
  .topbar nav { order: 3; flex-basis: 100%; gap: var(--space-3); overflow-x: auto; }
  .topbar nav a { white-space: nowrap; }
}

.card h3 { margin-bottom: var(--space-2); }
.card p { margin: 0; color: var(--color-text-secondary); }
.card .num {
  display: block; font-size: var(--text-caption); font-weight: 600;
  letter-spacing: 0.1em; text-transform: uppercase; color: var(--color-brand);
  margin-bottom: var(--space-2);
}

/* ---- pull quote -------------------------------------------------------- */
.quote { border-left: 3px solid var(--color-brand); padding: var(--space-3) 0 var(--space-3) var(--space-4); margin: 0; }
.quote p { font-size: var(--text-h4); color: var(--color-text-primary); margin-bottom: var(--space-2); }
.quote footer { font-size: var(--text-caption); color: var(--color-text-muted); }

/* ---- carousel (CSS only) ----------------------------------------------
   Radio buttons, one per slide: the keyboard gets arrow-key navigation for free
   from the browser's radio group, and a page with no `script` is a page a strict
   Content-Security-Policy cannot break. */
.carousel { margin-top: var(--space-5); }
.carousel input { position: absolute; opacity: 0; width: 1px; height: 1px; }
/* The aspect ratio belongs to the *viewport*, which is 100% wide. Putting it on
   the track — 500% wide to hold five slides — made the track 3950 px tall. */
.carousel__viewport {
  overflow: hidden;
  border: var(--border-width) solid var(--color-border);
  background: var(--color-surface-sunken);
  aspect-ratio: 16 / 10;
}
/* A fixed height for the viewport, with each image *contained* rather than
   stretched: the screenshots differ in shape (four landscape, one a portrait card
   crop), and forcing one aspect ratio would crop content the caption refers to. */
.carousel__track {
  display: flex; width: 500%;
  height: 100%;
  transition: transform var(--dur-page) var(--ease-out);
}
.carousel__slide { width: 20%; flex: 0 0 20%; margin: 0; display: flex; flex-direction: column; min-width: 0; }
/* The image sits in its own box: `max-height: 100%` inside a flexible parent is
   the only sizing that survives a container whose height comes from
   `aspect-ratio`, and a bare `flex: 1` on the img collapsed it to nothing. */
.carousel__shot { flex: 1 1 auto; min-height: 0; display: flex; background: var(--color-surface-sunken); }
.carousel__shot img { margin: auto; max-width: 100%; max-height: 100%; width: auto; height: auto; display: block; }
.carousel__slide figcaption {
  padding: var(--space-3) var(--space-4); font-size: var(--text-caption);
  color: var(--color-text-secondary); background: var(--color-bg);
  border-top: var(--border-width) solid var(--color-border);
}
#s1:checked ~ .carousel__viewport .carousel__track { transform: translateX(0); }
#s2:checked ~ .carousel__viewport .carousel__track { transform: translateX(-20%); }
#s3:checked ~ .carousel__viewport .carousel__track { transform: translateX(-40%); }
#s4:checked ~ .carousel__viewport .carousel__track { transform: translateX(-60%); }
#s5:checked ~ .carousel__viewport .carousel__track { transform: translateX(-80%); }

.carousel__dots { display: flex; flex-wrap: wrap; gap: var(--space-2); margin-top: var(--space-3); }
.carousel__dots label {
  display: inline-flex; align-items: center; gap: var(--space-2);
  min-height: 2.25rem; padding: 0.3rem 0.75rem;
  border: var(--border-width) solid var(--color-border-strong);
  font-size: var(--text-caption); font-weight: 600; color: var(--color-text-secondary);
  cursor: pointer; background: var(--color-bg);
}
.carousel__dots label:hover { border-color: var(--color-text-primary); color: var(--color-text-primary); }
#s1:checked ~ .carousel__dots label[for="s1"],
#s2:checked ~ .carousel__dots label[for="s2"],
#s3:checked ~ .carousel__dots label[for="s3"],
#s4:checked ~ .carousel__dots label[for="s4"],
#s5:checked ~ .carousel__dots label[for="s5"] {
  border-color: var(--color-brand); color: var(--color-brand);
  /* Not colour alone: the selected dot also carries a heavier border and the
     "current" text, so the state survives a colourblind reader. */
  border-width: 2px;
}
.carousel__dots label::before {
  content: ""; width: 0.5rem; height: 0.5rem; background: currentColor;
  border-radius: var(--radius-pill); opacity: 0.5;
}
#s1:checked ~ .carousel__dots label[for="s1"]::before,
#s2:checked ~ .carousel__dots label[for="s2"]::before,
#s3:checked ~ .carousel__dots label[for="s3"]::before,
#s4:checked ~ .carousel__dots label[for="s4"]::before,
#s5:checked ~ .carousel__dots label[for="s5"]::before { opacity: 1; }

/* ---- bands table ------------------------------------------------------- */
.bands { width: 100%; border-collapse: collapse; font-size: 0.95rem; margin-top: var(--space-3); }
.bands th, .bands td { text-align: left; padding: var(--space-2) var(--space-3); border-bottom: var(--border-width) solid var(--color-border); vertical-align: top; }
.bands th { font-size: var(--text-caption); text-transform: uppercase; letter-spacing: 0.08em; color: var(--color-text-muted); font-weight: 600; }
.bands tr:last-child td { border-bottom: 0; }
.swatch { display: inline-block; width: 0.7rem; height: 0.7rem; margin-right: var(--space-2); border: var(--border-width) solid var(--color-text-primary); vertical-align: baseline; }
.b1 { background: var(--color-surface); }
.b2 { background: var(--color-border-strong); }
.b3 { background: var(--color-brand); }
.b4 { background: var(--color-primary); }

/* ---- tools ------------------------------------------------------------- */
.tools { display: flex; flex-wrap: wrap; gap: var(--space-2); list-style: none; padding: 0; margin: var(--space-3) 0 0; }
.tools li {
  font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  font-size: 0.82rem; padding: 0.25rem 0.6rem;
  border: var(--border-width) solid var(--color-border);
  color: var(--color-text-secondary); background: var(--color-bg);
}
.tools li.hl { border-color: var(--color-brand); color: var(--color-brand); font-weight: 600; }

.note { font-size: var(--text-caption); color: var(--color-text-muted); border-left: 2px solid var(--color-border-strong); padding-left: var(--space-3); }
pre { background: var(--color-surface); border: var(--border-width) solid var(--color-border); padding: var(--space-3); overflow-x: auto; margin: 0 0 var(--space-3); }
pre code { border: 0; background: none; padding: 0; font-size: 0.86rem; line-height: 1.6; }

/* ---- footer ------------------------------------------------------------ */
footer.site { border-top: var(--border-width) solid var(--color-border); padding-block: var(--space-6); font-size: var(--text-caption); color: var(--color-text-muted); }
footer.site .cols { display: flex; flex-wrap: wrap; gap: var(--space-6); justify-content: space-between; }
footer.site h3 { font-size: var(--text-caption); text-transform: uppercase; letter-spacing: 0.1em; color: var(--color-text-muted); margin-bottom: var(--space-2); }
footer.site ul { list-style: none; padding: 0; margin: 0; }
footer.site li { margin-bottom: var(--space-1); }
footer.site a { color: var(--color-text-secondary); text-decoration: none; }
footer.site a:hover { color: var(--color-brand); text-decoration: underline; }
.fine { margin-top: var(--space-5); padding-top: var(--space-4); border-top: var(--border-width) solid var(--color-border); }

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition: none !important; animation: none !important; }
}
@media print {
  .topbar, .actions, .carousel__dots { display: none; }
  .carousel__viewport { overflow: visible; }
  .carousel__track { transform: none !important; width: auto; display: block; }
  .carousel__slide { width: 100%; break-inside: avoid; }
  body { background: #fff; color: #000; }
}
"""

BODY = """
<header class="hero" id="top">
  <div class="wrap">
    <p class="eyebrow">Knowledge Base Factory for Agents and Humans Alike</p>
    <h1>Turn a document pile into knowledge an organisation can act on.</h1>
    <p class="lede">
      Metamorph ingests the documents an organisation already has, extracts
      ontology-bound facts, classifies each document against strategic frameworks,
      and lets curators turn that into knowledge cards with per-claim citations —
      readable by people, queryable by agents.
    </p>
    <div class="actions">
      <a class="btn btn--primary" href="#interface">See the interface</a>
      <a class="btn btn--ghost" href="#why">Why curation, not collection</a>
    </div>
    <dl class="facts">
      <div><dt>Corpus</dt><dd>HTML, PDF, Office, OCR</dd></div>
      <div><dt>Evidence</dt><dd>Per-claim, verified</dd></div>
      <div><dt>Isolation</dt><dd>One database per base</dd></div>
      <div><dt>Agents</dt><dd>19 read-only MCP tools</dd></div>
      <div><dt>Tests</dt><dd>879 green</dd></div>
    </dl>
  </div>
</header>

<main>

  <section id="why">
    <div class="wrap">
      <p class="eyebrow">Why this exists</p>
      <div class="grid grid--2">
        <div>
          <h2>Human-in-the-loop knowledge curation at scale</h2>
          <p class="measure">
            When we asked people to do knowledge curation, we discovered that the
            concept was easy to state and hard to execute. The corpus wasn't a
            handful of tidy documents. It was dozens, sometimes hundreds of PDFs,
            many exceeding 200 pages. Under that volume, the assumption that anyone
            could genuinely bring a sharp, critical eye to the material was simply
            unrealistic. The workload guaranteed shallow review, not deep judgment.
          </p>
        </div>
        <div>
          <blockquote class="quote">
            <p>
              Knowledge curation — deciding what you adopt, reject, or reconcile from
              everything available — is not an administrative chore at the edge of the
              process. It is the act of encoding an organisation's strategy.
            </p>
            <footer>What you keep, trust and rule on defines what your organisation knows.</footer>
          </blockquote>
        </div>
      </div>

      <p class="eyebrow" style="margin-top:var(--space-6)">Two failure modes</p>
      <div class="grid grid--2">
        <article class="card">
          <span class="num">01</span>
          <h3>Not everything deserves the same treatment</h3>
          <p>
            Some content is routine and can be handled by automated pipelines; other
            content is genuinely complex and needs real expertise. Without a system
            that triages in advance, complex cases drown in the volume and get
            processed like everything else — which is to say, badly.
          </p>
        </article>
        <article class="card">
          <span class="num">02</span>
          <h3>Pretending a large corpus holds no contradictions is dangerous</h3>
          <p>
            If you assume total consistency, you are implicitly assuming there is
            nothing to decide, no position to take, and therefore no human in the loop
            at all. In reality, a corpus this size inevitably contains conflicting
            claims — and choosing among them is precisely where human judgment is
            irreplaceable.
          </p>
        </article>
      </div>

      <p class="eyebrow" style="margin-top:var(--space-6)">What the system does about it</p>
      <div class="grid grid--3">
        <article class="card">
          <span class="num">01</span>
          <h3>Triages the corpus upfront</h3>
          <p>
            Straightforward content is routed to automated processing, and only the
            genuinely hard cases are surfaced for review — so expert attention is
            spent where it changes the answer.
          </p>
        </article>
        <article class="card">
          <span class="num">02</span>
          <h3>Exposes contradictions</h3>
          <p>
            Conflicting claims are detected and shown instead of being silently
            averaged over — the failure mode of retrieval that blends the top chunks
            at answer time. Every conflict becomes an explicit decision point, and
            the ruling becomes the harmonised answer agents later receive.
          </p>
        </article>
        <article class="card">
          <span class="num">03</span>
          <h3>Keeps humans at the decisions that matter</h3>
          <p>
            Scale accelerates curation without replacing judgment: the pipeline
            proposes, a person rules, and the ruling is recorded against the evidence
            it rests on.
          </p>
        </article>
      </div>

      <p class="measure" style="margin-top:var(--space-5)">
        The result is a knowledge base that is actually <strong>curated</strong>, not
        just collected — and a curation process that scales because it concentrates
        human attention exactly where it carries the most weight.
      </p>
    </div>
  </section>

  <section id="interface">
    <div class="wrap">
      <p class="eyebrow">The interface</p>
      <h2>Five screens, one journey</h2>
      <p class="measure">
        Captured from the running application. Choose a view; each is a real
        screenshot of a knowledge base holding a handful of programme documents.
        The workspace leads with the work waiting on a person, keeps reasoning
        behind a disclosure until it is asked for, confirms consequential actions
        in an in-app dialog rather than a browser popup, and keeps the address
        bar in step with the tab, filters and open document so any view can be
        sent to a colleague as a permalink.
      </p>

      <div class="carousel">
        <input type="radio" name="slide" id="s1" checked>
        <input type="radio" name="slide" id="s2">
        <input type="radio" name="slide" id="s3">
        <input type="radio" name="slide" id="s4">
        <input type="radio" name="slide" id="s5">

        <div class="carousel__viewport">
          <div class="carousel__track">
            <figure class="carousel__slide">
              <div class="carousel__shot"><img src="__IMG_UPLOAD__" alt="Sources, File uploads tab: a chosen file shows its size and the confirm action labelled Upload 1 file(s) and create the source."></div>
              <figcaption><strong>Bringing documents in.</strong> Sources holds both website declarations and file uploads. A chosen file shows its size and the exact confirm action before anything is sent; either route lands as candidates, never straight into the knowledge base.</figcaption>
            </figure>
            <figure class="carousel__slide">
              <div class="carousel__shot"><img src="__IMG_REGISTRY__" alt="Document registry: status tabs with counts, a source filter, and rows with type, status, publication and Details or Reject actions."></div>
              <figcaption><strong>The registry.</strong> Every document with its lifecycle state, type and source. Status tabs carry counts, the source filter is accurate across pages, and Details opens the extraction record, hash and per-document parameters.</figcaption>
            </figure>
            <figure class="carousel__slide">
              <div class="carousel__shot"><img src="__IMG_ONTOLOGY__" alt="Ontology workspace: header with 24 entity types, 12 relationships and 13% populated, a Replace with preset disclosure, Turtle import and export, and the Add to the ontology form."></div>
              <figcaption><strong>The ontology.</strong> A small starter vocabulary, editable in place, with per-type population so unused types are visible rather than assumed. Presets sit behind a disclosure; Turtle validation and export stay one click away.</figcaption>
            </figure>
            <figure class="carousel__slide">
              <div class="carousel__shot"><img src="__IMG_CARDS__" alt="Knowledge cards: generated templates per entity type, with one instantiated Evaluation Card."></div>
              <figcaption><strong>Cards.</strong> One template per entity type; each instantiated card links to its own status and version. The card queue groups by type or flattens into one searchable list.</figcaption>
            </figure>
            <figure class="carousel__slide">
              <div class="carousel__shot"><img src="__IMG_CARD__" alt="One card: Evaluation Card Water access evaluation 2024, showing its sections, source counts and draft status."></div>
              <figcaption><strong>One card.</strong> Sections disclose their provenance and say plainly when they hold only facts — never a blank that reads as “nothing here”. Approval, history and discussion live beside the content.</figcaption>
            </figure>
          </div>
        </div>

        <div class="carousel__dots">
          <label for="s1">Upload</label>
          <label for="s2">Registry</label>
          <label for="s3">Ontology</label>
          <label for="s4">Cards</label>
          <label for="s5">One card</label>
        </div>
      </div>
    </div>
  </section>

  <section id="what">
    <div class="wrap">
      <p class="eyebrow">Capabilities</p>
      <h2>What it does</h2>
      <div class="grid grid--3">
        <article class="card">
          <span class="num">01 — Ingest</span>
          <h3>Bring in the documents you work with</h3>
          <p>
            Declare a source and Metamorph crawls it — respecting <code>robots.txt</code>,
            reading sitemaps, pacing requests — or upload the files directly, singly
            or as an archive. HTML, PDF and Office text is extracted, OCR included
            for scans, and every document is recorded with its real metadata and a
            content hash: a changed page becomes a new version, an unchanged one is
            recognised as a duplicate.
          </p>
        </article>
        <article class="card">
          <span class="num">02 — Extract</span>
          <h3>Facts against a closed vocabulary</h3>
          <p>
            Documents are chunked, embedded and decomposed into ontology-bound facts.
            A label the ontology does not recognise becomes an <em>unmapped signal</em>
            for a curator — never an invented node. Deterministic rules run by
            default, so the pipeline works without a model server; a model is an
            enhancement, not a dependency.
          </p>
        </article>
        <article class="card">
          <span class="num">03 — Classify</span>
          <h3>Which documents are the evidence</h3>
          <p>
            Each document is scored against a versioned strategic framework — a
            results framework, a policy taxonomy, your own. Every score carries a
            relevance band and, above a threshold, the passage it rests on. This is
            the question a search box cannot answer.
          </p>
        </article>
        <article class="card">
          <span class="num">04 — Curate</span>
          <h3>Cards a person signs off</h3>
          <p>
            The curated layer is a set of knowledge cards. Prose with per-claim
            citations, a diff-style history and section-anchored discussion. The graph
            proposes; a person approves, and every decision is audited.
          </p>
          <p>
            The approved card is the context an agent should receive:
            <strong>Context Augmented Generation</strong>. Fetched by key and injected
            into the prompt as a bounded, cited object instead of being re-retrieved
            and averaged on every question. On a contested topic the card carries one
            harmonised position, decided once and recorded.
          </p>
        </article>
        <article class="card">
          <span class="num">05 — Retrieve</span>
          <h3>Hybrid search, honest about itself</h3>
          <p>
            Lexical and semantic retrieval, fused by reciprocal rank. The answer says
            which retriever found each hit and whether the semantic arm was degraded —
            so an empty result reads as “nothing here”, not “unknown”. Search is for
            discovery — finding what exists; for answering, the curated card is the
            context to inject (<a href="#cards">why cards at all</a>).
          </p>
        </article>
        <article class="card">
          <span class="num">06 — Expose</span>
          <h3>An agent surface, read-only</h3>
          <p>
            Every knowledge base is also an MCP server. An agent can search, read
            cards, traverse the graph and ask for a component's evidence — without
            any write access, by construction rather than by policy. An agent that
            calls <code>kb_get_card</code> and injects the card is doing
            context-augmented generation: one lookup, bounded context, a cited
            position.
          </p>
        </article>
      </div>
    </div>
  </section>

  <section id="pipeline">
    <div class="wrap">
      <p class="eyebrow">Pipeline</p>
      <h2>Six stages, and a failure at any of them is reported as a failure</h2>
      <p class="measure">
        The design rule running through all of it: an unreachable model, an
        unparseable reply, a site that refuses, a document that cannot be stored —
        each is recorded with its reason. None becomes a zero, an empty list or a
        silently missing document, because all three read as <em>“there is nothing
        here”</em> and would be wrong.
      </p>
      <div class="grid grid--6">
        <article class="card"><span class="num">Discover</span><h3>Fetch</h3><p>Paced crawl, sitemaps, uploads, resumable in chunks.</p></article>
        <article class="card"><span class="num">Parse</span><h3>Text</h3><p>HTML, PDF, Office, OCR for scans.</p></article>
        <article class="card"><span class="num">Chunk</span><h3>Section</h3><p>Labelled by heading, correctable by a person.</p></article>
        <article class="card"><span class="num">Extract</span><h3>Facts</h3><p>Ontology-bound, with unmapped signals kept.</p></article>
        <article class="card"><span class="num">Map</span><h3>Evidence</h3><p>Scored against a framework, with quotes.</p></article>
        <article class="card"><span class="num">Curate</span><h3>Cards</h3><p>Cited prose, versioned, approved, expiring.</p></article>
      </div>
    </div>
  </section>

  <section id="mapping">
    <div class="wrap">
      <p class="eyebrow">The differentiator</p>
      <div class="grid grid--2">
        <div>
          <h2>Which of our documents are evidence for objective&nbsp;X?</h2>
          <p class="measure">
            A framework is a versioned vocabulary imported from its published files and
            immutable once published — a reworded objective becomes a new version,
            never a silent edit, because a score must stay attributable to the wording
            it was computed against.
          </p>
          <p class="measure">
            A score is not a bare float. The band is derived from the score <em>by
            code</em>, never accepted from the model, so the scorer, the API and a run
            diff cannot disagree about a boundary. Above <code>PERIPHERAL</code>, the
            model must quote the passage the score rests on — and that quote is checked
            against the text it actually read.
          </p>
          <p class="measure">
            Comparing two runs reports <strong>band transitions</strong> first. A move
            from 0.65 to 0.66 is one hundredth of a point and also the difference
            between “peripheral” and “worth an expert's time” — the second is what a
            reviewer needs to see.
          </p>
        </div>
        <div>
          <table class="bands">
            <caption class="note" style="text-align:left; margin-bottom:var(--space-2); border-left:0; padding-left:0;">
              Four bands, one definition, imported everywhere.
            </caption>
            <thead>
              <tr><th scope="col">Band</th><th scope="col">Score</th><th scope="col">What it means</th></tr>
            </thead>
            <tbody>
              <tr><td><span class="swatch b1"></span>Not relevant</td><td class="mono">0.00–0.33</td><td>Theme absent, or passing context only.</td></tr>
              <tr><td><span class="swatch b2"></span>Peripheral</td><td class="mono">0.34–0.65</td><td>Related content, no dedicated analysis.</td></tr>
              <tr><td><span class="swatch b3"></span>Relevant</td><td class="mono">0.66–0.83</td><td>A substantive section and findings, not the focus.</td></tr>
              <tr><td><span class="swatch b4"></span>Fundamental</td><td class="mono">0.84–1.00</td><td>Primary subject; essential evidence for a synthesis.</td></tr>
            </tbody>
          </table>
          <p class="note" style="margin-top:var(--space-4)">
            A score whose quote cannot be found in the source keeps the score but is
            marked unverified, and the run counts how many. Coverage is kept; trust is
            not overstated.
          </p>
        </div>
      </div>
    </div>
  </section>

  <section id="trust">
    <div class="wrap">
      <p class="eyebrow">Trust</p>
      <h2>Four principles, enforced rather than asserted</h2>
      <div class="grid grid--2" style="margin-top:var(--space-5)">
        <article class="card">
          <h3>Human judgement is not optional</h3>
          <p>
            The system drafts, alerts and flags. It does not replace the judgement
            required to read a context, assess a partner, or decide whether evidence
            transfers between settings. Nothing reaches a card without a person
            approving it.
          </p>
        </article>
        <article class="card">
          <h3>Every claim is traceable</h3>
          <p>
            No figure enters a card without a source. The graph stores provenance for
            every fact — the document, the date, the curator. A mapping score carries
            the passage it rests on, verified against the text the model actually read.
          </p>
        </article>
        <article class="card">
          <h3>Expiry is a feature</h3>
          <p>
            A six-month-old context card is not a current one. Cards carry a validity
            period, expire to draft automatically, and cannot be used downstream while
            expired.
          </p>
        </article>
        <article class="card">
          <h3>Honesty over presentation</h3>
          <p>
            Cards surface compliance issues, evidence gaps and contested findings.
            Output that hides problems loses trust; output that names them and explains
            mitigations builds it.
          </p>
        </article>
      </div>
    </div>
  </section>

  <section id="cards">
    <div class="wrap">
      <p class="eyebrow">The curated output</p>
      <div class="grid grid--2">
        <div>
          <h2>Why cards at all</h2>
          <p class="measure">
            A corpus does not arrive as knowledge. It arrives as documents, each
            written for its own purpose, each held together by the reader's patience.
            The moment someone asks a question of the whole corpus — what do we know
            about this place, this partner, this outcome — the documents stop being an
            answer and become a search problem.
          </p>
          <p class="measure">
            A card is what turns that search problem back into an answer. It is a
            <em>fixed set of questions</em> asked of everything the corpus holds on one
            subject, so that two cards can be compared, a gap can be seen, and an agent
            can rely on the shape it receives. Without that shape, every query invents
            its own answer and no two answers can be checked against each other.
          </p>
          <p class="measure">
            For an agent, the card is not a summary to browse — it is the context to
            inject. This is <strong>Context Augmented Generation</strong>: the
            organisation&rsquo;s position on a subject is assembled, cited and approved
            ahead of time, then fetched by key and handed to the model as one bounded
            object. Traditional retrieval-augmented generation instead re-derives
            context on every query from top-k chunks — embedding the question,
            searching, reranking, stitching fragments — which averages the corpus at
            the moment of answering. Conflicting claims are blended into a smooth
            middle, a less frequent but more accurate claim is diluted by volume, and
            a genuinely controversial topic gets a plausible non-answer instead of the
            organisation&rsquo;s actual position.
          </p>
        </div>
        <div>
          <h3 style="margin-top:0">What a card gives you that a document cannot</h3>
          <ul style="margin-top:var(--space-3)">
            <li><strong>A stable shape.</strong> The same sections every time, so a
              missing answer is visible as a gap rather than inferred from silence.</li>
            <li><strong>An accountable claim.</strong> Every statement carries the
              evidence behind it and the person who accepted it.</li>
            <li><strong>A unit of review.</strong> One section can be corrected,
              regenerated, verified or rejected without rewriting the whole.</li>
            <li><strong>A context to inject.</strong> For an agent, the card is the
              context to inject — a bounded, cited, already-decided answer instead of
              a pile of fragments re-searched and averaged per question.</li>
            <li><strong>A place for disagreement.</strong> When two documents conflict,
              the card records the conflict where a person will see it.</li>
            <li><strong>A harmonised stance.</strong> A contradiction is resolved once
              by a person; every agent reading the card repeats the same position
              instead of drifting with whichever chunks ranked highest.</li>
          </ul>
          <p class="note" style="margin-top:var(--space-4)">
            Templates are generated per entity type from the ontology, then edited in
            place under compliance control: a section may only cite fields the ontology
            declares, and an edit that would change existing cards must be
            acknowledged.
          </p>
        </div>
      </div>

      <p class="eyebrow" style="margin-top:var(--space-6)">Retrieval vs curation</p>
      <h2 style="font-size:var(--text-h3)">RAG re-reads the pile. CAG injects the decision.</h2>
      <p class="measure">
        Retrieval-augmented generation asks the model to rediscover the context for
        every question. Context-augmented generation hands it context that has
        already been curated and resolved.
      </p>
      <div class="grid grid--3" style="margin-top:var(--space-4)">
        <article class="card">
          <span class="num">Retrieval-augmented generation</span>
          <h3>Answers by averaging the corpus</h3>
          <p>
            Every question is embedded, searched against chunks, reranked and
            stitched from the top-k passages. The context is re-derived each time, so
            the answer moves with the ranking: repeated sources outvote the better
            one, conflicting figures are blended into a smooth middle, and a
            controversial topic receives a plausible non-answer rather than the
            organisation&rsquo;s position. Context is large, noisy and undecided.
          </p>
        </article>
        <article class="card">
          <span class="num">Context-augmented generation</span>
          <h3>Answers from context already resolved</h3>
          <p>
            One card is fetched by key: the fixed questions for that subject, the
            decided answer, per-claim citations, the winning value and the recorded
            disagreement. A contradiction scan and a person&rsquo;s ruling resolved it
            before generation, so the model receives a bounded, versioned object — not
            fragments. Contested topics get a harmonised, attributable answer.
          </p>
        </article>
        <article class="card">
          <span class="num">Why it is faster and cheaper</span>
          <h3>One lookup, fewer tokens, stable answers</h3>
          <p>
            CAG replaces embed, vector search, rerank and stitch on every call with a
            single index lookup of a few hundred distilled words. No repeated source
            text, no retrieval round-trips, cacheable context — and the same input
            yields the same answer across agents and runs. Less compute per question,
            shorter prompts, answers that stay harmonised.
          </p>
        </article>
      </div>
      <p class="note" style="margin-top:var(--space-4)">
        Hybrid search remains for exploration — finding what exists in the corpus.
        The card is what should be put in front of the model when the question is
        about a subject the organisation has already curated. Cards are versioned and
        expire, so a stale position is visible rather than silently averaged into an
        answer.
      </p>
    </div>
  </section>

  <section id="agents">
    <div class="wrap">
      <p class="eyebrow">For agents</p>
      <div class="grid grid--2">
        <div>
          <h2>Read-only by construction, not by promise</h2>
          <p class="measure">
            Each knowledge base runs its own MCP server. One process, one database, no
            parameter that selects another. Every query is a <code>SELECT</code> on a
            connection opened <code>readonly=True</code>, and a contract test asserts
            the query module contains no write verb.
          </p>
          <p class="measure">
            A curator's decisions reach the system through the review queue, where they
            are attributed to a person — so an agent can propose but never quietly
            change the record.
          </p>
          <p class="measure">
            Tool descriptions carry the interpretation rather than assuming it: an
            unverified quote is a lead and not a fact, and an empty result means nothing
            scored above the band — widen it or ingest more, rather than reading the
            empty answer as certainty.
          </p>
          <p class="measure">
            <code>kb_get_card</code> is the context-augmented path: one lookup returns
            the curated card with its citations and resolved position, ready to inject.
            <code>kb_search</code> remains for discovery.
          </p>
        </div>
        <div>
          <p class="eyebrow" style="margin-bottom:var(--space-1)">19 tools on the knowledge-base server</p>
          <ul class="tools">
            <li>kb_info</li><li>kb_coverage</li><li>kb_statuses</li>
            <li>kb_citation_health</li><li>kb_search</li><li>kb_list_cards</li>
            <li>kb_get_card</li><li>kb_find_entity</li><li>kb_get_entity</li>
            <li>kb_list_entities</li><li>kb_related_entities</li><li>kb_registry</li>
            <li>kb_pending_suggestions</li><li>kb_ontology</li><li>kb_relations</li>
            <li class="hl">kb_list_frameworks</li>
            <li class="hl">kb_framework_components</li>
            <li class="hl">kb_document_mappings</li>
            <li class="hl">kb_component_documents</li>
          </ul>
          <p class="eyebrow" style="margin-top:var(--space-5); margin-bottom:var(--space-1)">7 more on the wiki server</p>
          <ul class="tools">
            <li>wiki_search</li><li>wiki_list_cards</li><li>wiki_get_card</li>
            <li>wiki_get_block</li><li>wiki_graph</li><li>wiki_sources</li><li>wiki_stats</li>
          </ul>
          <p class="note" style="margin-top:var(--space-4)">
            Highlighted tools answer the framework question: which documents are
            evidence for this component, and how strongly.
          </p>
        </div>
      </div>
    </div>
  </section>

  <section id="built">
    <div class="wrap">
      <p class="eyebrow">Under the hood</p>
      <div class="grid grid--3">
        <article class="card">
          <h3>One address per knowledge base</h3>
          <p>
            Each base answers on its own prefix — <code>/&lt;slug&gt;/api/v1</code>,
            <code>/&lt;slug&gt;/mcp</code>, <code>/&lt;slug&gt;/redoc</code> — on a
            single port, so a link works for a person and for an agent without a port
            number. Every view is permalinked.
          </p>
        </article>
        <article class="card">
          <h3>One database per knowledge base</h3>
          <p>
            Tenancy is a database, not a nullable column. A missing
            <code>WHERE instance_id</code> is a bug caught in review, not a
            cross-tenant leak that stays invisible.
          </p>
        </article>
        <article class="card">
          <h3>A starting vocabulary, not a blank page</h3>
          <p>
            A new base is created with a <strong>starter ontology</strong> — 24 classes
            for agents, places, activities, documents, policy and context — because an
            ontology with no types extracts nothing. A fuller domain taxonomy is
            available as a preset, and both are editable.
          </p>
        </article>
        <article class="card">
          <h3>PostgreSQL all the way down</h3>
          <p>
            The graph is relational with a recursive CTE for traversal; the vector index
            is pgvector. No separate graph database or search cluster to keep alive.
          </p>
        </article>
        <article class="card">
          <h3>Schema through a ledger</h3>
          <p>
            Ordered, checksummed migrations under a transaction-scoped advisory lock
            keyed per database. A step whose definition changed after it shipped is
            refused, not silently re-run.
          </p>
        </article>
        <article class="card">
          <h3>Guarded outbound requests</h3>
          <p>
            Redirects are followed by the guard, so a public host that
            <code>302</code>s to a cloud metadata address is refused at the second hop.
            Link-local can never be allowlisted.
          </p>
        </article>
        <article class="card">
          <h3>A stated ceiling on crawling</h3>
          <p>
            <code>polite</code>, <code>standard</code> or <code>aggressive</code>,
            chosen per source. The aggressive profile reads a site's own feeds,
            sitemaps and structured data before crawling. It does not solve CAPTCHAs,
            rotate proxies or cycle user agents: a deliberate block is answered with a
            service token or an agreement, not with evasion.
          </p>
        </article>
        <article class="card">
          <h3>One seam for every model call</h3>
          <p>
            Usage and cost are recorded per instance, the model is chosen per instance,
            and tests replay real responses instead of stubbing them — so a changed
            prompt fails CI rather than drifting.
          </p>
        </article>
        <article class="card">
          <h3>French and Spanish, not just English</h3>
          <p>
            One shared instruction governs every model call that reads a document, and
            French and Spanish definition forms are recognised by the deterministic
            pass.
          </p>
        </article>
      </div>
    </div>
  </section>

  <section id="start">
    <div class="wrap">
      <p class="eyebrow">Get started</p>
      <div class="grid grid--2">
        <div>
          <h2>Clone it, then one command on a host with PostgreSQL</h2>
          <p class="measure">
            The stack is deliberately small: the backend image builds the front end and
            serves it, and reads PostgreSQL and a model endpoint from the host. No
            Redis, Celery, object store, wiki engine or reverse proxy to operate.
          </p>
          <pre><code>git clone https://github.com/Edouard-Legoupil/metamorph.git
cd metamorph
cp .env.example .env      # set DATABASE_URL, MCP_API_KEY, SECRET_KEY
./start_c.sh              # build and start
./start_c.sh --skip-build # reuse images
./start_c.sh --help</code></pre>
          <p class="note">
            Source, issues and releases:
            <a href="https://github.com/Edouard-Legoupil/metamorph">github.com/Edouard-Legoupil/metamorph</a>
          </p>
          <p class="note">
            API and interface on <code>127.0.0.1:8000</code> · health at
            <code>/health</code> · OpenAPI at <code>/docs</code>. Without a model
            endpoint the application still starts; narrative sections are labelled
            “facts only” rather than failing.
          </p>
        </div>
        <div>
          <h2>What you can check for yourself</h2>
          <ul class="measure">
            <li>The full backend suite, the front-end type check and both MCP contract
              suites run in CI on every push — <strong>879 backend tests</strong>,
              green.</li>
            <li>A mapping run against a real report, with the quoted passage and whether
              it verified, is reproducible end to end.</li>
            <li>The authorisation matrix is code, and the tests assert every cell of
              it.</li>
            <li>What is <em>not</em> built is written down: a gold set for mapping
              accuracy and threshold calibration are deferred, and no accuracy number
              is displayed anywhere while they are.</li>
          </ul>
        </div>
      </div>
    </div>
  </section>

</main>

<footer class="site">
  <div class="wrap">
    <div class="cols">
      <div>
        <span class="brand">
          <svg viewBox="0 0 149.12 147.84" aria-hidden="true" focusable="false" style="width:26px;height:26px">
            <g fill="currentColor"><path d="m71.72 135.54c-4.38-1.45-7.49-4.56-8.82-8.83-1.95-6.26 1.28-13.27 7.24-15.74l1.74-.72.03-21.94c.01-12.07.06-22.27.11-22.66.15-1.38-.33-.7-1.39 1.92-.58 1.45-1.95 4.37-3.04 6.48-4.97 11.58-14.14 22.29-27.09 32.02l-3.83 2.88-.01 3.32c0 3.06-.09 3.49-1.03 5.47-3.98 8.4-14.24 10.45-20.93 4.19-2.92-2.73-4.32-6.24-4.05-10.15.31-4.37 2.33-7.91 5.78-10.15 2.72-1.76 4.85-2.32 8.07-2.12 2.84.18 4.7.84 7.03 2.51l1.42 1.02 3.13-2.34c8.52-6.37 18.79-19.42 25.26-35.01 3.06-7.36 5.14-15.6 6.58-26.02l.18-1.3-1.93-.92c-2.24-1.07-4.97-3.78-5.88-5.83-.73-1.66-.83-1.66-5.27-.38-13.13 3.78-25 12.56-32.44 23.98-2.07 3.18-4.64 8.19-5.84 11.36-2.99 7.95-4.31 18.26-3.34 26.08.19 1.5.37 2.98.4 3.29.05.44-.48.75-2.3 1.37-1.3.44-2.77 1.02-3.28 1.28-.51.26-.92.44-.92.39 0-.05-.15-.95-.33-2.01-.68-4.07-.97-11.19-.67-15.28.4-5.42 1.34-10.17 3.03-15.32 7.14-21.7 25.14-38.07 47.39-43.09l2.29-.52.53-1.66c1.08-3.4 3.81-6.33 7.38-7.94 1.31-.59 2.18-.72 4.95-.74 3.03-.02 3.55.07 5.26.87 3.67 1.72 6.01 4.29 7.12 7.82l.53 1.68 2.42.53c4.07.88 9.9 2.95 13.98 4.95 6.96 3.41 12.26 7.24 17.89 12.94 9.62 9.73 15.76 22.01 17.95 35.89.89 5.65.69 16.18-.4 20.81l-.16.69-1.65-.72c-.91-.4-2.38-.96-3.26-1.25l-1.61-.53.39-2.96c2.17-16.51-3.75-34.2-15.54-46.41-5.18-5.36-10.63-9.38-16.83-12.41-3.54-1.73-10.18-4.04-12.36-4.31l-1.4-.17-.75 1.63c-.96 2.09-3.5 4.57-5.8 5.69l-1.81.87.42 3.36c3.21 25.4 16.05 47.32 36.8 62.84l3.27 2.44 1.92-1.24c7.58-4.9 17.25-1.52 19.87 6.94 2.35 7.61-2.39 15.27-10.37 16.74-5.26.97-11-1.87-13.59-6.72-1.28-2.4-1.88-5.72-1.43-7.96l.32-1.64-2.11-1.44c-8.77-6.47-21.45-21.7-28.13-36.96-1.1-2.52-2.08-4.59-2.17-4.59-.09 0-.12 10.2-.08 22.66l.08 22.66 1.84.75c2.61 1.07 5.78 4.3 6.75 6.88 2.56 6.76-.23 13.9-6.6 16.89-1.84.86-2.58 1.02-5.04 1.1-1.77.05-3.38-.08-4.16-.33zm6.4-7.17c2.13-1.05 3.36-3 3.36-5.32 0-2.62-1.25-4.54-3.68-5.67-4.1-1.9-8.79 1.44-8.41 5.99.37 4.42 4.78 6.95 8.73 5zm-53.2-8.71c1.93-1.32 2.64-2.71 2.64-5.13 0-1.78-.14-2.34-.88-3.46-1.12-1.69-2.91-2.62-5.04-2.62-3.49 0-6.08 2.52-6.08 5.91 0 2.53 1.42 4.74 3.73 5.81 1.4.65 4.32.38 5.63-.51zm107.7-.09c3.39-2.24 3.48-7.53.18-10.05-.95-.72-1.56-.91-3.28-1-1.9-.1-2.27-.01-3.59.84-4.1 2.63-3.64 8.55.83 10.67 1.77.84 4.19.65 5.86-.46zm-54.09-92.75c2.1-1.7 2.5-2.48 2.5-4.88 0-1.82-.14-2.37-.88-3.49-1.73-2.61-5.36-3.43-8.1-1.83-1.58.93-3.02 3.45-3.01 5.27.01 2.3 1.86 4.95 3.99 5.73 1.72.63 4.18.27 5.5-.8z"/></g>
          </svg>
          <span>Metamorph</span>
        </span>
        <p style="max-width:26ch; margin-top:var(--space-3)">Knowledge Base Factory for Agents and Humans Alike.</p>
      </div>
      <div>
        <h3>Documentation</h3>
        <ul>
          <li><a href="guide/">Documentation index</a></li>
          <li><a href="guide/get-started.html">Get started</a></li>
          <li><a href="guide/ARCHITECTURE.html">Architecture</a></li>
          <li><a href="guide/API.html">API &amp; MCP</a></li>
        </ul>
      </div>
      <div>
        <h3>Reference</h3>
        <ul>
          <li><a href="adr/">Decision records</a></li>
          <li><a href="ontology/">Ontology</a></li>
          <li><a href="plans/">Alignment plans</a></li>
          <li><a href="guide/IMPLEMENTATION_BACKLOG.html">What is built</a></li>
        </ul>
      </div>
      <div>
        <h3>Source</h3>
        <ul>
          <li><a href="https://github.com/Edouard-Legoupil/metamorph">Repository on GitHub</a></li>
          <li><a href="https://github.com/Edouard-Legoupil/metamorph#readme">README</a></li>
          <li><a href="https://github.com/Edouard-Legoupil/metamorph/blob/main/docs/guide/get-started.md">Get started</a></li>
        </ul>
      </div>
      <div>
        <h3>Principles</h3>
        <ul>
          <li><a href="guide/SECURITY.html">Security &amp; governance</a></li>
          <li><a href="guide/OPS.html">Operations</a></li>
          <li><a href="guide/CURATION.html">Curation</a></li>
        </ul>
      </div>
    </div>
    <p class="fine">
      Every figure on this page is drawn from the running system and its test
      suites; where something is not built, the
      <a href="guide/IMPLEMENTATION_BACKLOG.html">backlog</a> says so.
    </p>
  </div>
</footer>
"""


def build() -> str:
    a = assets()
    body = (
        BODY.replace("__IMG_UPLOAD__", a["images"]["upload"])
        .replace("__IMG_REGISTRY__", a["images"]["registry"])
        .replace("__IMG_ONTOLOGY__", a["images"]["ontology"])
        .replace("__IMG_CARDS__", a["images"]["cards"])
        .replace("__IMG_CARD__", a["images"]["card"])
    )
    css = CSS
    # The @font-face block lives in TEMPLATE, outside __CSS__, so the font URIs
    # must be substituted there too — otherwise the placeholder is requested as a
    # URL and every page load 404s twice.
    return (
        TEMPLATE.replace("__CSS__", css)
        .replace("__BODY__", body)
        .replace("__FONT400__", a["font400"])
        .replace("__FONT600__", a["font600"])
    )


TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Metamorph — Knowledge Base Factory for Agents and Humans Alike</title>
<meta name="description" content="Metamorph turns an organisation's document collection into a curated, queryable knowledge base: ontology-bound extraction, framework evidence mapping, human-curated cards, and read-only agent access.">
<meta name="color-scheme" content="light dark">
<meta property="og:title" content="Metamorph — Knowledge Base Factory for Agents and Humans Alike">
<meta property="og:description" content="From document collection to curated knowledge: ontology-bound extraction, framework evidence mapping, human-curated cards, and read-only MCP access for agents.">
<meta property="og:type" content="website">
<!-- A data URI, percent-encoded: a URI containing raw spaces is invalid, the browser
     discards it, and the fallback request for /favicon.ico is then blocked by a
     host that sets `img-src data:`. -->
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<link rel="shortcut icon" type="image/svg+xml" href="__FAVICON__">
<style>
@font-face {
  font-family: "Nunito Sans";
  font-style: normal;
  font-weight: 400;
  font-display: swap;
  src: url(__FONT400__) format("woff2");
}
@font-face {
  font-family: "Nunito Sans";
  font-style: normal;
  font-weight: 600;
  font-display: swap;
  src: url(__FONT600__) format("woff2");
}
__CSS__
</style>
</head>
<body>
<input type="checkbox" id="theme" class="theme-toggle" aria-label="Dark theme">
<div class="page">
  <div class="topbar">
    <div class="topbar__inner">
      <a class="brand" href="#top">
        <svg viewBox="0 0 149.12 147.84" role="img" aria-label="Metamorph" focusable="false">
          <g fill="currentColor"><path d="m71.72 135.54c-4.38-1.45-7.49-4.56-8.82-8.83-1.95-6.26 1.28-13.27 7.24-15.74l1.74-.72.03-21.94c.01-12.07.06-22.27.11-22.66.15-1.38-.33-.7-1.39 1.92-.58 1.45-1.95 4.37-3.04 6.48-4.97 11.58-14.14 22.29-27.09 32.02l-3.83 2.88-.01 3.32c0 3.06-.09 3.49-1.03 5.47-3.98 8.4-14.24 10.45-20.93 4.19-2.92-2.73-4.32-6.24-4.05-10.15.31-4.37 2.33-7.91 5.78-10.15 2.72-1.76 4.85-2.32 8.07-2.12 2.84.18 4.7.84 7.03 2.51l1.42 1.02 3.13-2.34c8.52-6.37 18.79-19.42 25.26-35.01 3.06-7.36 5.14-15.6 6.58-26.02l.18-1.3-1.93-.92c-2.24-1.07-4.97-3.78-5.88-5.83-.73-1.66-.83-1.66-5.27-.38-13.13 3.78-25 12.56-32.44 23.98-2.07 3.18-4.64 8.19-5.84 11.36-2.99 7.95-4.31 18.26-3.34 26.08.19 1.5.37 2.98.4 3.29.05.44-.48.75-2.3 1.37-1.3.44-2.77 1.02-3.28 1.28-.51.26-.92.44-.92.39 0-.05-.15-.95-.33-2.01-.68-4.07-.97-11.19-.67-15.28.4-5.42 1.34-10.17 3.03-15.32 7.14-21.7 25.14-38.07 47.39-43.09l2.29-.52.53-1.66c1.08-3.4 3.81-6.33 7.38-7.94 1.31-.59 2.18-.72 4.95-.74 3.03-.02 3.55.07 5.26.87 3.67 1.72 6.01 4.29 7.12 7.82l.53 1.68 2.42.53c4.07.88 9.9 2.95 13.98 4.95 6.96 3.41 12.26 7.24 17.89 12.94 9.62 9.73 15.76 22.01 17.95 35.89.89 5.65.69 16.18-.4 20.81l-.16.69-1.65-.72c-.91-.4-2.38-.96-3.26-1.25l-1.61-.53.39-2.96c2.17-16.51-3.75-34.2-15.54-46.41-5.18-5.36-10.63-9.38-16.83-12.41-3.54-1.73-10.18-4.04-12.36-4.31l-1.4-.17-.75 1.63c-.96 2.09-3.5 4.57-5.8 5.69l-1.81.87.42 3.36c3.21 25.4 16.05 47.32 36.8 62.84l3.27 2.44 1.92-1.24c7.58-4.9 17.25-1.52 19.87 6.94 2.35 7.61-2.39 15.27-10.37 16.74-5.26.97-11-1.87-13.59-6.72-1.28-2.4-1.88-5.72-1.43-7.96l.32-1.64-2.11-1.44c-8.77-6.47-21.45-21.7-28.13-36.96-1.1-2.52-2.08-4.59-2.17-4.59-.09 0-.12 10.2-.08 22.66l.08 22.66 1.84.75c2.61 1.07 5.78 4.3 6.75 6.88 2.56 6.76-.23 13.9-6.6 16.89-1.84.86-2.58 1.02-5.04 1.1-1.77.05-3.38-.08-4.16-.33zm6.4-7.17c2.13-1.05 3.36-3 3.36-5.32 0-2.62-1.25-4.54-3.68-5.67-4.1-1.9-8.79 1.44-8.41 5.99.37 4.42 4.78 6.95 8.73 5zm-53.2-8.71c1.93-1.32 2.64-2.71 2.64-5.13 0-1.78-.14-2.34-.88-3.46-1.12-1.69-2.91-2.62-5.04-2.62-3.49 0-6.08 2.52-6.08 5.91 0 2.53 1.42 4.74 3.73 5.81 1.4.65 4.32.38 5.63-.51zm107.7-.09c3.39-2.24 3.48-7.53.18-10.05-.95-.72-1.56-.91-3.28-1-1.9-.1-2.27-.01-3.59.84-4.1 2.63-3.64 8.55.83 10.67 1.77.84 4.19.65 5.86-.46zm-54.09-92.75c2.1-1.7 2.5-2.48 2.5-4.88 0-1.82-.14-2.37-.88-3.49-1.73-2.61-5.36-3.43-8.1-1.83-1.58.93-3.02 3.45-3.01 5.27.01 2.3 1.86 4.95 3.99 5.73 1.72.63 4.18.27 5.5-.8z"/></g>
        </svg>
        <span>Metamorph</span>
      </a>
      <nav aria-label="Sections">
        <a href="#why">Why</a>
        <a href="#interface">Interface</a>
        <a href="#what">Capabilities</a>
        <a href="#mapping">Mapping</a>
        <a href="#cards">Cards</a>
        <a href="#trust">Trust</a>
        <a href="#agents">Agents</a>
      </nav>
      <div class="theme">
        <!-- The repository sits beside the theme switch: both are "where do I go
             next" controls rather than navigation. The icon carries its own
             accessible name, so the link is not an unlabelled glyph. -->
        <a class="icon-link" href="https://github.com/Edouard-Legoupil/metamorph"
           aria-label="Metamorph on GitHub" title="Source code on GitHub">
          <svg viewBox="0 0 16 16" aria-hidden="true" focusable="false" fill="currentColor">
            <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/>
          </svg>
        </a>
        <label for="theme" class="switch"><span aria-hidden="true">◐</span> Toggle dark theme</label>
      </div>
    </div>
  </div>

__BODY__

</div>
</body>
</html>
"""


def main() -> None:
    favicon_svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 149 148'>"
        "<circle cx='74' cy='74' r='70' fill='#1a1a1a'/>"
        "<circle cx='74' cy='74' r='26' fill='#ffffff'/></svg>"
    )
    from urllib.parse import quote

    favicon = "data:image/svg+xml," + quote(favicon_svg, safe="")
    html = build().replace("__FAVICON__", favicon)
    target = ROOT / "docs" / "index.html"

    # The architecture diagrams are hand-authored inline SVG, and the template
    # below does not contain them. Running this script used to overwrite the page
    # and silently delete both figures — the second diagram's absence from the
    # published page was noticed by a reader before it was noticed here. A
    # generator that cannot reproduce a section must refuse to overwrite it
    # rather than quietly drop it, so the check is on the artefact, not on this
    # comment.
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        lost = [
            marker
            for marker in (".figure__frame", "Runtime topology", "Document lifecycle")
            if marker in existing and marker not in html
        ]
        if lost:
            raise SystemExit(
                "refusing to overwrite docs/index.html: the built page would drop "
                f"{', '.join(lost)}. The template in this script predates the "
                "diagrams; port them into BODY/CSS before running it, or edit "
                "docs/index.html directly."
            )

    target.write_text(html, encoding="utf-8")
    print(f"wrote {target} ({len(html) / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
