"""drop the pre-maparr phash corpus number columns

`phash_corpus.season`/`episodes`/`numbering_source` were the pre-maparr key
(a `(season, episodes)` pair under a numbering source); `episode_ids`
(maparr) replaced them in `c4e1a7b09d52` and nothing reads them any more.
Legacy rows get `episode_ids = '[]'` -- the conversion needs maparr, which a
migration has no access to -- and the column becomes non-null.

The downgrade restores the dropped columns with their old defaults (the
dropped values are not recoverable) and makes `episode_ids` nullable again.

Revision ID: d7f2b4c81a36
Revises: c4e1a7b09d52
Create Date: 2026-09-08 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f2b4c81a36"
down_revision: str | None = "c4e1a7b09d52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE phash_corpus SET episode_ids = '[]' WHERE episode_ids IS NULL")
    with op.batch_alter_table("phash_corpus") as batch:
        batch.alter_column("episode_ids", existing_type=sa.JSON(), nullable=False)
        batch.drop_column("season")
        batch.drop_column("episodes")
        batch.drop_column("numbering_source")


def downgrade() -> None:
    with op.batch_alter_table("phash_corpus") as batch:
        batch.add_column(sa.Column("season", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("episodes", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(
            sa.Column("numbering_source", sa.String(), nullable=False, server_default="tvdb")
        )
        batch.alter_column("episode_ids", existing_type=sa.JSON(), nullable=True)
