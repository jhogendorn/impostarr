"""phash corpus numbering_source

Every persisted season/episode pair carries the database it numbers
against (`impostarr.numbering`). `phash_corpus` rows are meant to travel
between libraries, so the source is a column, not an assumption. Existing
rows were written from Sonarr data: tvdb.

Revision ID: b8d3f6a2c9e1
Revises: f2a7c9d4e1b3
Create Date: 2026-09-02 01:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8d3f6a2c9e1"
down_revision: str | None = "f2a7c9d4e1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "phash_corpus",
        sa.Column("numbering_source", sa.String(), nullable=False, server_default="tvdb"),
    )


def downgrade() -> None:
    op.drop_column("phash_corpus", "numbering_source")
