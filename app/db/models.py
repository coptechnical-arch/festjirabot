"""SQLAlchemy models.

Tables are introduced milestone by milestone; everything registered here is
picked up by Alembic autogenerate through `Base.metadata`.
"""

from __future__ import annotations

from app.db.base import Base

__all__ = ["Base"]
