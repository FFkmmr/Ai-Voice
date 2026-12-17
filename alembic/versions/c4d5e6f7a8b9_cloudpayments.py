"""CloudPayments (BroadApps aggregator): issued payment links, payment amount and currency

Revision ID: c4d5e6f7a8b9
Revises: b7c8d9e0f1a2
Create Date: 2026-12-17

Additive only: a new table and two nullable columns. Verified payments are journaled in
processed_transactions (transaction_id ``cp-txn:{payment_id}``) with the amount actually
charged in price_local/currency (RUB), so the CRM shows real amounts.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4d5e6f7a8b9'
down_revision: Union[str, Sequence[str], None] = 'b7c8d9e0f1a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('processed_transactions', sa.Column('price_local', sa.Numeric(precision=12, scale=2), nullable=True))
    op.add_column('processed_transactions', sa.Column('currency', sa.String(length=3), nullable=True))
    op.create_table(
        'cloudpayments_checkouts',
        sa.Column('payment_id', sa.String(length=128), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('product_id', sa.String(length=128), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('provider_payment_id', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('payment_id'),
        sa.UniqueConstraint('provider_payment_id', name='uq_cloudpayments_checkouts_provider_payment_id'),
    )
    op.create_index('ix_cloudpayments_checkouts_user_id', 'cloudpayments_checkouts', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_cloudpayments_checkouts_user_id', table_name='cloudpayments_checkouts')
    op.drop_table('cloudpayments_checkouts')
    op.drop_column('processed_transactions', 'currency')
    op.drop_column('processed_transactions', 'price_local')
