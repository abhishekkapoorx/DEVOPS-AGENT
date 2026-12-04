"""Generate customer-specific Kubernetes collector installation artifacts."""

from __future__ import annotations

import json
import os
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile


COLLECTOR_NAMESPACE = "devops-agent-system"
COLLECTOR_CHART_VERSION = os.getenv("DEVOPS_AGENT_COLLECTOR_CHART_VERSION") or "0.1.0"
COLLECTOR_IMAGE = os.getenv("DEVOPS_AGENT_COLLECTOR_IMAGE") or (
    f"ghcr.io/abhishekkapoorx/devops-agent-collector:{COLLECTOR_CHART_VERSION}"
)


def _scalar(value: str) -> str:
    return json.dumps(value)


def raw_manifest(
    *, api_url: str, cluster_id: str, token: str, namespaces: list[str]
) -> str:
    """Return a complete multi-document install manifest with namespace RBAC."""
    documents = [
        f"""apiVersion: v1
kind: Namespace
metadata:
  name: {COLLECTOR_NAMESPACE}
""",
        f"""apiVersion: v1
kind: ServiceAccount
metadata:
  name: devops-agent-collector
  namespace: {COLLECTOR_NAMESPACE}
automountServiceAccountToken: true
""",
        f"""apiVersion: v1
kind: Secret
metadata:
  name: devops-agent-collector
  namespace: {COLLECTOR_NAMESPACE}
type: Opaque
stringData:
  token: {_scalar(token)}
""",
        f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: devops-agent-collector
  namespace: {COLLECTOR_NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: devops-agent-collector
  template:
    metadata:
      labels:
        app.kubernetes.io/name: devops-agent-collector
    spec:
      serviceAccountName: devops-agent-collector
      automountServiceAccountToken: true
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: collector
          image: {COLLECTOR_IMAGE}
          imagePullPolicy: IfNotPresent
          env:
            - name: DEVOPS_AGENT_API_URL
              value: {_scalar(api_url.rstrip('/'))}
            - name: DEVOPS_AGENT_CLUSTER_ID
              value: {_scalar(cluster_id)}
            - name: DEVOPS_AGENT_NAMESPACES
              value: {_scalar(json.dumps(namespaces, separators=(',', ':')))}
            - name: DEVOPS_AGENT_COLLECTOR_TOKEN
              valueFrom:
                secretKeyRef:
                  name: devops-agent-collector
                  key: token
          resources:
            requests:
              cpu: 25m
              memory: 64Mi
            limits:
              cpu: 250m
              memory: 256Mi
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
""",
    ]
    for namespace in sorted(set(namespaces)):
        documents.append(
            f"""apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: devops-agent-collector
  namespace: {_scalar(namespace)}
rules:
  - apiGroups: [""]
    resources: ["pods", "events", "services", "endpoints"]
    verbs: ["get", "list"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: ["apps"]
    resources: ["deployments", "replicasets"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: devops-agent-collector
  namespace: {_scalar(namespace)}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: devops-agent-collector
subjects:
  - kind: ServiceAccount
    name: devops-agent-collector
    namespace: {COLLECTOR_NAMESPACE}
"""
        )
    return "---\n".join(document.strip() for document in documents) + "\n"


def helm_values(
    *, api_url: str, cluster_id: str, token: str, namespaces: list[str]
) -> dict[str, object]:
    """Return only tenant-specific values for the public OCI Helm chart."""
    return {
        "apiUrl": api_url.rstrip("/"),
        "clusterId": cluster_id,
        "namespaces": sorted(set(namespaces)),
        "token": token,
    }


def helm_values_yaml(
    *, api_url: str, cluster_id: str, token: str, namespaces: list[str]
) -> str:
    """Serialize personalized values for the published OCI chart."""
    values = helm_values(
        api_url=api_url,
        cluster_id=cluster_id,
        token=token,
        namespaces=namespaces,
    )
    namespace_lines = "".join(
        f"  - {_scalar(namespace)}\n" for namespace in values["namespaces"]
    )
    return (
        f"apiUrl: {_scalar(values['apiUrl'])}\n"
        f"clusterId: {_scalar(values['clusterId'])}\n"
        f"namespaces:\n{namespace_lines}"
        f"token: {_scalar(values['token'])}\n"
    )


def kustomize_bundle(
    *, api_url: str, cluster_id: str, token: str, namespaces: list[str]
) -> bytes:
    """Return a self-contained Kustomize install bundle."""
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "resources:\n  - collector.yaml\n",
        )
        archive.writestr(
            "collector.yaml",
            raw_manifest(
                api_url=api_url,
                cluster_id=cluster_id,
                token=token,
                namespaces=namespaces,
            ),
        )
        archive.writestr(
            "README.md",
            "# DevOps Agent Kubernetes collector\n\n"
            "This bundle is personalized and contains a cluster-scoped credential. "
            "Keep it private. Apply with `kubectl apply -k .` from the extracted directory.\n",
        )
    return output.getvalue()


__all__ = [
    "COLLECTOR_CHART_VERSION",
    "helm_values",
    "helm_values_yaml",
    "kustomize_bundle",
    "raw_manifest",
]
