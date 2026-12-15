"""Export and bulk import of the website registry.

The registry file is the portable form of a knowledge base's declared website
references: export it, hand it to another knowledge base (or keep it as a
backup), import it in bulk. These tests pin what the file carries — no upload
references, no Cloudflare secrets — and how an import behaves per entry:
create new sites, skip already-declared URLs, report bad entries without
discarding the batch, and leave the database untouched on a dry run.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.models.sql.kb import KBBase, KBInstance

    monkeypatch.setattr(settings, "cf_access_client_id", "")
    monkeypatch.setattr(settings, "cf_access_client_secret", "")
    monkeypatch.setattr(settings, "cf_token_url", "")

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="Test KB", slug="test-kb", database_name="test_kb")
    second = KBInstance(name="Other KB", slug="other-kb", database_name="other_kb")
    db.add_all([instance, second])
    db.commit()
    db.refresh(instance)
    db.refresh(second)
    try:
        yield db, instance, second
    finally:
        db.close()
        engine.dispose()


def _add(db, instance, url, **overrides):
    from app.services.kb import service

    payload = {"name": overrides.pop("name", "Site"), "url": url, **overrides}
    return service.add_site(db, instance, payload, actor="tester")


def test_export_carries_website_declarations_not_secrets_or_uploads(kb):
    from app.services.kb import service

    db, instance, _second = kb
    _add(
        db,
        instance,
        "https://unhcr.org/reports",
        name="UNHCR reports",
        discovery_mode="recurring",
        schedule="weekly",
        scope={"depth": 2, "patterns": ["*reports*"]},
        crawl_profile="standard",
        cf_access_client_id="client-id.access",
        cf_access_client_secret="super-secret",
        cf_token_url="https://team.cloudflareaccess.com/cdn-cgi/access/cfaccess",
    )
    _add(db, instance, "upload:shape", name="Upload: Shape")
    _add(db, instance, "https://data.example.org/", name="Data portal")

    exported = service.export_site_registry(db, instance.id)
    assert exported["format"] == "metamorph.site-registry/v1"
    assert exported["exported_at"]
    urls = [site["url"] for site in exported["sites"]]
    assert urls == ["https://unhcr.org/reports", "https://data.example.org/"]

    first = exported["sites"][0]
    assert first["name"] == "UNHCR reports"
    assert first["discovery_mode"] == "recurring"
    assert first["schedule"] == "weekly"
    assert first["scope"] == {"depth": 2, "patterns": ["*reports*"]}
    assert first["crawl_profile"] == "standard"
    assert first["cf_access_client_id"] == "client-id.access"
    assert "cf_access_client_secret" not in first
    assert "super-secret" not in str(exported)


def test_import_bulk_creates_new_sites_and_skips_declared_urls(kb):
    from app.services.kb import service

    db, instance, _second = kb
    _add(db, instance, "https://existing.example.org/", name="Existing")

    result = service.import_site_registry(
        db,
        instance,
        {
            "format": "metamorph.site-registry/v1",
            "sites": [
                {
                    "name": "New one",
                    "url": "https://new.example.org/",
                    "discovery_mode": "recurring",
                    "schedule": "daily",
                    "scope": {"depth": 1},
                    "crawl_profile": "aggressive",
                },
                {"name": "Already here", "url": "https://existing.example.org/"},
                {"name": "Second new", "url": "https://second.example.org/"},
            ],
        },
        actor="tester",
    )

    assert result["created"] == 2
    assert result["updated"] == 0
    assert result["skipped"] == 1
    assert result["failed"] == 0
    assert result["skipped_sites"][0]["url"] == "https://existing.example.org/"

    sites = {site["url"]: site for site in service.list_sites(db, instance.id)}
    assert set(sites) == {
        "https://existing.example.org/",
        "https://new.example.org/",
        "https://second.example.org/",
    }
    new = sites["https://new.example.org/"]
    assert new["name"] == "New one"
    assert new["discovery_mode"] == "recurring"
    assert new["schedule"] == "daily"
    assert new["scope"] == {"depth": 1}
    assert new["crawl_profile"] == "aggressive"


def test_import_reports_bad_entries_without_discarding_the_batch(kb):
    from app.services.kb import service

    db, instance, _second = kb
    result = service.import_site_registry(
        db,
        instance,
        {
            "sites": [
                {"url": "https://good.example.org/", "name": "Good"},
                {"name": "No URL"},
                {"url": "upload:something", "name": "Upload"},
                {"url": "ftp://bad-scheme.example.org/"},
                {"url": "https://bad-mode.example.org/", "discovery_mode": "always"},
                {"url": "https://bad-scope.example.org/", "scope": "not-an-object"},
                "not-an-object",
            ]
        },
        actor="tester",
    )
    assert result["created"] == 1
    assert result["failed"] == 6
    assert [site["url"] for site in result["sites"]] == ["https://good.example.org/"]
    errors = {error["url"]: error["error"] for error in result["errors"]}
    assert errors["upload:something"] == "upload references are not part of the website registry"
    assert "http:// or https://" in errors["ftp://bad-scheme.example.org/"]
    assert "discovery mode" in errors["https://bad-mode.example.org/"]
    assert "scope" in errors["https://bad-scope.example.org/"]


def test_import_can_update_existing_sites_when_asked(kb):
    from app.services.kb import service

    db, instance, _second = kb
    _add(
        db,
        instance,
        "https://site.example.org/",
        name="Old name",
        discovery_mode="one_shot",
        crawl_profile="polite",
        scope={"depth": 2, "patterns": ["*old*"]},
    )

    result = service.import_site_registry(
        db,
        instance,
        {
            "sites": [
                {
                    "url": "https://site.example.org/",
                    "name": "New name",
                    "crawl_profile": "standard",
                }
            ]
        },
        update_existing=True,
        actor="tester",
    )
    assert result["updated"] == 1
    assert result["created"] == 0
    site = service.list_sites(db, instance.id)[0]
    assert site["name"] == "New name"
    assert site["crawl_profile"] == "standard"
    # Fields the entry did not name are left alone.
    assert site["scope"] == {"depth": 2, "patterns": ["*old*"]}


def test_dry_run_reports_intent_and_writes_nothing(kb):
    from app.services.kb import service

    db, instance, _second = kb
    _add(db, instance, "https://existing.example.org/", name="Existing")
    result = service.import_site_registry(
        db,
        instance,
        {
            "sites": [
                {"url": "https://new.example.org/", "name": "New"},
                {"url": "https://existing.example.org/", "name": "Changed"},
                {"url": "ftp://bad.example.org/"},
            ]
        },
        update_existing=True,
        dry_run=True,
        actor="tester",
    )
    assert result["dry_run"] is True
    assert result["created"] == 1
    assert result["updated"] == 1
    assert result["failed"] == 1
    sites = service.list_sites(db, instance.id)
    assert [site["url"] for site in sites] == ["https://existing.example.org/"]
    assert sites[0]["name"] == "Existing"


def test_export_then_import_round_trips_into_another_knowledge_base(kb):
    from app.services.kb import service

    db, instance, second = kb
    _add(
        db,
        instance,
        "https://site-a.example.org/",
        name="Site A",
        discovery_mode="recurring",
        schedule="monthly",
        crawl_profile="standard",
    )
    _add(db, instance, "https://site-b.example.org/", name="Site B")

    exported = service.export_site_registry(db, instance.id)
    result = service.import_site_registry(db, second, exported, actor="tester")
    assert result["created"] == 2
    assert result["failed"] == 0

    reexported = service.export_site_registry(db, second.id)
    assert reexported["sites"] == exported["sites"]


def test_import_rejects_a_file_without_sites(kb):
    from app.services.kb import service

    db, instance, _second = kb
    with pytest.raises(ValueError, match="no sites"):
        service.import_site_registry(db, instance, {"format": "metamorph.site-registry/v1"})
    with pytest.raises(ValueError, match="no sites"):
        service.import_site_registry(db, instance, {"sites": []})
    with pytest.raises(ValueError, match="object or list"):
        service.import_site_registry(db, instance, "not a mapping")
