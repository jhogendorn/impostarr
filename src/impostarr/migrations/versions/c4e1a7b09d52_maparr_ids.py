"""maparr ids on verdicts and the phash corpus

Contract v2 moved episode identity into maparr's id space (see
`plugins/base.py`): a verdict records which maparr episode ids its claim
resolved to, and a corpus row records which maparr episodes a frame-hash
sequence was identified as. Both are nullable because every row written
before this migration has neither.

`phash_corpus.season`/`episodes`/`numbering_source` are deliberately left
in place here: nothing reads them any more, but dropping them belongs with
the rest of the cleanup (maparr plan Task 9), not in the contract flip.

Revision ID: c4e1a7b09d52
Revises: b8d3f6a2c9e1
Create Date: 2026-09-07 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e1a7b09d52"
down_revision: str | None = "b8d3f6a2c9e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("verdicts", sa.Column("claimed_episode_ids", sa.JSON(), nullable=True))
    op.add_column("phash_corpus", sa.Column("episode_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("phash_corpus", "episode_ids")
    op.drop_column("verdicts", "claimed_episode_ids")
