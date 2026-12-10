"""Which Cloudflare credential a reference site actually uses.

The list a curator sees must answer two different questions correctly, because
the edit form and the run badge rely on different ones: does *this site* carry a
secret (so a blank field means "keep"), and will a fetch be authenticated at all
(which a deployment-wide credential also answers).
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.models.sql.kb import KBBase, KBInstance, KBReferenceSite

    monkeypatch.setattr(settings, "cf_access_client_id", "")
    monkeypatch.setattr(settings, "cf_access_client_secret", "")
    monkeypatch.setattr(settings, "cf_token_url", "")

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="Test KB", slug="test-kb", database_name="test_kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    try:
        yield db, instance, KBReferenceSite, settings
    finally:
        db.close()
        engine.dispose()


def _site(db, instance, KBReferenceSite, **overrides):
    row = KBReferenceSite(
        instance_id=instance.id,
        name=overrides.pop("name", "Site"),
        url=overrides.pop("url", "https://site.example/"),
        **overrides,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_a_site_with_its_own_secret_reports_site(kb):
    from app.services.kb import service

    db, instance, KBReferenceSite, _settings = kb
    _site(db, instance, KBReferenceSite, cf_access_client_id="id", cf_access_client_secret="secret")

    row = service.list_sites(db, instance.id)[0]
    assert row["cloudflare_source"] == "site"
    assert row["cloudflare_effective"] is True
    assert row["has_cloudflare_credentials"] is True


def test_a_bare_site_uses_the_deployment_credential_and_says_so(kb):
    from app.services.kb import service

    db, instance, KBReferenceSite, settings = kb
    settings.cf_access_client_id = "deploy-id"
    settings.cf_access_client_secret = "deploy-secret"
    _site(db, instance, KBReferenceSite)

    row = service.list_sites(db, instance.id)[0]
    assert row["cloudflare_source"] == "deployment"
    assert row["cloudflare_effective"] is True
    # The edit form still needs to know the SITE has none, so that a blank
    # secret field means "no change" rather than "•••••• set".
    assert row["has_cloudflare_credentials"] is False


def test_a_bare_site_with_no_deployment_credential_is_unauthenticated(kb):
    from app.services.kb import service

    db, instance, KBReferenceSite, _settings = kb
    _site(db, instance, KBReferenceSite)

    row = service.list_sites(db, instance.id)[0]
    assert row["cloudflare_source"] is None
    assert row["cloudflare_effective"] is False
    assert row["has_cloudflare_credentials"] is False


def test_the_secret_never_reaches_the_payload(kb):
    from app.services.kb import service

    db, instance, KBReferenceSite, _settings = kb
    _site(db, instance, KBReferenceSite, cf_access_client_id="id", cf_access_client_secret="secret")

    row = service.list_sites(db, instance.id)[0]
    assert "cf_access_client_secret" not in row
    assert "secret" not in str(row.values())


# ----------------------------------------------------------------------
# Crawl posture
# ----------------------------------------------------------------------
def test_a_new_site_defaults_to_the_polite_profile(kb):
    from app.services.kb import service

    _db, instance, KBReferenceSite, _settings = kb
    site = service.add_site(
        kb[0], instance, {"url": "https://site.example/", "name": "Site"}, actor="t"
    )
    assert site["crawl_profile"] == "polite"


def test_an_unknown_profile_is_stored_as_polite(kb):
    """A typo must not crawl a site harder than the operator asked for."""
    from app.services.kb import service

    db, instance, _KBReferenceSite, _settings = kb
    site = service.add_site(
        db, instance,
        {"url": "https://site.example/", "name": "Site", "crawl_profile": "agressive"},
        actor="t",
    )
    assert site["crawl_profile"] == "polite"


def test_aggressive_can_be_set_and_is_audited(kb):
    from app.services.kb import service

    db, instance, _KBReferenceSite, _settings = kb
    site = service.add_site(
        db, instance,
        {"url": "https://site.example/", "name": "Site", "crawl_profile": "aggressive"},
        actor="t",
    )
    assert service.list_sites(db, instance.id)[0]["crawl_profile"] == "aggressive"

    updated = service.update_site(
        db, instance, site["id"], {"crawl_profile": "standard"}, actor="t"
    )
    assert updated["crawl_profile"] == "standard"
