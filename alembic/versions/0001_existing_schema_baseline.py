"""Create any missing tables from the existing workbench schema.

Revision ID: 0001_existing_schema
Revises:
Create Date: 2026-12-11
"""
from alembic import op

from app import models  # noqa: F401 - register all schema objects
from app.database import Base

revision = "0001_existing_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Safe for the current Render database: create_all leaves existing tables and
    # their data untouched, while creating missing workbench tables and indexes.
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    # The baseline is adopted by existing databases and is intentionally irreversible.
    pass
