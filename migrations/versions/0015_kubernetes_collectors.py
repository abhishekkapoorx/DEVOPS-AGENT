"""Add tenant-scoped Kubernetes collectors and durable collection jobs."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0015_kubernetes_collectors"
down_revision = "0014_integrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "kubernetes_clusters",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_user_id", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("namespaces", postgresql.JSONB(), nullable=False),
        sa.Column("connector_token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("connector_token_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("connector_token_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.String(32), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "display_name", name="uq_kubernetes_clusters_owner_name"),
    )
    op.create_index("ix_kubernetes_clusters_owner_user_id", "kubernetes_clusters", ["owner_user_id"])

    op.add_column(
        "webhook_secrets",
        sa.Column("cluster_id", sa.String(32), sa.ForeignKey("kubernetes_clusters.id", ondelete="CASCADE")),
    )
    op.create_index("ix_webhook_secrets_cluster_id", "webhook_secrets", ["cluster_id"])

    for table in ("raw_webhooks", "alerts", "investigations", "investigation_evidence"):
        op.add_column(table, sa.Column("cluster_id", sa.String(32)))
        op.create_index(f"ix_{table}_cluster_id", table, ["cluster_id"])
    op.add_column("alerts", sa.Column("container", sa.String(255)))
    op.add_column("alerts", sa.Column("service", sa.String(255)))

    op.create_table(
        "collector_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_user_id", sa.String(255), nullable=False),
        sa.Column("cluster_id", sa.String(32), sa.ForeignKey("kubernetes_clusters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("investigation_id", sa.String(32), sa.ForeignKey("investigations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("namespace", sa.String(255)),
        sa.Column("workload", sa.String(255)),
        sa.Column("pod", sa.String(255)),
        sa.Column("container", sa.String(255)),
        sa.Column("service", sa.String(255)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result", postgresql.JSONB()),
        sa.Column("error", sa.String(255)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'claimed', 'completed', 'failed', 'expired')",
            name="ck_collector_jobs_status",
        ),
    )
    op.create_index("ix_collector_jobs_owner_user_id", "collector_jobs", ["owner_user_id"])
    op.create_index("ix_collector_jobs_cluster_id", "collector_jobs", ["cluster_id"])
    op.create_index("ix_collector_jobs_investigation_id", "collector_jobs", ["investigation_id"])
    op.create_index("ix_collector_jobs_status", "collector_jobs", ["status"])
    op.create_index("ix_collector_jobs_expires_at", "collector_jobs", ["expires_at"])
    op.create_index(
        "ix_collector_jobs_cluster_status_created",
        "collector_jobs",
        ["cluster_id", "status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_collector_jobs_cluster_status_created", table_name="collector_jobs")
    op.drop_index("ix_collector_jobs_expires_at", table_name="collector_jobs")
    op.drop_index("ix_collector_jobs_status", table_name="collector_jobs")
    op.drop_index("ix_collector_jobs_investigation_id", table_name="collector_jobs")
    op.drop_index("ix_collector_jobs_cluster_id", table_name="collector_jobs")
    op.drop_index("ix_collector_jobs_owner_user_id", table_name="collector_jobs")
    op.drop_table("collector_jobs")
    op.drop_column("alerts", "service")
    op.drop_column("alerts", "container")
    for table in ("investigation_evidence", "investigations", "alerts", "raw_webhooks"):
        op.drop_index(f"ix_{table}_cluster_id", table_name=table)
        op.drop_column(table, "cluster_id")
    op.drop_index("ix_webhook_secrets_cluster_id", table_name="webhook_secrets")
    op.drop_column("webhook_secrets", "cluster_id")
    op.drop_index("ix_kubernetes_clusters_owner_user_id", table_name="kubernetes_clusters")
    op.drop_table("kubernetes_clusters")
