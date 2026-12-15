"""
SQL Database Models for PostgreSQL.

Contains the application settings catalogue model. Knowledge-base models live in
``app.models.sql.kb`` on their own ``KBBase``; account models live in
``app.models.sql.auth``.
"""

from .settings import AppSettings

__all__ = ["AppSettings"]
