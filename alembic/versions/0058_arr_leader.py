"""Instances *arr mandataires et suiveuses

Revision ID: 0058_arr_leader
Revises: 0057_library_vf_indexes
Create Date: 2026-12-11
"""

import sqlalchemy as sa

from alembic import op

revision = "0058_arr_leader"
down_revision = "0057_library_vf_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("arr_instances") as batch_op:
        batch_op.add_column(sa.Column("leader_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("follower_monitor", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.create_foreign_key(
            "fk_arr_instances_leader_id", "arr_instances", ["leader_id"], ["id"], ondelete="SET NULL"
        )
    # Relais bloque vers une suiveuse : un probleme a traiter, rattache a cette instance.
    with op.batch_alter_table("media_issues") as batch_op:
        batch_op.add_column(sa.Column("arr_instance_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_media_issues_arr_instance_id", "arr_instances", ["arr_instance_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    with op.batch_alter_table("media_issues") as batch_op:
        batch_op.drop_constraint("fk_media_issues_arr_instance_id", type_="foreignkey")
        batch_op.drop_column("arr_instance_id")
    with op.batch_alter_table("arr_instances") as batch_op:
        batch_op.drop_constraint("fk_arr_instances_leader_id", type_="foreignkey")
        batch_op.drop_column("follower_monitor")
        batch_op.drop_column("leader_id")
