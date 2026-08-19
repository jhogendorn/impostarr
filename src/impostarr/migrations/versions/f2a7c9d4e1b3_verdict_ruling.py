"""verdict ruling

Revision ID: f2a7c9d4e1b3
Revises: a401c118b06b
Create Date: 2026-08-19 13:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f2a7c9d4e1b3"
down_revision: str | None = "a401c118b06b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("verdicts", sa.Column("ruling", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("verdicts", "ruling")
