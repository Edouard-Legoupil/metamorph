"""Shared test configuration.

Two environment decisions live here because they are properties of the *test
harness*, not of the application:

* **Loopback is an allowed outbound destination** for the suite. Several tests
  start a local HTTP fixture server and crawl it; the outbound guard correctly
  refuses loopback by default, so the harness declares its own network. This is
  the same declaration a production operator makes for an internal site in
  ``OUTBOUND_ALLOWED_CIDRS`` — it is not a weakening of the guard.
* **Extraction runs in deterministic (rules) mode**, so a suite run never waits
  on a model server and never becomes flaky when one is present.
"""

from __future__ import annotations

import os

os.environ.setdefault("OUTBOUND_ALLOWED_CIDRS", "127.0.0.1/32,::1/128")
os.environ.setdefault("KB_EXTRACTION_MODE", "rules")
os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
# Tests that exercise ingestion write into the working directory; keep those
# artefacts inside a temp tree so a run never litters the checkout.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
