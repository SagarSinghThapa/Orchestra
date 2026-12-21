"""add_project_repositories

Revision ID: 007_add_project_repositories
Revises: 006_add_evaluations
Create Date: 2026-12-21 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '007_add_project_repositories'
down_revision: Union[str, Sequence[str], None] = '006_add_evaluations'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create additive project_repositories table for public GitHub snapshot associations."""
    op.create_table(
        'project_repositories',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('project_id', sa.Integer(), nullable=False),
        sa.Column('repo_url', sa.String(length=512), nullable=False),
        sa.Column('owner', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('selected_ref', sa.String(length=255), nullable=True),
        sa.Column('default_branch', sa.String(length=255), nullable=True),
        sa.Column('status', sa.String(length=32), nullable=False, server_default='not_connected'),
        sa.Column('pending_commit_sha', sa.String(length=64), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('active_commit_sha', sa.String(length=64), nullable=True),
        sa.Column('active_snapshot_path', sa.String(length=512), nullable=True),
        sa.Column('active_file_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('active_total_bytes', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('reserved_bytes', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('active_analysis_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('active_analysis_expires_at', sa.DateTime(), nullable=True),
        sa.Column('import_lock_owner', sa.String(length=64), nullable=True),
        sa.Column('import_lock_expires_at', sa.DateTime(), nullable=True),
        sa.Column('fencing_token', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('imported_at', sa.DateTime(), nullable=True),
        sa.Column('last_synced_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.UniqueConstraint('project_id', name='uq_project_repositories_project_id'),
    )
    op.create_index('ix_project_repositories_id', 'project_repositories', ['id'])
    op.create_index('ix_project_repositories_project_id', 'project_repositories', ['project_id'])
    op.create_index('ix_project_repositories_status', 'project_repositories', ['status'])


def downgrade() -> None:
    """Drop project_repositories table cleanly without touching any existing tables."""
    op.drop_index('ix_project_repositories_status', table_name='project_repositories')
    op.drop_index('ix_project_repositories_project_id', table_name='project_repositories')
    op.drop_index('ix_project_repositories_id', table_name='project_repositories')
    op.drop_table('project_repositories')
