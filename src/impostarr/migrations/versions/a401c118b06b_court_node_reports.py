"""court node reports

Revision ID: a401c118b06b
Revises: 735bb431e62b
Create Date: 2026-08-19 12:29:57.145711

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a401c118b06b"
down_revision: str | None = "735bb431e62b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Autogenerate only detects the added columns; the status CHECK
    # constraint (gaining "skipped") is hand-added. SQLite can't ALTER a
    # CHECK constraint in place, so this goes through batch mode, which
    # copies the table under the hood on SQLite and falls back to plain
    # ALTER TABLE on backends (e.g. Postgres) that support it directly.
    with op.batch_alter_table("plugin_results", schema=None) as batch_op:
        batch_op.add_column(sa.Column("node_path", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("node_config_fingerprint", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("node_label", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("parent_path", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("duration_s", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("tokens_in", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("tokens_out", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("cost", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("provider", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("model", sa.String(), nullable=True))
        batch_op.drop_constraint(op.f("ck_plugin_results_status_valid"), type_="check")
        batch_op.create_check_constraint(
            op.f("ck_plugin_results_status_valid"),
            "status IN ('ok', 'abstain', 'error', 'skipped')",
        )


def downgrade() -> None:
    with op.batch_alter_table("plugin_results", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_plugin_results_status_valid"), type_="check")
        batch_op.create_check_constraint(
            op.f("ck_plugin_results_status_valid"),
            "status IN ('ok', 'abstain', 'error')",
        )
        batch_op.drop_column("model")
        batch_op.drop_column("provider")
        batch_op.drop_column("cost")
        batch_op.drop_column("tokens_out")
        batch_op.drop_column("tokens_in")
        batch_op.drop_column("duration_s")
        batch_op.drop_column("parent_path")
        batch_op.drop_column("node_label")
        batch_op.drop_column("node_config_fingerprint")
        batch_op.drop_column("node_path")
