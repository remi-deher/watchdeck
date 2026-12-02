"""Index VF and subtitle status on library items.

Revision ID: 0056_library_vf_indexes
Revises: 0055_collection_projections
"""

from alembic import op

revision = "0056_library_vf_indexes"
down_revision = "0055_collection_projections"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX IF NOT EXISTS ix_library_items_has_vf ON library_items (has_vf)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_library_items_sub_fr_status ON library_items (sub_fr_status)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_library_items_forced_fr_status ON library_items (forced_fr_status)")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_library_items_forced_fr_status")
    op.execute("DROP INDEX IF EXISTS ix_library_items_sub_fr_status")
    op.execute("DROP INDEX IF EXISTS ix_library_items_has_vf")
