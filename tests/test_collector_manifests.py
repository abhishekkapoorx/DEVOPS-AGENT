from io import BytesIO
from zipfile import ZipFile

from agent_server.collector_manifests import helm_values, kustomize_bundle, raw_manifest


def test_raw_manifest_contains_namespaced_read_only_collector_and_secret():
    manifest = raw_manifest(
        api_url="https://agent.example.com",
        cluster_id="cluster-123",
        token="collector-token",
        namespaces=["payments"],
    )

    assert "kind: Role" in manifest
    assert "kind: RoleBinding" in manifest
    assert 'namespace: "payments"' in manifest
    assert "pods/log" in manifest
    assert "collector-token" in manifest
    assert "verbs: [\"get\", \"list\"]" in manifest
    assert "verbs: [\"create\", \"update\", \"delete\"]" not in manifest


def test_helm_and_kustomize_installers_preserve_cluster_identity():
    helm = helm_values(
        api_url="https://agent.example.com",
        cluster_id="cluster-123",
        token="collector-token",
        namespaces=["payments"],
    )
    bundle = kustomize_bundle(
        api_url="https://agent.example.com",
        cluster_id="cluster-123",
        token="collector-token",
        namespaces=["payments"],
    )

    with ZipFile(BytesIO(bundle)) as archive:
        files = set(archive.namelist())
        assert "kustomization.yaml" in files
        assert "collector.yaml" in files
        assert b"cluster-123" in archive.read("collector.yaml")
    assert helm["clusterId"] == "cluster-123"
    assert helm["token"] == "collector-token"
    assert helm["namespaces"] == ["payments"]


def test_helm_values_do_not_duplicate_the_chart_or_pin_a_different_image():
    values = helm_values(
        api_url="https://agent.example.com",
        cluster_id="cluster-123",
        token="collector-token",
        namespaces=["payments"],
    )

    assert set(values) == {"apiUrl", "clusterId", "namespaces", "token"}
    assert "image" not in values
