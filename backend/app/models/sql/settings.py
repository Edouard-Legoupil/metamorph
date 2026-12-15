"""
Application settings model.

``app_settings`` is the documented directory of every setting and the store of
the administrator's overrides (see ``app.core.settings_catalog`` and
``app.core.runtime_settings``). It is the only table this module declares.
"""

from sqlalchemy import Column, String, Text, Integer, Boolean, DateTime, JSON
from sqlalchemy.sql import func

from .base import Base


class AppSettings(Base):
    """One documented setting: its default, metadata and optional override."""

    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)

    # Setting key (unique)
    key = Column(String(200), unique=True, nullable=False, index=True)

    # The documented default (NULL for secrets). Never the admin's value.
    value = Column(Text, nullable=True)
    json_value = Column(JSON, nullable=True)  # metadata: type/scope/restart/default
    # The value set from the administration screen. NULL = no override; the
    # process uses the environment variable, else the documented default.
    override_value = Column(Text, nullable=True)
    updated_by = Column(String(120), nullable=True)

    # Metadata
    description = Column(Text, nullable=True)
    category = Column(String(100), nullable=True)

    # Validation
    is_required = Column(Boolean, default=False)
    is_editable = Column(Boolean, default=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def __repr__(self):
        return f"<AppSettings(id={self.id}, key='{self.key}')>"
