import json

import pytest

from agent_collector.local_runner import environment_from_values


def test_local_runner_maps_private_helm_values_to_collector_environment(tmp_path):
    values_path = tmp_path / "collector-values.yaml"
    values_path.write_text(
        "apiUrl: https://agent.example.test\n"
        'clusterId: "cluster-123"\n'
        "namespaces:\n  - payments\n"
        'token: "local-only-token"\n',
        encoding="utf-8",
    )

    environment = environment_from_values(values_path, "C:\\Users\\demo\\.kube\\config")

    assert environment["DEVOPS_AGENT_API_URL"] == "https://agent.example.test"
    assert environment["DEVOPS_AGENT_CLUSTER_ID"] == "cluster-123"
    assert environment["DEVOPS_AGENT_NAMESPACES"] == json.dumps(["payments"])
    assert environment["DEVOPS_AGENT_COLLECTOR_TOKEN"] == "local-only-token"
    assert environment["DEVOPS_AGENT_LOCAL_RUNNER"] == "1"
    assert environment["DEVOPS_AGENT_KUBECONFIG"] == "C:\\Users\\demo\\.kube\\config"


@pytest.mark.parametrize(
    "yaml_text",
    [
        "clusterId: cluster-123\nnamespaces: [payments]\napiUrl: https://agent.example.test\n",
        "apiUrl: file:///tmp/x\nclusterId: c\nnamespaces: [payments]\ntoken: t\n",
        "apiUrl: https://agent.example.test\nclusterId: c\nnamespaces: []\ntoken: t\n",
    ],
)
def test_local_runner_rejects_incomplete_or_unsafe_values(tmp_path, yaml_text):
    values_path = tmp_path / "collector-values.yaml"
    values_path.write_text(yaml_text, encoding="utf-8")

    with pytest.raises(ValueError):
        environment_from_values(values_path)
