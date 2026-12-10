"""
Database Configuration and Setup

Handles SQL database connections and session management.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import os

# ONE declarative base for the whole application.
#
# ``app.database`` used to declare its own ``Base`` while every model in
# ``app/models/sql`` inherited from ``app.models.sql.base.Base``. Two bases mean
# two metadata registries: ``create_all`` on one of them creates nothing, and
# the failure is silent until a query hits a missing table. Importing the
# models' base is the single source of truth.
from app.models.sql.base import Base

# SQL database configuration
def _database_url() -> str:
    """The configured URL, normalised to the driver this image actually ships.

    ``postgresql://`` is ambiguous to SQLAlchemy 2: it selects psycopg (v3),
    which is not installed, and the failure surfaces as
    ``ModuleNotFoundError: No module named 'psycopg'`` at import time -- taking
    down every router and every test module that imports the app. Pinning the
    dialect here makes a bare URL work, which is what every deployment
    template and every test harness passes.
    """
    url = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/metamorph")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    return url


SQLALCHEMY_DATABASE_URL = _database_url()

# Create SQL engine
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
    pool_recycle=3600,
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base is imported from app.models.sql.base at the top of this module: one
# registry, shared by every model and by create_all.


def get_db():
    """
    Dependency to get database session.
    
    Usage:
        from fastapi import Depends
        from app.database import get_db
        
        def some_route(db: Session = Depends(get_db)):
            # Use db here
            pass
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """
    Initialize database tables.
    
    Creates all tables defined in the models.
    """
    # Knowledge-card models were missing from these imports, so their tables were
    # never created even when init_db ran. /api/v1/cards and /api/v1/blocks query
    # them and answered 500 on a table that did not exist.
    from app.models.sql import knowledge_card  # noqa: F401  (registers its models)
    # Knowledge-graph tables (kg_entities / kg_relationships). Registered here so
    # create_all provisions them with the rest of the schema -- the graph is now
    # PostgreSQL, and a missing table would surface as a 500 on every graph call.
    from app.models.sql import knowledge_graph  # noqa: F401  (registers its models)
    # Knowledge Base Builder: the control database holds only the instance
    # registry. Each instance owns a separate database (provisioned on creation)
    # that carries the rest of the kb_* tables.
    from app.services.kb import provisioning as kb_provisioning

    # Import all models to ensure they're registered with Base
    # SQLAlchemy will create tables for all models that inherit from Base
    
    # Import to trigger model registration
    # All models are imported above, which registers them with SQLAlchemy's Base
    
    # Schema evolution goes through the migration runner (app/db/migrations.py).
    # It adopts an existing create_all-built database as its baseline, applies
    # the additive steps after it, records what ran in ``schema_migrations``,
    # and serialises concurrent workers with an advisory lock.
    from app.db import migrations as schema_migrations

    schema_migrations.run(engine, "control")

    # kb_instances lives in the control database; everything else lives in the
    # instance's own database. The helper also adds the provisioning columns to
    # a pre-existing table and moves legacy single-database instances into
    # dedicated databases.
    kb_provisioning.ensure_control_schema()
    kb_provisioning.migrate_legacy()
    # Columns added to the models after an instance database was provisioned,
    # plus any pending migration for every instance database.
    kb_provisioning.upgrade_all_instances()
    print("Database schema is current.")


def drop_db():
    """
    Drop all database tables.
    
    WARNING: This will delete all data!
    """
    from app.models.sql.base import Base
    print("Dropping database tables...")
    Base.metadata.drop_all(bind=engine)
    print("Database tables dropped successfully!")


# For backwards compatibility. Same object as Base -- a second base here would
# reintroduce the split registry this module now avoids.
BaseModel = Base
