"""
Database models for Metamorph application.

This module contains SQL models for relational data (PostgreSQL). The
knowledge-base models live under ``app.models.sql.kb``.
"""

from .sql import AppSettings

__all__ = ["AppSettings"]
