"""CRM admin contract: provider usage, catalog, overrides, credentials

Revision ID: b7c8d9e0f1a2
Revises: a1b2c3d4e5f6
Create Date: 2026-12-11

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7c8d9e0f1a2'
down_revision: Union[str, Sequence[str], None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'provider_usage',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=False),
        sa.Column('operation', sa.String(length=32), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=True),
        sa.Column('render_job_id', sa.String(length=36), nullable=True),
        sa.Column('request_id', sa.String(length=128), nullable=True),
        sa.Column('status_url', sa.Text(), nullable=True),
        sa.Column('response_url', sa.Text(), nullable=True),
        sa.Column('unit', sa.String(length=16), nullable=True),
        sa.Column('units', sa.Float(), nullable=True),
        sa.Column('reported_units', sa.Float(), nullable=True),
        sa.Column('tokens', sa.Integer(), nullable=True),
        sa.Column('cost_usd', sa.Numeric(precision=18, scale=8), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('settled_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_provider_usage_created_at', 'provider_usage', ['created_at'])
    op.create_index('ix_provider_usage_render_job_id', 'provider_usage', ['render_job_id'])
    op.create_index('ix_provider_usage_user_id', 'provider_usage', ['user_id'])
    op.create_index('ix_provider_usage_status_created', 'provider_usage', ['status', 'created_at'])

    op.create_table(
        'crm_overrides',
        sa.Column('resource', sa.String(length=16), nullable=False),
        sa.Column('item_id', sa.String(length=64), nullable=False),
        sa.Column('value', sa.JSON(), nullable=False),
        sa.Column('actor', sa.String(length=255), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('resource', 'item_id'),
    )
    op.create_table(
        'crm_products',
        sa.Column('product_id', sa.String(length=128), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=True),
        sa.Column('purchase_kind', sa.String(length=16), nullable=True),
        sa.Column('plan', sa.String(length=16), nullable=True),
        sa.Column('tokens', sa.Integer(), nullable=True),
        sa.Column('archived', sa.Boolean(), nullable=False),
        sa.Column('actor', sa.String(length=255), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('product_id'),
    )
    op.create_table(
        'crm_subscription_grants',
        sa.Column('grant_id', sa.String(length=255), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('product_id', sa.String(length=128), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('grant_id'),
    )
    op.create_index('ix_crm_subscription_grants_user_id', 'crm_subscription_grants', ['user_id'])
    op.create_table(
        'crm_credentials',
        sa.Column('credential_id', sa.String(length=64), nullable=False),
        sa.Column('value_enc', sa.Text(), nullable=False),
        sa.Column('fingerprint', sa.String(length=16), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('credential_id'),
    )

    op.add_column('subscriptions', sa.Column('product_id', sa.String(length=128), nullable=True))
    # existing jobs keep false: their provider cost was never recorded (unmeasured, not 0)
    op.add_column(
        'render_jobs',
        sa.Column('cost_tracked', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column('processed_transactions', sa.Column('kind', sa.String(length=16), nullable=True))
    op.add_column('processed_transactions', sa.Column('event_type', sa.String(length=64), nullable=True))
    op.add_column('processed_transactions', sa.Column('price_usd', sa.Numeric(precision=12, scale=4), nullable=True))
    op.add_column('processed_transactions', sa.Column('store', sa.String(length=32), nullable=True))
    op.add_column('processed_transactions', sa.Column('environment', sa.String(length=16), nullable=True))
    # until now product_id held the event type for cancel/expire rows and the product otherwise
    op.execute(
        "UPDATE processed_transactions SET kind = CASE "
        "WHEN product_id IN ('subscription_cancelled', 'subscription_canceled') THEN 'cancel' "
        "WHEN product_id IN ('subscription_expired', 'subscription_refunded') THEN 'expire' "
        "ELSE 'purchase' END"
    )


def downgrade() -> None:
    op.drop_column('processed_transactions', 'environment')
    op.drop_column('processed_transactions', 'store')
    op.drop_column('processed_transactions', 'price_usd')
    op.drop_column('processed_transactions', 'event_type')
    op.drop_column('processed_transactions', 'kind')
    op.drop_column('render_jobs', 'cost_tracked')
    op.drop_column('subscriptions', 'product_id')
    op.drop_table('crm_credentials')
    op.drop_index('ix_crm_subscription_grants_user_id', table_name='crm_subscription_grants')
    op.drop_table('crm_subscription_grants')
    op.drop_table('crm_products')
    op.drop_table('crm_overrides')
    op.drop_index('ix_provider_usage_status_created', table_name='provider_usage')
    op.drop_index('ix_provider_usage_user_id', table_name='provider_usage')
    op.drop_index('ix_provider_usage_render_job_id', table_name='provider_usage')
    op.drop_index('ix_provider_usage_created_at', table_name='provider_usage')
    op.drop_table('provider_usage')
