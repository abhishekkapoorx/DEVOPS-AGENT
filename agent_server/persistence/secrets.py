"""User secret adapters and one-time webhook credential management."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_server.persistence.postgres import (
    AuditLogRow,
    CollectorJobRow,
    IntegrationRow,
    KubernetesClusterRow,
    UserSecretRow,
    WebhookSecretRow,
)
from agent_server.secrets import SecretBox


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class SecretRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], secret_box: SecretBox) -> None:
        self._sessions = sessions
        self._box = secret_box

    async def create_webhook_secret(self, user_id: str, name: str) -> tuple[WebhookSecretRow, str]:
        raw = f"whsec_{secrets.token_urlsafe(32)}"
        row = WebhookSecretRow(
            id=uuid4().hex,
            user_id=user_id,
            name=name,
            secret_hash=_hash_secret(raw),
            created_at=datetime.now(timezone.utc),
        )
        async with self._sessions() as session:
            session.add(row)
            await session.commit()
        return row, raw

    async def create_kubernetes_cluster(
        self, user_id: str, name: str, namespaces: list[str]
    ) -> tuple[KubernetesClusterRow, str, str]:
        """Create a tenant-bound cluster and its alert webhook credential."""
        now = datetime.now(timezone.utc)
        cluster_id = uuid4().hex
        connector_token = f"k8sconn_{secrets.token_urlsafe(32)}"
        webhook_token = f"whsec_{secrets.token_urlsafe(32)}"
        associated_data = f"{user_id}:kubernetes-cluster:{cluster_id}"
        ciphertext, nonce = self._box.encrypt(connector_token, associated_data=associated_data)
        cluster = KubernetesClusterRow(
            id=cluster_id,
            owner_user_id=user_id,
            display_name=name,
            namespaces=sorted(set(namespaces)),
            connector_token_hash=_hash_secret(connector_token),
            connector_token_ciphertext=ciphertext,
            connector_token_nonce=nonce,
            key_version=self._box.key_version,
            created_at=now,
            updated_at=now,
        )
        webhook = WebhookSecretRow(
            id=uuid4().hex,
            user_id=user_id,
            cluster_id=cluster_id,
            name=f"{name} Alertmanager",
            secret_hash=_hash_secret(webhook_token),
            created_at=now,
        )
        async with self._sessions() as session:
            session.add(cluster)
            session.add(webhook)
            session.add(
                AuditLogRow(
                    ts=now,
                    actor=user_id,
                    action="kubernetes_cluster_created",
                    object_type="kubernetes_cluster",
                    object_id=cluster_id,
                    details={"namespace_count": len(cluster.namespaces)},
                )
            )
            await session.commit()
        return cluster, connector_token, webhook_token

    async def list_kubernetes_clusters(self, user_id: str) -> list[KubernetesClusterRow]:
        async with self._sessions() as session:
            return list(
                (
                    await session.scalars(
                        select(KubernetesClusterRow)
                        .where(KubernetesClusterRow.owner_user_id == user_id)
                        .order_by(KubernetesClusterRow.created_at.desc())
                    )
                ).all()
            )

    async def get_kubernetes_cluster(
        self, user_id: str, cluster_id: str
    ) -> KubernetesClusterRow | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(KubernetesClusterRow).where(
                    KubernetesClusterRow.id == cluster_id,
                    KubernetesClusterRow.owner_user_id == user_id,
                )
            )

    async def decrypt_kubernetes_cluster_token(self, row: KubernetesClusterRow) -> str:
        return self._box.decrypt(
            row.connector_token_ciphertext,
            row.connector_token_nonce,
            associated_data=f"{row.owner_user_id}:kubernetes-cluster:{row.id}",
        )

    async def revoke_kubernetes_cluster(self, user_id: str, cluster_id: str) -> bool:
        now = datetime.now(timezone.utc)
        async with self._sessions() as session:
            row = await session.scalar(
                select(KubernetesClusterRow).where(
                    KubernetesClusterRow.id == cluster_id,
                    KubernetesClusterRow.owner_user_id == user_id,
                    KubernetesClusterRow.revoked_at.is_(None),
                )
            )
            if row is None:
                return False
            row.revoked_at = now
            row.updated_at = now
            await session.execute(
                update(WebhookSecretRow)
                .where(
                    WebhookSecretRow.cluster_id == cluster_id,
                    WebhookSecretRow.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await session.execute(
                update(CollectorJobRow)
                .where(
                    CollectorJobRow.cluster_id == cluster_id,
                    CollectorJobRow.status.in_(("pending", "claimed")),
                )
                .values(status="failed", error="cluster_revoked", completed_at=now)
            )
            session.add(
                AuditLogRow(
                    ts=now,
                    actor=user_id,
                    action="kubernetes_cluster_revoked",
                    object_type="kubernetes_cluster",
                    object_id=cluster_id,
                    details={},
                )
            )
            await session.commit()
            return True

    async def rotate_kubernetes_cluster(
        self, user_id: str, cluster_id: str
    ) -> tuple[KubernetesClusterRow, str] | None:
        """Rotate collector and Alertmanager credentials for one owned cluster."""
        now = datetime.now(timezone.utc)
        connector_token = f"k8sconn_{secrets.token_urlsafe(32)}"
        webhook_token = f"whsec_{secrets.token_urlsafe(32)}"
        async with self._sessions() as session:
            cluster = await session.scalar(
                select(KubernetesClusterRow).where(
                    KubernetesClusterRow.id == cluster_id,
                    KubernetesClusterRow.owner_user_id == user_id,
                    KubernetesClusterRow.revoked_at.is_(None),
                ).with_for_update()
            )
            if cluster is None:
                return None
            ciphertext, nonce = self._box.encrypt(
                connector_token,
                associated_data=f"{user_id}:kubernetes-cluster:{cluster.id}",
            )
            cluster.connector_token_hash = _hash_secret(connector_token)
            cluster.connector_token_ciphertext = ciphertext
            cluster.connector_token_nonce = nonce
            cluster.key_version = self._box.key_version
            cluster.last_seen_at = None
            cluster.updated_at = now
            await session.execute(
                update(WebhookSecretRow)
                .where(
                    WebhookSecretRow.cluster_id == cluster_id,
                    WebhookSecretRow.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await session.execute(
                update(CollectorJobRow)
                .where(
                    CollectorJobRow.cluster_id == cluster_id,
                    CollectorJobRow.status.in_(("pending", "claimed")),
                )
                .values(status="failed", error="credential_rotated", completed_at=now)
            )
            session.add(
                WebhookSecretRow(
                    id=uuid4().hex,
                    user_id=user_id,
                    cluster_id=cluster_id,
                    name=f"{cluster.display_name} Alertmanager {uuid4().hex[:8]}",
                    secret_hash=_hash_secret(webhook_token),
                    created_at=now,
                )
            )
            session.add(
                AuditLogRow(
                    ts=now,
                    actor=user_id,
                    action="kubernetes_cluster_credentials_rotated",
                    object_type="kubernetes_cluster",
                    object_id=cluster_id,
                    details={},
                )
            )
            await session.commit()
            return cluster, webhook_token

    async def find_webhook_identity(self, raw_secret: str) -> tuple[str, str | None] | None:
        digest = _hash_secret(raw_secret)
        async with self._sessions() as session:
            row = await session.scalar(
                select(WebhookSecretRow).where(
                    WebhookSecretRow.secret_hash == digest,
                    WebhookSecretRow.revoked_at.is_(None),
                )
            )
            if row is None:
                return None
            row.last_used_at = datetime.now(timezone.utc)
            await session.commit()
            return row.user_id, row.cluster_id

    async def authenticate_kubernetes_connector(
        self, raw_token: str
    ) -> KubernetesClusterRow | None:
        digest = _hash_secret(raw_token)
        async with self._sessions() as session:
            row = await session.scalar(
                select(KubernetesClusterRow).where(
                    KubernetesClusterRow.connector_token_hash == digest,
                    KubernetesClusterRow.revoked_at.is_(None),
                )
            )
            if row is None:
                return None
            now = datetime.now(timezone.utc)
            if row.last_seen_at is None or row.last_seen_at < now - timedelta(minutes=1):
                row.last_seen_at = now
                await session.commit()
            return row

    async def list_webhook_secrets(self, user_id: str) -> list[WebhookSecretRow]:
        async with self._sessions() as session:
            return list(
                (
                    await session.scalars(
                        select(WebhookSecretRow)
                        .where(WebhookSecretRow.user_id == user_id, WebhookSecretRow.revoked_at.is_(None))
                        .order_by(WebhookSecretRow.created_at.desc())
                    )
                ).all()
            )

    async def revoke_webhook_secret(self, user_id: str, secret_id: str) -> bool:
        async with self._sessions() as session:
            result = await session.execute(
                update(WebhookSecretRow)
                .where(
                    WebhookSecretRow.id == secret_id,
                    WebhookSecretRow.user_id == user_id,
                    WebhookSecretRow.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(timezone.utc))
            )
            await session.commit()
            return result.rowcount == 1

    async def find_webhook_owner(self, raw_secret: str) -> str | None:
        digest = _hash_secret(raw_secret)
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(WebhookSecretRow).where(WebhookSecretRow.revoked_at.is_(None))
                )
            ).all()
            for row in rows:
                if hmac.compare_digest(row.secret_hash, digest):
                    row.last_used_at = datetime.now(timezone.utc)
                    await session.commit()
                    return row.user_id
        return None

    async def save_resource_secret(self, user_id: str, provider: str, name: str, plaintext: str) -> UserSecretRow:
        associated_data = f"{user_id}:{provider}:{name}"
        ciphertext, nonce = self._box.encrypt(plaintext, associated_data=associated_data)
        async with self._sessions() as session:
            row = await session.scalar(
                select(UserSecretRow).where(
                    UserSecretRow.user_id == user_id,
                    UserSecretRow.provider == provider,
                    UserSecretRow.name == name,
                )
            )
            if row is None:
                row = UserSecretRow(
                    id=uuid4().hex,
                    user_id=user_id,
                    provider=provider,
                    name=name,
                    ciphertext=ciphertext,
                    nonce=nonce,
                    key_version=self._box.key_version,
                    created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
                session.add(row)
            else:
                row.ciphertext = ciphertext
                row.nonce = nonce
                row.key_version = self._box.key_version
                row.updated_at = datetime.now(timezone.utc)
            await session.commit()
            return row

    async def list_resource_secrets(self, user_id: str) -> list[UserSecretRow]:
        async with self._sessions() as session:
            return list(
                (
                    await session.scalars(
                        select(UserSecretRow)
                        .where(UserSecretRow.user_id == user_id)
                        .order_by(UserSecretRow.updated_at.desc())
                    )
                ).all()
            )

    async def delete_resource_secret(self, user_id: str, secret_id: str) -> bool:
        async with self._sessions() as session:
            row = await session.scalar(
                select(UserSecretRow).where(
                    UserSecretRow.id == secret_id,
                    UserSecretRow.user_id == user_id,
                )
            )
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True


    async def save_integration(
        self,
        owner_user_id: str,
        provider: str,
        display_name: str,
        webhook_url: str,
        enabled: bool,
    ) -> IntegrationRow:
        now = datetime.now(timezone.utc)
        async with self._sessions() as session:
            row = await session.scalar(
                select(IntegrationRow).where(
                    IntegrationRow.owner_user_id == owner_user_id,
                    IntegrationRow.provider == provider,
                )
            )
            if row is None:
                row = IntegrationRow(
                    id=uuid4().hex,
                    owner_user_id=owner_user_id,
                    provider=provider,
                    created_at=now,
                )
                session.add(row)
            ciphertext, nonce = self._box.encrypt(
                webhook_url, associated_data=f"{owner_user_id}:{provider}:{row.id}"
            )
            row.display_name = display_name
            row.enabled = enabled
            row.webhook_url_ciphertext = ciphertext
            row.webhook_url_nonce = nonce
            row.key_version = self._box.key_version
            row.updated_at = now
            await session.commit()
            return row

    async def list_integrations(self, owner_user_id: str) -> list[IntegrationRow]:
        async with self._sessions() as session:
            return list(
                (
                    await session.scalars(
                        select(IntegrationRow)
                        .where(IntegrationRow.owner_user_id == owner_user_id)
                        .order_by(IntegrationRow.provider, IntegrationRow.display_name)
                    )
                ).all()
            )

    async def get_integration(self, owner_user_id: str, provider: str) -> IntegrationRow | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(IntegrationRow).where(
                    IntegrationRow.owner_user_id == owner_user_id,
                    IntegrationRow.provider == provider,
                )
            )

    async def decrypt_integration_webhook_url(self, row: IntegrationRow) -> str:
        return self._box.decrypt(
            row.webhook_url_ciphertext,
            row.webhook_url_nonce,
            associated_data=f"{row.owner_user_id}:{row.provider}:{row.id}",
        )

    async def delete_integration(self, owner_user_id: str, provider: str) -> bool:
        async with self._sessions() as session:
            row = await session.scalar(
                select(IntegrationRow).where(
                    IntegrationRow.owner_user_id == owner_user_id,
                    IntegrationRow.provider == provider,
                )
            )
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True


def mask_secret(value: str) -> str:
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}****{value[-4:]}"


__all__ = ["SecretRepository", "mask_secret"]
