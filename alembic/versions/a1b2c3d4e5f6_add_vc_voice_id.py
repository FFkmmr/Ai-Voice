"""add vc_voice_id to voices

Revision ID: a1b2c3d4e5f6
Revises: cc8957e58c63
Create Date: 2026-06-12

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, Sequence[str], None] = 'cc8957e58c63'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('voices', sa.Column('vc_voice_id', sa.String(length=128), nullable=True))


def downgrade() -> None:
    op.drop_column('voices', 'vc_voice_id')
